"""A local primary WebSocket, the gateway wake router, and the C device on TCP."""

import asyncio
import base64
import ctypes as C
import os
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from wyoming.event import async_read_event

from satellite_gateway import config, live
from satellite_gateway.loop import VoiceLoop
from test_continuous import LiveDevice, MUTED


class Calls(LiveDevice):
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
        self.assertEqual(self.lease.live_call.state, live.State.STARTED)
        self.assertTrue(self.received.empty())
        self.ready.set()
        await self.expect_mic(bytes(320))
        self.assertEqual(self.lease.live_call.state, live.State.ACTIVE)
        self.ring = (C.c_int32 * 4096)()
        self.assertEqual(self.lib.wy_session_playback_configure(self.session, self.ring, C.sizeof(self.ring), 100), 0)

    async def output(self, pcm):
        await self.ws.send_json({'type': 'session.output_audio.delta', 'delta': base64.b64encode(pcm).decode()})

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

    def test_duplex(self):
        asyncio.run(asyncio.wait_for(self.duplex(), 8))

    async def duplex(self):
        async with self.connected():
            await self.start()
            call = self.lease.live_call
            await self.ws.send_json({'type': 'session.input_transcript.delta', 'delta': 'thanks'})
            await self.ws.send_json({'type': 'session.delegation.created', 'delegation': {'target': 'client'}})
            await self.output(b'\x0c\x00' * 160)
            self.assertEqual((await self.device_event('audio-start')).data['rate'], 48000)
            first = await self.device_event('audio-chunk')
            self.assertEqual(first.payload, b'\x0c\x00' * 478)
            mic = bytes(range(160)) * 2
            self.send_mic(mic)
            await self.expect_mic(mic)
            self.assertEqual((await self.device_event('ping')).data['text'], 'live:1:2')
            self.assertTrue(call.request_end(live.EndRequest.FAREWELL))
            await self.device_event('pause-satellite')
            self.check_closed()
            await self.output(b'\x0c\x00' * 160)
            last = await self.device_event('audio-chunk')
            self.assertEqual(last.payload, b'\x0c\x00' * 480)
            await self.drain()
            self.assertEqual(call.state, live.State.CLOSED)
            self.assertFalse(call.request_end(live.EndRequest.HANG_UP))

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
            now = time.monotonic() + 59
            call.clock = lambda: now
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
