import asyncio
import json

import httpx

from stevin_zoom import botlink, config, webhook
from stevin_zoom.meeting import Meeting
from stevin_zoom.transcriber import SpeakerTranscriber, Turn
from stevin_zoom.transcript import TRUNCATION_NOTE, Transcript, fit


class FakeTranscriber:
    """Stands in for the realtime connection: 'transcribes' a turn as its byte count."""

    def __init__(self):
        self.turn, self.heard = None, 0

    async def start(self, turn):
        self.turn, self.heard = turn, 0

    async def audio(self, pcm):
        self.heard += len(pcm)

    async def stop(self):
        if self.turn:
            turn, self.turn = self.turn, None
            turn.on_final(f"{self.heard} bytes" if self.heard else "")

    async def close(self):
        await self.stop()


def make_meeting(tmp_path):
    now = [0.0]
    meeting = Meeting(Transcript(tmp_path), FakeTranscriber, sample_rate=1000, clock=lambda: now[0])
    return meeting, now


def test_turns_follow_zoom_active_speakers(tmp_path):
    async def run():
        meeting, now = make_meeting(tmp_path)
        await meeting.on_event(
            {
                "type": "participants",
                "participants": [{"id": 1, "name": "Yuandong"}, {"id": 2, "name": "Alice"}],
            }
        )
        now[0] = 10
        await meeting.on_audio(1, b"x" * 500)  # arrives before Zoom reports the speaker
        await meeting.on_event({"type": "active_speakers", "ids": [1]})
        await meeting.on_audio(1, b"x" * 300)
        await meeting.on_audio(2, b"x" * 100)  # Alice is not an active speaker: not a turn
        now[0] = 15
        await meeting.on_event({"type": "chat", "sender": "Alice", "text": "链接发一下"})
        now[0] = 20
        await meeting.on_event({"type": "active_speakers", "ids": [2]})  # Yuandong stopped
        await meeting.on_audio(2, b"x" * 40)
        await meeting.close()
        return meeting

    meeting = asyncio.run(run())
    assert meeting.transcript.render().split("\n") == [
        "[00:00:09] Yuandong: 800 bytes",  # pre-roll kept, start moved back by its length
        "[00:00:15] (chat) Alice: 链接发一下",
        "[00:00:19] Alice: 140 bytes",
    ]
    saved = (tmp_path / "transcript.md").read_text()
    assert saved == meeting.transcript.render() + "\n"
    assert len((tmp_path / "transcript.jsonl").read_text().splitlines()) == 3


def test_silent_turn_leaves_no_entry(tmp_path):
    async def run():
        meeting, _ = make_meeting(tmp_path)
        await meeting.on_event({"type": "active_speakers", "ids": [7]})
        await meeting.close()
        return meeting

    assert asyncio.run(run()).transcript.render() == ""


def test_transcriber_matches_final_text_to_its_turn():
    sent = []

    async def run():
        transcriber = SpeakerTranscriber("key", "gpt-live-transcribe", (), 24_000)
        transcriber._socket = object()

        async def send(event):
            sent.append(event["type"])

        transcriber._send = send
        finals, partials = [], []
        for label in ("first", "second"):
            await transcriber.start(
                Turn(partials.append, lambda t, label=label: finals.append((label, t)))
            )
            await transcriber.audio(b"\0" * 9600)
            await transcriber.stop()
        transcriber.handle({"type": "input_audio_buffer.committed", "item_id": "a"})
        transcriber.handle({"type": "input_audio_buffer.committed", "item_id": "b"})
        delta = "conversation.item.input_audio_transcription.delta"
        done = "conversation.item.input_audio_transcription.completed"
        transcriber.handle({"type": delta, "item_id": "b", "delta": "wor"})
        # Completion order across turns is not guaranteed.
        transcriber.handle({"type": done, "item_id": "b", "transcript": "world"})
        transcriber.handle({"type": done, "item_id": "a", "transcript": "hello"})
        # Too short to commit: cleared, and the turn ends empty.
        await transcriber.start(Turn(partials.append, lambda t: finals.append(("short", t))))
        await transcriber.audio(b"\0" * 100)
        await transcriber.stop()
        return finals, partials

    finals, partials = asyncio.run(run())
    assert finals == [("second", "world"), ("first", "hello"), ("short", "")]
    assert partials == ["wor"]
    assert sent.count("input_audio_buffer.commit") == 2
    assert sent[-1] == "input_audio_buffer.clear"


def test_fit_cuts_on_lines():
    text = "\n".join(f"[00:00:{i:02d}] A: line {i}" for i in range(50))
    assert fit(text, 10_000) == (text, False)
    head, cut = fit(text, 200)
    assert cut and len(head) <= 200
    assert head.startswith("[00:00:00]") and head.endswith(TRUNCATION_NOTE)
    tail, _ = fit(text, 200, keep="tail")
    assert len(tail) <= 200
    assert tail.startswith(TRUNCATION_NOTE) and tail.endswith("line 49")


def test_webhook_retries_then_succeeds_with_same_key(monkeypatch):
    monkeypatch.setenv("HOOK_KEY", "s3cret")
    seen = []

    def handler(request):
        seen.append(
            (
                request.headers["authorization"],
                request.headers["x-idempotency-key"],
                json.loads(request.content)["event"],
            )
        )
        return httpx.Response(503 if len(seen) == 1 else 202)

    async def run():
        subscription = config.Subscription(
            "meeting_ended", "https://hl.test/webhook/custom/a", "HOOK_KEY"
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await webhook.deliver(
                client, subscription, {"event": "meeting_ended"}, "run1:meeting_ended", backoff=0
            )

    assert asyncio.run(run()) is True
    assert seen == [("Bearer s3cret", "run1:meeting_ended", "meeting_ended")] * 2


def test_webhook_does_not_retry_a_rejected_key(monkeypatch):
    monkeypatch.setenv("HOOK_KEY", "wrong")
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401)

    async def run():
        subscription = config.Subscription("meeting_ended", "https://hl.test/x", "HOOK_KEY")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await webhook.deliver(client, subscription, {}, "k", backoff=0)

    assert asyncio.run(run()) is False and len(calls) == 1


def test_config_rejects_unknown_event_and_plain_http(tmp_path):
    import pytest

    path = tmp_path / "c.toml"
    path.write_text('[[subscriptions]]\nevent = "nope"\nurl = "https://a"\nkey_env = "K"\n')
    with pytest.raises(ValueError, match="unknown event"):
        config.load(path)
    path.write_text('[[subscriptions]]\nevent = "meeting_ended"\nurl = "http://a"\nkey_env="K"\n')
    with pytest.raises(ValueError, match="https"):
        config.load(path)
    example = config.load(__import__("pathlib").Path("config.example.toml"))
    assert example.languages == ("zh", "en") and len(example.subscribers("meeting_ended")) == 1


def test_botlink_frames_round_trip():
    async def run():
        reader = asyncio.StreamReader()
        reader.feed_data(botlink.encode_command({"type": "send_chat", "text": "你好"}))
        reader.feed_data(botlink.HEADER.pack(b"A", 8) + (42).to_bytes(4, "big") + b"\1\2\3\4")
        reader.feed_eof()
        return [await botlink.read_frame(reader) for _ in range(3)]

    command, audio, end = asyncio.run(run())
    assert json.loads(command[1]) == {"type": "send_chat", "text": "你好"}
    assert botlink.decode_audio(audio[1]) == (42, b"\1\2\3\4")
    assert end is None
