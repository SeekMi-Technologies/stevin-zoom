import asyncio
import io
import struct

from PIL import Image

from stevin_zoom import botlink
from stevin_zoom.live import build_instructions
from stevin_zoom.video import (
    BORDER_SPEAKER,
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    STREAM_CAMERA,
    STREAM_SHARE,
    CanvasVideoTrack,
    VideoCanvas,
)


def _jpeg(color: tuple[int, int, int], size: tuple[int, int] = (320, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_botlink_decode_video():
    jpg = _jpeg((200, 40, 40))
    payload = struct.pack(">IB", 42, STREAM_SHARE) + jpg
    uid, kind, data = botlink.decode_video(payload)
    assert uid == 42
    assert kind == STREAM_SHARE
    assert data == jpg


def test_canvas_gallery_and_active_speaker_border():
    now = [100.0]
    canvas = VideoCanvas(clock=lambda: now[0])
    canvas.set_participants({1: "Yuandong", 2: "Ziyue"})
    assert canvas.layout_mode() == "none"
    assert canvas.render() is None

    assert canvas.push_frame(1, STREAM_CAMERA, _jpeg((40, 80, 200)))
    assert canvas.push_frame(2, STREAM_CAMERA, _jpeg((200, 80, 40)))
    canvas.set_active_speakers([2])

    assert canvas.layout_mode() == "gallery"
    assert "Yuandong" in canvas.describe_layout()
    assert "Ziyue" in canvas.describe_layout()

    img = canvas.render()
    assert img is not None
    assert img.size == (CANVAS_WIDTH, CANVAS_HEIGHT)

    # Active speaker (uid=2) is sorted first -> left tile border should be green.
    assert img.getpixel((4, 4)) == BORDER_SPEAKER
    # Second tile (uid=1, non-speaker) should not have green border.
    assert img.getpixel((CANVAS_WIDTH // 2 + 4, 4)) != BORDER_SPEAKER


def test_canvas_share_primary_and_transitions():
    now = [200.0]
    canvas = VideoCanvas(camera_ttl=5.0, share_ttl=10.0, clock=lambda: now[0])
    canvas.set_participants({1: "Yuandong", 2: "Ziyue"})

    canvas.push_frame(1, STREAM_CAMERA, _jpeg((30, 120, 200)))
    canvas.push_frame(2, STREAM_SHARE, _jpeg((240, 240, 240), size=(1280, 720)))

    assert canvas.layout_mode() == "share"
    desc = canvas.describe_layout()
    assert "Ziyue is sharing their screen" in desc
    assert "Yuandong" in desc

    img = canvas.render()
    assert img is not None
    assert img.size == (CANVAS_WIDTH, CANVAS_HEIGHT)
    # Main area center should be bright (from white screen share)
    r, g, b = img.getpixel((CANVAS_WIDTH // 2, 260))
    assert r > 200 and g > 200 and b > 200

    # Stopping share falls back to gallery
    canvas.set_share_state(False, 2)
    assert canvas.layout_mode() == "gallery"

    # Turning camera off returns to none
    canvas.mark_video_off(1, STREAM_CAMERA)
    assert canvas.layout_mode() == "none"
    assert canvas.render() is None


def test_canvas_ttl_expiry_and_bad_jpeg():
    now = [10.0]
    canvas = VideoCanvas(camera_ttl=3.0, clock=lambda: now[0])
    assert not canvas.push_frame(1, STREAM_CAMERA, b"not-a-jpeg")
    assert canvas.layout_mode() == "none"

    assert canvas.push_frame(1, STREAM_CAMERA, _jpeg((10, 200, 10)))
    assert canvas.layout_mode() == "gallery"

    now[0] += 4.0
    assert canvas.layout_mode() == "none"
    assert canvas.render() is None


def test_canvas_video_track_emits_yuv420p_frames():
    async def scenario():
        canvas = VideoCanvas()
        canvas.set_participants({1: "Yuandong"})
        canvas.push_frame(1, STREAM_CAMERA, _jpeg((80, 160, 240)))

        track = CanvasVideoTrack(canvas, fps=5.0)
        f1 = await track.recv()
        f2 = await track.recv()
        track.stop()

        assert f1.width == CANVAS_WIDTH
        assert f1.height == CANVAS_HEIGHT
        assert f1.format.name == "yuv420p"
        assert f2.pts > f1.pts

    asyncio.run(scenario())


def test_instructions_include_live_video_guidance():
    prompt = build_instructions("Stevin", topic="Weekly Sync", participants=["Yuandong"])
    assert "Seeing the room (live video):" in prompt
    assert "green border" in prompt
    assert "shared screen" in prompt
