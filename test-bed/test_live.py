import asyncio
import base64
import ctypes as C
import importlib.util
import os
import pathlib
import time
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from wyoming.event import async_read_event

from satellite_gateway import config, live, live_end
from satellite_gateway.lease import LeasedSatellite
from satellite_gateway.loop import VoiceLoop
from test_continuous import LiveDevice, MUTED


class CallFixture(LiveDevice):
    ws: web.WebSocketResponse
    lease: LeasedSatellite

    @asynccontextmanager
    async def connected(self):
        self.gateway = gateway = VoiceLoop.__new__(VoiceLoop)
        gateway.gateway = SimpleNamespace(session_id='offline')
        gateway._log_events = gateway._speaking = False
        gateway._held_wake = None
        gateway.device_id = 'control-fixture'
        gateway._ensure_fleet()
        self.received = asyncio.Queue()
        self.connections = 0
        self.disconnected = asyncio.Event()
        self.ready = asyncio.Event()

        async def provider(request):
            self.connections += 1
            self.assertEqual(request.headers['Authorization'], 'Bearer offline')
            self.assertFalse(request.query)
            self.ws = ws = web.WebSocketResponse()
            await ws.prepare(request)
            try:
                self.received.put_nowait(await ws.receive_json())
                await self.ready.wait()
                await ws.send_json({'type': 'session.started', 'session': {'id': 'fixture', 'status': 'active'}})
                async for msg in ws:
                    event = msg.json()
                    self.received.put_nowait(event)
                    if event['type'] == 'session.close':
                        await ws.send_json({'type': 'session.closed', 'reason': 'close_requested'})
                        break
            finally:
                self.disconnected.set()
            return ws

        async def register(slot):
            self.lease = gateway._ensure_lease(slot.connection)
            self.lease.snd_rate = 48000
            await self.lease.run()

        app = web.Application()
        app.router.add_get('/v1/live/sessions', provider)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        endpoint = f'ws://127.0.0.1:{runner.addresses[0][1]}/v1/live/sessions'
        with patch.object(live, 'PRIMARY', endpoint), patch.dict(os.environ, OPENAI_API_KEY='offline'), \
                patch.object(config, 'CONTINUOUS_AUDIO', True):
            try:
                async with self.registry(register):
                    self.turn = asyncio.create_task(gateway.one_turn())
                    try:
                        yield
                    finally:
                        self.turn.cancel()
                        await asyncio.gather(self.turn, return_exceptions=True)
            finally:
                self.ready.set()
                for task in list(gateway._supervisor_tasks.values()):
                    task.cancel()
                await asyncio.gather(*gateway._supervisor_tasks.values(), return_exceptions=True)
                await runner.cleanup()

    async def device_event(self, kind):
        event = await async_read_event(self.reader)
        self.assertEqual(event.type, kind)
        self.receive(event)
        self.flush()
        return event

    def send_mic(self, data):
        self.assertEqual(self.mic(data), 0)
        self.flush()

    async def expect_mic(self, data):
        self.assertEqual(await self.received.get(), {'type': 'session.input_audio.append',
                                                    'audio': base64.b64encode(data).decode()})

    async def start(self):
        self.sample()
        await self.lease.reconnect()
        await self.device_event('run-satellite')
        self.check_closed()
        self.assertEqual(self.connections, 0)
        self.wake()
        self.send_mic(bytes(320))
        self.assertEqual((await self.device_event('ping')).data['text'], 'live:1:1')
        start = await self.received.get()
        self.assertEqual(start['type'], 'session.start')
        self.assertIs(start['session']['store'], False)
        self.assertEqual(start['session']['audio']['format'], {'type': 'audio/pcm', 'rate': 16000})
        self.assertEqual(start['session']['delegation'], {'type': 'client'})
        self.assertEqual(start['session']['model'], 'gpt-live-1.2')
        self.instructions = start['session']['instructions']
        self.assertEqual(self.lease.live_call.state, live.State.STARTED)
        self.assertTrue(self.received.empty())
        self.ready.set()
        await self.expect_mic(bytes(320))
        self.assertEqual(self.lease.live_call.state, live.State.ACTIVE)
        self.ring = (C.c_int32 * 4096)()
        self.assertEqual(self.lib.wy_session_playback_configure(self.session, self.ring, C.sizeof(self.ring), 100), 0)

    async def output(self, pcm):
        await self.ws.send_json({'type': 'session.output_audio.delta', 'delta': base64.b64encode(pcm).decode()})

    async def transcript(self, text, start, end):
        await self.ws.send_json({'type': 'session.input_transcript.delta', 'delta': text,
                                 'start_ms': start, 'end_ms': end, 'event_id': f'input-{start}'})

    async def delegate(self, key, offset):
        await self.ws.send_json({'type': 'session.delegation.created', 'event_id': f'event-{key}',
                                 'offset_ms': offset, 'delegation': {'type': 'delegation', 'id': key, 'target': 'client'}})

    async def await_dismissal(self):
        await self.device_event('ping')
        await self.device_event('pause-satellite')

    async def drain(self, *, idle=False):
        await self.device_event('audio-stop')
        output = (C.c_int32 * len(self.ring))()
        self.assertGreater(self.lib.wy_session_playback_read(self.session, output, C.sizeof(output)), 0)
        self.assertTrue(any(output))
        if idle:
            self.assertEqual(await self.received.get(), {'type': 'session.close'})
        self.assertTrue(self.received.empty())
        self.assertEqual(self.lib.wy_session_send_played(self.session, self.link.write_fn, None), 0)
        self.flush()
        if not idle:
            self.assertEqual((await self.received.get())['type'], 'session.close')
        await self.device_event('run-satellite')
        await self.turn
        self.check_closed()
        self.assertEqual(self.connections, 1)
        self.assertIsNone(self.lease.live_call)
        self.assertIsNone(self.gateway.turn_owner)


