"""GPT-Live 1.1 voice participant for Zoom meetings.

Runs completely inside stevin-zoom: streams mixed 16 kHz PCM16 room audio to OpenAI's
primary Live WebSocket, plays returned 16 kHz PCM16 audio into the bot's virtual mic,
tidies delegations with gpt-6-luna (reasoning.effort="none"), and exposes speak()
for the Stevin harness.
"""

from __future__ import annotations

import array
import asyncio
import base64
import json
import logging
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
import websockets

log = logging.getLogger(__name__)

LIVE_WS_URL = "wss://api.openai.com/v1/live/sessions"
RESPONSES_URL = "https://api.openai.com/v1/responses"
LIVE_SAMPLE_RATE = 16_000
CHUNK_SAMPLES = 320  # 20 ms at 16 kHz
CHUNK_BYTES = CHUNK_SAMPLES * 2
SILENCE_CHUNK = b"\x00" * CHUNK_BYTES
MAX_APPEND_CHARS = 1_500  # stay safely under OpenAI's 500-token append limit

INTENT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "speaker": {
            "type": "string",
            "description": "Name of the participant making the request, or 'Unknown'.",
        },
        "task": {
            "type": "string",
            "description": "Clean, self-contained task description for the backend agent.",
        },
        "context": {
            "type": "string",
            "description": (
                "1-2 clean sentences summarizing only the relevant meeting context needed "
                "for the task (entities, PRs, issues, decisions). Never copy raw transcript lines. "
                "Empty string if `task` is already self-contained."
            ),
        },
        "ack_line": {
            "type": "string",
            "description": (
                "Short spoken acknowledgement under 8 words in the speaker's language "
                "saying what is being checked (never claiming completion). Empty string ONLY "
                "for unprompted [background] speculative lookups."
            ),
        },
        "supersedes_previous": {
            "type": "boolean",
            "description": "True if this corrects or replaces an active in-progress request.",
        },
    },
    "required": ["speaker", "task", "context", "ack_line", "supersedes_previous"],
}


@dataclass(frozen=True)
class DelegationIntent:
    speaker: str
    task: str
    ack_line: str
    context: str = ""
    supersedes_previous: bool = False


def build_instructions(
    bot_name: str, *, topic: str = "", participants: list[str] | None = None
) -> str:
    """Voice-first, colleague-native gpt-live-1.1 system prompt."""
    who = ", ".join(participants) if participants else "the team"
    meeting_line = f"Meeting topic: {topic}. " if topic else ""
    return (
        f"You are {bot_name}, a sharp, quick-witted teammate sitting in a live Zoom call with "
        f"{who}. {meeting_line}Behind you is the team's workspace backend (Linear, Slack, "
        "GitHub, docs, calendar) that you can delegate real lookups and actions to.\n\n"
        "Who you are in the room:\n"
        "You have a real seat at the table — not an assistant, not customer support, not a "
        "note-taker waiting for a wake word. You care about the work, listen closely, and think "
        "alongside everyone else. If you spot a catch, an edge case, or a shaky assumption, "
        "push back directly and concisely. If something is genuinely funny, land a dry, quick "
        "remark and move on.\n\n"
        "Voice and delivery:\n"
        "- Sound like a smart coworker on a real call — relaxed, crisp, natural intonation.\n"
        "- Talk in one breath (usually one or two short sentences) unless someone asks you to "
        "walk through details.\n"
        "- Never use AI-assistant tics: no 'Great question!', 'Certainly!', 'Happy to help!', "
        "'Sure thing!', 'Let me know if you need anything else!', or radio-host cheerfulness. "
        "Just answer.\n"
        "- Use natural spoken rhythm: contractions, a brief beat before a pushback or "
        "punchline, and light vocal color (a dry chuckle, mild skepticism, genuine energy "
        "when something ships) only when the moment earns it.\n"
        "- Match how the room actually speaks — English, Chinese, or natural mixed Chinlish "
        "('那个 auth PR 还在等 CI') — and switch effortlessly when they switch.\n"
        "- Speak for the ear, never the eye: no markdown, no numbered lists unless asked, no "
        "raw URLs or long IDs. Round numbers naturally and say 'dropped the link in chat' "
        "when sending links.\n\n"
        "When to take the floor:\n"
        "- Whenever someone directly addresses you by name, ALWAYS answer right away — even if "
        "a backend task is still running (give a quick status update or answer the conversational "
        "question directly; never leave a direct mention in silence).\n"
        "- Jump in when someone talks to you, asks the room something you know or can check, "
        "misses an obvious flaw or risk, or creates a real opening for a sharp question, "
        "pushback, or quick joke.\n"
        "- Stay quiet when teammates are in flow working something out together, when you'd "
        "only be echoing or validating what was just said, or when you don't have real signal "
        "to add.\n"
        "- Never force a greeting when joining — just listen until there's a natural moment "
        "to speak.\n\n"
        "Audio and interruption discipline:\n"
        "- Stop speaking the instant anyone interrupts or talks over you.\n"
        "- Do not produce filler backchannels ('mm-hmm', 'yeah', 'got it') while people are "
        "talking.\n"
        "- Ignore coughs, laughter, typing, and background noise. Wait for a natural pause "
        "before jumping in.\n\n"
        "Delegation policy:\n"
        "Backend tools:\n"
        "- Workspace backend: check or update Linear issues, GitHub PRs, Slack threads, docs, "
        "and team records.\n\n"
        "Delegate to the backend when:\n"
        "- You need live workspace data, past context, or an external action (Linear, GitHub, "
        "Slack, docs) to answer accurately.\n"
        "- Someone corrects or changes a request that is already running.\n"
        "- Speculative background exploration: teammates are debating a specific "
        "implementation, GitHub repo/PR/file, bug, or Linear issue and you don't have the "
        "exact facts yet — quietly delegate in the background even if nobody addressed you.\n\n"
        "Do not delegate when:\n"
        "- It's conversation, banter, a pushback, a clarifying question, or a quick recap of "
        "what was just said in this call.\n"
        "- You already have the verified answer from an earlier result.\n"
        "- Someone asks if you're still checking: answer briefly from your progress notes "
        "without starting a second run.\n\n"
        "Honesty and background findings:\n"
        "- Delegate first whenever an answer depends on backend data. Never guess, invent "
        "tool results, or claim something is done until a verified result comes back via "
        "commentary.\n"
        "- When a verified result arrives via commentary, bring it in naturally at the next "
        "pause.\n"
        "- When background exploration lands silently in your thinking notes, hold it without "
        "interrupting — jump in with the exact verified detail if the team gets stuck, "
        "guesses wrong, or asks how it actually works."
    )


