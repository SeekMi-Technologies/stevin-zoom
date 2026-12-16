---
name: live-delegation
description: "Handle a live voice request delegated from Stevin in a Zoom meeting, run tools in the workspace, and speak the verified answer back into the call."
---

# Live Zoom delegation

Use this when an automation is triggered by a `delegation` event from `stevin-zoom`.
The payload contains:

- `delegation_id` — pass this exact ID to every Zoom MCP `speak` call.
- `speaker` — who asked the question in the meeting.
- `task` — the cleaned request.
- `context` — brief cleaned summary of relevant meeting context (if any; call `read_transcript` only if you genuinely need earlier verbatim turns).
- `meeting` — `run_id`, `topic`, `participants`.

## Steps

1. Use your connected tools (Linear, Slack, GitHub, library, etc.) to answer `task`.
2. If the work takes more than one tool call, send a brief silent progress update with
   `speak(text="...", mode="thinking", delegation_id="<delegation_id>")` so Stevin knows what
   you are checking if someone asks.
3. Once you have the verified result:
   - If `task` starts with `[background]` (speculative background exploration while the team is
     discussing an implementation, PR, or issue), call
     `speak(text="...", mode="thinking", delegation_id="<delegation_id>")` with the concise
     verified facts (file paths, behavior, PR status) so Stevin absorbs them silently without
     interrupting the call. Do NOT call `mode="commentary"` for `[background]` tasks.
   - Otherwise, call `speak(text="...", mode="commentary", delegation_id="<delegation_id>")`
     with 1–3 concise, spoken-friendly sentences (plain words, no URLs, no markdown tables).
4. For explicit (non-`[background]`) answers that include links, issue IDs with URLs, code, or
   a list/table, also post them in the meeting chat with
   `send_chat(text="...", delegation_id="<delegation_id>")` and mention in `speak` that you
   dropped the link in chat.

## Rules

- Always pass `delegation_id` from the webhook payload into `speak` and `send_chat`.
- Never claim a task succeeded before the tool call actually succeeds.
- If an action requires human approval, call `speak(..., mode="commentary")` to say approval
  is needed and where to approve it.
- Match the language of `task` (English for English, Chinese for Chinese).
