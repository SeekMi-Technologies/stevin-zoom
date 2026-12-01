"""The meeting record: what was said and typed, by whom, when. No model rewrites it."""

import json
from dataclasses import asdict, dataclass
from pathlib import Path

TRUNCATION_NOTE = "[… transcript truncated; read the rest with read_transcript …]"


@dataclass
class Entry:
    start: float  # seconds since the bot joined
    speaker: str
    text: str
    kind: str = "speech"  # speech | chat
    final: bool = True

    def render(self) -> str:
        seconds = int(self.start)
        stamp = f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
        label = f"(chat) {self.speaker}" if self.kind == "chat" else self.speaker
        return f"[{stamp}] {label}: {self.text.strip()}"


class Transcript:
    """Entries ordered by start time. Finished entries are appended to `transcript.jsonl`
    as they complete, so a crash loses at most the turns still being spoken."""

    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.entries: list[Entry] = []
        self._log = (directory / "transcript.jsonl").open("a", encoding="utf-8")

    def open_turn(self, start: float, speaker: str) -> Entry:
        entry = Entry(start, speaker, "", final=False)
        self.entries.append(entry)
        self.entries.sort(key=lambda item: item.start)
        return entry

    def finish(self, entry: Entry, text: str) -> None:
        entry.text, entry.final = text, True
        if not text.strip():
            self.entries.remove(entry)
            return
        self._persist(entry)

    def add_chat(self, start: float, speaker: str, text: str) -> Entry:
        entry = Entry(start, speaker, text, kind="chat")
        self.entries.append(entry)
        self.entries.sort(key=lambda item: item.start)
        self._persist(entry)
        return entry

    def _persist(self, entry: Entry) -> None:
        self._log.write(json.dumps(asdict(entry), ensure_ascii=False) + "\n")
        self._log.flush()
        (self.directory / "transcript.md").write_text(self.render() + "\n", encoding="utf-8")

    def render(self, *, include_partial: bool = False) -> str:
        return "\n".join(
            entry.render()
            for entry in self.entries
            if entry.text.strip() and (entry.final or include_partial)
        )

    def close(self) -> None:
        self._log.close()


def fit(text: str, limit: int, *, keep: str = "head") -> tuple[str, bool]:
    """Cut `text` to `limit` characters on line boundaries. `head` keeps the start of the
    meeting; `tail` keeps the most recent lines."""
    if len(text) <= limit:
        return text, False
    budget = limit - len(TRUNCATION_NOTE) - 1
    lines = text.split("\n")
    if keep == "tail":
        lines.reverse()
    kept, used = [], 0
    for line in lines:
        if used + len(line) + 1 > budget:
            break
        kept.append(line)
        used += len(line) + 1
    if keep == "tail":
        return "\n".join([TRUNCATION_NOTE, *reversed(kept)]), True
    return "\n".join([*kept, TRUNCATION_NOTE]), True
