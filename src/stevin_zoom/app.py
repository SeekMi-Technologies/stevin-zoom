"""Run one meeting: start the bot, record until it leaves, then tell the automations."""

import argparse
import asyncio
import json
import logging
import os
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


def ended_payload(meeting: Meeting, run_id: str, limit: int) -> dict:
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
    }


async def record(settings: config.Config, join_url: str) -> int:
    run_id = uuid.uuid4().hex[:12]
    directory = settings.data_dir / "meetings" / run_id
    key = os.environ[settings.transcribe_key_env]
    meeting = Meeting(
        Transcript(directory),
        lambda on_turn: SpeakerTranscriber(
            key,
            settings.transcribe_model,
            settings.languages,
            ZOOM_SAMPLE_RATE,
            (settings.bot_name, *settings.keywords),
            on_turn,
        ),
    )
    left = asyncio.Event()
    joined = False
    socket_path = directory / "bot.sock"

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while frame := await botlink.read_frame(reader):
                kind, payload = frame
                if kind == b"A":
                    await meeting.on_audio(*botlink.decode_audio(payload))
                    continue
                event = json.loads(payload)
                log.info("bot event: %s", event.get("type"))
                if event.get("type") == "joined":
                    nonlocal joined
                    joined = True
                    notice = {"type": "send_chat", "text": settings.recording_notice}
                    writer.write(botlink.encode_command(notice))
                    await writer.drain()
                elif event.get("type") == "left":
                    break
                else:
                    await meeting.on_event(event)
        finally:
            left.set()

    server = await asyncio.start_unix_server(serve, path=str(socket_path))
    socket_path.chmod(0o600)
    command = [*settings.bot_command, "--join-url", join_url, "--socket", str(socket_path)]
    bot = await asyncio.create_subprocess_exec(*command)
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, left.set)

    exited = asyncio.create_task(bot.wait())
    await asyncio.wait([exited, asyncio.create_task(left.wait())], return_when="FIRST_COMPLETED")
    if bot.returncode is None:
        bot.terminate()
    await exited
    try:  # the bot's last frames may still be in the socket
        await asyncio.wait_for(left.wait(), 5)
    except TimeoutError:
        log.warning("bot link did not drain")
    server.close()
    await meeting.close()
    socket_path.unlink(missing_ok=True)

    if not joined:
        log.error("the bot never joined %s; nothing recorded", directory)
        return 1
    payload = ended_payload(meeting, run_id, settings.transcript_max_chars)
    (directory / "meeting_ended.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1))
    targets = settings.subscribers("meeting_ended")
    async with httpx.AsyncClient(timeout=30) as client:
        results = await webhook.publish(client, targets, payload, f"{run_id}:meeting_ended")
    log.info(
        "meeting %s recorded in %s; delivered %d/%d", run_id, directory, sum(results), len(targets)
    )
    return 0 if all(results) else 1


def main() -> None:
    parser = argparse.ArgumentParser(prog="stevin-zoom")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    join = commands.add_parser("join", help="join a meeting and record it until it ends")
    join.add_argument("url")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(message)s",
    )
    raise SystemExit(asyncio.run(record(config.load(args.config), args.url)))
