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

The bot needs the Zoom Meeting SDK for Linux. Download it from the Zoom Marketplace (your
app → Features → Embed → Meeting SDK) and unpack it into `bot/lib/zoomsdk/`.

```sh
cp config.example.toml config.toml   # fill in the automation URL
docker build -t stevin-zoom .
docker run --rm -v "$PWD/config.toml:/app/config.toml" -v "$PWD/data:/app/data" \
  -e ZOOM_CLIENT_ID -e ZOOM_CLIENT_SECRET -e ELEVENLABS_API_KEY -e ZOOM_HOOK_KEY_NOTES \
  stevin-zoom join '<zoom join url>'
```

To let Stevin drive the bot, run `serve` instead of `join` and publish port 8080 over https:

```sh
docker run -d -p 8080:8080 -v "$PWD/config.toml:/app/config.toml" -v "$PWD/data:/app/data" \
  -e ZOOM_CLIENT_ID -e ZOOM_CLIENT_SECRET -e ELEVENLABS_API_KEY -e ZOOM_HOOK_KEY_NOTES \
  -e ZOOM_MCP_TOKEN stevin-zoom serve
```

- `<public_url>/mcp` is a streamable-HTTP MCP (bearer `ZOOM_MCP_TOKEN`) with `join`, `leave`,
  `status`, `send_chat`, `read_chat`, `read_transcript` and `list_meetings`. Install it in
  Stevin as a custom MCP.
- `<public_url>/t/<run id>/<token>` is the transcript page of one meeting, live while the
  meeting runs. The bot posts the link in the meeting chat and it is part of `meeting_ended`.
  Links stop working after `link_days`.

Each meeting is stored under `data/meetings/<run id>/`: `transcript.md`,
`transcript.jsonl` and the `meeting_ended.json` that was sent.

`bot/` is derived from Zoom's MIT-licensed
[meetingsdk-headless-linux-sample](https://github.com/zoom/meetingsdk-headless-linux-sample)
at `c10031ec`; see `bot/LICENSE.md`.
