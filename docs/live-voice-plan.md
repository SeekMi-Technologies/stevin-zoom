# Stevin speaks in Zoom (GPT-Live 1.1) — plan

## Strategy
- **Keep `stevin-zoom` 100% decoupled from Hidden Layer.** `stevin-zoom` owns audio, the `gpt-live-1.1` WebSocket, persona/modes, and the fast intent/ack step. Zero Zoom code in Hidden Layer.
- **Reuse the real Stevin harness over the existing boundary.** On delegation, `stevin-zoom` calls a Stevin automation webhook; Commander runs with all org MCPs, skills, and approvals, and replies through a new `speak` MCP tool on `stevin-zoom` (plus `send_chat` for links).
- **Upgrade cleanly when STV-212 lands.** Once Hidden Layer exposes its generic Session API (`POST /api/sessions/{id}/messages` + SSE), `stevin-zoom` swaps the webhook for that API for lower latency and automatic step progress — still zero Zoom code in Hidden Layer.
- **Voice is opt-in, recorder stays untouched.** Per-speaker ElevenLabs transcription, `meeting_ended`, and post-meeting Slack summaries remain unchanged. When voice is off, no Live session opens and cost is zero.
- **Fix delegation quality with `gpt-6-luna` + prompting.** Start with **client delegation** (`type: "client"`) so we can feed speaker-labelled ElevenLabs turns to `gpt-6-luna` (`reasoning.effort: "none"`, standard tier) and control specific acks. Revisit **hosted Responses delegation** (`type: "responses"` with `gpt-6-luna` + an `ask_stevin` tool) later once the MVP is running.
- **Make it genuinely fun, not another Granola.** Custom prompt-to-voice character, switchable modes (`normal` / `hype` / `roast` / `quiet`), and Zoom-native moves (links in chat, 30s recap, timekeeper, latecomer catch-up).

## 1. Architecture
```
Zoom ── bot (C++) ──botlink── stevin-zoom sidecar ◀──(24 kHz PCM WS)──▶ OpenAI gpt-live-1.1
                                  │  ▲   │
          per-speaker PCM ────────┘  │   └── on delegation: gpt-6-luna (effort=none) → {task, ack_line}
          → ElevenLabs transcript    │
                                     ▼
                         Hidden Layer (unchanged)
              webhook: delegation ──▶ Commander (org MCPs, approvals)
              ◀── MCP: speak(commentary|thinking) + send_chat
```
- **Audio path (`stevin-zoom`):** mixes human speakers (excluding the bot) from 32 kHz to 24 kHz PCM16 for `gpt-live-1.1`; paces `session.output_audio.delta` into the bot's virtual mic; flushes queued audio on interruption or `voice off`.
- **Step 1 — Hear & trigger:** `gpt-live-1.1` listens to mixed room audio; when a request needs backend tools, it emits `session.delegation.created` (`delegation_id`, no task text).
- **Step 2 — Hold auto-ack & tidy task:** `stevin-zoom` sends an empty `session.thinking.append(delegation_id)` to suppress the generic auto-ack (`acknowledgement_delay_ms: 800`), runs `gpt-6-luna` (`reasoning.effort: "none"`, standard tier, Structured Output) over the last few speaker-labelled ElevenLabs turns to produce `{task, ack_line, supersedes_previous}`, and sends `session.commentary.append(delegation_id, ack_line)`.
- **Step 3 — Delegate to Hidden Layer:** `stevin-zoom` POSTs `{run_id, delegation_id, speaker, task, recent_transcript}` to the org's in-meeting Stevin automation webhook (with `X-Idempotency-Key`).
- **Step 4 — Harness runs tools:** Commander runs normally with org MCPs, skills, and approvals, and calls `stevin-zoom` MCP tools with the same `delegation_id`:
  - `speak(delegation_id, text, mode="thinking")` — silent progress notes so *"still checking?"* gets a real answer without starting a duplicate job.
  - `speak(delegation_id, text, mode="commentary")` — short, speakable result.
  - `send_chat(text)` — URLs, tables, or long lists.
- **Step 5 — Speak back:** `stevin-zoom` forwards `speak()` to `gpt-live-1.1` as `thinking.append` / `commentary.append`. Stale `delegation_id`s (superseded by a correction) are dropped; if voice was turned off mid-task, `speak()` falls back to `send_chat`.
- **Auth & approvals:** automation runs as its creator (same as `docs/plan.md`). A Zoom display name is never authorization. Approvals stay in Hidden Layer's normal flow; Commander calls `speak()` to tell the room approval is needed.

