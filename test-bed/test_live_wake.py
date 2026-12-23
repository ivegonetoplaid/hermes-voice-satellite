"""Only a winning, acknowledged local wake may open a live call."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from wyoming.event import Event, async_read_event, async_write_event
from wyoming.ping import Pong
from wyoming.wake import Detection

from satellite_gateway import config
from satellite_gateway.loop import VoiceLoop
from scripts.test_lease import leased_pair
from test_live import CallFixture


@asynccontextmanager
async def device(gateway, capable):
    _, connection, reader, writer = await leased_pair()
    try:
        caps = ['microphone', 'speaker']
        if capable:
            caps.append('continuous-audio')
        connection.identity = SimpleNamespace(capabilities=caps)
        lease = gateway._ensure_lease(connection)
        await lease.run()
        yield lease, reader
    finally:
        writer.close()
        await connection.close()


@pytest.mark.parametrize('enabled, capable, continuous', [
    (False, True, False), (True, False, False), (True, True, True),
])
def test_registration_arm(enabled, capable, continuous):
    async def register():
        gateway = VoiceLoop.__new__(VoiceLoop)
        gateway._log_events = False
        gateway._ensure_fleet()
        with patch.object(config, 'CONTINUOUS_AUDIO', enabled):
            async with device(gateway, capable) as (_, reader):
                arm = await async_read_event(reader)
                assert arm.type == 'run-satellite'
                assert arm.data.get('continuous', False) is continuous

    asyncio.run(asyncio.wait_for(register(), 2))


class LiveWake(CallFixture):
    def test_stronger_second_device_wins(self):
        asyncio.run(asyncio.wait_for(self.compete(), 6))

    async def compete(self):
        async with self.connected(), device(self.gateway, True) as (first, reader):
            self.assertEqual((await async_read_event(reader)).type, 'run-satellite')
            router = self.gateway.wake_router
            router.claim_window_s = 0.1
            # Queue both before yielding so arrival order never depends on socket timing.
            for lease, level, wake_id in ((first, 5, 1), (self.lease, 95, 2)):
                detection = Detection(name='test', context={'wake_level': level})
                lease.live_detection = detection
                router.submit(lease.device_id, detection.name, detection)
                lease.connection.deliver(Event(type='run-pipeline'))
                lease.connection.deliver(Event(type='streaming-started', data={'live_wake': wake_id}))

            self.assertEqual((await async_read_event(reader)).type, 'pause-satellite')
            arm = await async_read_event(reader)
            self.assertEqual(arm.type, 'run-satellite')
            self.assertIs(arm.data['continuous'], True)
            ping = asyncio.create_task(async_read_event(self.reader))
            done, _ = await asyncio.wait({self.turn, ping}, return_when=asyncio.FIRST_COMPLETED)
            self.assertIn(ping, done, 'turn ended without pinging the winning device')
            self.assertEqual(ping.result().type, 'ping')
            self.assertEqual(ping.result().data['text'], 'live:2:1')
            await async_write_event(Pong(text='live:2:1').event(), self.writer)
            self.ready.set()
            self.assertEqual((await self.received.get())['type'], 'session.start')
            self.assertEqual(self.connections, 1)
            await first.close()
            self.assertIsNone(await async_read_event(reader))

    def test_wrong_pong_then_fresh_wake(self):
        asyncio.run(asyncio.wait_for(self.recover(), 6))

    async def recover(self):
        async with self.connected():
            self.ready.set()
            self.sample()
            self.wake()
            self.send_mic(b'\x01\x00' * 160)
            ping = await async_read_event(self.reader)
            self.assertEqual(ping.data['text'], 'live:1:1')
            await async_write_event(Pong(text='live:99:1').event(), self.writer)
            await self.turn
            messages = [self.received.get_nowait()['type'] for _ in range(self.received.qsize())]
            self.assertEqual((self.connections, messages), (0, []))
            await self.device_event('pause-satellite')
            await self.device_event('run-satellite')

            self.turn = asyncio.create_task(self.gateway.one_turn())
            self.sample()
            self.wake()
            fresh = b'\x02\x00' * 160
            self.send_mic(fresh)
            self.assertEqual((await self.device_event('ping')).data['text'], 'live:2:1')
            self.assertEqual((await self.received.get())['type'], 'session.start')
            await self.expect_mic(fresh)
            self.assertEqual(self.connections, 1)
