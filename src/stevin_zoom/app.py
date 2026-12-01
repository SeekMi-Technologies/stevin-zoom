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

    def __init__(self, settings: config.Config, join_url: str, links: bool = False):
        """`links`: only `serve` runs the web server that transcript links point at."""
        self.settings, self.join_url = settings, join_url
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
        )
        (self.directory / "token").write_text(self.token)
        self.joined = asyncio.Event()
        self.left = asyncio.Event()
        self._writer: asyncio.StreamWriter | None = None

    async def _command(self, command: dict) -> bool:
        if self._writer is None or not self.joined.is_set():
            return False
        self._writer.write(botlink.encode_command(command))
        await self._writer.drain()
        return True

    async def send_chat(self, text: str) -> bool:
        return await self._command({"type": "send_chat", "text": text})

    async def leave(self) -> None:
        if not await self._command({"type": "leave"}):
            self.left.set()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writer = writer
        try:
            while frame := await botlink.read_frame(reader):
                kind, payload = frame
                if kind == b"A":
                    await self.meeting.on_audio(*botlink.decode_audio(payload))
                    continue
                event = json.loads(payload)
                log.info("bot event: %s", event.get("type"))
                if event.get("type") == "joined":
                    self.joined.set()
                    await self.send_chat(
                        " ".join(filter(None, [self.settings.recording_notice, self.url]))
                    )
                elif event.get("type") == "left":
                    break
                else:
                    await self.meeting.on_event(event)
        finally:
            self._writer = None
            self.left.set()

    async def run(self) -> bool:
        """Record until the bot leaves; True when every automation accepted the event."""
        settings, meeting, directory = self.settings, self.meeting, self.directory
        socket_path = directory / "bot.sock"
        server = await asyncio.start_unix_server(self._serve, path=str(socket_path))
        socket_path.chmod(0o600)
        command = [*settings.bot_command, "--join-url", self.join_url, "--socket", str(socket_path)]
        bot = await asyncio.create_subprocess_exec(*command)
        exited = asyncio.create_task(bot.wait())
        left = asyncio.create_task(self.left.wait())
        await asyncio.wait([exited, left], return_when="FIRST_COMPLETED")
        left.cancel()
        if bot.returncode is None:
            bot.terminate()
        await exited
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


async def record(settings: config.Config, join_url: str) -> int:
    recording = Recording(settings, join_url)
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
    raise SystemExit(asyncio.run(record(settings, args.url)))
