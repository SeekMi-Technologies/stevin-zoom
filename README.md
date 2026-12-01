# stevin-zoom

Zoom meeting sidecar for Stevin. It joins a meeting, records who said what, and hands the
transcript to Stevin automations through their custom webhooks. Hidden Layer core is not
changed and never sees the Zoom SDK. Design and stages: [docs/plan.md](docs/plan.md).

## Layout

- `src/stevin_zoom/` – the sidecar: per-speaker transcription, transcript store, webhooks.
- `bot/` – the C++ Zoom Meeting SDK process. The SDK itself is not in the repo; download
  it from the Zoom Marketplace.
- `skills/meeting-notes/` – default skill for the post-meeting automation.

## Develop

```sh
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/pytest
```

## Run

```sh
cp config.example.toml config.toml   # fill in the automation URL
OPENAI_API_KEY=… ZOOM_HOOK_KEY_NOTES=… .venv/bin/stevin-zoom join '<zoom join url>'
```

Each meeting is stored under `data/meetings/<run id>/`: `transcript.md`,
`transcript.jsonl` and the `meeting_ended.json` that was sent.
