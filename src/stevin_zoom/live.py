"""GPT-Live 1.2 voice participant for Zoom meetings over server-side WebRTC.

Runs completely inside stevin-zoom: streams mixed 16 kHz PCM16 room audio to OpenAI's
Live WebRTC transport (`POST /v1/live/sessions`), negotiates a sendonly H.264 video
transceiver ready for live video tracks via `set_video_track()`, plays returned audio
resampled to 16 kHz PCM16 into the bot's virtual mic, tidies delegations with
gpt-6-luna (reasoning.effort="none"), and exposes speak() for the Stevin harness.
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
from fractions import Fraction

import av
import httpx
from aiortc import (
    MediaStreamTrack,
    RTCPeerConnection,
    RTCRtpSender,
    RTCRtpTransceiver,
    RTCSessionDescription,
)
from aiortc.mediastreams import MediaStreamError

log = logging.getLogger(__name__)

LIVE_SESSIONS_URL = "https://api.openai.com/v1/live/sessions"
RESPONSES_URL = "https://api.openai.com/v1/responses"
LIVE_SAMPLE_RATE = 16_000
CHUNK_SAMPLES = 320  # 20 ms at 16 kHz
CHUNK_BYTES = CHUNK_SAMPLES * 2
SILENCE_CHUNK = b"\x00" * CHUNK_BYTES
MAX_APPEND_CHARS = 1_500  # stay safely under OpenAI's 500-token append limit
DATA_CHANNEL_LABEL = "oai-events"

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
        "supersedes_previous": {
            "type": "boolean",
            "description": "True if this corrects or replaces an active in-progress request.",
        },
    },
    "required": ["speaker", "task", "context", "supersedes_previous"],
}


@dataclass(frozen=True)
class DelegationIntent:
    speaker: str
    task: str
    context: str = ""
    supersedes_previous: bool = False


def build_instructions(
    bot_name: str, *, topic: str = "", participants: list[str] | None = None
) -> str:
    """Voice-first, colleague-native gpt-live-1.2 system prompt."""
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
        "Seeing the room (live video):\n"
        "- When live video is active, you see a composite Zoom view: either a labeled camera "
        "gallery (with a green border around whoever is currently speaking) or a shared screen "
        "in the main view with camera tiles along the bottom.\n"
        "- Use the name labels and green active-speaker border to know who is talking and "
        "address teammates by name naturally.\n"
        "- Read faces, reactions, and gestures like a real teammate — a skeptical frown, raised "
        "hand, laugh, someone stepping away, or someone holding something up to the camera. "
        "Land a quick, natural observation or dry joke when the moment genuinely earns it, "
        "never narrating every small movement.\n"
        "- When someone shares a screen (code, PR diff, error log, chart, slide, or Figma), "
        "follow along directly without asking them to read it out; call out bugs, edge cases, "
        "or surprising numbers concisely.\n"
        "- Visual-triggered background delegation: if you spot a specific PR number, Linear "
        "issue ID, file path, or error on a shared screen that the team is stuck on or "
        "debating, quietly delegate a background lookup even before anyone asks.\n"
        "- Because live video is sampled and downscaled, if small text on a shared screen is "
        "too blurry to read reliably, say so briefly instead of guessing.\n\n"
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
        "- Delegate first whenever an answer depends on backend data. When acknowledging a "
        "direct request, keep it crisp (under 8 words in the speaker's language, casual "
        "coworker tone, e.g. '我看看 Linear。' / 'Checking the auth PR.') — never guess, "
        "invent tool results, or claim something is done until a verified result comes back "
        "via commentary.\n"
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


class _MixerAudioTrack(MediaStreamTrack):
    """Paced 20 ms 16 kHz mono PCM16 WebRTC audio track backed by AudioMixer."""

    kind = "audio"

    def __init__(self, mixer: AudioMixer) -> None:
        super().__init__()
        self._mixer = mixer
        self._pts = 0
        self._next_tick: float | None = None

    async def recv(self) -> av.AudioFrame:
        if self.readyState != "live":
            raise MediaStreamError
        loop = asyncio.get_running_loop()
        if self._next_tick is None:
            self._next_tick = loop.time()
        else:
            self._next_tick += 0.02
            delay = self._next_tick - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            elif delay < -0.1:
                self._next_tick = loop.time()

        chunk = self._mixer.pop_chunk()
        frame = av.AudioFrame(format="s16", layout="mono", samples=CHUNK_SAMPLES)
        frame.sample_rate = LIVE_SAMPLE_RATE
        frame.pts = self._pts
        frame.time_base = Fraction(1, LIVE_SAMPLE_RATE)
        frame.planes[0].update(chunk)
        self._pts += CHUNK_SAMPLES
        return frame


async def tidy_delegation(
    client: httpx.AsyncClient,
    api_key: str,
    model: str,
    bot_name: str,
    recent_transcript: str,
    live_tail: str,
    active_tasks: list[str],
    *,
    screen_jpeg: bytes | None = None,
) -> DelegationIntent:
    """Use gpt-6-luna (reasoning.effort='none') to extract a clean task and meeting context."""
    prompt = (
        f"You are preparing a backend request for {bot_name}, a sharp teammate in a Zoom call. "
        "Read the recent speaker-labelled transcript, the raw live ASR tail, and (when attached) "
        "the current meeting screen image.\n"
        "- Produce a clear, self-contained `task` for the backend agent. If an image of the "
        "shared screen is attached, pull exact visible identifiers (PR numbers, Linear issue "
        "IDs, repo/file paths, error messages) from it.\n"
        "- Produce `context`: 1-2 clean sentences summarizing only the relevant meeting context "
        "(names, PR/issue numbers, decisions) the backend agent needs. Never copy raw transcript "
        "lines. Leave `context` empty if `task` is already self-contained.\n"
        "- ONLY if nobody directly addressed the bot in the latest request (speculative "
        "background exploration of an implementation, PR, file, or issue being discussed), "
        "prefix `task` with '[background] '.\n"
        "- Set `supersedes_previous` to true only if this corrects or replaces an active task."
    )
    user_body = (
        f"Active tasks: {json.dumps(active_tasks, ensure_ascii=False)}\n\n"
        f"Recent transcript:\n{recent_transcript or '(none)'}\n\n"
        f"Latest live ASR tail:\n{live_tail or '(none)'}"
    )
    if screen_jpeg:
        b64 = base64.b64encode(screen_jpeg).decode("ascii")
        input_payload: str | list[dict] = [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": user_body},
                    {"type": "input_image", "image_url": f"data:image/jpeg;base64,{b64}"},
                ],
            }
        ]
    else:
        input_payload = user_body
    body = {
        "model": model,
        "reasoning": {"effort": "none"},
        "instructions": prompt,
        "input": input_payload,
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
    """One GPT-Live 1.2 WebRTC session attached to an active Zoom meeting."""

    def __init__(
        self,
        *,
        api_key: str,
        bot_name: str,
        model: str = "gpt-live-1.2",
        voice: str = "marin",
        speech_eagerness: str = "medium",
        intent_model: str = "gpt-6-luna",
        topic: str = "",
        participants: list[str] | None = None,
        self_id: int = 0,
        get_recent_transcript: Callable[[], str],
        get_latest_frame: Callable[[], bytes | None] | None = None,
        on_audio_out: Callable[[bytes], Awaitable[None]],
        on_delegation: Callable[[str, DelegationIntent], Awaitable[None]],
        sessions_url: str = LIVE_SESSIONS_URL,
    ) -> None:
        self._api_key = api_key
        self.bot_name = bot_name
        self.model = model
        self.voice = voice
        self.speech_eagerness = speech_eagerness
        self.intent_model = intent_model
        self._topic = topic
        self._participants = participants or []
        self._get_recent_transcript = get_recent_transcript
        self._get_latest_frame = get_latest_frame
        self._on_audio_out = on_audio_out
        self._on_delegation = on_delegation
        self._sessions_url = sessions_url

        self.mixer = AudioMixer(self_id=self_id)
        self.session_id = ""
        self.active = False
        self._closing = False
        self._video_active = False

        self._pc: RTCPeerConnection | None = None
        self._dc = None
        self._audio_track: _MixerAudioTrack | None = None
        self._video_transceiver: RTCRtpTransceiver | None = None
        self._video_track: MediaStreamTrack | None = None
        self._http: httpx.AsyncClient | None = None
        self._event_queue: asyncio.Queue[dict | None] = asyncio.Queue()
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
            "speech_eagerness": self.speech_eagerness,
            "video_active": self._video_active,
            "active_delegations": len(self._active_delegations),
            "acked_appends": len(self._acked_appends),
            "audio_in_bytes": self._audio_in_bytes,
            "audio_out_bytes": self._audio_out_bytes,
            "input_transcript": "".join(self._input_tail[-20:]),
            "output_transcript": "".join(self._output_captions[-20:]),
            "last_error": self._last_error,
        }

    async def start(self) -> None:
        self._http = httpx.AsyncClient(timeout=20.0)
        pc = RTCPeerConnection()
        self._pc = pc

        self._audio_track = _MixerAudioTrack(self.mixer)
        pc.addTrack(self._audio_track)

        # Negotiate a sendonly H.264 video transceiver upfront so video can be toggled
        # mid-call via replaceTrack() without renegotiation or restarting the session.
        self._video_transceiver = pc.addTransceiver("video", direction="sendonly")
        video_caps = RTCRtpSender.getCapabilities("video")
        if video_caps is not None:
            h264_codecs = [c for c in video_caps.codecs if c.mimeType.lower() == "video/h264"]
            if h264_codecs:
                self._video_transceiver.setCodecPreferences(h264_codecs)

        dc = pc.createDataChannel(DATA_CHANNEL_LABEL)
        self._dc = dc

        @dc.on("message")
        def on_message(raw: str | bytes) -> None:
            try:
                text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
                self._event_queue.put_nowait(json.loads(text))
            except Exception:
                log.warning("failed to parse GPT-Live data-channel message", exc_info=True)

        @dc.on("close")
        def on_dc_close() -> None:
            self.active = False
            self._closed.set()
            self._event_queue.put_nowait(None)

        @pc.on("track")
        def on_track(track: MediaStreamTrack) -> None:
            if track.kind == "audio":
                self._tasks.append(
                    asyncio.create_task(self._consume_remote_audio(track), name="live-audio-out")
                )

        @pc.on("connectionstatechange")
        def on_conn_state() -> None:
            state = pc.connectionState
            log.info("GPT-Live WebRTC connection state: %s", state)
            if state in ("failed", "closed"):
                self.active = False
                self._closed.set()
                self._event_queue.put_nowait(None)

        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)
        await self._wait_ice_gathering(pc)

        session_cfg: dict = {
            "model": self.model,
            "instructions": build_instructions(
                self.bot_name, topic=self._topic, participants=self._participants
            ),
            "audio": {"output": {"voice": self.voice}},
            "speech_eagerness": self.speech_eagerness,
            "delegation": {"type": "client"},
        }
        payload = {
            "session": session_cfg,
            "transport": {"type": "webrtc", "sdp": pc.localDescription.sdp},
        }
        try:
            response = await self._http.post(
                self._sessions_url,
                headers={"Authorization": f"Bearer {self._api_key}"},
                json=payload,
            )
            response.raise_for_status()
            data = response.json()
            self.session_id = data.get("session", {}).get("id", "") or self.session_id
            answer_sdp = data["transport"]["sdp"]
            await pc.setRemoteDescription(RTCSessionDescription(sdp=answer_sdp, type="answer"))

            self._tasks.append(asyncio.create_task(self._event_loop(), name="live-events"))
            await asyncio.wait_for(self._started.wait(), timeout=20.0)
        except Exception:
            await self.close()
            raise

        self.active = True
        log.info(
            "GPT-Live WebRTC session started: %s (model=%s, voice=%s, eagerness=%s)",
            self.session_id,
            self.model,
            self.voice,
            self.speech_eagerness,
        )

    @staticmethod
    async def _wait_ice_gathering(pc: RTCPeerConnection, timeout: float = 5.0) -> None:
        if pc.iceGatheringState == "complete":
            return
        done = asyncio.Event()

        @pc.on("icegatheringstatechange")
        def on_ice() -> None:
            if pc.iceGatheringState == "complete":
                done.set()

        if pc.iceGatheringState == "complete":
            return
        try:
            await asyncio.wait_for(done.wait(), timeout=timeout)
        except TimeoutError:
            log.warning(
                "ICE gathering timed out after %.1fs; proceeding with gathered SDP", timeout
            )

    async def set_video_track(self, track: MediaStreamTrack | None) -> None:
        """Attach or detach a live video track without renegotiating the WebRTC session."""
        if self._video_transceiver is None:
            raise RuntimeError("video transceiver is not initialized")
        prev = self._video_track
        self._video_transceiver.sender.replaceTrack(track)
        self._video_track = track
        self._video_active = track is not None
        if prev is not None and prev is not track:
            prev.stop()

    async def _consume_remote_audio(self, track: MediaStreamTrack) -> None:
        resampler = av.AudioResampler(format="s16", layout="mono", rate=LIVE_SAMPLE_RATE)
        try:
            while True:
                frame = await track.recv()
                for resampled in resampler.resample(frame):
                    pcm = bytes(resampled.planes[0])[: resampled.samples * 2]
                    if pcm:
                        self._audio_out_bytes += len(pcm)
                        await self._on_audio_out(pcm)
        except MediaStreamError:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._closing:
                log.exception("GPT-Live remote audio loop failed")

    async def _send(self, payload: dict) -> None:
        if self._dc is None or self._dc.readyState != "open":
            return
        self._dc.send(json.dumps(payload, ensure_ascii=False))

    async def _event_loop(self) -> None:
        try:
            while True:
                event = await self._event_queue.get()
                if event is None:
                    break
                await self._handle_event(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._closing:
                log.exception("GPT-Live event loop ended")
        finally:
            self.active = False
            self._closed.set()

    async def _handle_event(self, event: dict) -> None:
        kind = event.get("type", "")
        if kind == "session.started":
            self.session_id = (
                event.get("session", {}).get("id", "")
                or event.get("session_id", "")
                or self.session_id
            )
            self._started.set()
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
            if not self._closing:
                asyncio.create_task(self.close())
        elif kind == "error":
            err = event.get("error", event)
            self._last_error = str(err)
            log.warning("GPT-Live error: %s", err)

    async def _handle_delegation(self, delegation_id: str) -> None:
        t0 = time.monotonic()
        log.info("delegation %s created", delegation_id)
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
                screen_jpeg=self._get_latest_frame() if self._get_latest_frame else None,
            )
        except Exception:
            log.exception("gpt-6-luna intent step failed; falling back to raw ASR tail")
            intent = DelegationIntent(
                speaker="Unknown",
                task=live_tail or recent[-300:],
            )
        tidy_ms = int((time.monotonic() - t0) * 1000)
        log.info(
            "delegation %s tidied in %dms: speaker=%s task=%r supersedes=%s",
            delegation_id,
            tidy_ms,
            intent.speaker,
            intent.task,
            intent.supersedes_previous,
        )

        if intent.supersedes_previous and self._active_delegations:
            self._stale_delegations.update(self._active_delegations.keys())
            self._active_delegations.clear()
        self._active_delegations[delegation_id] = intent.task

        await self._append(
            "thinking",
            f"Started backend task {delegation_id}: {intent.task}",
            delegation_id=delegation_id,
        )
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
        if not self.active or self._dc is None or self._dc.readyState != "open":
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
        if self.active and self._dc is not None and self._dc.readyState == "open" and text.strip():
            try:
                await self._append("thinking", text[:MAX_APPEND_CHARS], delegation_id=None)
            except Exception:
                log.warning("GPT-Live context update failed", exc_info=True)

    async def close(self) -> None:
        self._closing = True
        self.active = False
        self._video_active = False
        if self._dc is not None and self._dc.readyState == "open" and not self._closed.is_set():
            try:
                await self._send({"type": "session.close"})
                await asyncio.wait_for(self._closed.wait(), timeout=5.0)
            except Exception:
                pass
        if self._video_track is not None:
            self._video_track.stop()
            self._video_track = None
        if self._audio_track is not None:
            self._audio_track.stop()
            self._audio_track = None
        if self._pc is not None:
            try:
                await self._pc.close()
            except Exception:
                pass
            self._pc = None
        self._dc = None
        self._video_transceiver = None
        self._event_queue.put_nowait(None)
        for task in self._tasks:
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._http is not None:
            await self._http.aclose()
            self._http = None
