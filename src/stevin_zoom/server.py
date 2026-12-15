"""The long-running sidecar: an MCP endpoint Stevin uses to drive the bot, and transcript links.

`/mcp` needs the bearer token. `/t/<run id>/<token>` is the transcript page for people: each
meeting has its own unguessable token, and the link stops working after `link_days`.
"""

import asyncio
import html
import json
import os
import re
import secrets
import time
from pathlib import Path

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse

from . import config
from .app import Recording
from .transcript import fit

RUN_ID = re.compile(r"[0-9a-f]{12}")
JOIN_TIMEOUT = 90
PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
{refresh}<title>{title}</title>
<style>body{{font:15px/1.6 system-ui,sans-serif;max-width:52rem;margin:2rem auto;padding:0 1rem}}
pre{{white-space:pre-wrap;font:inherit}}small{{color:#777}}</style>
<h1>{title}</h1><small>{state}</small><pre>{body}</pre>"""


class Sidecar:
    """Holds the one meeting the bot can be in."""

    def __init__(self, settings: config.Config, make_recording=Recording):
        self.settings = settings
        self._make = make_recording
        self.current: Recording | None = None
        self._task: asyncio.Task | None = None

    def _live(self) -> Recording | None:
        return self.current if self._task and not self._task.done() else None

    def _directory(self, run_id: str) -> Path | None:
        if not RUN_ID.fullmatch(run_id):
            return None
        directory = self.settings.data_dir / "meetings" / run_id
        return directory if directory.is_dir() else None

    def _resolve(self, run_id: str) -> str:
        if run_id:
            return run_id
        live = self._live()
        if live:
            return live.run_id
        recorded = self.list_meetings(1)
        if not recorded:
            raise ValueError("no meeting has been recorded yet")
        return recorded[0]["run_id"]

    def text(self, run_id: str) -> str | None:
        live = self._live()
        if live and live.run_id == run_id:
            return live.meeting.transcript.render(include_partial=True)
        directory = self._directory(run_id)
        if directory is None:
            return None
        path = directory / "transcript.md"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def status(self) -> dict:
        live = self._live()
        if live is None:
            return {"in_meeting": False}
        meeting = live.meeting
        voice = getattr(live, "voice", None)
        return {
            "in_meeting": live.joined.is_set(),
            "run_id": live.run_id,
            "topic": meeting.topic,
            "zoom_meeting_id": meeting.meeting_id,
            "participants": list(meeting.participants.values()),
            "transcript_url": live.url,
            "voice": voice.stats if voice else {"active": False},
        }

    async def join(self, url: str, voice: bool = False) -> dict:
        if self._live():
            return {"error": "already in a meeting; leave it first", **self.status()}
        kwargs = {"links": True}
        if voice:
            kwargs["voice_on_join"] = True
        recording = self.current = self._make(self.settings, url, **kwargs)
        self._task = asyncio.create_task(recording.run())
        waits = [asyncio.create_task(e.wait()) for e in (recording.joined, recording.left)]
        await asyncio.wait(waits, timeout=JOIN_TIMEOUT, return_when="FIRST_COMPLETED")
        for wait in waits:
            wait.cancel()
        if recording.left.is_set():
            return {"error": "the bot could not join this meeting", "in_meeting": False}
        if not recording.joined.is_set():
            return {"note": "still connecting; call status to check", **self.status()}
        return self.status()

    async def leave(self) -> dict:
        live = self._live()
        if live is None:
            return {"in_meeting": False}
        await live.leave()
        await self._task
        return {"in_meeting": False, "run_id": live.run_id, "transcript_url": live.url}

    async def send_chat(self, text: str, delegation_id: str = "") -> dict:
        live = self._live()
        if live is None:
            return {"error": "not in a meeting"}
        voice = getattr(live, "voice", None)
        if delegation_id and voice and voice.is_stale(delegation_id):
            return {"sent": False, "dropped": True, "reason": "superseded delegation"}
        if not await live.send_chat(text):
            return {"error": "not in a meeting"}
        return {"sent": True}

    async def set_voice(self, enabled: bool, mode: str = "", voice_name: str = "") -> dict:
        live = self._live()
        if live is None:
            return {"error": "not in a meeting"}
        if enabled:
            return await live.start_voice(voice_name=voice_name, mode=mode)
        return await live.stop_voice()

    async def speak(self, text: str, mode: str = "commentary", delegation_id: str = "") -> dict:
        live = self._live()
        if live is None:
            return {"error": "not in a meeting"}
        return await live.speak(text, mode=mode, delegation_id=delegation_id or None)

    def read_transcript(self, run_id: str, start_line: int, max_chars: int) -> dict:
        run_id = self._resolve(run_id)
        text = self.text(run_id)
        if text is None:
            return {"error": f"unknown run_id {run_id!r}"}
        lines = text.strip("\n").split("\n") if text.strip() else []
        rest = "\n".join(lines[max(start_line, 1) - 1 :])
        chunk, truncated = fit(rest, max_chars)
        shown = chunk.count("\n") + (0 if truncated else 1) if chunk else 0
        if truncated and shown == 0:  # one turn longer than the budget: never cut inside it
            chunk, shown = rest.split("\n", 1)[0], 1
            truncated = "\n" in rest
        return {
            "run_id": run_id,
            "total_lines": len(lines),
            "start_line": max(start_line, 1),
            "next_line": max(start_line, 1) + shown if truncated else None,
            "text": chunk,
        }

    def read_chat(self, run_id: str) -> dict:
        run_id = self._resolve(run_id)
        text = self.text(run_id)
        if text is None:
            return {"error": f"unknown run_id {run_id!r}"}
        return {
            "run_id": run_id,
            "chat": [line for line in text.split("\n") if "] (chat) " in line],
        }

    def list_meetings(self, limit: int) -> list[dict]:
        ended = sorted(
            (self.settings.data_dir / "meetings").glob("*/meeting_ended.json"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        meetings = []
        for path in ended[:limit]:
            payload = json.loads(path.read_text(encoding="utf-8"))
            meetings.append(
                {**payload["meeting"], "transcript_url": payload.get("transcript_url", "")}
            )
        return meetings

    def page(self, run_id: str, token: str) -> str | None:
        directory = self._directory(run_id)
        secret = directory / "token" if directory else None
        if secret is None or not secret.exists():
            return None
        if time.time() - secret.stat().st_mtime > self.settings.link_days * 86400:
            return None
        if not secrets.compare_digest(secret.read_text().strip(), token):
            return None
        live = self._live()
        live = live if live and live.run_id == run_id else None
        ended = directory / "meeting_ended.json"
        topic = live.meeting.topic if live else ""
        if not live and ended.exists():
            topic = json.loads(ended.read_text(encoding="utf-8"))["meeting"]["topic"]
        return PAGE.format(
            refresh='<meta http-equiv="refresh" content="5">' if live else "",
            title=html.escape(topic or "Meeting transcript"),
            state="Recording, refreshes every 5 seconds" if live else "Meeting ended",
            body=html.escape(self.text(run_id) or ""),
        )


def build(sidecar: Sidecar, token: str):
    mcp = FastMCP(
        "stevin-zoom",
        instructions="Join Zoom meetings as the recording bot, chat in them, and read what "
        "was said. The bot can be in one meeting at a time.",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool()
    async def join(url: str, voice: bool = False) -> dict:
        """Join a Zoom meeting by its full join link (including the password) and start
        recording it. Set `voice=True` to enable GPT-Live 1.1 voice mode on join."""
        return await sidecar.join(url, voice=voice)

    @mcp.tool()
    async def leave() -> dict:
        """Leave the current meeting. The meeting's automations run afterwards."""
        return await sidecar.leave()

    @mcp.tool()
    async def status() -> dict:
        """Whether the bot is in a meeting, which one, and who is there."""
        return sidecar.status()

    @mcp.tool()
    async def send_chat(text: str, delegation_id: str = "") -> dict:
        """Post a message to everyone in the current meeting's chat. Pass `delegation_id`
        when replying to a live delegation so superseded runs do not post duplicate messages."""
        return await sidecar.send_chat(text, delegation_id=delegation_id)

    @mcp.tool()
    async def voice(enabled: bool, mode: str = "", voice_name: str = "") -> dict:
        """Turn GPT-Live 1.1 voice mode on or off in the current meeting. Optional `mode`:
        normal, hype, roast, or quiet."""
        return await sidecar.set_voice(enabled, mode=mode, voice_name=voice_name)

    @mcp.tool()
    async def speak(text: str, mode: str = "commentary", delegation_id: str = "") -> dict:
        """Speak in the current meeting (mode='commentary') or pass silent progress notes
        (mode='thinking'). Falls back to meeting chat if voice mode is off."""
        return await sidecar.speak(text, mode=mode, delegation_id=delegation_id)

    @mcp.tool()
    async def read_chat(run_id: str = "") -> dict:
        """Chat messages of a meeting, oldest first. Defaults to the latest meeting."""
        return sidecar.read_chat(run_id)

    @mcp.tool()
    async def read_transcript(
        run_id: str = "", start_line: int = 1, max_chars: int = 20000
    ) -> dict:
        """Read a meeting's transcript (speech and chat, one line per turn) from `start_line`.
        When `next_line` is set there is more: call again with it. Defaults to the latest
        meeting; in a live meeting this includes what is being said right now."""
        return sidecar.read_transcript(run_id, start_line, max_chars)

    @mcp.tool()
    async def list_meetings(limit: int = 10) -> list[dict]:
        """Recently recorded meetings, newest first, with their run_id and transcript link."""
        return sidecar.list_meetings(limit)

    @mcp.custom_route("/t/{run_id}/{token}", methods=["GET"])
    async def transcript_page(request: Request):
        page = sidecar.page(request.path_params["run_id"], request.path_params["token"])
        if page is None:
            return PlainTextResponse("Not found", status_code=404)
        return HTMLResponse(page, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request):
        return JSONResponse({"ok": True})

    app = mcp.streamable_http_app()
    expected = f"Bearer {token}".encode()

    async def guarded(scope, receive, send):
        if scope["type"] == "lifespan":
            # uvicorn re-raises the stop signal once it returns, so the meeting has to be
            # ended here, while the server is still shutting down.
            async def ending(message):
                if message["type"] == "lifespan.shutdown.complete":
                    await sidecar.leave()
                await send(message)

            return await app(scope, receive, ending)
        if scope["type"] == "http" and scope["path"].startswith("/mcp"):
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not secrets.compare_digest(given, expected):
                response = JSONResponse({"error": "unauthorized"}, status_code=401)
                return await response(scope, receive, send)
        await app(scope, receive, send)

    return guarded


def serve(settings: config.Config) -> int:
    token = os.environ[settings.mcp_token_env]
    if len(token) < 24:
        raise SystemExit(f"{settings.mcp_token_env} must be at least 24 characters")
    sidecar = Sidecar(settings)
    server = uvicorn.Server(
        # No access log: transcript links carry their token in the path.
        uvicorn.Config(build(sidecar, token), host="0.0.0.0", port=settings.port, access_log=False)
    )
    asyncio.run(server.serve())
    return 0
