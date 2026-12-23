"""Optional LiveCall callbacks on a loopback connection."""

import asyncio
import time
from unittest.mock import patch

import test_live
from satellite_gateway import live, live_end


class Watcher:
    """A synthetic hook object that records what it is given."""

    port: live.LivePort

    def __init__(self):
        self.mics, self.events, self.closes = [], [], 0
        self.delegated = asyncio.Event()

    def opened(self, port):
        self.port = port

    def mic(self, pcm):
        self.mics.append(pcm)

    def event(self, event):
        self.events.append(event)
        if event['type'] == 'session.delegation.created':
            self.delegated.set()

    def closed(self):
        self.closes += 1


class Broken:
    def opened(self, port):
        self.port = port
        raise RuntimeError

    def mic(self, pcm):
        raise ValueError

    def event(self, event):
        raise KeyError

    def closed(self):
        raise OSError


class Slow(Watcher):
    def mic(self, pcm):
        time.sleep(live.HOOK_BUDGET_SECONDS * 3)


class Hooks(test_live.CallFixture):
    def hooks(self, hooks):
        seen = []
        self.gateway.live_hooks = lambda info: (seen.append(info), hooks)[1]
        return seen

    async def context(self, text='A short hint.', **kw):
        self.assertTrue(self.lease.live_call.hooks.port.append_context(text, **kw))

    def test_goodbye_and_context_together(self):
        asyncio.run(asyncio.wait_for(self.together(), 10))

    async def together(self):
        watcher = Watcher()
        async with self.connected():
            seen = self.hooks(watcher)
            await self.start()
            call = self.lease.live_call
            self.assertEqual([(i.device_id, type(i.generation)) for i in seen], [('control-fixture', int)])
            mic = bytes(range(160)) * 2
            await self.context()
            self.send_mic(mic)
            self.assertEqual(await self.received.get(), {
                'type': 'session.thinking.append', 'event_id': 'ctx-1', 'delegation_id': None,
                'content': 'A short hint.'})
            await self.expect_mic(mic)
            self.assertEqual(watcher.mics, [bytes(320), mic])
            await self.transcript('Goodbye.', 100, 400)
            await self.delegate('bye', 500)
            await watcher.delegated.wait()
            self.assertEqual([e['type'] for e in watcher.events],
                             ['session.input_transcript.delta', 'session.delegation.created'])
            await self.context('during acknowledgment')
            self.send_mic(mic)
            await self.expect_mic(mic)
            self.assertEqual(call.context_dropped, 1)
            await self.await_dismissal()
            self.assertFalse(watcher.port.append_context('after the end was requested'))
            self.assertEqual(await self.received.get(), {'type': 'session.close'})
            await self.device_event('run-satellite')
            await self.turn
            self.assertEqual((watcher.closes, call.hook_errors, call.hooks), (1, 0, None))
            self.assertFalse(watcher.port.active)
            self.assertFalse(watcher.port.append_context('after close'))
            self.assertTrue(self.received.empty())

    def test_factory_hooks_and_gate_that_raise_leave_audio_alone(self):
        asyncio.run(asyncio.wait_for(self.raising(), 10))

    async def raising(self):
        async with self.connected():
            broken = Broken()
            self.gateway.live_hooks = lambda info: broken
            await self.start()
            call = self.lease.live_call
            mic = bytes(range(160)) * 2
            for gate in (lambda: 1 / 0, lambda: False):
                await self.context(valid=gate)
                self.send_mic(mic)
                await self.expect_mic(mic)
            self.assertEqual(call.context_dropped, 2)
            self.assertEqual(call.state, live.State.ACTIVE)
            self.assertGreaterEqual(call.hook_errors, 4)
            self.assertTrue(self.received.empty())
            await self.finish(call)

    async def finish(self, call):
        """End the call and prove the close is the next thing on the wire."""
        self.assertTrue(call.request_end(live.EndRequest.HANG_UP))
        await self.device_event('pause-satellite')
        self.assertEqual(await self.received.get(), {'type': 'session.close'})
        await self.device_event('run-satellite')
        await self.turn
        self.assertEqual(call.state, live.State.CLOSED)

    def test_raising_factory_is_no_hooks(self):
        asyncio.run(asyncio.wait_for(self.factory(), 10))

    async def factory(self):
        async with self.connected():
            def explode(info):
                raise RuntimeError

            self.gateway.live_hooks = explode
            await self.start()
            call = self.lease.live_call
            self.assertIsNone(call.hooks)
            self.send_mic(bytes(320))
            await self.expect_mic(bytes(320))
            self.assertEqual(call.state, live.State.ACTIVE)
            await self.finish(call)
        self.assertIsNone(live.make_hooks(None, self.lease))

    def test_slow_hook_is_detached_and_audio_continues(self):
        asyncio.run(asyncio.wait_for(self.slow(), 10))

    async def slow(self):
        async with self.connected():
            slow = Slow()
            self.hooks(slow)
            await self.start()
            call = self.lease.live_call
            self.assertIsNone(call.hooks)
            self.assertFalse(slow.port.append_context('detached'))
            self.assertEqual(call.hook_errors, 1)
            for _ in range(3):
                self.send_mic(bytes(320))
                await self.expect_mic(bytes(320))
            self.assertEqual(call.hook_errors, 1)
            await self.finish(call)
            self.assertEqual(slow.closes, 1)

    def test_append_limits(self):
        asyncio.run(asyncio.wait_for(self.limits(), 10))

    async def limits(self):
        watcher = Watcher()
        async with self.connected():
            self.hooks(watcher)
            await self.start()
            port = watcher.port
            self.assertFalse(port.append_context('x' * (live.MAX_APPEND_BYTES + 1)))
            self.assertFalse(port.append_context('é' * 251))
            for bad in ('', '  \n', None, b'bytes', 7, '\udfff'):
                self.assertFalse(port.append_context(bad))
            self.assertTrue(port.append_context('x' * live.MAX_APPEND_BYTES))
            self.assertTrue(port.append_context('é' * 250))
            for _ in range(live.CONTEXT_QUEUE - 2):
                self.assertTrue(port.append_context('queued'))
            self.assertFalse(port.append_context('one too many'))
            self.send_mic(bytes(320))
            sent = [await self.received.get() for _ in range(live.CONTEXT_QUEUE)]
            self.assertEqual([e['event_id'] for e in sent], [f'ctx-{n}' for n in range(1, live.CONTEXT_QUEUE + 1)])
            self.assertTrue(all(set(e) == {'type', 'event_id', 'delegation_id', 'content'} for e in sent))
            self.assertTrue(all(e['delegation_id'] is None and len(e['content'].encode()) <= 500 for e in sent))
            await self.expect_mic(bytes(320))
            await self.finish(self.lease.live_call)

    def test_nothing_is_sent_once_the_end_is_requested(self):
        asyncio.run(asyncio.wait_for(self.ending(), 10))

    async def ending(self):
        watcher = Watcher()
        async with self.connected():
            self.hooks(watcher)
            await self.start()
            call = self.lease.live_call
            await self.context()
            self.assertTrue(call.request_end(live.EndRequest.HANG_UP))
            self.assertFalse(watcher.port.append_context('too late'))
            self.send_mic(bytes(320))
            await self.device_event('pause-satellite')
            self.assertEqual(await self.received.get(), {'type': 'session.close'})
            await self.device_event('run-satellite')
            await self.turn
            self.assertTrue(self.received.empty())

    def test_context_waits_out_a_delegation_acknowledgment(self):
        asyncio.run(asyncio.wait_for(self.holding(), 10))

    async def holding(self):
        watcher = Watcher()
        started = asyncio.Event()
        cancelled = asyncio.Event()
        send = live.aiohttp.ClientWebSocketResponse.send_json

        async def block_append(ws, event):
            if event['type'] == 'session.thinking.append':
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            await send(ws, event)

        async with self.connected():
            self.hooks(watcher)
            await self.start()
            call = self.lease.live_call
            now = [100.0]
            call.clock = lambda: now[0]
            with patch.object(live.aiohttp.ClientWebSocketResponse, 'send_json', block_append), \
                    patch.object(live, 'HOOK_BUDGET_SECONDS', 5):
                await self.context('in flight')
                await started.wait()
                await self.delegate('job', 10)
                await watcher.delegated.wait()
                await asyncio.wait_for(cancelled.wait(), 1)
            with patch.object(live.SileroVad, 'is_speech', return_value=True):
                self.send_mic(bytes(320))
                await self.expect_mic(bytes(320))
            await self.context('inside the window')
            self.send_mic(bytes(320))
            await self.expect_mic(bytes(320))
            self.assertEqual(call.context_dropped, 2)
            now[0] += live.ACK_HOLD_SECONDS + 0.1
            await self.context('after the window')
            self.send_mic(bytes(320))
            self.assertEqual((await self.received.get())['content'], 'after the window')
            await self.expect_mic(bytes(320))
            self.assertEqual(call.context_dropped, 2)

    def test_context_waits_while_an_end_decision_is_pending(self):
        asyncio.run(asyncio.wait_for(self.waiting(), 10))

    async def waiting(self):
        watcher = Watcher()
        async with self.connected():
            self.hooks(watcher)
            await self.start()
            call = self.lease.live_call
            now = time.monotonic()
            call.clock = lambda: now
            await self.delegate('bye', 500)
            await watcher.delegated.wait()
            now += live.ACK_HOLD_SECONDS + 0.1
            await self.context('while the decision is pending')
            self.send_mic(bytes(320))
            await self.expect_mic(bytes(320))
            self.assertEqual(call.context_dropped, 1)
            await asyncio.sleep(live_end.ARRIVAL_SECONDS + 0.1)
            await self.transcript('Goodbye.', 100, 400)
            await self.context('after expiry')
            self.assertEqual((await self.received.get())['content'], 'after expiry')
            await asyncio.sleep(live_end.ARRIVAL_SECONDS + 0.1)
            self.send_mic(bytes(320))
            await self.expect_mic(bytes(320))

    def test_refused_append_does_not_end_the_call(self):
        asyncio.run(asyncio.wait_for(self.refused_append(), 10))

    async def refused_append(self):
        watcher = Watcher()
        async with self.connected():
            self.hooks(watcher)
            await self.start()
            call = self.lease.live_call
            await self.context()
            self.send_mic(bytes(320))
            self.assertEqual((await self.received.get())['event_id'], 'ctx-1')
            await self.expect_mic(bytes(320))
            error = {'type': 'error', 'event_id': 'e1', 'error': {
                'type': 'invalid_request_error', 'code': 'invalid_value', 'message': 'refused',
                'client_event_id': 'ctx-1'}}
            await self.ws.send_json(error)
            await asyncio.sleep(0.1)
            self.assertEqual(call.state, live.State.ACTIVE)
            self.assertEqual([e['type'] for e in watcher.events], ['error'])
            self.send_mic(bytes(320))
            await self.expect_mic(bytes(320))
            await self.ws.send_json({**error, 'error': {**error['error'], 'client_event_id': 'other'}})
            await self.device_event('pause-satellite')
            await self.device_event('run-satellite')
            await self.turn
            self.assertEqual(call.state, live.State.CLOSED)

    def test_context_failure_and_stall_do_not_block_audio(self):
        asyncio.run(asyncio.wait_for(self.stall(), 6))

    async def stall(self):
        watcher = Watcher()
        blocked = asyncio.Event()
        release = asyncio.Event()
        send = live.aiohttp.ClientWebSocketResponse.send_json

        async def slow_send(ws, event):
            if event['type'] == 'session.thinking.append':
                if event['content'] == 'fail':
                    raise OSError
                blocked.set()
                await release.wait()
            await send(ws, event)

        async with self.connected():
            self.hooks(watcher)
            await self.start()
            call = self.lease.live_call
            with patch.object(live.aiohttp.ClientWebSocketResponse, 'send_json', slow_send), \
                    patch.object(live, 'HOOK_BUDGET_SECONDS', 5):
                await self.context('fail')
                await self.context('blocked')
                await blocked.wait()
                frames = [bytes([i]) * 320 for i in range(32)]
                for frame in frames:
                    self.send_mic(frame)
                for frame in frames:
                    await self.expect_mic(frame)
                self.assertEqual(watcher.mics[1:], frames)
                self.assertTrue(call.request_end(live.EndRequest.HANG_UP))
                release.set()
                await self.device_event('pause-satellite')
                self.assertEqual(await self.received.get(), {'type': 'session.close'})
                await self.device_event('run-satellite')
                await self.turn
                self.assertEqual(watcher.closes, 1)