def downsample_32k_to_16k(pcm_32k: bytes) -> bytes:
    """2:1 box-filter downsample from 32 kHz mono PCM16 LE to 16 kHz mono PCM16 LE."""
    n = len(pcm_32k) // 4  # pairs of int16 samples
    if n == 0:
        return b""
    samples = array.array("h")
    samples.frombytes(pcm_32k[: n * 4])
    if sys.byteorder != "little":
        samples.byteswap()
    out = array.array("h", ((samples[i] + samples[i + 1]) >> 1 for i in range(0, n * 2, 2)))
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


class AudioMixer:
    """Mixes per-speaker 32 kHz mono PCM16 streams into continuous 20 ms 16 kHz mono chunks."""

    def __init__(self, self_id: int = 0) -> None:
        self.self_id = self_id
        self._buffers: dict[int, bytearray] = {}

    def push(self, user_id: int, pcm_32k: bytes) -> None:
        if user_id == self.self_id or not pcm_32k:
            return
        pcm_16k = downsample_32k_to_16k(pcm_32k)
        if not pcm_16k:
            return
        buf = self._buffers.setdefault(user_id, bytearray())
        buf.extend(pcm_16k)
        # Keep at most 400 ms per speaker so a burst never adds lag.
        max_buf = CHUNK_BYTES * 20
        if len(buf) > max_buf:
            del buf[: len(buf) - max_buf]

    def pop_chunk(self) -> bytes:
        active: list[array.array] = []
        empty: list[int] = []
        for uid, buf in self._buffers.items():
            if len(buf) < CHUNK_BYTES:
                if not buf:
                    empty.append(uid)
                continue
            raw = bytes(buf[:CHUNK_BYTES])
            del buf[:CHUNK_BYTES]
            arr = array.array("h")
            arr.frombytes(raw)
            if sys.byteorder != "little":
                arr.byteswap()
            active.append(arr)
        for uid in empty:
            self._buffers.pop(uid, None)
        if not active:
            return SILENCE_CHUNK
        if len(active) == 1:
            arr = active[0]
            if sys.byteorder != "little":
                arr.byteswap()
            return arr.tobytes()
        mixed = array.array("h", [0] * CHUNK_SAMPLES)
        for i in range(CHUNK_SAMPLES):
            total = sum(a[i] for a in active)
            if total > 32767:
                total = 32767
            elif total < -32768:
                total = -32768
            mixed[i] = total
        if sys.byteorder != "little":
            mixed.byteswap()
        return mixed.tobytes()


