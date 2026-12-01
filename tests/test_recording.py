import asyncio
import json

import httpx

from stevin_zoom import botlink, config, webhook
from stevin_zoom.meeting import Meeting
from stevin_zoom.transcriber import SpeakerTranscriber, Turn
from stevin_zoom.transcript import TRUNCATION_NOTE, Transcript, fit


class FakeTranscriber:
    """Stands in for the realtime connection: every 100 bytes heard is one turn."""

    def __init__(self, on_turn):
        self.on_turn = on_turn

    async def audio(self, pcm):
        if len(pcm) >= 100:
            self.on_turn().on_final(f"{len(pcm)} bytes")

    async def close(self):
        pass


def make_meeting(tmp_path):
    now = [0.0]
    meeting = Meeting(Transcript(tmp_path), FakeTranscriber, clock=lambda: now[0])
    return meeting, now


def test_turns_carry_the_zoom_participant_name(tmp_path):
    async def run():
        meeting, now = make_meeting(tmp_path)
        await meeting.on_event(
            {
                "type": "participants",
                "participants": [{"id": 1, "name": "Yuandong"}, {"id": 2, "name": "Alice"}],
            }
        )
        now[0] = 10
        await meeting.on_audio(1, b"x" * 800)
        await meeting.on_audio(2, b"x" * 10)  # background noise: the service reports no turn
        now[0] = 15
        await meeting.on_event({"type": "chat", "sender": "Alice", "text": "链接发一下"})
        now[0] = 20
        await meeting.on_audio(2, b"x" * 140)
        await meeting.close()
        return meeting

    meeting = asyncio.run(run())
    assert meeting.transcript.render().split("\n") == [
        "[00:00:10] Yuandong: 800 bytes",
        "[00:00:15] (chat) Alice: 链接发一下",
        "[00:00:20] Alice: 140 bytes",
    ]
    saved = (tmp_path / "transcript.md").read_text()
    assert saved == meeting.transcript.render() + "\n"
    assert len((tmp_path / "transcript.jsonl").read_text().splitlines()) == 3


def test_transcriber_turns_follow_the_service_commits():
    finals, partials = [], []
    transcriber = SpeakerTranscriber(
        "key",
        "scribe_v3_live",
        ("zh", "en"),
        32_000,
        ("Stevin",),
        lambda: Turn(partials.append, finals.append),
    )
    assert "commit_strategy=turn_prediction" in transcriber._url()
    assert "keyterms=Stevin" in transcriber._url()
    transcriber.handle({"message_type": "session_started"})
    transcriber.handle({"message_type": "partial_transcript", "text": ""})
    transcriber.handle({"message_type": "partial_transcript", "text": "Stevin 帮"})
    transcriber.handle({"message_type": "partial_transcript", "text": "Stevin 帮我建"})
    transcriber.handle({"message_type": "committed_transcript", "text": "Stevin 帮我建个 issue。"})
    transcriber.handle({"message_type": "committed_transcript", "text": ""})  # silence
    transcriber.handle({"message_type": "committed_transcript", "text": "好的。"})  # no partial
    assert partials == ["Stevin 帮", "Stevin 帮我建"]
    assert finals == ["Stevin 帮我建个 issue。", "好的。"]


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


class FakeRecording:
    def __init__(self, settings, url, links=False):
        self.run_id, self.url = "0123456789ab", "https://zoom.example/t/0123456789ab/tok"
        self.directory = settings.data_dir / "meetings" / self.run_id
        self.meeting = Meeting(Transcript(self.directory), FakeTranscriber)
        (self.directory / "token").write_text("tok")
        self.joined, self.left = asyncio.Event(), asyncio.Event()
        self.sent = []

    async def run(self):
        self.joined.set()
        await self.left.wait()
        self.meeting.transcript.close()
        return True

    async def send_chat(self, text):
        self.sent.append(text)
        self.meeting.transcript.add_chat(1, "Stevin", text)
        return True

    async def leave(self):
        self.left.set()


def test_sidecar_tools_and_transcript_link(tmp_path):
    from stevin_zoom.server import Sidecar

    async def run():
        sidecar = Sidecar(config.Config(data_dir=tmp_path), FakeRecording)
        assert sidecar.status() == {"in_meeting": False}
        assert (await sidecar.send_chat("hi"))["error"]
        joined = await sidecar.join("https://zoom.us/j/1")
        assert joined["in_meeting"] and joined["run_id"] == "0123456789ab"
        assert "error" in await sidecar.join("https://zoom.us/j/2")  # one meeting at a time
        await sidecar.current.meeting.on_audio(1, b"x" * 300)
        assert await sidecar.send_chat("<b>在的</b>") == {"sent": True}
        assert sidecar.read_chat("")["chat"] == ["[00:00:01] (chat) Stevin: <b>在的</b>"]
        first = sidecar.read_transcript("", 1, 40)
        assert first["total_lines"] == 2 and first["next_line"] == 2
        rest = sidecar.read_transcript("", first["next_line"], 20000)
        assert rest["next_line"] is None and "(chat) Stevin" in rest["text"]
        live = sidecar.page("0123456789ab", "tok")
        assert "refresh" in live and "&lt;b&gt;在的" in live
        assert sidecar.page("0123456789ab", "wrong") is None
        assert sidecar.page("../../etc", "tok") is None
        assert (await sidecar.leave())["in_meeting"] is False
        assert "refresh" not in sidecar.page("0123456789ab", "tok")
        assert sidecar.read_transcript("0123456789ab", 1, 20000)["total_lines"] == 2
        assert sidecar.read_transcript("ffffffffffff", 1, 100)["error"]

    asyncio.run(run())


def test_a_speaker_who_left_gives_up_the_transcription_connection(tmp_path):
    closed = []

    class Tracked(FakeTranscriber):
        async def close(self):
            closed.append(self)

    async def run():
        meeting = Meeting(Transcript(tmp_path), Tracked, clock=lambda: 0.0)
        both = [{"id": 1, "name": "A"}, {"id": 2, "name": "B"}]
        await meeting.on_event({"type": "participants", "participants": both})
        await meeting.on_audio(1, b"x" * 10)
        await meeting.on_event({"type": "participants", "participants": both[1:]})
        await asyncio.sleep(0)
        return meeting

    meeting = asyncio.run(run())
    assert 1 not in meeting.speakers
    assert len(closed) == 1
