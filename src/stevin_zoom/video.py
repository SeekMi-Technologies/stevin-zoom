"""Dynamic composite video canvas and WebRTC video track for GPT-Live 1.2.

Zoom exposes multiple camera streams plus screen sharing, while GPT-Live 1.2
accepts a single WebRTC video track. This module composites active camera tiles
(with clear name labels and green active-speaker borders) or a screen-share-primary
layout onto one 1280x720 canvas at a low frame rate (default 1.5 fps).
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import time
from fractions import Fraction
from pathlib import Path

import av
from aiortc import MediaStreamTrack
from aiortc.mediastreams import MediaStreamError
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("stevin_zoom.video")

STREAM_CAMERA = 0
STREAM_SHARE = 1

CANVAS_WIDTH = 1280
CANVAS_HEIGHT = 720
VIDEO_CLOCK_RATE = 90_000

BG_COLOR = (18, 20, 24)
CELL_BG = (26, 29, 36)
BORDER_NORMAL = (47, 53, 66)
BORDER_SPEAKER = (34, 197, 94)
BADGE_BG = (15, 18, 24)
SHARE_BADGE_BG = (180, 83, 9)
TEXT_COLOR = (255, 255, 255)

_FONT_CANDIDATES = (
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _FONT_CANDIDATES:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _fit_into(img: Image.Image, max_w: int, max_h: int) -> Image.Image:
    """Resize preserving aspect ratio to fit within (max_w, max_h)."""
    if img.width <= 0 or img.height <= 0 or max_w <= 0 or max_h <= 0:
        return img
    scale = min(max_w / img.width, max_h / img.height)
    new_w = max(1, int(round(img.width * scale)))
    new_h = max(1, int(round(img.height * scale)))
    if new_w == img.width and new_h == img.height:
        return img
    return img.resize((new_w, new_h), Image.Resampling.BILINEAR)


def _draw_badge(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    *,
    bg: tuple[int, int, int] = BADGE_BG,
    max_width: int | None = None,
) -> None:
    label = text.strip() or "Participant"
    if max_width is not None and len(label) > 4:
        while len(label) > 4:
            box = draw.textbbox((0, 0), label, font=font)
            if (box[2] - box[0]) + 16 <= max_width:
                break
            label = label[:-2] + "…"
    box = draw.textbbox((0, 0), label, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    pad_x, pad_y = 8, 4
    draw.rectangle((x, y, x + tw + pad_x * 2, y + th + pad_y * 2), fill=bg)
    draw.text((x + pad_x - box[0], y + pad_y - box[1]), label, font=font, fill=TEXT_COLOR)


class VideoCanvas:
    """Maintains latest camera & screen-share frames and composites a 1280x720 frame."""

    def __init__(
        self,
        *,
        width: int = CANVAS_WIDTH,
        height: int = CANVAS_HEIGHT,
        max_cameras: int = 6,
        camera_ttl: float = 10.0,
        share_ttl: float = 15.0,
        clock=time.monotonic,
    ) -> None:
        self.width = width
        self.height = height
        self.max_cameras = max_cameras
        self.camera_ttl = camera_ttl
        self.share_ttl = share_ttl
        self._clock = clock

        self._cameras: dict[int, tuple[Image.Image, float]] = {}
        self._share: tuple[int, Image.Image, float] | None = None
        self._names: dict[int, str] = {}
        self._active_speakers: set[int] = set()
        self._font_tile = _load_font(22)
        self._font_strip = _load_font(16)
        self._font_share = _load_font(20)

    def set_participants(self, participants: dict[int, str]) -> None:
        self._names = dict(participants)

    def set_active_speakers(self, speaker_ids: list[int] | set[int]) -> None:
        self._active_speakers = {int(uid) for uid in speaker_ids if int(uid) > 0}

    def push_frame(self, user_id: int, stream_kind: int, jpeg_bytes: bytes) -> bool:
        """Decode and store a JPEG frame from BotLink. Returns True if accepted."""
        try:
            with Image.open(io.BytesIO(jpeg_bytes)) as opened:
                img = opened.convert("RGB")
        except Exception:
            log.debug("dropping invalid JPEG frame (user=%s kind=%s)", user_id, stream_kind)
            return False

        now = self._clock()
        if stream_kind == STREAM_SHARE:
            self._share = (user_id, img, now)
        else:
            self._cameras[user_id] = (img, now)
        return True

    def mark_video_off(self, user_id: int, stream_kind: int) -> None:
        if stream_kind == STREAM_SHARE:
            if self._share is not None and (user_id == 0 or self._share[0] == user_id):
                self._share = None
        else:
            self._cameras.pop(user_id, None)

    def set_share_state(self, active: bool, user_id: int = 0) -> None:
        if not active and self._share is not None:
            if user_id == 0 or self._share[0] == user_id:
                self._share = None

    def clear(self) -> None:
        self._cameras.clear()
        self._share = None
        self._active_speakers.clear()

    def _prune(self) -> None:
        now = self._clock()
        if self._share is not None and (now - self._share[2]) > self.share_ttl:
            self._share = None
        stale = [uid for uid, (_, ts) in self._cameras.items() if (now - ts) > self.camera_ttl]
        for uid in stale:
            self._cameras.pop(uid, None)

    def _name_for(self, user_id: int) -> str:
        return self._names.get(user_id) or f"User {user_id}"

    def layout_mode(self) -> str:
        self._prune()
        if self._share is not None:
            return "share"
        if self._cameras:
            return "gallery"
        return "none"

    def has_video(self) -> bool:
        return self.layout_mode() != "none"

    def layout_key(self) -> tuple:
        """Stable key for detecting meaningful visual layout changes."""
        mode = self.layout_mode()
        if mode == "share":
            sharer = self._share[0] if self._share else 0
            return ("share", sharer, tuple(sorted(self._cameras)))
        if mode == "gallery":
            return ("gallery", tuple(sorted(self._cameras)))
        return ("none",)

    def describe_layout(self) -> str:
        mode = self.layout_mode()
        if mode == "none":
            return "Live video is off (no active cameras or screen share)."
        cam_names = [self._name_for(uid) for uid in sorted(self._cameras)[: self.max_cameras]]
        if mode == "share":
            sharer = self._name_for(self._share[0]) if self._share else "Someone"
            if cam_names:
                return (
                    f"{sharer} is sharing their screen (main view is the shared screen; "
                    f"bottom strip shows cameras: {', '.join(cam_names)}; "
                    f"green border marks active speaker)."
                )
            return f"{sharer} is sharing their screen (full frame)."
        return (
            f"Live camera gallery is on showing: {', '.join(cam_names)} "
            f"(each tile is labeled; green border marks active speaker)."
        )

    def _ordered_cameras(
        self, limit: int, *, prefer_user: int = 0
    ) -> list[tuple[int, Image.Image]]:
        def sort_key(item: tuple[int, tuple[Image.Image, float]]) -> tuple[int, int, int]:
            uid = item[0]
            return (
                0 if uid in self._active_speakers else 1,
                0 if (prefer_user and uid == prefer_user) else 1,
                uid,
            )

        ordered = sorted(self._cameras.items(), key=sort_key)
        return [(uid, img) for uid, (img, _) in ordered[:limit]]

    def _draw_tile(
        self,
        canvas: Image.Image,
        draw: ImageDraw.ImageDraw,
        rect: tuple[int, int, int, int],
        uid: int,
        img: Image.Image,
        *,
        font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
        compact: bool = False,
    ) -> None:
        x0, y0, x1, y1 = rect
        pad = 3
        ix0, iy0, ix1, iy1 = x0 + pad, y0 + pad, x1 - pad, y1 - pad
        cell_w, cell_h = max(1, ix1 - ix0), max(1, iy1 - iy0)
        draw.rectangle((ix0, iy0, ix1, iy1), fill=CELL_BG)

        fitted = _fit_into(img, cell_w, cell_h)
        px = ix0 + (cell_w - fitted.width) // 2
        py = iy0 + (cell_h - fitted.height) // 2
        canvas.paste(fitted, (px, py))

        speaking = uid in self._active_speakers
        border_color = BORDER_SPEAKER if speaking else BORDER_NORMAL
        border_width = 4 if speaking else 2
        draw.rectangle((ix0, iy0, ix1, iy1), outline=border_color, width=border_width)

        name = self._name_for(uid)
        label = f"{name} (speaking)" if (speaking and not compact) else name
        badge_h = 26 if compact else 32
        _draw_badge(
            draw,
            ix0 + 8,
            max(iy0 + 6, iy1 - badge_h - 6),
            label,
            font,
            bg=BORDER_SPEAKER if speaking else BADGE_BG,
            max_width=cell_w - 16,
        )

    def render(self) -> Image.Image | None:
        """Render the current composite 1280x720 RGB image, or None if no video is active."""
        mode = self.layout_mode()
        if mode == "none":
            return None

        canvas = Image.new("RGB", (self.width, self.height), BG_COLOR)
        draw = ImageDraw.Draw(canvas)

        if mode == "share" and self._share is not None:
            sharer_id, share_img, _ = self._share
            cams = self._ordered_cameras(4, prefer_user=sharer_id)
            strip_h = 160 if cams else 0
            main_h = self.height - strip_h

            fitted = _fit_into(share_img, self.width, main_h)
            px = (self.width - fitted.width) // 2
            py = (main_h - fitted.height) // 2
            canvas.paste(fitted, (px, py))

            _draw_badge(
                draw,
                12,
                10,
                f"Screen: {self._name_for(sharer_id)}",
                self._font_share,
                bg=SHARE_BADGE_BG,
                max_width=self.width - 24,
            )

            if cams:
                cols = len(cams)
                tile_w = self.width // cols
                for idx, (uid, cam_img) in enumerate(cams):
                    x0 = idx * tile_w
                    x1 = self.width if idx == cols - 1 else (idx + 1) * tile_w
                    self._draw_tile(
                        canvas,
                        draw,
                        (x0, main_h, x1, self.height),
                        uid,
                        cam_img,
                        font=self._font_strip,
                        compact=True,
                    )
            return canvas

        cams = self._ordered_cameras(self.max_cameras)
        if not cams:
            return None
        n = len(cams)
        if n == 1:
            cols, rows = 1, 1
        elif n == 2:
            cols, rows = 2, 1
        elif n <= 4:
            cols, rows = 2, 2
        else:
            cols, rows = 3, math.ceil(n / 3)

        tile_w = self.width // cols
        tile_h = self.height // rows
        for idx, (uid, cam_img) in enumerate(cams):
            r, c = divmod(idx, cols)
            x0 = c * tile_w
            y0 = r * tile_h
            x1 = self.width if c == cols - 1 else (c + 1) * tile_w
            y1 = self.height if r == rows - 1 else (r + 1) * tile_h
            self._draw_tile(
                canvas,
                draw,
                (x0, y0, x1, y1),
                uid,
                cam_img,
                font=self._font_tile,
                compact=False,
            )
        return canvas

    def snapshot_jpeg(self, *, quality: int = 80) -> bytes | None:
        """Encode the current composite frame as JPEG for visual delegation intent extraction."""
        img = self.render()
        if img is None:
            return None
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()


class CanvasVideoTrack(MediaStreamTrack):
    """Paced low-fps WebRTC video track backed by VideoCanvas."""

    kind = "video"

    def __init__(self, canvas: VideoCanvas, *, fps: float = 1.5) -> None:
        super().__init__()
        self._canvas = canvas
        self._fps = max(0.5, min(fps, 5.0))
        self._interval = 1.0 / self._fps
        self._pts = 0
        self._pts_step = int(round(VIDEO_CLOCK_RATE * self._interval))
        self._next_tick: float | None = None
        self._blank = Image.new("RGB", (canvas.width, canvas.height), BG_COLOR)

    async def recv(self) -> av.VideoFrame:
        if self.readyState != "live":
            raise MediaStreamError
        loop = asyncio.get_running_loop()
        if self._next_tick is None:
            self._next_tick = loop.time()
        else:
            self._next_tick += self._interval
            delay = self._next_tick - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            elif delay < -self._interval:
                self._next_tick = loop.time()

        img = self._canvas.render() or self._blank
        frame = av.VideoFrame.from_image(img).reformat(format="yuv420p")
        frame.pts = self._pts
        frame.time_base = Fraction(1, VIDEO_CLOCK_RATE)
        self._pts += self._pts_step
        return frame