## 2. Official API docs to honor
- [Prompting GPT-Live](https://developers.openai.com/api/docs/guides/live-prompting): keep `Backchannel policy`, `Interruption policy`, and `Delegation policy` headings; **`gpt-live-1.1` uses plain-language delegation ("Delegate to the backend when…")**, not `<|SpawnThinking|>`. Use "Selected requests only" for meeting participation.
- [Delegation and tools](https://developers.openai.com/api/docs/guides/live-delegation): `delegation: {type: "client", acknowledgement_delay_ms: 800}`; three steer events (`instructions.append`, `thinking.append`, `commentary.append`), max 500 tokens per append; track `session.*.appended` by `client_event_id`.
- [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna): `model: "gpt-6-luna"`, `reasoning.effort: "none"`, standard tier ($0.10/1M in, $0.01 cached, $0.50/1M out), Structured Outputs on `/v1/responses`.
- **To quote before Stage 1:** Zoom Meeting SDK Linux C++ virtual-mic raw audio send API (`IZoomSDKAudioRawDataSender`) and OpenAI Live primary WebSocket (`session.start`, `session.input_audio.append`, `session.output_audio.delta`).

## 3. Prompt & delegation fixes (in `stevin-zoom`, portable to HL later)
- **P1 — Clean task extraction:** `gpt-6-luna` (`effort: "none"`) tidies recent speaker-labelled ElevenLabs turns into `{task, ack_line, supersedes_previous}` instead of passing raw partial live ASR.
- **P2 — Specific acks:** `acknowledgement_delay_ms: 800` + empty `thinking.append` cancels generic filler; `commentary.append(ack_line)` states what Stevin is actually checking.
- **P3 — Quiet progress:** `speak(mode="thinking")` carries background progress; `speak(mode="commentary")` fires only for real milestones or final results.
- **P4 — Spoken vs written split:** concise speakable facts go to `speak(mode="commentary")`; links, tables, and lists go to `send_chat`.
- **P5 — Meeting-native `gpt-live-1.1` prompt:** addressed-only, no greeting on join, backchannels off during group discussion, wait for a pause, never talk over people, remove the "right away" vs "after they finish" conflict.
- **P6 — Light meeting context:** low-volume `thinking.append(null)` for title, attendee list, and joins/leaves (never raw transcript dumps).
- **P7 — Delivery proof:** track `session.*.appended` per `event_id` and actual mic playout so evals separate "done" from "heard".

## 4. The fun layer
- **Character:** custom voice via [Custom voices](https://developers.openai.com/api/docs/guides/custom-voices) prompt-to-voice + witty, warm personality with a little attitude (jokes when invited or at a natural moment, never forced).
- **Modes** (switched by voice or `@Stevin mode …` via `instructions.append`): `normal` · `hype` (celebrates ships) · `roast` (gentle roasts on request) · `quiet` (only when named).
- **Zoom moves:** 30s `"Stevin, recap"` (movie-trailer style if asked), topic timer (`"2 minutes left"`), quick chat poll, one-line catch-up for latecomers, optional short spoken wrap-up before leaving (written summary still goes to Slack).

## 5. Stages (user-facing PR order)
- **Stage 0 — Docs + mic spike (no PR):** quote Zoom C++ raw-audio-send docs and OpenAI Live primary WS docs for your OK; play a test tone into a real Zoom call via virtual mic.
- **Stage 1 — Text mentions + `speak` MCP (`stevin-zoom` PR #1):** finish `@Stevin` chat mentions and wire `speak` MCP tool (falls back to `send_chat` when voice is off). Done when `@Stevin check Linear` works in a `stevinbeta` Zoom call.
- **Stage 2 — Voice mode MVP (`stevin-zoom` PR #2):** `@Stevin voice on/off` (or MCP `voice` tool), `gpt-live-1.1` audio bridge, `gpt-6-luna` intent + ack, delegation webhook + `speak` back. Done when `"Stevin, what's assigned to me in Linear?"` gets a specific ack, spoken answer, and link in chat, while staying silent during 5 min of normal talk.
- **Stage 3 — Delegation polish + eval (`stevin-zoom` PR #3):** corrections (`supersedes_previous`), approvals, silent `thinking` progress, meeting context, delivery tracking (P3, P6, P7). Done when 20 recorded meeting requests pass on task accuracy, ack quality, no duplicates, stale drops, and verified playout.
- **Stage 4 — Character & fun (`stevin-zoom` PR #4):** custom voice, modes, recap, timer, latecomer catch-up. Done after one real team standup to decide what stays.
- **Stage 5 — Swap to HL Session API (`stevin-zoom` PR #5, after STV-212):** replace webhook with `POST /api/sessions/{id}/messages` + SSE for lower latency and automatic step progress, still zero Zoom code in HL.