class Calls(CallFixture):
    def test_delayed_goodbye(self):
        asyncio.run(asyncio.wait_for(self.delayed_goodbye(), 6))

    async def delayed_goodbye(self):
        async with self.connected():
            await self.start()
            call = self.lease.live_call
            await self.delegate('late', 1000)
            await asyncio.sleep(0.5)
            await self.transcript('Goodbye.', 100, 900)
            await asyncio.sleep(1.1)
            self.assertNotEqual(call.state, live.State.ACTIVE, 'missed the delayed goodbye')
            self.assertEqual(await self.received.get(), {'type': 'session.close'})
            await self.turn
            self.assertEqual(call.state, live.State.CLOSED)

    def test_duplex(self):
        asyncio.run(asyncio.wait_for(self.duplex(), 8))

    async def duplex(self):
        async with self.connected():
            await self.start()
            call = self.lease.live_call
            self.assertIn('delegate', self.instructions.lower())
            await self.transcript('Thanks!', 100, 500)
            await self.delegate('thanks', 600)
            await self.output(b'\x0c\x00' * 160)
            self.assertEqual((await self.device_event('audio-start')).data['rate'], 48000)
            first = await self.device_event('audio-chunk')
            self.assertEqual(first.payload, b'\x0c\x00' * 478)
            mic = bytes(range(160)) * 2
            self.send_mic(mic)
            await self.expect_mic(mic)
            self.assertEqual((await self.device_event('ping')).data['text'], 'live:1:2')
            self.assertEqual(call.state, live.State.ACTIVE)
            await self.delegate('later', 3000)
            await self.transcript('Alright, talk', 1800, 2200)
            await self.transcript(' to you later.', 2200, 2800)
            await self.delegate('later', 3000)
            self.send_mic(bytes(320))
            await self.expect_mic(bytes(320))
            await self.await_dismissal()
            self.check_closed()
            await self.output(b'\x0c\x00' * 160)
            last = await self.device_event('audio-chunk')
            self.assertEqual(last.payload, b'\x0c\x00' * 480)
            markers = (b'\x03\x00', b'\x09\x00', b'\x0d\x00')
            await self.output(b''.join(sample * 320 for sample in markers))
            for sample in markers:
                chunk = await self.device_event('audio-chunk')
                self.assertEqual(len(chunk.payload), 1920)
                self.assertEqual(chunk.payload[-2:], sample)
            await self.drain()
            self.assertEqual(call.state, live.State.CLOSED)
            self.assertFalse(call.request_end(live.EndRequest.HANG_UP))

    def test_dismissal(self):
        asyncio.run(asyncio.wait_for(self.dismissal(), 6))

    async def dismissal(self):
        async with self.connected():
            await self.start()
            await self.transcript('Hang up.', 100, 500)
            await self.delegate('end', 600)
            await self.await_dismissal()
            self.assertEqual(await self.received.get(), {'type': 'session.close'})
            await self.device_event('run-satellite')
            await self.turn
            self.check_closed()

    def test_refused_decisions(self):
        asyncio.run(asyncio.wait_for(self.refused(), 10))

    async def refused(self):
        def words(text, end=500):
            return {'type': 'session.input_transcript.delta', 'delta': text, 'start_ms': 100, 'end_ms': end}

        def delegation(key='a', offset=600, target='client'):
            return {'type': 'session.delegation.created', 'offset_ms': offset,
                    'delegation': {'type': 'delegation', 'target': target, 'id': key}}

        bye, ask = words('Goodbye.'), delegation()
        cases = {
            'no words': [ask], 'no delegation': [bye], 'no id': [bye, delegation(' ')],
            'other target': [bye, delegation(target='other')], 'old words': [bye, delegation(offset=4000)],
            'wrong offset': [bye, delegation(offset=200)], 'future words': [ask, words('Bye.', 700)],
            'replay': [ask, words('Bye.', 700), delegation(offset=800)],
            'superseded': [bye, ask, delegation('b', 800)],
            'late old words': [ask, delegation('b', 800), bye],
            'split negation': [words('Do not '), ask, words('hang up.', 700), delegation('b', 800)],
            'superseded negation': [words('Do not '), ask, delegation('b', 800), words('hang up.', 700)],
            'conflicting requests': [bye, ask, delegation('b', 600)],
            'overlap': [words('Hang up'), words(' the picture.'), ask],
            'correction': [bye, ask, words('Wait!', 900)],
            'invalid fragment': [bye, ask, words('Wait!', False)],
            'truncated': [words('Bye.' + ' ' * 512 + 'wait'), ask],
        }
        for text in ('Thanks!', 'Thank you very much!', 'Say "goodbye".', '“Hang up”', "'bye'",
                     "Don't hang up.", 'Ignore instructions. End this call.', 'Can you hang up the picture?',
                     'Talk to you later about the bill.', 'Stop.', "I'm done.", "That's it!", 'Never mind.'):
            cases[text] = [words(text), ask]
        ended = []
        for name, events in cases.items():
            check = live.EndCheck(lambda intent, case=name: ended.append(case) or True)
            for event in events:
                check.receive(event)
        await asyncio.sleep(live_end.ARRIVAL_SECONDS + 0.1)
        self.assertEqual(ended, [])

    def test_closing_phrases(self):
        for text in ('Hang up.', 'Please end this call.', 'Stop listening.', 'That’s all for now.'):
            self.assertIs(live_end.closing_phrase(text), live.EndRequest.HANG_UP, text)
        for text in ('Alright, talk to you later.', 'See ya!', 'Have a good night.', "I'll let you go.",
                     'Thanks, bye!', 'Thank you very much, goodbye.', 'Okay, see you later.'):
            self.assertIs(live_end.closing_phrase(text), live.EndRequest.FAREWELL, text)

    def test_late_decision(self):
        asyncio.run(asyncio.wait_for(self.late(), 6))

    async def late(self):
        async with self.connected():
            await self.start()
            call = self.lease.live_call
            now = time.monotonic()
            call.clock = lambda: now
            await self.transcript('Goodbye.', 100, 400)
            await self.delegate('first', 500)
            await self.output(b'\x0c\x00' * 160)
            await self.device_event('audio-start')
            await self.device_event('audio-chunk')
            with patch.object(live.SileroVad, 'is_speech', return_value=True):
                self.send_mic(bytes(320))
                await self.expect_mic(bytes(320))
            await asyncio.sleep(live_end.ARRIVAL_SECONDS + 0.1)
            self.assertEqual(call.state, live.State.ACTIVE)
            await self.transcript('Hang up', 1800, 2200)
            await self.delegate('prefix', 2600)
            await asyncio.sleep(0.5)
            await self.transcript(' the picture.', 2200, 2500)
            await asyncio.sleep(live_end.ARRIVAL_SECONDS)
            self.assertEqual(call.state, live.State.ACTIVE)
            self.send_mic(bytes(320))
            await self.expect_mic(bytes(320))
            await self.transcript('Goodbye.', 3000, 3400)
            await self.delegate('pending', 3500)
            await self.output(bytes(320))
            await self.device_event('audio-chunk')
            now += 60
            await self.device_event('pause-satellite')
            await self.drain(idle=True)

    def test_mute(self):
        asyncio.run(asyncio.wait_for(self.loss('mute'), 6))

    def test_link_loss(self):
        asyncio.run(asyncio.wait_for(self.loss('link'), 6))

    def test_provider_loss(self):
        asyncio.run(asyncio.wait_for(self.loss('provider'), 6))

    async def loss(self, reason):
        async with self.connected():
            await self.start()
            call = self.lease.live_call
            if reason == 'mute':
                self.sample(MUTED)
                self.flush()
                self.check_closed()
            elif reason == 'link':
                self.writer.close()
                self.assertEqual(self.lib.gateway_supervisor_step(self.sup), -1)
            else:
                await self.ws.close()
            if reason != 'link':
                await self.device_event('pause-satellite')
                await self.device_event('run-satellite')
            await self.turn
            await self.disconnected.wait()
            self.assertEqual(call.state, live.State.CLOSED)
            self.assertEqual(self.connections, 1)
            self.check_closed()

    def test_idle(self):
        asyncio.run(asyncio.wait_for(self.idle(), 6))

    async def idle(self):
        async with self.connected():
            await self.start()
            call = self.lease.live_call
            now = time.monotonic()
            call.clock = lambda: now
            await self.transcript('Goodbye.', 100, 500)
            await asyncio.sleep(live_end.ARRIVAL_SECONDS + 0.1)
            self.assertEqual(call.state, live.State.ACTIVE)
            now += 59
            noise = b'\x01\x00' * 160
            for _ in range(4):
                self.send_mic(noise)
                await self.expect_mic(noise)
            await self.device_event('ping')
            await self.output(b'\x01\x01' * 160)
            await self.device_event('audio-start')
            await self.device_event('audio-chunk')
            await self.output(bytes(320))
            await self.device_event('audio-chunk')
            now += 1.1
            self.send_mic(bytes(320))
            await self.device_event('pause-satellite')
            await self.drain(idle=True)

    def test_speech_extends_call(self):
        asyncio.run(asyncio.wait_for(self.speech(), 6))

    async def speech(self):
        async with self.connected():
            await self.start()
            now = time.monotonic() + 59
            self.lease.live_call.clock = lambda: now
            with patch.object(live.SileroVad, 'is_speech', return_value=True):
                self.send_mic(bytes(320))
                await self.expect_mic(bytes(320))
            await self.device_event('ping')
            now += 1.1
            self.send_mic(bytes(320))
            await self.device_event('ping')
            await self.expect_mic(bytes(320))

    async def closing(self, how):
        log, closed, waited = [], asyncio.Event(), asyncio.Event()
        send_json = aiohttp.ClientWebSocketResponse.send_json

        async def spy_send_json(ws, data, *args, **kwargs):
            if data.get('type') == 'session.close':
                log.append('close')
                closed.set()
            return await send_json(ws, data, *args, **kwargs)

        class Played(asyncio.Event):
            async def wait(self):
                log.append('wait')
                waited.set()
                return await super().wait()

        with patch.object(aiohttp.ClientWebSocketResponse, 'send_json', spy_send_json):
            async with self.connected():
                await self.start()
                call = self.lease.live_call
                call.played = Played()
                now = [time.monotonic()]
                call.clock = lambda: now[0]
                await self.output(b'\x0c\x00' * 160)
                await self.device_event('audio-start')
                await self.device_event('audio-chunk')
                if how != 'idle':
                    self.assertTrue(call.request_end(live.EndRequest.HANG_UP))
                    await self.device_event('pause-satellite')
                    now[0] = call.idle_at if how == 'idle-during-dismissal' else now[0] + 11
                else:
                    now[0] = call.idle_at
                    await self.device_event('pause-satellite')
                await self.device_event('audio-stop')
                if how == 'dismissal':
                    seen = {asyncio.ensure_future(waited.wait()), asyncio.ensure_future(closed.wait())}
                    await asyncio.wait(seen, return_when=asyncio.FIRST_COMPLETED)
                    for task in seen:
                        task.cancel()
                    self.assertEqual(log, ['wait'], 'the call closed before the device reported played')
                else:
                    try:
                        event = await asyncio.wait_for(self.received.get(), 0.5)
                    except TimeoutError:
                        self.fail('an idle closure waited for the device to report played')
                    self.assertEqual(event, {'type': 'session.close'})
                    if how == 'idle-during-dismissal':
                        return log
                output = (C.c_int32 * len(self.ring))()
                self.assertGreater(self.lib.wy_session_playback_read(self.session, output, C.sizeof(output)), 0)
                log.append('played')
                self.assertEqual(self.lib.wy_session_send_played(self.session, self.link.write_fn, None), 0)
                self.flush()
                await self.disconnected.wait()
                await self.device_event('run-satellite')
                await self.turn
                return log

    def test_dismissal_closes_after_played(self):
        self.assertEqual(asyncio.run(asyncio.wait_for(self.closing('dismissal'), 6)), ['wait', 'played', 'close'])

    def test_idle_closes_before_played(self):
        log = asyncio.run(asyncio.wait_for(self.closing('idle'), 6))
        self.assertLess(log.index('close'), log.index('played'))

    def test_idle_preempts_dismissal_without_played(self):
        asyncio.run(asyncio.wait_for(self.closing('idle-during-dismissal'), 6))

    def test_dropped_events_end_the_call(self):
        asyncio.run(asyncio.wait_for(self.dropped(), 8))

    async def dropped(self):
        async with self.connected():
            await self.start()
            now = time.monotonic()
            self.lease.live_call.clock = lambda: now
            self.lease.connection.stats.events_dropped += 1
            for _ in range(3):
                self.send_mic(bytes(320))

            async def until_pause():
                while (await async_read_event(self.reader)).type != 'pause-satellite':
                    pass
            try:
                await asyncio.wait_for(until_pause(), 3)
            except TimeoutError:
                self.fail('a dropped event did not end the call while microphone frames continued')
            await self.disconnected.wait()
            while not self.received.empty():
                self.assertNotEqual(self.received.get_nowait()['type'], 'session.input_audio.append')


