"""One realtime transcription connection per speaker.

Zoom gives each participant's audio separately, so a connection only ever hears one person
and its text needs no diarization. Zoom sends that audio continuously and never says when
someone stops, so the transcription service decides where each turn ends.
"""

import asyncio
import audioop
import base64
import json
import logging
from collections.abc import Callable
from urllib.parse import urlencode

import websockets

log = logging.getLogger(__name__)
URL = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
RATE = 16_000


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
        keywords: tuple[str, ...],
        on_turn: Callable[[], Turn],
    ):
        self._key, self._model, self._languages = key, model, languages
        self._keywords = keywords
        self._source_rate = source_rate
        self._on_turn = on_turn
        self._state = None
        self._socket = None
        self._reader: asyncio.Task | None = None
        self._turn: Turn | None = None
        self._commits = 0

    def _url(self) -> str:
        query: dict = {
            "model_id": self._model,
            "audio_format": f"pcm_{RATE}",
            "commit_strategy": "turn_prediction",
            "keyterms": list(self._keywords),
        }
        if len(self._languages) == 1:
            query["language_code"] = self._languages[0]
        else:
            query["multilang_mode"] = "true"
        return f"{URL}?{urlencode(query, doseq=True)}"

    async def _chunk(self, pcm: bytes, commit: bool = False) -> None:
        await self._socket.send(
            json.dumps(
                {
                    "message_type": "input_audio_chunk",
                    "audio_base_64": base64.b64encode(pcm).decode(),
                    "commit": commit,
                    "sample_rate": RATE,
                }
            )
        )

    async def audio(self, pcm: bytes) -> None:
        if self._socket is None:
            self._state = None
            self._socket = await websockets.connect(
                self._url(), additional_headers={"xi-api-key": self._key}, max_size=None
            )
            self._reader = asyncio.create_task(self._read())
        if self._source_rate != RATE:
            pcm, self._state = audioop.ratecv(pcm, 2, 1, self._source_rate, RATE, self._state)
        await self._chunk(pcm)

    def _finish(self, text: str) -> None:
        if self._turn is not None:
            self._turn.on_final(text)
            self._turn = None

    def handle(self, event: dict) -> None:
        kind = event.get("message_type", "")
        text = event.get("text", "").strip()
        if kind == "partial_transcript" and text:
            if self._turn is None:
                self._turn = self._on_turn()
            self._turn.text = text
            self._turn.on_delta(text)
        elif kind.startswith("committed_transcript"):
            self._commits += 1
            if text and self._turn is None:
                self._turn = self._on_turn()
            self._finish(text)
        elif "error" in kind:
            log.error("transcription error: %s", event)

    async def _read(self) -> None:
        try:
            async for message in self._socket:
                self.handle(json.loads(message))
        except websockets.ConnectionClosed as error:
            log.warning("transcription connection closed: %r", error)
        finally:
            # Keep what was heard so far rather than dropping the turn in flight.
            self._finish(self._turn.text if self._turn else "")
            self._socket = None

    async def close(self, timeout: float = 10.0) -> None:
        if self._socket is None:
            return
        # Audio already sent may not have produced any text yet, so always ask for what is left.
        seen = self._commits
        try:
            await self._chunk(b"", commit=True)
        except websockets.ConnectionClosed:
            pass
        deadline = asyncio.get_running_loop().time() + timeout
        while (
            self._socket is not None
            and self._commits == seen
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.1)
        if self._socket is not None:
            await self._socket.close()
        if self._reader is not None:
            await self._reader
