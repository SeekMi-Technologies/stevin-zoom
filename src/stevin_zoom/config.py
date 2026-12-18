"""Sidecar configuration: one TOML file per org. Secrets are named by env var, never inlined."""

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

EVENTS = ("meeting_ended", "delegation")
SPEECH_EAGERNESS = ("low", "medium", "high")


@dataclass(frozen=True)
class Subscription:
    event: str
    url: str
    key_env: str

    @property
    def key(self) -> str:
        return os.environ[self.key_env]


@dataclass(frozen=True)
class Config:
    bot_name: str = "Stevin"
    data_dir: Path = Path("data")
    recording_notice: str = "Stevin 正在记录本次会议"
    transcribe_key_env: str = "ELEVENLABS_API_KEY"
    transcribe_model: str = "scribe_v3_live"
    languages: tuple[str, ...] = ()
    # Names and terms the transcription should spell correctly; the bot name is always added.
    keywords: tuple[str, ...] = ()
    # The automation renders a trigger payload into its prompt up to 64,000 characters;
    # the transcript gets what is left after the meeting metadata.
    transcript_max_chars: int = 56_000
    bot_command: tuple[str, ...] = ()
    # `serve` only. `public_url` is where this sidecar is reachable from outside; transcript
    # links are built from it, and its host is the one the MCP endpoint accepts.
    public_url: str = ""
    mcp_token_env: str = "ZOOM_MCP_TOKEN"
    port: int = 8080
    link_days: int = 30
    openai_key_env: str = "OPENAI_API_KEY"
    live_model: str = "gpt-live-1.2"
    live_voice: str = "marin"
    live_speech_eagerness: str = "medium"
    live_video: bool = True
    live_video_fps: float = 1.5
    live_intent_model: str = "gpt-6-luna"
    subscriptions: tuple[Subscription, ...] = field(default_factory=tuple)

    def subscribers(self, event: str) -> list[Subscription]:
        return [s for s in self.subscriptions if s.event == event]


def load(path: Path) -> Config:
    raw = tomllib.loads(path.read_text())
    raw.pop("live_ack_delay_ms", None)  # removed; ignore for backwards-compatible configs
    subscriptions = tuple(Subscription(**row) for row in raw.pop("subscriptions", []))
    for row in subscriptions:
        if row.event not in EVENTS:
            raise ValueError(f"unknown event {row.event!r}; expected one of {EVENTS}")
        if not row.url.startswith("https://"):
            raise ValueError(f"subscription url must be https: {row.url!r}")
    known = set(Config.__dataclass_fields__) - {"subscriptions"}
    if unknown := set(raw) - known:
        raise ValueError(f"unknown config keys: {sorted(unknown)}")
    for key in ("languages", "keywords", "bot_command"):
        if key in raw:
            raw[key] = tuple(raw[key])
    if "data_dir" in raw:
        raw["data_dir"] = Path(raw["data_dir"])
    if "live_speech_eagerness" in raw and raw["live_speech_eagerness"] not in SPEECH_EAGERNESS:
        raise ValueError(
            f"unknown live_speech_eagerness {raw['live_speech_eagerness']!r}; "
            f"expected one of {SPEECH_EAGERNESS}"
        )
    return Config(**raw, subscriptions=subscriptions)
