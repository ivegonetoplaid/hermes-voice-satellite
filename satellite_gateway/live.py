"""One primary Live WebSocket for one confirmed device wake."""

from __future__ import annotations

import asyncio
import base64
import os
import time
from enum import Enum, auto

import aiohttp
from wyoming.audio import AudioChunk, AudioChunkConverter, AudioStart, AudioStop
from wyoming.ping import Pong
from wyoming.wake import Detection

from satellite_gateway.config import SILERO_THRESHOLD
from satellite_gateway.lease import LeasedSatellite, LiveWake
from satellite_gateway.live_end import EndCheck, EndRequest, LocalClassifier
from satellite_gateway.silero_vad import SileroVad

PRIMARY = "wss://api.openai.com/v1/live/sessions"
RATE = 16000
FRAME_BYTES = 640
PLAYOUT_SECONDS = 4
IDLE_SECONDS = 60
# Live has no output-done event. Leave a quiet interval for the last audio deltas.
FAREWELL_GAP = 1.0


class State(Enum):
    STARTED = auto()
    ACTIVE = auto()
    CLOSING = auto()
    CLOSED = auto()


class LiveCall:
    def __init__(self, lease: LeasedSatellite, classifier: LocalClassifier | None = None):
        self.lease = lease
        self.classifier = classifier
        self.end_check: EndCheck | None = None
        self.clock = time.monotonic
        self.state = State.STARTED
        self.mic = asyncio.Queue[bytes](maxsize=400)
        self.speaker = asyncio.Queue[bytes | None](maxsize=PLAYOUT_SECONDS * RATE * 2 // FRAME_BYTES)
        self.played = asyncio.Event()
        self.speaking = False
        self.paused = False
        self.output_until = 0.0
        self.audible_until = 0.0
        self.last_mic = self.clock()
        self.idle_at = self.last_mic + IDLE_SECONDS
        self.expected_pong: str | None = None
        self.end_requested = False

    def request_end(self, request: EndRequest) -> bool:
        """The trusted application calls this on the specific call it intends to end."""
        if self.state is not State.ACTIVE or self.clock() >= self.idle_at or not isinstance(request, EndRequest):
            return False
        self.state = State.CLOSING
        self.end_requested = True
        return True

    async def run(self, detection: Detection) -> None:
        if self.state is not State.STARTED or self.lease.live_call is not None:
            raise ConnectionError("device busy")
        if self.lease.playback_lock.locked():
            self.state = State.CLOSED
            await self.lease.run()
            return
        async with self.lease.playback_lock:
            self.lease.live_call = self
            tasks = []
            try:
                wake = await self.lease.begin_live(detection)
                self.last_mic = self.clock()
                tasks = [asyncio.create_task(self._device()), asyncio.create_task(self._provider(wake))]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                self.state = State.CLOSING
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                try:
                    if not self.lease.eof:
                        async with asyncio.timeout(2):
                            await self._pause()
                            if self.speaking:
                                await self.lease.send(AudioStop().event())
                            await self.lease.run()
                finally:
                    self.state = State.CLOSED
                    self.lease.live_call = None

    async def _pause(self) -> None:
        if not self.paused:
            await self.lease.pause()
            self.paused = True

    async def _device(self) -> None:
        """The sole lease consumer, including during startup and playback drain."""
        vad = SileroVad(rate=RATE, threshold=SILERO_THRESHOLD)
        dropped = self.lease.connection.stats.events_dropped
        while not self.lease.eof:
            event = await self.lease.next_event(0.25)
            if self.lease.eof or self.lease.connection.stats.events_dropped != dropped:
                break
            if event is None:
                continue
            if event.type == "streaming-stopped" and self.state is not State.CLOSING:
                break
            if event.type in ("detection", "streaming-started", "audio-stop"):
                break
            if event.type == "played":
                self.played.set()
            elif Pong.is_type(event.type):
                if Pong.from_event(event).text == self.expected_pong:
                    self.expected_pong = None
            elif AudioChunk.is_type(event.type) and self.state is not State.CLOSING:
                chunk = AudioChunk.from_event(event)
                if ((chunk.rate, chunk.width, chunk.channels) != (RATE, 2, 1)
                        or not 0 < len(chunk.audio) <= 320 or len(chunk.audio) % 2):
                    raise ValueError("invalid microphone frame")
                self.last_mic = self.clock()
                if self.last_mic >= self.idle_at:
                    continue
                if vad.is_speech(chunk.audio, RATE):
                    self.idle_at = self.last_mic + IDLE_SECONDS
                    if self.end_check:
                        self.end_check.caller_spoke()
                self.mic.put_nowait(chunk.audio)
        raise ConnectionError("microphone stream ended")

    async def _provider(self, wake: LiveWake) -> None:
        async with aiohttp.ClientSession() as client:
            async with asyncio.timeout(3):
                ws = await client.ws_connect(PRIMARY, heartbeat=2, headers={
                    "Authorization": "Bearer " + os.environ["OPENAI_API_KEY"],
                })
                instructions = ("Converse directly. Say a short goodbye when dismissed. "
                                "Thanks alone does not mean the caller is finished.")
                if self.classifier:
                    instructions += (" Delegation policy: The backend can only end this call. Delegate once "
                                     "when the caller explicitly dismisses you or says a natural farewell. "
                                     "Never delegate ordinary conversation, quoted words, or gratitude alone.")
                await ws.send_json({"type": "session.start", "session": {
                    "model": "gpt-live-1.2", "store": False,
                    "audio": {"format": {"type": "audio/pcm", "rate": RATE}},
                    "delegation": {"type": "client"},
                    "instructions": instructions,
                }})
                ready = await ws.receive_json()
                if (ready.get("type") != "session.started" or self.lease.eof
                        or self.clock() - self.last_mic >= 2):
                    raise ConnectionError("live start failed")
            self.state = State.ACTIVE
            self.idle_at = self.clock() + IDLE_SECONDS
            match ready:
                case {"session": {"id": str(call_id)}} if self.classifier and call_id.strip():
                    self.end_check = EndCheck(call_id, self.classifier)
            async with asyncio.TaskGroup() as group:
                player = group.create_task(self._play())
                await self._stream(client, ws, wake)
                drain = group.create_task(self._drain(player))
                if self.end_requested:
                    await asyncio.wait({drain}, timeout=self.idle_at - self.clock())
                async with asyncio.timeout(3):
                    await ws.send_json({"type": "session.close"})
                    while (await ws.receive_json()).get("type") != "session.closed":
                        pass

    async def _stream(self, client: aiohttp.ClientSession, ws: aiohttp.ClientWebSocketResponse, wake: LiveWake) -> None:
        tasks = [asyncio.create_task(self._upload(ws)), asyncio.create_task(self._read(ws)),
                 asyncio.create_task(self._watch(wake))]
        if self.end_check:
            tasks.append(asyncio.create_task(self.end_check.run(client, self.request_end)))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _upload(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while True:
            pcm = await self.mic.get()
            if self.state is State.ACTIVE and self.clock() < self.idle_at:
                async with asyncio.timeout(2):
                    await ws.send_json({"type": "session.input_audio.append",
                                        "audio": base64.b64encode(pcm).decode("ascii")})

    async def _read(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while True:
            event = await ws.receive_json()
            if event.get("type") in ("error", "session.closed"):
                raise ConnectionError("live session ended")
            if event.get("type") != "session.output_audio.delta":
                if self.end_check and self.state is State.ACTIVE:
                    self.end_check.receive(event)
                continue
            pcm = base64.b64decode(event["delta"], validate=True)
            if not pcm or len(pcm) % 2:
                raise ValueError("invalid live audio")
            for pos in range(0, len(pcm), FRAME_BYTES):
                await self.speaker.put(pcm[pos:pos + FRAME_BYTES])

    async def _play(self) -> None:
        rate, width, channels = self.lease.out_format()
        converter = AudioChunkConverter(rate, width, channels)
        while (part := await self.speaker.get()) is not None:
            if not self.speaking:
                await self.lease.send(AudioStart(rate, width, channels).event())
                self.speaking = True
            # Pace bursts at the speaker clock. Keep at most 100 ms ahead of the device.
            delay = self.output_until - self.clock() - 0.1
            if delay > 0:
                await asyncio.sleep(delay)
            chunk = converter.convert(AudioChunk(RATE, 2, 1, part))
            self.output_until = max(self.clock(), self.output_until) + len(part) / (2 * RATE)
            if any(part):
                self.audible_until = self.output_until
            async with asyncio.timeout(2):
                await self.lease.send(chunk.event())

    async def _watch(self, wake: LiveWake) -> None:
        sequence = 1
        renew_at = self.clock() + 1
        while self.state is State.ACTIVE:
            now = self.clock()
            if now >= self.idle_at:
                self.state = State.CLOSING
                return
            if now - self.last_mic >= 2 or self.lease.eof:
                raise ConnectionError("microphone stalled")
            if now >= renew_at:
                if self.expected_pong is not None:
                    raise ConnectionError("lease renewal unconfirmed")
                sequence += 1
                ping = wake.renewal(sequence)
                self.expected_pong = ping.text
                async with asyncio.timeout(1):
                    await self.lease.send(ping.event())
                renew_at = now + 1
            await asyncio.sleep(min(0.05, self.idle_at - self.clock()))
        async with asyncio.timeout(2):
            await self._pause()
        requested = self.clock()
        limit = min(requested + 10, self.idle_at)
        while self.clock() < min(limit, max(requested, self.audible_until) + FAREWELL_GAP):
            await asyncio.sleep(0.05)

    async def _drain(self, player: asyncio.Task[None]) -> None:
        async with asyncio.timeout(2):
            await self._pause()
        async with asyncio.timeout(PLAYOUT_SECONDS):
            await self.speaker.put(None)
            await player
            if self.speaking:
                self.played.clear()
                await self.lease.send(AudioStop().event())
                self.speaking = False
                await self.played.wait()
