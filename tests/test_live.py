"""Unit tests for the GPT-Live 1.1 bridge, audio mixer, and voice/speak MCP wiring."""

from __future__ import annotations

import array
import asyncio
import base64
import json
import struct
from unittest.mock import AsyncMock, patch

import websockets

from stevin_zoom import botlink, config
from stevin_zoom.live import (
    CHUNK_BYTES,
    CHUNK_SAMPLES,
    SILENCE_CHUNK,
    AudioMixer,
    DelegationIntent,
    LiveVoice,
    build_instructions,
    downsample_32k_to_16k,
)


def _pcm(samples: list[int]) -> bytes:
    return array.array("h", samples).tobytes()


def test_downsample_and_audio_mixer_excludes_self_and_clamps():
    # 4 samples at 32 kHz -> 2 samples at 16 kHz via 2:1 average
    down = downsample_32k_to_16k(_pcm([1000, 3000, -4000, -2000]))
    assert list(array.array("h", down)) == [2000, -3000]

    mixer = AudioMixer(self_id=99)
    assert mixer.pop_chunk() == SILENCE_CHUNK

    # Self audio is ignored
    mixer.push(99, _pcm([10_000] * (CHUNK_SAMPLES * 2)))
    assert mixer.pop_chunk() == SILENCE_CHUNK

    # Two human speakers mix with int16 saturation clamping
    mixer.push(1, _pcm([25_000] * (CHUNK_SAMPLES * 2)))
    mixer.push(2, _pcm([20_000] * (CHUNK_SAMPLES * 2)))
    chunk = mixer.pop_chunk()
    assert len(chunk) == CHUNK_BYTES
    assert array.array("h", chunk)[0] == 32767


def test_botlink_encode_audio_out():
    frame = botlink.encode_audio_out(b"\x01\x02\x03\x04")
    kind, length = struct.unpack(">cI", frame[:5])
    assert kind == b"O"
    assert length == 4
    assert frame[5:] == b"\x01\x02\x03\x04"


def test_instructions_follow_gpt_live_1_1_guide():
    prompt = build_instructions(
        "Stevin", topic="Weekly Standup", participants=["Yuandong", "Ziyue"]
    )
    assert "<|SpawnThinking|>" not in prompt
    for heading in (
        "Voice and delivery:",
        "When to take the floor:",
        "Audio and interruption discipline:",
        "Delegation policy:",
        "Delegate to the backend when:",
        "Do not delegate when:",
        "Honesty and background findings:",
    ):
        assert heading in prompt
    assert "Weekly Standup" in prompt
    assert "Yuandong, Ziyue" in prompt


def test_config_allows_delegation_subscription(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        'live_model = "gpt-live-1.1"\n'
        'live_intent_model = "gpt-6-luna"\n'
        "[[subscriptions]]\n"
        'event = "delegation"\n'
        'url = "https://example.com/hook"\n'
        'key_env = "HOOK_KEY"\n'
    )
    loaded = config.load(cfg_path)
    assert loaded.live_model == "gpt-live-1.1"
    assert loaded.live_intent_model == "gpt-6-luna"
    assert len(loaded.subscribers("delegation")) == 1


