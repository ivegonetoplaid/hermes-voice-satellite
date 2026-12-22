"""Exercise real device framing and the registry with generated audio and a monotonic test clock."""

import asyncio
import ctypes as C
from contextlib import asynccontextmanager

from wyoming.event import Event, async_read_event
from wyoming.ping import Ping
from wyoming.wake import Detection

from satellite_gateway.lease import LeasedSatellite
from satellite_gateway.registry import RegistryServer, SatelliteRegistry
from scripts import test_esp32_supervisor as host
from test_classic import Device

CLEAR = bytes([0, 1, 0, 1, 0, 1])
MUTED = bytes([0, 0, 1, 0, 0, 0])
ARM = Event(type='run-satellite', data={'continuous': True})


class LiveDevice(Device):
    def register(self):
        self.now = host.NOW(lambda: self.link.clock.value)
        self.lib.wy_session_enable_live.argtypes = [C.c_void_p, host.NOW]
        self.lib.wy_session_check_mute.argtypes = [C.c_void_p, C.c_int64, C.c_void_p, C.c_size_t, host.IO, C.c_void_p]
        self.lib.wy_session_enable_live(self.session, self.now)
        super().register()

    def sample(self, reply=CLEAR, age=0):
        self.assertEqual(self.lib.wy_session_check_mute(
            self.session, self.now() - age, reply, len(reply or b''), self.link.write_fn, None), 0)

    def flush(self):
        self.writer.write(self.wire.getvalue())
        self.wire.seek(0)
        self.wire.truncate()

    @asynccontextmanager
    async def registry(self, registered):
        server = RegistryServer(SatelliteRegistry(), '127.0.0.1', 0, on_registered=registered)
        await server.start()
        try:
            port = server._server._server.sockets[0].getsockname()[1]
            self.reader, self.writer = await asyncio.open_connection('127.0.0.1', port)
            try:
                self.lib.wy_session_init.argtypes = [C.c_void_p, C.c_char_p, C.c_char_p]
                self.lib.wy_session_step.argtypes = [C.c_void_p, host.IO, host.IO, C.c_void_p]
                self.assertEqual(self.lib.wy_session_init(self.session, b'control-fixture', b'boot-2'), 0)
                for kind in ('describe', 'hermes.register.ok', 'run-satellite'):
                    event = await async_read_event(self.reader)
                    self.assertEqual(event.type, kind)
                    self.link.add(0, [event])
                    self.assertEqual(self.lib.wy_session_step(
                        self.session, self.link.read_fn, self.link.write_fn, None), 0)
                    self.flush()
                yield
            finally:
                self.writer.close()
                await self.writer.wait_closed()
        finally:
            await server.stop()


class LeaseTests(LiveDevice):
    def test_mute(self):
        self.receive(ARM)
        for reply in (None, MUTED, bytes(5), bytes([64, 0, 0, 0, 0, 0]), CLEAR[:-1] + b'\xff'):
            self.sample(reply)
            self.assertEqual(self.lib.wy_session_wake(self.session, b'test', 50, .9, self.link.write_fn, None), -1)
            self.check_closed()
        self.sample()
        self.receive(Event(type='wake-now'))
        self.check_closed()
        self.wake()
        self.events()
        self.sample(MUTED)
        self.assertEqual(self.events(), ['streaming-stopped'])
        self.sample()
        self.receive(Ping(text='live:1:1').event())
        self.assertEqual(self.events(), ['pong'])
        self.check_closed()
        self.wake()
        self.events()
        self.link.clock.value += 2_000_000
        self.assertEqual(self.mic(bytes(320)), -1)
        self.assertEqual(self.events(), ['streaming-stopped'])
        self.check_closed()

    def test_expiry(self):
        self.receive(ARM)
        self.sample()
        self.wake()
        self.events()
        for i in range(1, 33):
            self.link.clock.value += 1_000_000
            self.sample()
            self.receive(Ping(text=f'live:1:{i}').event())
            for _ in range(100):
                self.assertEqual(self.mic(bytes(320)), 0)
            self.assertEqual(self.events(), ['pong'] + ['audio-chunk'] * 100)
        for text in ('live:1:32', 'live:1:34', 'live:2:33', 'ordinary'):
            self.link.clock.value += 1_000_000
            self.sample()
            self.receive(Ping(text=text).event())
            self.assertEqual(self.events(), ['pong'])
        self.link.clock.value += 1_000_000
        self.sample()
        self.assertEqual(self.events(), ['streaming-stopped'])
        self.receive(Ping(text='live:1:33').event())
        self.assertEqual(self.events(), ['pong'])
        self.check_closed()

    def test_wake(self):
        asyncio.run(asyncio.wait_for(self.exchange(), 5))

    async def exchange(self):
        async def register(slot):
            self.lease = LeasedSatellite(slot.connection, continuous=True)
            await self.lease.run()

        async with self.registry(register):
            self.sample()
            self.check_closed()
            self.wake()
            pcm = bytes(range(160)) * 2
            self.assertEqual(self.mic(pcm), 0)
            self.flush()
            detection = Detection.from_event(await self.lease.next_event(1))
            self.lease.live_detection = detection
            pending = asyncio.create_task(self.lease.begin_live(detection))
            ping = await async_read_event(self.reader)
            self.assertEqual(ping.data, {'text': 'live:1:1'})
            self.receive(ping)
            self.flush()
            await pending
            self.assertEqual((await self.lease.next_event(1)).payload, pcm)
            with self.assertRaises(ConnectionError):
                await self.lease.begin_live(detection)
            self.assertEqual(self.lib.gateway_supervisor_step(self.sup), -1)
            self.check_closed()