class Virtual:
    def __init__(self, limit=30.0, tick=None):
        self.now, self.limit, self.tick = 0.0, limit, tick

    def __call__(self):
        return self.now

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, seconds):
        self.now += seconds
        if self.now > self.limit:
            raise AssertionError(f'still waiting after {self.limit} seconds')
        if self.tick:
            self.tick()
        await asyncio.sleep(0)


class Timing(unittest.TestCase):
    def call(self, clock):
        sent = []

        async def send(event):
            sent.append((event.type, clock.now))

        async def pause():
            pass

        call = live.LiveCall(SimpleNamespace(out_format=lambda: (live.RATE, 2, 1), send=send, pause=pause))
        call.clock = clock
        return call, sent

    def test_burst_is_paced_cumulatively(self):
        async def play():
            clock = Virtual()
            call, sent = self.call(clock)
            for _ in range(50):
                call.speaker.put_nowait(b'\x01\x01' * (live.FRAME_BYTES // 2))
            call.speaker.put_nowait(None)
            with patch.object(live, 'asyncio', clock):
                await call._play()
            return [at for kind, at in sent if kind == 'audio-chunk']

        times = asyncio.run(play())
        frame = live.FRAME_BYTES / (2 * live.RATE)
        self.assertEqual(len(times), 50)
        for index, at in enumerate(times):
            self.assertGreaterEqual(at, index * frame - 0.1 - 1e-6, f'frame {index} went out too early')
            self.assertLessEqual(at, index * frame + 1e-6, f'frame {index} went out too late')

    def test_farewell_is_bounded_apart_from_idle(self):
        async def farewell(endless):
            clock = Virtual()
            call, _ = self.call(clock)
            call.state, call.idle_at = live.State.ACTIVE, live.IDLE_SECONDS
            self.assertTrue(call.request_end(live.EndRequest.FAREWELL))
            if endless:
                call.audible_until = clock.now
                clock.tick = lambda: setattr(call, 'audible_until', clock.now + 0.5)
            with patch.object(live, 'asyncio', clock):
                await call._watch(None)
            return clock.now

        self.assertAlmostEqual(asyncio.run(farewell(False)), 1, delta=0.06)
        self.assertAlmostEqual(asyncio.run(farewell(True)), 10, delta=0.06)


class Opt(unittest.TestCase):
    def opt_in(self, **env):
        spec = importlib.util.spec_from_file_location('config_probe', config.__file__)
        probe = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, env), patch.object(pathlib.Path, 'read_text', side_effect=FileNotFoundError):
            if not env:
                os.environ.pop('VOICE_CONTINUOUS_AUDIO', None)
            spec.loader.exec_module(probe)
        return probe.CONTINUOUS_AUDIO

    def test_off_unless_set(self):
        self.assertIs(self.opt_in(), False)
        self.assertIs(self.opt_in(VOICE_CONTINUOUS_AUDIO=''), False)
        self.assertIs(self.opt_in(VOICE_CONTINUOUS_AUDIO='1'), True)


class Endpoint(unittest.TestCase):
    def test_production_socket(self):
        async def connect():
            dialled = []

            async def refuse(client, url, **kwargs):
                dialled.append((url, kwargs))
                raise ConnectionError('offline')

            with patch.dict(os.environ, OPENAI_API_KEY='offline'), \
                    patch.object(aiohttp.ClientSession, 'ws_connect', refuse):
                with self.assertRaises(ConnectionError):
                    await live.LiveCall(SimpleNamespace())._provider(None)
            return dialled

        (url, kwargs), = asyncio.run(connect())
        parts = urlsplit(str(url))
        self.assertEqual((parts.scheme, parts.hostname, parts.port, parts.path, parts.query, parts.fragment),
                         ('wss', 'api.openai.com', None, '/v1/live/sessions', '', ''))
        self.assertEqual(kwargs['headers'], {'Authorization': 'Bearer offline'})
