import asyncio
import unittest

import test_live
from satellite_gateway import live
from satellite_gateway.live_end import EndCheck, EndRequest


def words(text, start, end, side='input'):
    return {'type': f'session.{side}_transcript.delta', 'delta': text, 'start_ms': start, 'end_ms': end}


def delegate(offset):
    return {'type': 'session.delegation.created', 'offset_ms': offset,
            'delegation': {'type': 'delegation', 'target': 'client', 'id': 'end'}}


class Pairing(unittest.IsolatedAsyncioTestCase):
    async def test_hang_up_after_short_answer(self):
        ended = []
        check = EndCheck(lambda intent: ended.append(intent) or True)
        check.receive(words('What time is it?', 50, 800))
        check.receive(words('Seven.', 920, 1320, 'output'))
        check.caller_spoke()
        check.receive(words(' Hang up.', 1640, 2220))
        check.receive(delegate(2390))
        await asyncio.sleep(1.4)
        self.assertEqual(ended, [EndRequest.HANG_UP])

    async def test_delegation_age_at_pairing(self):
        ended = []
        loop = asyncio.get_running_loop()
        for delay in (2.0, 3.1):
            check = EndCheck(lambda intent, lag=delay: ended.append((lag, intent)) or True)
            check.receive(words('Hang up.', 50, 720))
            loop.call_later(delay, check.receive, delegate(950))
        await asyncio.sleep(4.6)
        self.assertEqual(ended, [(2.0, EndRequest.HANG_UP)])

    async def test_split_farewell_after_answer_with_replayed_fragment(self):
        ended = []
        check = EndCheck(lambda intent: ended.append(intent) or True)
        check.receive(words('What time is it?', 50, 800))
        check.receive(words('Sev', 920, 1100, 'output'))
        check.receive(words('en.', 1100, 1320, 'output'))
        check.receive(delegate(2390))
        first = dict(words(' See', 1640, 1780), event_id='fragment')
        check.receive(first)
        check.receive(first)
        check.receive(words(' ya!', 1780, 2220))
        check.receive(words('Extra context', 2400, 2400))
        await asyncio.sleep(1.4)
        self.assertEqual(ended, [EndRequest.FAREWELL])

    async def test_output_cannot_isolate_a_closing_suffix(self):
        ended = []
        for prefix, output in (
            ('Do not', words('Uh-huh.', 920, 1320, 'output')),
            ('Do not...', words('Uh-huh.', 920, 1320, 'output')),
            ('Don’t!', words('Okay.', 920, 1320, 'output')),
            ('What time is it?', words('Seven.', 650, 1320, 'output')),
            ('What time is it?', words('Seven.', 920, 1700, 'output')),
            ('What time is it?', words('Context', 920, 920, 'output')),
            ('What time is it?', words(' ', 920, 1320, 'output')),
            ('What time is it?', {'type': 'session.output_audio.delta', 'delta': 'AAAA'}),
        ):
            check = EndCheck(lambda intent, case=(prefix, output): ended.append(case) or True)
            check.receive(words(prefix, 50, 800))
            check.receive(output)
            check.receive(words(' hang up.', 1640, 2220))
            check.receive(delegate(2390))
        await asyncio.sleep(1.4)
        self.assertEqual(ended, [])


class Corrections(test_live.CallFixture):
    def test_correction_after_arrival_window(self):
        asyncio.run(asyncio.wait_for(self.correct(), 6))

    async def correct(self):
        async with self.connected():
            await self.start()
            await self.delegate('picture', 1000)
            await asyncio.sleep(1.07)
            await self.transcript('Hang up', 100, 500)
            await asyncio.sleep(0.19)
            await self.transcript(' the picture.', 500, 900)
            await asyncio.sleep(0.4)
            self.assertIs(self.lease.live_call.state, live.State.ACTIVE)
            self.send_mic(bytes(320))
            await self.expect_mic(bytes(320))