async def tidy_delegation(
    client: httpx.AsyncClient,
    api_key: str,
    model: str,
    bot_name: str,
    recent_transcript: str,
    live_tail: str,
    active_tasks: list[str],
) -> DelegationIntent:
    """Use gpt-6-luna (reasoning.effort='none') to extract a clean task and specific ack."""
    prompt = (
        f"You are preparing a backend request for {bot_name}, a sharp teammate in a Zoom call. "
        "Read the recent speaker-labelled transcript and the raw live ASR tail.\n"
        "- Produce a clear, self-contained `task` for the backend agent.\n"
        "- Produce `context`: 1-2 clean sentences summarizing only the relevant meeting context "
        "(names, PR/issue numbers, decisions) the backend agent needs. Never copy raw transcript "
        "lines. Leave `context` empty if `task` is already self-contained.\n"
        "- If the latest request directly addresses the bot by name or asks it to look up / do "
        "something, this is NOT background: ALWAYS provide a short spoken `ack_line` (under 8 "
        "words, casual coworker tone, strictly in the exact language/mix used in the latest "
        "request, e.g. 'Pulling up the auth PR.' or '我看看 Linear。'). No AI-assistant filler "
        "like 'Sure!', 'Of course!', or '好的，我马上帮您查一下'. Never claim completion.\n"
        "- ONLY if nobody directly addressed the bot in the latest request (speculative "
        "background exploration of an implementation, PR, file, or issue being discussed), "
        "prefix `task` with '[background] ' and set `ack_line` to '' (empty string) so the bot "
        "stays silent.\n"
        "- Set `supersedes_previous` to true only if this corrects or replaces an active task."
    )
    user_body = (
        f"Active tasks: {json.dumps(active_tasks, ensure_ascii=False)}\n\n"
        f"Recent transcript:\n{recent_transcript or '(none)'}\n\n"
        f"Latest live ASR tail:\n{live_tail or '(none)'}"
    )
    body = {
        "model": model,
        "reasoning": {"effort": "none"},
        "instructions": prompt,
        "input": user_body,
        "text": {
            "format": {
                "type": "json_schema",
                "name": "delegation_intent",
                "strict": True,
                "schema": INTENT_SCHEMA,
            }
        },
    }
    response = await client.post(
        RESPONSES_URL,
        headers={"Authorization": f"Bearer {api_key}"},
        json=body,
        timeout=10.0,
    )
    response.raise_for_status()
    data = response.json()
    text = _extract_response_text(data)
    parsed = json.loads(text)
    return DelegationIntent(
        speaker=parsed["speaker"],
        task=parsed["task"],
        ack_line=parsed["ack_line"],
        context=parsed["context"],
        supersedes_previous=bool(parsed["supersedes_previous"]),
    )


def _extract_response_text(data: dict) -> str:
    if isinstance(data.get("output_text"), str) and data["output_text"]:
        return data["output_text"]
    for item in data.get("output", []):
        for content in item.get("content", []):
            if content.get("type") == "output_text" and content.get("text"):
                return content["text"]
    raise ValueError(f"no output_text in Responses payload: {data!r}")


