"""Pair a client delegation with recent caller words on the same Live socket."""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections.abc import Callable
from enum import Enum


class EndRequest(Enum):
    HANG_UP = "dismissal"
    FAREWELL = "farewell"


MAX_QUOTE = 512
EVIDENCE_SECONDS = 3
ARRIVAL_SECONDS = 1.2
SETTLE_SECONDS = 0.3
THANKS = r"(?:thanks(?: a lot)?|thank you(?: very much)?)"
CLOSING = re.compile(
    rf"(?:(?:ok|okay|alright|all right|well|please|{THANKS}) )*"
    r"(?:(?P<dismissal>(?:(?:can|could) you (?:please )?)?"
    r"(?:hang up|(?:end|close) (?:the |this )?(?:call|conversation)|stop listening)|"
    r"you can go|that(?:'s| is|'ll be) all)|"
    r"good ?bye|bye(?: bye)?|good ?night|take care|see ya|i'll let you go|"
    r"have a (?:good|nice|great) (?:day|night|evening|one)|"
    r"(?:i'll )?(?:talk to|see|catch) you (?:later|soon|tomorrow))"
    rf"(?: (?:now|for now|please|{THANKS}|bye|goodbye))*"
)


def closing_phrase(text: str) -> EndRequest | None:
    words = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    words = "".join(c for c in words if unicodedata.category(c) != "Cf")
    phrase = re.sub(r"[\s,.!?-]+", " ", words).strip()
    match = CLOSING.fullmatch(phrase)
    if not match:
        return None
    return EndRequest.HANG_UP if match["dismissal"] else EndRequest.FAREWELL


class EndCheck:
    """Live has no transcript-done event. Keep the whole candidate until the window shuts."""

    def __init__(self, request_end: Callable[[EndRequest], bool]):
        self.request_end = request_end
        self.seen: set[str] = set()
        self.pending: asyncio.TimerHandle | None = None
        self.previous_offset_ms = -1
        self.offset_ms = -1
        self.end_ms = -1
        self.text = ""
        self.received_at = 0.0
        self.deadline = 0.0

    def cancel(self) -> None:
        """Cancel a delegation without cutting a sentence at the delegation offset."""
        if self.pending:
            self.pending.cancel()
            self.pending = None

    def caller_spoke(self) -> None:
        self.cancel()
        self.received_at = float("-inf")

    def receive(self, event: dict) -> None:
        match event:
            case {"type": "session.input_transcript.delta", "delta": str(text), "start_ms": start, "end_ms": end} if (
                    type(start) is int and type(end) is int and 0 <= start < end and text):
                self._append(start, end, text)
            case {"type": "session.input_transcript.delta"}:
                self.caller_spoke()
            case {"type": "session.delegation.created", "offset_ms": offset,
                  "delegation": {"target": "client", "type": "delegation", "id": str(key)}}:
                if type(offset) is int and key.strip() and key not in self.seen:
                    self.seen.add(key)
                    self._delegate(offset)

    def _delegate(self, offset: int) -> None:
        if offset < self.offset_ms:
            return
        self.cancel()
        if offset == self.offset_ms:
            return
        self.previous_offset_ms, self.offset_ms = self.offset_ms, offset
        if self.end_ms > offset:
            return
        loop = asyncio.get_running_loop()
        self.deadline = loop.time() + ARRIVAL_SECONDS
        self.pending = loop.call_at(self.deadline, self._finish)

    def _append(self, start: int, end: int, text: str) -> None:
        if end < self.end_ms:
            self.caller_spoke()
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        if self.pending:
            if end > self.offset_ms or now >= self.deadline:
                self.cancel()
            elif now + SETTLE_SECONDS > self.deadline:
                self.cancel()
                self.pending = loop.call_later(SETTLE_SECONDS, self._finish)
        if start - self.end_ms > 1000:
            self.text = ""
        self.text = (self.text + text)[:MAX_QUOTE + 1]
        self.end_ms = end
        self.received_at = now

    def _finish(self) -> None:
        self.cancel()
        if self.end_ms <= self.previous_offset_ms:
            return
        if not 0 <= self.offset_ms - self.end_ms <= EVIDENCE_SECONDS * 1000:
            return
        if len(self.text) > MAX_QUOTE or asyncio.get_running_loop().time() - self.received_at > EVIDENCE_SECONDS:
            return
        if intent := closing_phrase(self.text):
            self.request_end(intent)
