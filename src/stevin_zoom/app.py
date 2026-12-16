"""Record a meeting: start the bot, record until it leaves, then tell the automations."""

import argparse
import asyncio
import json
import logging
import os
import secrets
import signal
import uuid
from pathlib import Path

import httpx

from . import botlink, config, webhook
from .avatar import OUT_H, OUT_W, DogeDeskAvatar
from .live import DelegationIntent, LiveVoice
from .meeting import Meeting
from .transcriber import SpeakerTranscriber
from .transcript import Transcript, fit

log = logging.getLogger("stevin_zoom")
ZOOM_SAMPLE_RATE = 32_000


def transcript_url(settings: config.Config, run_id: str, token: str) -> str:
    return f"{settings.public_url.rstrip('/')}/t/{run_id}/{token}" if settings.public_url else ""


def ended_payload(meeting: Meeting, run_id: str, limit: int, url: str = "") -> dict:
    text, truncated = fit(meeting.transcript.render(), limit)
    return {
        "event": "meeting_ended",
        "meeting": {
            "run_id": run_id,
            "zoom_meeting_id": meeting.meeting_id,
            "topic": meeting.topic,
            "started_at": meeting.started_at.isoformat(timespec="seconds"),
            "ended_at": meeting.ended_at.isoformat(timespec="seconds"),
            "participants": meeting.seen,
        },
        "transcript": text,
        "transcript_truncated": truncated,
        "transcript_url": url,
    }