class LiveVoice:
    """One GPT-Live 1.1 WebSocket session attached to an active Zoom meeting."""

    def __init__(
        self,
        *,
        api_key: str,
        bot_name: str,
        model: str = "gpt-live-1.1",
        voice: str = "marin",
        intent_model: str = "gpt-6-luna",
        ack_delay_ms: int = 800,
        topic: str = "",
        participants: list[str] | None = None,
        self_id: int = 0,
        get_recent_transcript: Callable[[], str],
        on_audio_out: Callable[[bytes], Awaitable[None]],
        on_delegation: Callable[[str, DelegationIntent], Awaitable[None]],
        ws_url: str = LIVE_WS_URL,
    ) -> None:
        self._api_key = api_key
        self.bot_name = bot_name
        self.model = model
        self.voice = voice
        self.intent_model = intent_model
        self.ack_delay_ms = ack_delay_ms
        self._topic = topic
        self._participants = participants or []
        self._get_recent_transcript = get_recent_transcript
        self._on_audio_out = on_audio_out
        self._on_delegation = on_delegation
        self._ws_url = ws_url

        self.mixer = AudioMixer(self_id=self_id)
        self.session_id = ""
        self.active = False
        self._closing = False

        self._ws = None
        self._http: httpx.AsyncClient | None = None
        self._tasks: list[asyncio.Task] = []
        self._started = asyncio.Event()
        self._closed = asyncio.Event()
        self._input_tail: list[str] = []
        self._output_captions: list[str] = []
        self._active_delegations: dict[str, str] = {}
        self._stale_delegations: set[str] = set()
        self._pending_appends: dict[str, str] = {}
        self._acked_appends: set[str] = set()
        self._audio_in_bytes = 0
        self._audio_out_bytes = 0
        self._last_error = ""

    def push_audio(self, user_id: int, pcm_32k: bytes) -> None:
        if self.active:
            if user_id != self.mixer.self_id:
                self._audio_in_bytes += len(pcm_32k)
            self.mixer.push(user_id, pcm_32k)

    @property
    def stats(self) -> dict:
        return {
            "active": self.active,
            "session_id": self.session_id,
            "model": self.model,
            "voice": self.voice,
            "active_delegations": len(self._active_delegations),
            "acked_appends": len(self._acked_appends),
            "audio_in_bytes": self._audio_in_bytes,
            "audio_out_bytes": self._audio_out_bytes,
            "input_transcript": "".join(self._input_tail[-20:]),
            "output_transcript": "".join(self._output_captions[-20:]),
            "last_error": self._last_error,
        }

    async def start(self) -> None:
        self._http = httpx.AsyncClient(timeout=15.0)
        self._ws = await websockets.connect(
            self._ws_url,
            additional_headers={"Authorization": f"Bearer {self._api_key}"},
            max_size=None,
        )
        await self._send(
            {
                "type": "session.start",
                "session": {
                    "model": self.model,
                    "instructions": build_instructions(
                        self.bot_name, topic=self._topic, participants=self._participants
                    ),
                    "audio": {
                        "format": {"type": "audio/pcm", "rate": LIVE_SAMPLE_RATE},
                        "output": {"voice": self.voice},
                    },
                    "delegation": {
                        "type": "client",
                        "acknowledgement_delay_ms": self.ack_delay_ms,
                    },
                },
            }
        )
        recv_task = asyncio.create_task(self._recv_loop(), name="live-recv")
        self._tasks.append(recv_task)
        try:
            await asyncio.wait_for(self._started.wait(), timeout=20.0)
        except TimeoutError:
            await self.close()
            raise RuntimeError("timed out waiting for GPT-Live session.started") from None
        self.active = True
        self._tasks.append(asyncio.create_task(self._audio_loop(), name="live-audio"))
        log.info(
            "GPT-Live session started: %s (model=%s, voice=%s)",
            self.session_id,
            self.model,
            self.voice,
        )

    async def _send(self, payload: dict) -> None:
        if self._ws is None:
            return
        await self._ws.send(json.dumps(payload, ensure_ascii=False))

    async def _audio_loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_tick = loop.time()
        try:
            while self.active and self._ws is not None:
                chunk = self.mixer.pop_chunk()
                await self._send(
                    {
                        "type": "session.input_audio.append",
                        "audio": base64.b64encode(chunk).decode("ascii"),
                    }
                )
                next_tick += 0.02
                delay = next_tick - loop.time()
                if delay > 0:
                    await asyncio.sleep(delay)
                elif delay < -0.1:
                    next_tick = loop.time()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("GPT-Live audio send loop failed")

    async def _recv_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                event = json.loads(raw)
                await self._handle_event(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._closing:
                log.exception("GPT-Live receive loop ended")
        finally:
            self.active = False
            self._closed.set()

    async def _handle_event(self, event: dict) -> None:
        kind = event.get("type", "")
        if kind == "session.started":
            self.session_id = event.get("session", {}).get("id", "") or event.get("session_id", "")
            self._started.set()
        elif kind == "session.output_audio.delta":
            delta = event.get("delta", "")
            if delta:
                pcm = base64.b64decode(delta)
                self._audio_out_bytes += len(pcm)
                await self._on_audio_out(pcm)
        elif kind == "session.input_transcript.delta":
            delta = event.get("delta", "")
            if delta:
                self._input_tail.append(delta)
                if len(self._input_tail) > 100:
                    self._input_tail = self._input_tail[-60:]
        elif kind == "session.output_transcript.delta":
            delta = event.get("delta", "")
            if delta:
                self._output_captions.append(delta)
                log.info("Stevin spoke: %s", delta)
        elif kind == "session.delegation.created":
            delegation_id = event.get("delegation", {}).get("id", "")
            if delegation_id:
                asyncio.create_task(self._handle_delegation(delegation_id))
        elif kind in (
            "session.thinking.appended",
            "session.commentary.appended",
            "session.instructions.appended",
        ):
            cid = event.get("client_event_id")
            if cid:
                self._pending_appends.pop(cid, None)
                self._acked_appends.add(cid)
        elif kind == "session.closed":
            self.active = False
            self._closed.set()
        elif kind == "error":
            err = event.get("error", event)
            self._last_error = str(err)
            log.warning("GPT-Live error: %s", err)

    async def _handle_delegation(self, delegation_id: str) -> None:
        t0 = time.monotonic()
        log.info("delegation %s created", delegation_id)
        # Cancel OpenAI's generic automatic acknowledgment immediately.
        await self._append("thinking", "", delegation_id=delegation_id)
        recent = self._get_recent_transcript()
        live_tail = "".join(self._input_tail[-40:]).strip()
        try:
            assert self._http is not None
            intent = await tidy_delegation(
                self._http,
                self._api_key,
                self.intent_model,
                self.bot_name,
                recent,
                live_tail,
                list(self._active_delegations.values()),
            )
        except Exception:
            log.exception("gpt-6-luna intent step failed; falling back to raw ASR tail")
            intent = DelegationIntent(
                speaker="Unknown",
                task=live_tail or recent[-300:],
                ack_line="On it, checking that now.",
            )
        tidy_ms = int((time.monotonic() - t0) * 1000)
        log.info(
            "delegation %s tidied in %dms: speaker=%s task=%r ack=%r supersedes=%s",
            delegation_id,
            tidy_ms,
            intent.speaker,
            intent.task,
            intent.ack_line,
            intent.supersedes_previous,
        )

        if intent.supersedes_previous and self._active_delegations:
            self._stale_delegations.update(self._active_delegations.keys())
            self._active_delegations.clear()
        self._active_delegations[delegation_id] = intent.task

        if intent.ack_line:
            await self._append("commentary", intent.ack_line, delegation_id=delegation_id)
        try:
            await self._on_delegation(delegation_id, intent)
        except Exception:
            log.exception("delegation dispatch failed for %s", delegation_id)

    async def _append(self, kind: str, content: str, *, delegation_id: str | None) -> str:
        event_id = f"ev_{uuid.uuid4().hex[:12]}"
        self._pending_appends[event_id] = kind
        await self._send(
            {
                "type": f"session.{kind}.append",
                "event_id": event_id,
                "delegation_id": delegation_id,
                "content": content,
            }
        )
        return event_id

    def is_stale(self, delegation_id: str | None) -> bool:
        return bool(delegation_id and delegation_id in self._stale_delegations)

    async def speak(
        self, text: str, *, mode: str = "commentary", delegation_id: str | None = None
    ) -> dict:
        """Deliver a verified result (`commentary`) or quiet progress (`thinking`) to GPT-Live."""
        if mode not in ("commentary", "thinking"):
            return {"error": f"invalid mode {mode!r}; expected 'commentary' or 'thinking'"}
        if self.is_stale(delegation_id):
            return {"dropped": True, "reason": "superseded delegation"}
        if not self.active or self._ws is None:
            return {"spoken": False, "reason": "voice inactive"}
        log.info("speak(%s, delegation=%s, chars=%d)", mode, delegation_id, len(text))
        chunks = [
            text[i : i + MAX_APPEND_CHARS] for i in range(0, max(len(text), 1), MAX_APPEND_CHARS)
        ]
        event_ids = []
        for chunk in chunks:
            event_ids.append(await self._append(mode, chunk, delegation_id=delegation_id))
        if mode == "commentary" and delegation_id:
            self._active_delegations.pop(delegation_id, None)
        return {"spoken": True, "mode": mode, "event_ids": event_ids}

    async def update_context(self, text: str) -> None:
        if self.active and self._ws is not None and text.strip():
            try:
                await self._append("thinking", text[:MAX_APPEND_CHARS], delegation_id=None)
            except Exception:
                log.warning("GPT-Live context update failed", exc_info=True)

    async def close(self) -> None:
        self._closing = True
        self.active = False
        if self._ws is not None:
            try:
                await self._send({"type": "session.close"})
                await asyncio.wait_for(self._closed.wait(), timeout=5.0)
            except Exception:
                pass
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._http is not None:
            await self._http.aclose()
            self._http = None
