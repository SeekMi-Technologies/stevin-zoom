"""Turn the bot's event stream into the transcript.

Turn boundaries are Zoom's: a turn opens when Zoom lists a participant as an active speaker
and closes when Zoom stops listing them. Nothing here detects speech or sentences.
"""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from .transcriber import Turn
from .transcript import Transcript

log = logging.getLogger(__name__)
# Zoom reports a speaker shortly after they start; keep this much of each person's most
# recent audio so the first syllables of a turn are not lost.
PREROLL_SECONDS = 1.0


@dataclass
class Speaker:
    name: str
    transcriber: object
    preroll: deque = field(default_factory=deque)
    preroll_bytes: int = 0
    speaking: bool = False


class Meeting:
    def __init__(
        self,
        transcript: Transcript,
        make_transcriber: Callable[[], object],
        *,
        sample_rate: int,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.transcript = transcript
        self._make = make_transcriber
        self._clock = clock
        self._preroll_limit = int(PREROLL_SECONDS * sample_rate * 2)
        self._origin = clock()
        self.started_at = datetime.now(UTC)
        self.ended_at: datetime | None = None
        self.topic = ""
        self.meeting_id = ""
        self.speakers: dict[int, Speaker] = {}
        self.participants: dict[int, str] = {}
        self.seen: list[str] = []
        self._pending: set[asyncio.Future] = set()

    def elapsed(self) -> float:
        return self._clock() - self._origin

    def _speaker(self, user_id: int) -> Speaker:
        if user_id not in self.speakers:
            name = self.participants.get(user_id, f"Participant {user_id}")
            self.speakers[user_id] = Speaker(name, self._make())
        return self.speakers[user_id]

    async def on_event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "meeting":
            self.topic = event.get("topic", "")
            self.meeting_id = str(event.get("id", ""))
        elif kind == "participants":
            self.participants = {int(p["id"]): p["name"] for p in event["participants"]}
            for user_id, name in self.participants.items():
                if name not in self.seen:
                    self.seen.append(name)
                if user_id in self.speakers:
                    self.speakers[user_id].name = name
        elif kind == "active_speakers":
            await self._set_active({int(user_id) for user_id in event["ids"]})
        elif kind == "chat":
            self.transcript.add_chat(self.elapsed(), event["sender"], event["text"])

    async def _set_active(self, active: set[int]) -> None:
        for user_id, speaker in self.speakers.items():
            if speaker.speaking and user_id not in active:
                speaker.speaking = False
                await speaker.transcriber.stop()
        for user_id in active:
            speaker = self._speaker(user_id)
            if speaker.speaking:
                continue
            speaker.speaking = True
            lead = speaker.preroll_bytes / (self._preroll_limit / PREROLL_SECONDS)
            entry = self.transcript.open_turn(max(0.0, self.elapsed() - lead), speaker.name)
            done = asyncio.get_running_loop().create_future()
            self._pending.add(done)

            def final(text, entry=entry, done=done):
                self.transcript.finish(entry, text)
                self._pending.discard(done)
                if not done.done():
                    done.set_result(None)

            def delta(text, entry=entry):
                entry.text = text

            await speaker.transcriber.start(Turn(delta, final))
            for chunk in speaker.preroll:
                await speaker.transcriber.audio(chunk)
            speaker.preroll.clear()
            speaker.preroll_bytes = 0

    async def on_audio(self, user_id: int, pcm: bytes) -> None:
        speaker = self._speaker(user_id)
        if speaker.speaking:
            await speaker.transcriber.audio(pcm)
            return
        speaker.preroll.append(pcm)
        speaker.preroll_bytes += len(pcm)
        while speaker.preroll_bytes > self._preroll_limit:
            speaker.preroll_bytes -= len(speaker.preroll.popleft())

    async def close(self) -> None:
        self.ended_at = datetime.now(UTC)
        await self._set_active(set())
        await asyncio.gather(*(s.transcriber.close() for s in self.speakers.values()))
        if self._pending:
            log.warning("%d turns had no final transcript", len(self._pending))
        self.transcript.close()