def test_live_voice_session_delegation_ack_and_supersede():
    async def run():
        received: list[dict] = []
        delegations: list[tuple[str, DelegationIntent]] = []
        audio_out: list[bytes] = []

        async def fake_server(ws):
            first = json.loads(await ws.recv())
            received.append(first)
            assert first["type"] == "session.start"
            assert first["session"]["model"] == "gpt-live-1.1"
            assert first["session"]["audio"]["format"] == {"type": "audio/pcm", "rate": 16000}
            assert first["session"]["delegation"] == {"type": "client"}
            await ws.send(json.dumps({"type": "session.started", "session": {"id": "sess_test"}}))
            await ws.send(
                json.dumps(
                    {
                        "type": "session.output_audio.delta",
                        "delta": base64.b64encode(b"\x10\x20\x30\x40").decode("ascii"),
                    }
                )
            )
            await ws.send(
                json.dumps({"type": "session.delegation.created", "delegation": {"id": "del_1"}})
            )

            async for raw in ws:
                msg = json.loads(raw)
                if msg["type"] == "session.input_audio.append":
                    continue
                received.append(msg)
                if msg["type"].endswith(".append"):
                    kind = msg["type"].split(".")[1]
                    await ws.send(
                        json.dumps(
                            {
                                "type": f"session.{kind}.appended",
                                "client_event_id": msg["event_id"],
                            }
                        )
                    )
                if msg["type"] == "session.close":
                    await ws.send(json.dumps({"type": "session.closed"}))
                    break

        intent1 = DelegationIntent(
            speaker="Yuandong",
            task="Check what is blocking the auth PR",
            supersedes_previous=False,
        )
        intent2 = DelegationIntent(
            speaker="Yuandong",
            task="Check the Slack PR instead",
            supersedes_previous=True,
        )

        async with websockets.serve(fake_server, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]

            async def on_audio(pcm: bytes) -> None:
                audio_out.append(pcm)

            async def on_del(did: str, intent: DelegationIntent) -> None:
                delegations.append((did, intent))

            voice = LiveVoice(
                api_key="test-key",
                bot_name="Stevin",
                get_recent_transcript=lambda: "[00:00:05] Yuandong: Stevin, check the auth PR",
                on_audio_out=on_audio,
                on_delegation=on_del,
                ws_url=f"ws://127.0.0.1:{port}",
            )
            with patch(
                "stevin_zoom.live.tidy_delegation",
                new=AsyncMock(side_effect=[intent1, intent2]),
            ):
                await voice.start()
                for _ in range(50):
                    if delegations:
                        break
                    await asyncio.sleep(0.02)
                assert len(delegations) == 1
                assert delegations[0][0] == "del_1"
                assert delegations[0][1].task == "Check what is blocking the auth PR"
                assert audio_out == [b"\x10\x20\x30\x40"]

                non_start = [m for m in received if m["type"] != "session.start"]
                assert non_start[0]["type"] == "session.thinking.append"
                assert (
                    non_start[0]["content"]
                    == "Started backend task del_1: Check what is blocking the auth PR"
                )
                assert non_start[0]["delegation_id"] == "del_1"

                await voice._handle_delegation("del_2")
                assert voice.is_stale("del_1") is True
                assert voice.is_stale("del_2") is False
                stale_res = await voice.speak("old result", delegation_id="del_1")
                assert stale_res == {"dropped": True, "reason": "superseded delegation"}

                ok_res = await voice.speak("Slack PR is approved.", delegation_id="del_2")
                assert ok_res["spoken"] is True

                await asyncio.sleep(0.05)
                assert voice.stats["acked_appends"] >= 3
                await voice.close()

    asyncio.run(run())


def test_meeting_labels_self_audio_with_bot_name(tmp_path):
    from stevin_zoom.meeting import Meeting
    from stevin_zoom.transcript import Transcript

    class FakeTranscriber:
        def __init__(self, on_turn):
            self.on_turn = on_turn

        async def push(self, pcm):
            pass

        async def close(self):
            pass

    async def run():
        meeting = Meeting(Transcript(tmp_path), FakeTranscriber, bot_name="Stevin")
        await meeting.on_event({"type": "meeting", "id": "1", "self_id": 16780288, "topic": "t"})
        await meeting.on_event(
            {"type": "participants", "participants": [{"id": 1, "name": "Yuandong"}]}
        )
        assert meeting._speaker(16780288).name == "Stevin"
        assert meeting._speaker(1).name == "Yuandong"
        assert meeting._speaker(999).name == "Participant 999"

    asyncio.run(run())