class Recording:
    """One meeting, from starting the bot to telling the automations it ended."""

    def __init__(
        self,
        settings: config.Config,
        join_url: str,
        links: bool = False,
        *,
        voice_on_join: bool = False,
    ):
        """`links`: only `serve` runs the web server that transcript links point at."""
        self.settings, self.join_url = settings, join_url
        self._voice_on_join = voice_on_join
        self.run_id = uuid.uuid4().hex[:12]
        self.directory = settings.data_dir / "meetings" / self.run_id
        self.token = secrets.token_urlsafe(24)
        self.url = transcript_url(settings, self.run_id, self.token) if links else ""
        key = os.environ[settings.transcribe_key_env]
        self.meeting = Meeting(
            Transcript(self.directory),
            lambda on_turn: SpeakerTranscriber(
                key,
                settings.transcribe_model,
                settings.languages,
                ZOOM_SAMPLE_RATE,
                (settings.bot_name, *settings.keywords),
                on_turn,
            ),
            bot_name=settings.bot_name,
        )
        (self.directory / "token").write_text(self.token)
        self.joined = asyncio.Event()
        self.left = asyncio.Event()
        self._writer: asyncio.StreamWriter | None = None
        self.voice: LiveVoice | None = None
        self._avatar: DogeDeskAvatar | None = None
        self._avatar_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._voice_lock = asyncio.Lock()

    async def _command(self, command: dict) -> bool:
        if self._writer is None or not self.joined.is_set():
            return False
        async with self._write_lock:
            if self._writer is None:
                return False
            self._writer.write(botlink.encode_command(command))
            await self._writer.drain()
        return True

    async def _send_audio_out(self, pcm: bytes) -> None:
        if self._avatar is not None:
            self._avatar.feed_audio(pcm)
        if self._writer is None or not self.joined.is_set():
            return
        async with self._write_lock:
            if self._writer is None:
                return
            self._writer.write(botlink.encode_audio_out(pcm))
            await self._writer.drain()

    async def _send_video_out(self, width: int, height: int, i420: bytes) -> None:
        if self._writer is None or not self.joined.is_set():
            return
        async with self._write_lock:
            if self._writer is None:
                return
            self._writer.write(botlink.encode_video_out(width, height, i420))
            await self._writer.drain()

    async def _avatar_loop(self, avatar: DogeDeskAvatar) -> None:
        try:
            while self.voice is not None and self.voice.active:
                active = len(self.voice._active_delegations)
                avatar.set_working(active)
                frame = avatar.render_i420()
                await self._send_video_out(OUT_W, OUT_H, frame)
                await asyncio.sleep(1 / 12)
        except asyncio.CancelledError:
            return
        except OSError:
            return
        if self._avatar is avatar:
            self._avatar = None
        try:
            await self._command({"type": "video_mute", "muted": True})
        except OSError:
            pass

    async def send_chat(self, text: str) -> bool:
        ok = await self._command({"type": "send_chat", "text": text})
        if ok and self._avatar is not None:
            self._avatar.flash_chat_sent()
        return ok

    async def start_voice(self, *, voice_name: str = "") -> dict:
        async with self._voice_lock:
            if not self.joined.is_set():
                return {"error": "not in a meeting"}
            if self.voice and self.voice.active:
                return self.voice.stats
            api_key = os.environ.get(self.settings.openai_key_env, "")
            if not api_key:
                return {"error": f"{self.settings.openai_key_env} is not set"}
            live = LiveVoice(
                api_key=api_key,
                bot_name=self.settings.bot_name,
                model=self.settings.live_model,
                voice=voice_name or self.settings.live_voice,
                intent_model=self.settings.live_intent_model,
                topic=self.meeting.topic,
                participants=list(self.meeting.participants.values()),
                self_id=self.meeting.self_id,
                get_recent_transcript=self.meeting.recent_transcript,
                on_audio_out=self._send_audio_out,
                on_delegation=self._dispatch_delegation,
            )
            await live.start()
            self.voice = live
            self._avatar = DogeDeskAvatar()
            await self._send_video_out(OUT_W, OUT_H, self._avatar.render_i420())
            self._avatar_task = asyncio.create_task(self._avatar_loop(self._avatar))
            await self._command({"type": "mic_mute", "muted": False})
            await self._command({"type": "video_mute", "muted": False})
            return live.stats

    async def stop_voice(self) -> dict:
        async with self._voice_lock:
            if self._avatar_task is not None:
                task, self._avatar_task = self._avatar_task, None
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self._avatar = None
            try:
                await self._command({"type": "mic_mute", "muted": True})
                await self._command({"type": "video_mute", "muted": True})
            except OSError:
                pass
            if self.voice is not None:
                log.info("stopping voice: %s", self.voice.stats)
                voice, self.voice = self.voice, None
                await voice.close()
            return {"active": False}

    async def speak(
        self, text: str, *, mode: str = "commentary", delegation_id: str | None = None
    ) -> dict:
        if self.voice and self.voice.active:
            return await self.voice.speak(text, mode=mode, delegation_id=delegation_id or None)
        if mode == "commentary" and await self.send_chat(text):
            return {"spoken": False, "fallback": "chat"}
        return {"error": "voice is off and not in a meeting"}

    async def _dispatch_delegation(self, delegation_id: str, intent: DelegationIntent) -> None:
        targets = self.settings.subscribers("delegation")
        if not targets:
            log.info("delegation %s (%s): no subscribers configured", delegation_id, intent.task)
            if self.voice is not None:
                self.voice._active_delegations.pop(delegation_id, None)
            return
        payload = {
            "event": "delegation",
            "meeting": {
                "run_id": self.run_id,
                "zoom_meeting_id": self.meeting.meeting_id,
                "topic": self.meeting.topic,
                "participants": list(self.meeting.participants.values()),
            },
            "delegation_id": delegation_id,
            "speaker": intent.speaker,
            "task": intent.task,
            "context": intent.context,
            "transcript_url": self.url,
        }
        async with httpx.AsyncClient(timeout=30) as client:
            await webhook.publish(
                client, targets, payload, f"{self.run_id}:delegation:{delegation_id}"
            )

    async def leave(self) -> None:
        await self.stop_voice()
        if not await self._command({"type": "leave"}):
            self.left.set()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writer = writer
        try:
            while frame := await botlink.read_frame(reader):
                kind, payload = frame
                if kind == b"A":
                    user_id, pcm = botlink.decode_audio(payload)
                    await self.meeting.on_audio(user_id, pcm)
                    if self.voice and self.voice.active:
                        self.voice.push_audio(user_id, pcm)
                    continue
                event = json.loads(payload)
                log.info("bot event: %s", event.get("type"))
                if event.get("type") == "joined":
                    self.joined.set()
                    await self.send_chat(
                        " ".join(filter(None, [self.settings.recording_notice, self.url]))
                    )
                    if self._voice_on_join:
                        try:
                            await self.start_voice()
                        except Exception:
                            log.exception("failed to start voice on join")
                elif event.get("type") == "left":
                    break
                else:
                    await self.meeting.on_event(event)
                    if event.get("type") == "participants" and self.voice and self.voice.active:
                        names = ", ".join(self.meeting.participants.values())
                        count = len(self.meeting.participants)
                        await self.voice.update_context(
                            f"Current human participants ({count}): {names or 'none'}"
                        )
        finally:
            await self.stop_voice()
            self._writer = None
            self.left.set()

    async def run(self) -> bool:
        """Record until the bot leaves; True when every automation accepted the event."""
        settings, meeting, directory = self.settings, self.meeting, self.directory
        socket_path = directory / "bot.sock"
        log_handler = logging.FileHandler(directory / "sidecar.log", encoding="utf-8")
        log_handler.setFormatter(
            logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
        )
        pkg_logger = logging.getLogger("stevin_zoom")
        pkg_logger.addHandler(log_handler)
        server = await asyncio.start_unix_server(self._serve, path=str(socket_path))
        socket_path.chmod(0o600)
        command = [*settings.bot_command, "--join-url", self.join_url, "--socket", str(socket_path)]
        bot_log = (directory / "bot.log").open("wb")
        try:
            bot = await asyncio.create_subprocess_exec(
                *command, stdout=bot_log, stderr=asyncio.subprocess.STDOUT
            )
            exited = asyncio.create_task(bot.wait())
            left = asyncio.create_task(self.left.wait())
            await asyncio.wait([exited, left], return_when="FIRST_COMPLETED")
            left.cancel()
            if bot.returncode is None:
                bot.terminate()
            await exited
        finally:
            bot_log.close()
            pkg_logger.removeHandler(log_handler)
            log_handler.close()
        try:  # the bot's last frames may still be in the socket
            await asyncio.wait_for(self.left.wait(), 5)
        except TimeoutError:
            log.warning("bot link did not drain")
            self.left.set()
        server.close()
        await meeting.close()
        socket_path.unlink(missing_ok=True)
        if not self.joined.is_set():
            log.error("the bot never joined %s; nothing recorded", directory)
            return False

        payload = ended_payload(meeting, self.run_id, settings.transcript_max_chars, self.url)
        (directory / "meeting_ended.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=1)
        )
        targets = settings.subscribers("meeting_ended")
        async with httpx.AsyncClient(timeout=30) as client:
            results = await webhook.publish(
                client, targets, payload, f"{self.run_id}:meeting_ended"
            )
        log.info(
            "meeting %s recorded in %s; delivered %d/%d",
            self.run_id,
            directory,
            sum(results),
            len(targets),
        )
        return all(results)


async def record(settings: config.Config, join_url: str, *, voice: bool = False) -> int:
    recording = Recording(settings, join_url, voice_on_join=voice)
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, lambda: asyncio.ensure_future(recording.leave()))
    return 0 if await recording.run() else 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="stevin-zoom")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    join = commands.add_parser("join", help="join a meeting and record it until it ends")
    join.add_argument("url")
    join.add_argument("--voice", action="store_true", help="enable GPT-Live 1.1 voice mode on join")
    commands.add_parser("serve", help="serve the MCP and transcript links; join on request")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(message)s",
    )
    settings = config.load(args.config)
    if args.command == "serve":
        from .server import serve

        raise SystemExit(serve(settings))
    raise SystemExit(asyncio.run(record(settings, args.url, voice=args.voice)))
