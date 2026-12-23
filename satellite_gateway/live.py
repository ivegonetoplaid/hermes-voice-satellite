"""One primary Live WebSocket for one confirmed device wake."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto
from weakref import ref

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
MAX_APPEND_BYTES = 500
CONTEXT_QUEUE = 4
# An append may cancel the spoken acknowledgment of a delegation, so hold appends after one is created.
ACK_HOLD_SECONDS = 1.0
HOOK_BUDGET_SECONDS = 0.1
_LOGGER = logging.getLogger(__name__)


class State(Enum):
    STARTED = auto()
    ACTIVE = auto()
    CLOSING = auto()
    CLOSED = auto()


@dataclass(frozen=True)
class LiveInfo:
    device_id: str
    generation: int


class LivePort:
    """Convenience API for trusted in-process code, not a permission boundary."""

    def __init__(self, call: LiveCall):
        self._call = ref(call)

    @property
    def active(self) -> bool:
        call = self._call()
        return call is not None and call.hooks is not None and call.state is State.ACTIVE and call.clock() < call.idle_at

    def clock(self) -> float:
        call = self._call()
        return call.clock() if call else time.monotonic()

    def append_context(self, content: str, valid: Callable[[], bool] | None = None) -> bool:
        """Queue one `session.thinking.append` with a null delegation. True means queued, not sent.

        `valid` runs just before the send; a false or raising result drops the event."""
        call = self._call()
        return call is not None and self.active and call._append_context(content, valid)


def make_hooks(factory: Callable[[LiveInfo], object] | None, lease: LeasedSatellite) -> object | None:
    """A missing or raising factory means no hooks, never a failed call."""
    if factory is None:
        return None
    try:
        return factory(LiveInfo(lease.device_id, lease.generation))
    except (Exception, asyncio.CancelledError) as exc:
        _LOGGER.warning("Live hook factory failed (%s)", type(exc).__name__)
        return None


class LiveCall:
    def __init__(self, lease: LeasedSatellite, classifier: LocalClassifier | None = None,
                 hooks: object | None = None):
        """`hooks` optionally has `opened(port)`, `mic(pcm)`, `event(event)` and `closed()`.

        Only trusted nonblocking handoffs may run here. A slow callback cannot be preempted.
        Detachment stops further input but still delivers closed() once."""
        self.lease = lease
        self.classifier = classifier
        self.hooks = hooks
        self.hook_errors = 0
        self.context_dropped = 0
        self._context = asyncio.Queue[tuple[str, Callable[[], bool] | None]](CONTEXT_QUEUE)
        self._context_task: asyncio.Task[None] | None = None
        self._sending: asyncio.Timeout | None = None
        self._context_seq = 0
        self._ack_hold_until = float("-inf")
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

    def _hook(self, name: str, *args: object) -> None:
        if self.hooks is None:
            return
        started = time.perf_counter()
        try:
            if fn := getattr(self.hooks, name, None):
                fn(*args)
        except (Exception, asyncio.CancelledError) as exc:
            self.hook_errors += 1
            if self.hook_errors == 1:
                _LOGGER.warning("Live hook %s failed (%s)", name, type(exc).__name__)
        if time.perf_counter() - started > HOOK_BUDGET_SECONDS:
            self.hook_errors += 1
            self.hooks = None
            self._stop_context()

    def _stop_context(self) -> None:
        if self._context_task:
            self._context_task.cancel()
        while not self._context.empty():
            self._context.get_nowait()
            self.context_dropped += 1

    def _append_context(self, content: str, valid: Callable[[], bool] | None) -> bool:
        if not isinstance(content, str) or len(content) > MAX_APPEND_BYTES or not content.strip():
            return False
        try:
            if len(content.encode()) > MAX_APPEND_BYTES:
                return False
            self._context.put_nowait((content, valid))
        except (UnicodeEncodeError, asyncio.QueueFull):
            return False
        return True

    def _holding_ack(self) -> bool:
        return self.clock() < self._ack_hold_until or bool(self.end_check and self.end_check.pending)

    def _rejected_context(self, event: dict) -> bool:
        error = event.get("error")
        ids = (error.get("client_event_id") if isinstance(error, dict) else None, event.get("client_event_id"))
        return any(isinstance(i, str) and re.fullmatch(r"ctx-[1-9][0-9]{0,15}", i)
                   and int(i[4:]) <= self._context_seq for i in ids)

    def request_end(self, request: EndRequest) -> bool:
        """The trusted application calls this on the specific call it intends to end."""
        if self.state is not State.ACTIVE or self.clock() >= self.idle_at or not isinstance(request, EndRequest):
            return False
        self.state = State.CLOSING
        self.end_requested = True
        self._stop_context()
        return True

    async def run(self, detection: Detection) -> None:
        hooks = self.hooks
        try:
            await self._run(detection)
        finally:
            self.hooks = hooks
            self._hook("closed")
            self.hooks = None

    async def _run(self, detection: Detection) -> None:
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
        if self.hooks is not None:
            self._context_task = asyncio.create_task(self._send_context(ws))
            self._hook("opened", LivePort(self))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self.state = State.CLOSING
            self._stop_context()
            if self._context_task:
                tasks.append(self._context_task)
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
                self._hook("mic", pcm)

    async def _send_context(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while True:
            content, valid = await self._context.get()
            try:
                if (not self.mic.empty() or self._holding_ack() or (valid is not None and not valid())
                        or self.state is not State.ACTIVE or self.clock() >= self.idle_at):
                    self.context_dropped += 1
                    continue
                self._context_seq += 1
                async with asyncio.timeout(HOOK_BUDGET_SECONDS) as self._sending:
                    await ws.send_json({"type": "session.thinking.append", "event_id": f"ctx-{self._context_seq}",
                                        "delegation_id": None, "content": content})
            except Exception as exc:
                self.context_dropped += 1
                _LOGGER.warning("Live context dropped (%s)", type(exc).__name__)
            finally:
                self._sending = None

    async def _read(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while True:
            event = await ws.receive_json()
            if event.get("type") == "error" and self._rejected_context(event):
                self._hook("event", event)
                continue
            if event.get("type") in ("error", "session.closed"):
                raise ConnectionError("live session ended")
            if event.get("type") != "session.output_audio.delta":
                if self.state is State.ACTIVE:
                    if event.get("type") == "session.delegation.created":
                        self._ack_hold_until = self.clock() + ACK_HOLD_SECONDS
                        if self._sending and not self._sending.expired():
                            self._sending.reschedule(0)
                    if self.end_check:
                        self.end_check.receive(event)
                    self._hook("event", event)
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
