"""Turn the bot's event stream into the transcript.

Each participant's audio goes to that participant's own transcriber, which reports their
turns. Nothing here detects speech or sentences.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from .transcriber import Turn
from .transcript import Transcript, fit

log = logging.getLogger(__name__)


@dataclass
class Speaker:
    name: str
    transcriber: object = None


class Meeting:
    def __init__(
        self,
        transcript: Transcript,
        make_transcriber: Callable[[Callable[[], Turn]], object],
        *,
        bot_name: str = "",
        clock: Callable[[], float] = time.monotonic,
    ):
        self.transcript = transcript
        self._make = make_transcriber
        self.bot_name = bot_name
        self._clock = clock
        self._origin = clock()
        self.started_at = datetime.now(UTC)
        self.ended_at: datetime | None = None
        self.topic = ""
        self.meeting_id = ""
        self.self_id = 0
        self.speakers: dict[int, Speaker] = {}
        self.participants: dict[int, str] = {}
        self.seen: list[str] = []
        self._pending: set[asyncio.Future] = set()
        self._closing: list[asyncio.Task] = []

    def elapsed(self) -> float:
        return self._clock() - self._origin

    def _speaker(self, user_id: int) -> Speaker:
        if user_id not in self.speakers:
            fallback = (
                self.bot_name
                if self.bot_name and self.self_id and user_id == self.self_id
                else f"Participant {user_id}"
            )
            name = self.participants.get(user_id, fallback)
            speaker = self.speakers[user_id] = Speaker(name)
            speaker.transcriber = self._make(lambda: self._open_turn(speaker))
        return self.speakers[user_id]

    async def on_event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "meeting":
            self.topic = event.get("topic", "")
            self.meeting_id = str(event.get("id", ""))
            self.self_id = int(event.get("self_id", 0) or 0)
        elif kind == "participants":
            self.participants = {int(p["id"]): p["name"] for p in event["participants"]}
            for user_id in self.speakers.keys() - self.participants.keys():
                # In the background: closing waits for the last words, audio must keep flowing.
                self._closing.append(
                    asyncio.create_task(self.speakers.pop(user_id).transcriber.close())
                )
            for user_id, name in self.participants.items():
                if name not in self.seen:
                    self.seen.append(name)
                if user_id in self.speakers:
                    self.speakers[user_id].name = name
        elif kind == "chat":
            self.transcript.add_chat(self.elapsed(), event["sender"], event["text"])

    def _open_turn(self, speaker: Speaker) -> Turn:
        entry = self.transcript.open_turn(self.elapsed(), speaker.name)
        done = asyncio.get_running_loop().create_future()
        self._pending.add(done)

        def final(text):
            self.transcript.finish(entry, text)
            self._pending.discard(done)

        def delta(text):
            entry.text = text

        return Turn(delta, final)

    def recent_transcript(self, max_chars: int = 4_000) -> str:
        text, _ = fit(self.transcript.render(include_partial=True), max_chars, keep="tail")
        return text

    async def on_audio(self, user_id: int, pcm: bytes) -> None:
        await self._speaker(user_id).transcriber.audio(pcm)

    async def close(self) -> None:
        self.ended_at = datetime.now(UTC)
        await asyncio.gather(
            *self._closing, *(s.transcriber.close() for s in self.speakers.values())
        )
        if self._pending:
            log.warning("%d turns had no final transcript", len(self._pending))
        self.transcript.close()
