"""Feed synthetic microphone samples through the host build of the ESP32 supervisor."""

import asyncio
import ctypes as C
import io
import tempfile
import unittest
import wave
from pathlib import Path

from wyoming.event import Event, async_read_event, read_event

from scripts import test_esp32_supervisor as host
from scripts.test_lease import leased_pair


class Device(unittest.TestCase):
    def setUp(self):
        harness = host.SupervisorTests()
        self.addCleanup(harness.doCleanups)
        lib = self.lib = harness.library()
        lib.gateway_supervisor_session.argtypes = [C.c_void_p]
        lib.gateway_supervisor_session.restype = C.c_void_p
        lib.wy_session_wake.argtypes = [C.c_void_p, C.c_char_p, C.c_int, C.c_float, host.IO, C.c_void_p]
        lib.wy_session_send_audio.argtypes = [C.c_void_p, C.c_void_p, C.c_size_t, host.IO, C.c_void_p]
        lib.wy_session_send_played.argtypes = [C.c_void_p, host.IO, C.c_void_p]
        lib.wy_session_playback_configure.argtypes = [C.c_void_p, C.c_void_p, C.c_size_t, C.c_int]
        lib.wy_session_playback_read.argtypes = [C.c_void_p, C.c_void_p, C.c_size_t]
        lib.wy_session_playback_read.restype = C.c_size_t
        self.link = host.FakeTransport()
        self.wire = io.BytesIO()
        self.link.write_fn = host.IO(lambda _, p, n: self.wire.write(C.string_at(p, n)))
        self.sup = harness.run_supervisor(lib, self.link)
        self.session = lib.gateway_supervisor_session(self.sup)
        self.register()

    def register(self):
        self.link.add(0, [Event(type='describe'), Event(type='hermes.register.ok', data={
            'device_id': 'control-fixture', 'protocol_version': 1})])
        self.assertEqual(self.lib.gateway_supervisor_step(self.sup), 0)
        self.assertEqual(self.events(), ['info', 'hermes.register'])

    def events(self):
        self.wire.seek(0)
        types = [event.type for event in iter(lambda: read_event(self.wire), None)]
        self.wire.seek(0)
        self.wire.truncate()
        return types

    def receive(self, event):
        self.link.add(0, [event])
        self.assertEqual(self.lib.gateway_supervisor_step(self.sup), 0)

    def mic(self, pcm):
        return self.lib.wy_session_send_audio(self.session, pcm, len(pcm), self.link.write_fn, None)

    def check_closed(self):
        self.assertEqual(self.mic(b'\x01\x02' * 160), -1)
        self.assertEqual(self.wire.getvalue(), b'')

    def wake(self):
        self.check_closed()
        self.assertEqual(self.lib.wy_session_wake(
            self.session, b'test', -1, -1.0, self.link.write_fn, None), 0)


class ClassicTests(Device):
    def test_eof(self):
        self.check_lost_host()

    def test_read_error(self):
        self.link.eof = False
        self.check_lost_host()

    def check_lost_host(self):
        self.receive(Event(type='run-satellite'))
        self.wake()
        self.assertEqual(self.mic(bytes(320)), 0)
        self.assertEqual(self.events(), ['detection', 'run-pipeline', 'streaming-started', 'audio-chunk'])
        self.assertEqual(self.lib.gateway_supervisor_step(self.sup), -1)
        self.assertEqual(self.link.teardown_calls, 1)
        self.check_closed()

    def test_missing_transcript(self):
        self.receive(Event(type='run-satellite'))
        self.wake()
        self.events()
        for _ in range(2999):
            self.assertEqual(self.mic(bytes(320)), 0)
        self.assertEqual(self.mic(bytes(320)), -1)
        self.assertEqual(self.events(), ['audio-chunk'] * 2999 + ['streaming-stopped'])
        self.check_closed()

    def test_classic_turn(self):
        asyncio.run(asyncio.wait_for(self.exchange(), timeout=5))

    async def exchange(self):
        gateway, _, reader, writer = await leased_pair()
        try:
            await gateway.run()
            self.receive(await async_read_event(reader))
            self.wake()
            pcm = bytes(range(160)) * 2
            self.assertEqual(self.mic(pcm), 0)
            writer.write(self.wire.getvalue())
            self.assertEqual(self.events(), ['detection', 'run-pipeline', 'streaming-started', 'audio-chunk'])
            with tempfile.TemporaryDirectory() as folder:
                clip = Path(folder) / 'sample.wav'
                result = await gateway.capture(clip, seconds=0.01, max_wait=2)
                self.assertEqual((result.detected, result.rate, result.width, result.channels), ('test', 16000, 2, 1))
                with wave.open(str(clip)) as source:
                    self.assertEqual(source.readframes(161), pcm)
                stop = await async_read_event(reader)
                self.assertEqual(stop.type, 'transcript')
                self.receive(stop)
                self.assertEqual(self.events(), ['streaming-stopped'])
                self.check_closed()
                played, _ = await asyncio.gather(
                    gateway.play_wav(clip, pace=0, timeout=2), self.reply(reader, writer))
                self.assertTrue(played)
            self.wake()
            self.events()
            await gateway.pause()
            self.receive(await async_read_event(reader))
            self.assertEqual(self.events(), ['streaming-stopped'])
            self.check_closed()
        finally:
            writer.close()
            await gateway.close()

    async def reply(self, reader, writer):
        ring = (C.c_int32 * 2048)()
        self.assertEqual(self.lib.wy_session_playback_configure(self.session, ring, C.sizeof(ring), 100), 0)
        for expected in ('audio-start', 'audio-chunk', 'audio-stop'):
            event = await async_read_event(reader)
            self.assertEqual(event.type, expected)
            self.receive(event)
        output = (C.c_int32 * len(ring))()
        self.assertGreater(self.lib.wy_session_playback_read(self.session, output, C.sizeof(output)), 0)
        self.assertTrue(any(output))
        self.assertEqual(self.lib.wy_session_send_played(self.session, self.link.write_fn, None), 0)
        writer.write(self.wire.getvalue())
        self.assertEqual(self.events(), ['played'])
