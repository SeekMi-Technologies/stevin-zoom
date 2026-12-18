"""Unit tests for the GPT-Live 1.2 WebRTC bridge, audio mixer, and voice/speak MCP wiring."""

from __future__ import annotations

import array
import asyncio
import json
import struct
from fractions import Fraction
from unittest.mock import AsyncMock, patch

import av
import pytest
from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription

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


class _ToneAudioTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self) -> None:
        super().__init__()
        self._pts = 0

    async def recv(self) -> av.AudioFrame:
        await asyncio.sleep(0.02)
        frame = av.AudioFrame(format="s16", layout="mono", samples=CHUNK_SAMPLES)
        frame.sample_rate = 16_000
        frame.pts = self._pts
        frame.time_base = Fraction(1, 16_000)
        frame.planes[0].update(_pcm([1200] * CHUNK_SAMPLES))
        self._pts += CHUNK_SAMPLES
        return frame


class _DummyVideoTrack(MediaStreamTrack):
    kind = "video"

    def __init__(self) -> None:
        super().__init__()
        self._pts = 0

    async def recv(self) -> av.VideoFrame:
        await asyncio.sleep(0.1)
        frame = av.VideoFrame(width=160, height=120, format="yuv420p")
        frame.pts = self._pts
        frame.time_base = Fraction(1, 10)
        self._pts += 1
        return frame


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


def test_instructions_follow_gpt_live_1_2_guide():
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


def test_config_defaults_and_speech_eagerness_validation(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        'live_speech_eagerness = "low"\n'
        'live_intent_model = "gpt-6-luna"\n'
        "[[subscriptions]]\n"
        'event = "delegation"\n'
        'url = "https://example.com/hook"\n'
        'key_env = "HOOK_KEY"\n'
    )
    loaded = config.load(cfg_path)
    assert loaded.live_model == "gpt-live-1.2"
    assert loaded.live_speech_eagerness == "low"
    assert loaded.live_intent_model == "gpt-6-luna"
    assert len(loaded.subscribers("delegation")) == 1

    bad_path = tmp_path / "bad.toml"
    bad_path.write_text('live_speech_eagerness = "ultra"\n')
    with pytest.raises(ValueError, match="live_speech_eagerness"):
        config.load(bad_path)


def test_live_voice_webrtc_session_delegation_audio_and_video_toggle():
    async def run():
        received: list[dict] = []
        delegations: list[tuple[str, DelegationIntent]] = []
        audio_out: list[bytes] = []
        create_payloads: list[dict] = []
        server_pcs: list[RTCPeerConnection] = []

        async def handle_http(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            head = await reader.readuntil(b"\r\n\r\n")
            content_length = 0
            for line in head.decode().split("\r\n"):
                if line.lower().startswith("content-length:"):
                    content_length = int(line.split(":", 1)[1].strip())
            body = await reader.readexactly(content_length)
            req = json.loads(body)
            create_payloads.append(req)

            server_pc = RTCPeerConnection()
            server_pcs.append(server_pc)
            server_pc.addTrack(_ToneAudioTrack())

            @server_pc.on("datachannel")
            def on_dc(channel):
                assert channel.label == "oai-events"

                @channel.on("message")
                def on_msg(raw):
                    msg = json.loads(raw)
                    received.append(msg)
                    if msg["type"].endswith(".append"):
                        kind = msg["type"].split(".")[1]
                        channel.send(
                            json.dumps(
                                {
                                    "type": f"session.{kind}.appended",
                                    "client_event_id": msg["event_id"],
                                }
                            )
                        )
                    elif msg["type"] == "session.close":
                        channel.send(json.dumps({"type": "session.closed"}))

                channel.send(
                    json.dumps({"type": "session.started", "session": {"id": "live_test"}})
                )
                channel.send(
                    json.dumps(
                        {"type": "session.delegation.created", "delegation": {"id": "del_1"}}
                    )
                )

            await server_pc.setRemoteDescription(
                RTCSessionDescription(sdp=req["transport"]["sdp"], type="offer")
            )
            answer = await server_pc.createAnswer()
            await server_pc.setLocalDescription(answer)

            resp_body = json.dumps(
                {
                    "session": {"id": "live_test"},
                    "transport": {"type": "webrtc", "sdp": server_pc.localDescription.sdp},
                }
            ).encode()
            writer.write(
                b"HTTP/1.1 201 Created\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(resp_body)}\r\n\r\n".encode()
                + resp_body
            )
            await writer.drain()
            writer.close()
            await writer.wait_closed()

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

        http_server = await asyncio.start_server(handle_http, "127.0.0.1", 0)
        port = http_server.sockets[0].getsockname()[1]
        try:

            async def on_audio(pcm: bytes) -> None:
                audio_out.append(pcm)

            async def on_del(did: str, intent: DelegationIntent) -> None:
                delegations.append((did, intent))

            voice = LiveVoice(
                api_key="test-key",
                bot_name="Stevin",
                speech_eagerness="low",
                get_recent_transcript=lambda: "[00:00:05] Yuandong: Stevin, check the auth PR",
                on_audio_out=on_audio,
                on_delegation=on_del,
                sessions_url=f"http://127.0.0.1:{port}/v1/live/sessions",
            )
            with patch(
                "stevin_zoom.live.tidy_delegation",
                new=AsyncMock(side_effect=[intent1, intent2]),
            ):
                await voice.start()

                assert len(create_payloads) == 1
                req = create_payloads[0]
                assert req["session"]["model"] == "gpt-live-1.2"
                assert req["session"]["speech_eagerness"] == "low"
                assert req["session"]["audio"] == {"output": {"voice": "marin"}}
                assert req["session"]["delegation"] == {"type": "client"}
                assert req["transport"]["type"] == "webrtc"
                sdp = req["transport"]["sdp"]
                assert "m=video" in sdp
                assert "H264" in sdp
                assert "a=sendonly" in sdp

                for _ in range(100):
                    if delegations and audio_out:
                        break
                    await asyncio.sleep(0.02)
                assert len(delegations) == 1
                assert delegations[0][0] == "del_1"
                assert delegations[0][1].task == "Check what is blocking the auth PR"
                assert sum(len(chunk) for chunk in audio_out) > 0

                assert received[0]["type"] == "session.thinking.append"
                assert (
                    received[0]["content"]
                    == "Started backend task del_1: Check what is blocking the auth PR"
                )
                assert received[0]["delegation_id"] == "del_1"

                # Video track can be attached and detached mid-call via replaceTrack().
                assert voice.stats["video_active"] is False
                vtrack = _DummyVideoTrack()
                await voice.set_video_track(vtrack)
                assert voice.stats["video_active"] is True
                await voice.set_video_track(None)
                assert voice.stats["video_active"] is False
                assert vtrack.readyState == "ended"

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
        finally:
            for pc in server_pcs:
                await pc.close()
            http_server.close()
            await http_server.wait_closed()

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
