"""One realtime transcription connection per speaker.

Zoom gives each participant's audio separately, so a connection only ever hears one person
and its text needs no diarization. The model does not detect turns itself: the caller
commits the buffer when Zoom reports that the speaker stopped.
"""

import asyncio
import audioop
import base64
import json
import logging
from collections import deque
from collections.abc import Callable

import websockets

log = logging.getLogger(__name__)
URL = "wss://api.openai.com/v1/realtime?intent=transcription"
RATE = 24_000
MIN_TURN_BYTES = RATE * 2 // 10  # 100 ms; a commit with less audio is rejected


class Turn:
    """One person's uninterrupted stretch of speech."""

    def __init__(self, on_delta: Callable[[str], None], on_final: Callable[[str], None]):
        self.on_delta, self.on_final = on_delta, on_final
        self.text = ""


class SpeakerTranscriber:
    def __init__(
        self,
        key: str,
        model: str,
        languages: tuple[str, ...],
        source_rate: int,
        keywords: tuple[str, ...] = (),
    ):
        self._key, self._model, self._languages = key, model, languages
        self._keywords = keywords
        self._source_rate = source_rate
        self._state = None
        self._socket = None
        self._reader: asyncio.Task | None = None
        self._current: Turn | None = None
        self._buffered = 0
        self._committing: deque[Turn] = deque()  # committed, item id not yet known
        self._items: dict[str, Turn] = {}

    async def _connect(self) -> None:
        self._socket = await websockets.connect(
            URL, additional_headers={"Authorization": f"Bearer {self._key}"}, max_size=None
        )
        transcription: dict = {"model": self._model}
        if self._languages:
            transcription["languages"] = list(self._languages)
        if self._keywords:
            transcription["keywords"] = list(self._keywords)
        await self._send(
            {
                "type": "session.update",
                "session": {
                    "type": "transcription",
                    "audio": {
                        "input": {
                            "format": {"type": "audio/pcm", "rate": RATE},
                            "transcription": transcription,
                            "turn_detection": None,
                        }
                    },
                },
            }
        )
        self._reader = asyncio.create_task(self._read())

    async def _send(self, event: dict) -> None:
        await self._socket.send(json.dumps(event))

    async def start(self, turn: Turn) -> None:
        if self._socket is None:
            await self._connect()
        self._current, self._buffered, self._state = turn, 0, None

    async def audio(self, pcm: bytes) -> None:
        if self._current is None:
            return
        if self._source_rate != RATE:
            pcm, self._state = audioop.ratecv(pcm, 2, 1, self._source_rate, RATE, self._state)
        self._buffered += len(pcm)
        await self._send(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()}
        )

    async def stop(self) -> None:
        turn, self._current = self._current, None
        if turn is None:
            return
        if self._buffered < MIN_TURN_BYTES:
            await self._send({"type": "input_audio_buffer.clear"})
            turn.on_final("")
            return
        self._committing.append(turn)
        await self._send({"type": "input_audio_buffer.commit"})

    def handle(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "input_audio_buffer.committed":
            # Commits on one connection are acknowledged in the order they were sent.
            self._items[event["item_id"]] = self._committing.popleft()
        elif kind == "conversation.item.input_audio_transcription.delta":
            turn = self._items.get(event["item_id"]) or self._current
            if turn:
                turn.text += event["delta"]
                turn.on_delta(turn.text)
        elif kind == "conversation.item.input_audio_transcription.completed":
            if turn := self._items.pop(event["item_id"], None):
                turn.on_final(event["transcript"])
        elif kind == "conversation.item.input_audio_transcription.failed":
            log.error("transcription failed: %s", event.get("error"))
            if turn := self._items.pop(event["item_id"], None):
                turn.on_final(turn.text)
        elif kind == "error":
            log.error("transcription error: %s", event.get("error"))

    async def _read(self) -> None:
        try:
            async for message in self._socket:
                self.handle(json.loads(message))
        except websockets.ConnectionClosed as error:
            log.warning("transcription connection closed: %r", error)
        finally:
            # Keep what was heard so far rather than dropping the turns in flight.
            for turn in [*self._items.values(), *self._committing]:
                turn.on_final(turn.text)
            self._items.clear()
            self._committing.clear()
            self._socket = None

    async def close(self, timeout: float = 20.0) -> None:
        await self.stop()
        deadline = asyncio.get_running_loop().time() + timeout
        while (self._items or self._committing) and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.1)
        if self._socket is not None:
            await self._socket.close()
        if self._reader is not None:
            await self._reader
