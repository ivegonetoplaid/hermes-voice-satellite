"""Check classic control frames and the playback format for each device."""

import asyncio
from unittest.mock import patch

from wyoming.event import async_read_event

from satellite_gateway.satellite import SatelliteClient
from scripts.test_lease import leased_pair


def test_run_and_pause():
    async def controls():
        gateway, _, reader, writer = await leased_pair()
        try:
            await gateway.run()
            await gateway.pause()
            assert (await async_read_event(reader)).type == 'run-satellite'
            assert (await async_read_event(reader)).type == 'pause-satellite'
        finally:
            writer.close()
            await gateway.close()

    asyncio.run(asyncio.wait_for(controls(), timeout=2))


def test_playback_format():
    client = SatelliteClient('localhost', 0)
    assert client.out_format() == (22050, 2, 1)
    for rate, expected in [(0, 22050), (1, 1), ('48000', 22050), (48000, 48000)]:
        with patch.object(client, 'snd_rate', rate, create=True):
            assert client.out_format() == (expected, 2, 1)