def test_sidecar_send_chat_drops_stale_delegation(tmp_path):
    from stevin_zoom.config import Config
    from stevin_zoom.server import Sidecar

    class FakeVoice:
        def is_stale(self, delegation_id):
            return delegation_id == "del_old"

    class FakeRecording:
        def __init__(self):
            self.voice = FakeVoice()
            self.sent: list[str] = []

        async def send_chat(self, text: str) -> bool:
            self.sent.append(text)
            return True

    async def run():
        sidecar = Sidecar(Config(data_dir=tmp_path), lambda *a, **kw: None)
        rec = FakeRecording()
        sidecar._live = lambda: rec  # type: ignore[method-assign]
        dropped = await sidecar.send_chat("old links", delegation_id="del_old")
        assert dropped == {"sent": False, "dropped": True, "reason": "superseded delegation"}
        assert rec.sent == []

        ok = await sidecar.send_chat("new links", delegation_id="del_new")
        assert ok == {"sent": True}
        assert rec.sent == ["new links"]

        plain = await sidecar.send_chat("no id")
        assert plain == {"sent": True}
        assert rec.sent == ["new links", "no id"]

    asyncio.run(run())


def test_delegation_payload_omits_raw_transcript_and_includes_context(tmp_path):
    from stevin_zoom.app import Recording
    from stevin_zoom.config import Config, Subscription

    async def run():
        cfg = Config(
            data_dir=tmp_path,
            subscriptions=[
                Subscription(event="delegation", url="https://example.com/hook", key_env="K")
            ],
        )
        with patch.dict("os.environ", {"ELEVENLABS_API_KEY": "test-el"}):
            rec = Recording(cfg, "https://zoom.us/j/123")
        rec.meeting.transcript.add_chat(1.0, "Yuandong", "raw noisy transcript line")
        captured: list[dict] = []

        async def fake_publish(client, targets, payload, key):
            captured.append(payload)
            return [True]

        intent = DelegationIntent(
            speaker="Yuandong",
            task="Post in Slack #team asking why Linear disconnects.",
            context="Linear MCP is in pending review (tools_changed).",
        )
        with patch("stevin_zoom.app.webhook.publish", new=fake_publish):
            await rec._dispatch_delegation("del_clean", intent)

        assert len(captured) == 1
        assert "recent_transcript" not in captured[0]
        assert captured[0]["task"] == intent.task
        assert captured[0]["context"] == intent.context

    asyncio.run(run())


def test_botlink_encode_video_out_and_doge_avatar():
    from stevin_zoom.avatar import OUT_H, OUT_W, DogeDeskAvatar, pcm16_level

    av = DogeDeskAvatar()
    idle = av.render_i420(now=1.0)
    expected_len = OUT_W * OUT_H * 3 // 2
    assert len(idle) == expected_len

    frame = botlink.encode_video_out(OUT_W, OUT_H, idle)
    kind, length = struct.unpack(">cI", frame[:5])
    w, h = struct.unpack(">HH", frame[5:9])
    assert kind == b"V"
    assert length == 4 + expected_len
    assert (w, h) == (OUT_W, OUT_H)

    loud_pcm = _pcm([12_000 if (i % 16) < 8 else -12_000 for i in range(640)])
    assert pcm16_level(b"\x00" * 640) == 0.0
    assert pcm16_level(loud_pcm) > 0.8

    av.feed_audio(loud_pcm, now=2.0)
    av.feed_audio(loud_pcm, now=2.02)
    speaking = av.render_i420(now=2.05)
    assert len(speaking) == expected_len
    assert speaking != idle

    av.set_working(1, "LINEAR...")
    working = av.render_i420(now=3.0)
    assert len(working) == expected_len
    assert working != speaking

    av.set_working(0)
    av.flash_chat_sent(now=4.0)
    flashed = av.render_i420(now=4.1)
    assert len(flashed) == expected_len
    assert flashed != idle
