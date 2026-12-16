"""Retro GBA pixel-art Shiba Inu (Doge) coworker desk renderer for Zoom virtual camera.

Renders a crisp 160x90 pixel-art scene upscaled 4x to 640x360 I420 YUV with zero external
dependencies. Mouth openness tracks GPT-Live output PCM RMS; delegation state triggers
frantic keyboard typing with flying pixel sparks and updates the GBA bottom status bar.
"""

from __future__ import annotations

import array
import math
import struct
import time
import zlib

GRID_W = 160
GRID_H = 90
SCALE = 4
OUT_W = GRID_W * SCALE  # 640
OUT_H = GRID_H * SCALE  # 360

# Retro GBA palette: index -> (R, G, B)
PALETTE: list[tuple[int, int, int]] = [
    (22, 26, 48),  # 0:  bg wall dark indigo
    (34, 40, 70),  # 1:  bg wall mid indigo
    (48, 56, 94),  # 2:  bg wall highlight / trim
    (16, 20, 38),  # 3:  night sky
    (255, 240, 170),  # 4:  moon / star / spark yellow
    (24, 18, 22),  # 5:  pixel outline (near-black)
    (226, 152, 62),  # 6:  shiba fur main (warm orange-gold)
    (184, 110, 38),  # 7:  shiba fur shadow
    (246, 194, 112),  # 8:  shiba fur highlight
    (252, 240, 214),  # 9:  shiba cream cheeks / muzzle / chest
    (232, 212, 178),  # 10: shiba cream shadow
    (255, 255, 255),  # 11: pure white (sclera / shine / border)
    (236, 102, 120),  # 12: tongue / blush pink
    (168, 54, 72),  # 13: dark mouth interior
    (46, 196, 176),  # 14: headphones teal main
    (26, 122, 116),  # 15: headphones teal shadow
    (138, 242, 226),  # 16: headphones highlight / screen glow
    (138, 86, 54),  # 17: desk wood top
    (98, 58, 36),  # 18: desk wood front / shadow
    (74, 82, 108),  # 19: laptop / keyboard body gray
    (116, 126, 156),  # 20: laptop / keyboard light gray
    (42, 48, 68),  # 21: laptop screen dark / keyboard recess
    (78, 224, 122),  # 22: matrix green / active LED / VU green
    (255, 146, 48),  # 23: spark orange / warning / VU mid
    (242, 72, 92),  # 24: red LED / VU peak / hoodie accent
    (242, 220, 118),  # 25: sticky note yellow
    (194, 144, 96),  # 26: corkboard / milk tea liquid
    (82, 156, 88),  # 27: cactus green
    (52, 108, 60),  # 28: cactus dark green
    (18, 22, 44),  # 29: GBA status bar fill
    (108, 126, 174),  # 30: GBA status bar inner border
    (66, 98, 168),  # 31: hoodie / shirt cobalt blue
]


def _rgb_to_yuv_full(r: int, g: int, b: int) -> tuple[int, int, int]:
    """Full-range BT.601 RGB -> (Y, U, V) matching Zoom FrameDataFormat_I420_FULL."""
    y = max(0, min(255, round(0.299 * r + 0.587 * g + 0.114 * b)))
    u = max(0, min(255, round(-0.168736 * r - 0.331264 * g + 0.5 * b + 128)))
    v = max(0, min(255, round(0.5 * r - 0.418688 * g - 0.081312 * b + 128)))
    return y, u, v


_YUV_PALETTE = [_rgb_to_yuv_full(*rgb) for rgb in PALETTE]
_Y4 = [bytes([y]) * SCALE for y, _, _ in _YUV_PALETTE]
_U2 = [bytes([u]) * (SCALE // 2) for _, u, _ in _YUV_PALETTE]
_V2 = [bytes([v]) * (SCALE // 2) for _, _, v in _YUV_PALETTE]

# Crisp 3x5 bitmap font for the GBA status bar (rows of 3 bits).
_FONT_3X5: dict[str, tuple[str, ...]] = {
    "A": (".#.", "#.#", "###", "#.#", "#.#"),
    "B": ("##.", "#.#", "##.", "#.#", "##."),
    "C": (".##", "#..", "#..", "#..", ".##"),
    "D": ("##.", "#.#", "#.#", "#.#", "##."),
    "E": ("###", "#..", "##.", "#..", "###"),
    "F": ("###", "#..", "##.", "#..", "#.."),
    "G": (".##", "#..", "#.#", "#.#", ".##"),
    "H": ("#.#", "#.#", "###", "#.#", "#.#"),
    "I": ("###", ".#.", ".#.", ".#.", "###"),
    "J": ("..#", "..#", "..#", "#.#", ".#."),
    "K": ("#.#", "#.#", "##.", "#.#", "#.#"),
    "L": ("#..", "#..", "#..", "#..", "###"),
    "M": ("#.#", "###", "###", "#.#", "#.#"),
    "N": ("###", "#.#", "#.#", "#.#", "#.#"),
    "O": (".#.", "#.#", "#.#", "#.#", ".#."),
    "P": ("##.", "#.#", "##.", "#..", "#.."),
    "Q": (".#.", "#.#", "#.#", ".##", "..#"),
    "R": ("##.", "#.#", "##.", "#.#", "#.#"),
    "S": (".##", "#..", ".#.", "..#", "##."),
    "T": ("###", ".#.", ".#.", ".#.", ".#."),
    "U": ("#.#", "#.#", "#.#", "#.#", "###"),
    "V": ("#.#", "#.#", "#.#", "#.#", ".#."),
    "W": ("#.#", "#.#", "###", "###", "#.#"),
    "X": ("#.#", "#.#", ".#.", "#.#", "#.#"),
    "Y": ("#.#", "#.#", ".#.", ".#.", ".#."),
    "Z": ("###", "..#", ".#.", "#..", "###"),
    "0": ("###", "#.#", "#.#", "#.#", "###"),
    "1": (".#.", "##.", ".#.", ".#.", "###"),
    "2": ("##.", "..#", ".#.", "#..", "###"),
    "3": ("##.", "..#", ".#.", "..#", "##."),
    "4": ("#.#", "#.#", "###", "..#", "..#"),
    "5": ("###", "#..", "##.", "..#", "##."),
    "6": (".##", "#..", "###", "#.#", "###"),
    "7": ("###", "..#", ".#.", ".#.", ".#."),
    "8": ("###", "#.#", "###", "#.#", "###"),
    "9": ("###", "#.#", "###", "..#", "##."),
    ":": ("...", ".#.", "...", ".#.", "..."),
    ".": ("...", "...", "...", "...", ".#."),
    "!": (".#.", ".#.", ".#.", "...", ".#."),
    "-": ("...", "...", "###", "...", "..."),
    "[": (".##", ".#.", ".#.", ".#.", ".##"),
    "]": ("##.", ".#.", ".#.", ".#.", "##."),
    " ": ("...", "...", "...", "...", "..."),
}


class PixelCanvas:
    """Tiny 160x90 indexed-color canvas with integer 4x I420 export."""

    __slots__ = ("w", "h", "buf")

    def __init__(self, w: int = GRID_W, h: int = GRID_H, fill: int = 0) -> None:
        self.w = w
        self.h = h
        self.buf = bytearray([fill]) * (w * h)

    def px(self, x: int, y: int, c: int) -> None:
        if 0 <= x < self.w and 0 <= y < self.h:
            self.buf[y * self.w + x] = c

    def rect(self, x: int, y: int, w: int, h: int, c: int) -> None:
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(self.w, x + w)
        y1 = min(self.h, y + h)
        if x0 >= x1 or y0 >= y1:
            return
        span = bytes([c]) * (x1 - x0)
        for row in range(y0, y1):
            base = row * self.w
            self.buf[base + x0 : base + x1] = span

    def frame_rect(self, x: int, y: int, w: int, h: int, c: int) -> None:
        self.rect(x, y, w, 1, c)
        self.rect(x, y + h - 1, w, 1, c)
        self.rect(x, y, 1, h, c)
        self.rect(x + w - 1, y, 1, h, c)

    def ellipse(self, cx: int, cy: int, rx: int, ry: int, c: int) -> None:
        if rx <= 0 or ry <= 0:
            return
        rx2 = rx * rx
        ry2 = ry * ry
        for dy in range(-ry, ry + 1):
            y = cy + dy
            if not (0 <= y < self.h):
                continue
            rem = 1.0 - (dy * dy) / ry2
            if rem < 0:
                continue
            span = int(math.sqrt(rem * rx2))
            x0 = max(0, cx - span)
            x1 = min(self.w, cx + span + 1)
            base = y * self.w
            self.buf[base + x0 : base + x1] = bytes([c]) * (x1 - x0)

    def text(self, x: int, y: int, s: str, c: int) -> None:
        cx = x
        for ch in s.upper():
            glyph = _FONT_3X5.get(ch, _FONT_3X5[" "])
            for ry, row in enumerate(glyph):
                for rx, bit in enumerate(row):
                    if bit == "#":
                        self.px(cx + rx, y + ry, c)
            cx += 4

    def to_i420(self) -> bytes:
        """Upscale 4x to 640x360 I420 YUV."""
        w = self.w
        buf = self.buf
        y_rows: list[bytes] = []
        u_rows: list[bytes] = []
        v_rows: list[bytes] = []
        y4 = _Y4
        u2 = _U2
        v2 = _V2
        for row_idx in range(self.h):
            row = buf[row_idx * w : (row_idx + 1) * w]
            y_line = b"".join(y4[c] for c in row)
            u_line = b"".join(u2[c] for c in row)
            v_line = b"".join(v2[c] for c in row)
            y_rows.extend((y_line, y_line, y_line, y_line))
            u_rows.extend((u_line, u_line))
            v_rows.extend((v_line, v_line))
        return b"".join(y_rows) + b"".join(u_rows) + b"".join(v_rows)

    def to_png(self) -> bytes:
        """Export a 4x crisp RGB PNG (useful for tests & visual verification)."""
        w_out = self.w * SCALE
        h_out = self.h * SCALE
        raw_rows: list[bytes] = []
        rgb_lut = [bytes(rgb) * SCALE for rgb in PALETTE]
        for row_idx in range(self.h):
            row = self.buf[row_idx * self.w : (row_idx + 1) * self.w]
            line = b"\x00" + b"".join(rgb_lut[c] for c in row)
            raw_rows.extend((line, line, line, line))

        def chunk(tag: bytes, data: bytes) -> bytes:
            return (
                struct.pack(">I", len(data))
                + tag
                + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
            )

        ihdr = struct.pack(">IIBBBBB", w_out, h_out, 8, 2, 0, 0, 0)
        return (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(b"".join(raw_rows), 6))
            + chunk(b"IEND", b"")
        )


def pcm16_level(pcm: bytes) -> float:
    """Return normalized [0.0, 1.0] speech loudness from 16-bit signed LE PCM."""
    n = len(pcm) // 2
    if n == 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm[: n * 2])
    # Subsample stride 4 for speed; RMS over speech is plenty smooth.
    acc = 0.0
    count = 0
    for s in samples[::4]:
        acc += s * s
        count += 1
    rms = math.sqrt(acc / max(count, 1))
    # Typical GPT-Live speech RMS is ~1500-9000; map softly to [0, 1].
    return max(0.0, min(1.0, (rms - 250.0) / 5500.0))


class DogeDeskAvatar:
    """Stateful GBA pixel-art Doge coworker desk animator."""

    def __init__(self) -> None:
        self._mouth_level = 0.0
        self._last_audio_at = 0.0
        self._working_tasks: int = 0
        self._working_label: str = ""
        self._chat_flash_until = 0.0
        self._tick = 0

    def feed_audio(self, pcm: bytes, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        lvl = pcm16_level(pcm)
        # Fast attack, smooth decay for snappy lip-sync.
        if lvl > self._mouth_level:
            self._mouth_level = 0.7 * lvl + 0.3 * self._mouth_level
        else:
            self._mouth_level = 0.35 * lvl + 0.65 * self._mouth_level
        if lvl > 0.05:
            self._last_audio_at = t

    def set_working(self, active_count: int, label: str = "") -> None:
        self._working_tasks = max(0, active_count)
        self._working_label = label

    def flash_chat_sent(self, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        self._chat_flash_until = t + 3.0

    def render_canvas(self, now: float | None = None) -> PixelCanvas:
        t = time.monotonic() if now is None else now
        self._tick += 1
        tick = self._tick

        # Decay mouth when no recent speech audio.
        if t - self._last_audio_at > 0.18:
            self._mouth_level *= 0.5
            if self._mouth_level < 0.04:
                self._mouth_level = 0.0

        speaking = self._mouth_level >= 0.08
        working = self._working_tasks > 0
        chat_flash = t < self._chat_flash_until

        c = PixelCanvas(GRID_W, GRID_H, fill=0)
        self._draw_room(c, tick)
        self._draw_doge(c, tick, speaking=speaking, working=working, chat_flash=chat_flash)
        self._draw_desk(c, tick, speaking=speaking, working=working)
        self._draw_status_bar(c, tick, speaking=speaking, working=working, chat_flash=chat_flash)
        return c

    def render_i420(self, now: float | None = None) -> bytes:
        return self.render_canvas(now=now).to_i420()

    def _draw_room(self, c: PixelCanvas, tick: int) -> None:
        # Subtle GBA wall stripes
        c.rect(0, 0, GRID_W, 56, 0)
        for y in range(0, 56, 8):
            c.rect(0, y, GRID_W, 1, 1)
        # Wainscoting trim
        c.rect(0, 50, GRID_W, 6, 1)
        c.rect(0, 50, GRID_W, 1, 2)

        # Left night window with moon & twinkling stars
        c.rect(8, 7, 34, 30, 5)
        c.rect(9, 8, 32, 28, 3)
        # City skyline silhouette inside window
        c.rect(10, 26, 6, 10, 1)
        c.rect(17, 22, 7, 14, 1)
        c.rect(25, 28, 5, 8, 1)
        c.rect(31, 24, 9, 12, 1)
        # Lit city windows
        c.px(12, 28, 4)
        c.px(19, 25, 4)
        c.px(21, 29, 4)
        c.px(34, 27, 4)
        c.px(37, 30, 16)
        # Crescent moon
        c.ellipse(16, 14, 3, 3, 4)
        c.ellipse(18, 13, 3, 3, 3)
        # Twinkling stars
        if (tick // 8) % 2 == 0:
            c.px(27, 12, 4)
            c.px(35, 16, 11)
        else:
            c.px(31, 11, 11)
            c.px(24, 17, 4)
        # Window panes
        c.rect(24, 8, 2, 28, 2)
        c.rect(9, 21, 32, 2, 2)
        c.frame_rect(8, 7, 34, 30, 2)

        # Right corkboard with colorful pixel sticky notes
        c.rect(118, 8, 34, 26, 5)
        c.rect(119, 9, 32, 24, 26)
        c.frame_rect(118, 8, 34, 26, 18)
        # Sticky notes
        c.rect(122, 12, 9, 9, 25)
        c.rect(123, 14, 6, 1, 18)
        c.rect(123, 16, 5, 1, 18)
        c.px(126, 12, 24)  # red pin

        c.rect(134, 13, 11, 8, 16)
        c.rect(135, 15, 8, 1, 15)
        c.rect(135, 17, 6, 1, 15)
        c.px(139, 13, 24)

        c.rect(126, 22, 10, 8, 12)
        c.rect(127, 24, 7, 1, 13)
        c.px(131, 22, 4)

        # Tiny potted pixel cactus on shelf (left of boba cup)
        c.rect(112, 44, 16, 2, 18)
        c.rect(117, 39, 6, 5, 23)
        c.rect(116, 38, 8, 2, 17)
        c.rect(118, 33, 4, 6, 27)
        c.rect(116, 35, 2, 2, 27)
        c.rect(122, 34, 2, 3, 27)
        c.px(119, 34, 28)
        c.px(120, 36, 28)

    def _draw_doge(
        self,
        c: PixelCanvas,
        tick: int,
        *,
        speaking: bool,
        working: bool,
        chat_flash: bool,
    ) -> None:
        # Subtle breathing / typing bounce
        if working:
            bob = 1 if (tick // 2) % 2 == 0 else 0
        elif speaking:
            bob = -1 if self._mouth_level > 0.45 else 0
        else:
            bob = 1 if (tick // 18) % 2 == 0 else 0

        cx = 80
        cy = 34 + bob

        # Hoodie / torso
        c.ellipse(cx, cy + 22, 22, 14, 5)
        c.ellipse(cx, cy + 22, 20, 12, 31)
        # Cream Shiba chest fluff peeking out
        c.ellipse(cx, cy + 16, 8, 6, 9)
        # Hoodie collar & drawstrings
        c.rect(cx - 7, cy + 16, 2, 7, 11)
        c.rect(cx + 5, cy + 16, 2, 7, 11)

        # Headphone band over top of head
        for dx in range(-21, 22):
            arch = int(-18 + (dx * dx) * 0.032)
            c.rect(cx + dx, cy + arch - 2, 1, 4, 5)
            c.rect(cx + dx, cy + arch - 1, 1, 2, 14)
        c.rect(cx - 8, cy - 19, 16, 1, 16)

        # Pointy Shiba ears (left & right)
        for side in (-1, 1):
            ex = cx + side * 14
            ey = cy - 17
            for row in range(11):
                half = 1 + row // 2
                ox = ex - side * (row // 4)
                c.rect(ox - half - 1, ey + row, half * 2 + 3, 1, 5)
                c.rect(ox - half, ey + row, half * 2 + 1, 1, 6)
                if row >= 3 and half >= 2:
                    c.rect(ox - half + 1, ey + row, half * 2 - 1, 1, 9)

        # Main Doge head (classic round-cheeked Shiba silhouette)
        c.ellipse(cx, cy, 20, 16, 5)
        c.ellipse(cx, cy, 19, 15, 6)
        # Forehead fur highlight
        c.ellipse(cx, cy - 6, 12, 6, 8)
        # Cream lower cheeks & muzzle (classic Doge U-shape cream fur)
        c.ellipse(cx, cy + 5, 16, 9, 9)
        c.ellipse(cx - 9, cy + 4, 7, 6, 9)
        c.ellipse(cx + 9, cy + 4, 7, 6, 9)
        # Subtle chin shadow
        c.ellipse(cx, cy + 12, 10, 2, 10)
        # Iconic Doge eyebrow dots (cream ovals above eyes)
        c.rect(cx - 10, cy - 7, 4, 2, 9)
        c.rect(cx + 6, cy - 7, 4, 2, 9)

        # Chunky retro teal headphone earcups
        for side in (-1, 1):
            hx = cx + side * 19 - (3 if side < 0 else 2)
            c.rect(hx - 1, cy - 6, 7, 13, 5)
            c.rect(hx, cy - 5, 5, 11, 14)
            c.rect(hx + (3 if side > 0 else 1), cy - 4, 1, 9, 15)
            c.px(hx + 2, cy - 3, 16)
        # Active green LED on right earcup + mic boom on left
        c.px(cx + 19, cy + 3, 22 if (speaking or working) else 4)
        c.rect(cx - 19, cy + 5, 9, 2, 5)
        c.rect(cx - 11, cy + 5, 3, 2, 20)

        # Eyes — iconic Doge side-eye / blink / focused typing / happy flash!
        blink = (tick % 67) in (65, 66) and not speaking and not working
        glance = 1 if (tick // 45) % 3 == 0 else (-1 if (tick // 45) % 3 == 2 else 0)
        if chat_flash:
            # Happy ^ ^ Doge grin
            for side in (-1, 1):
                ex = cx + side * 8
                c.px(ex - 2, cy - 1, 5)
                c.px(ex - 1, cy - 2, 5)
                c.px(ex, cy - 3, 5)
                c.px(ex + 1, cy - 2, 5)
                c.px(ex + 2, cy - 1, 5)
        elif blink:
            c.rect(cx - 11, cy - 2, 6, 1, 5)
            c.rect(cx + 5, cy - 2, 6, 1, 5)
        elif working:
            # Focused narrowed typing eyes + anime sweat drop!
            for side in (-1, 1):
                ex = cx + side * 8
                c.rect(ex - 3, cy - 3, 6, 3, 11)
                c.rect(ex - 3, cy - 4, 6, 2, 6)  # lowered brow
                c.rect(ex - 3, cy - 3, 6, 1, 5)
                c.rect(ex - 1, cy - 2, 2, 2, 5)
            # Sweat drop on temple
            drop_y = cy - 10 + (tick // 3) % 3
            c.px(cx + 14, drop_y, 16)
            c.rect(cx + 13, drop_y + 1, 3, 2, 16)
        else:
            # Classic Doge side-eye!
            for side in (-1, 1):
                ex = cx + side * 8
                c.rect(ex - 3, cy - 4, 6, 4, 11)
                c.frame_rect(ex - 3, cy - 4, 6, 4, 5)
                px = ex - 1 + glance
                c.rect(px, cy - 3, 3, 3, 5)
                c.px(px + 1, cy - 3, 11)  # crisp specular glint

        # Cute rosy blush when speaking or happy
        if speaking or chat_flash:
            c.rect(cx - 14, cy + 2, 3, 2, 12)
            c.rect(cx + 11, cy + 2, 3, 2, 12)

        # Shiba snout & dark nose
        c.rect(cx - 2, cy + 1, 5, 3, 5)
        c.px(cx - 1, cy + 1, 20)  # nose shine

        # Mouth — 3-stage lip-sync driven by GPT-Live PCM RMS!
        if self._mouth_level >= 0.42:
            # Wide open talking mouth with pink tongue
            c.rect(cx - 5, cy + 5, 11, 6, 5)
            c.rect(cx - 4, cy + 6, 9, 4, 13)
            c.rect(cx - 3, cy + 8, 7, 2, 12)
        elif self._mouth_level >= 0.12:
            # Half-open talking mouth
            c.rect(cx - 4, cy + 5, 9, 4, 5)
            c.rect(cx - 3, cy + 6, 7, 2, 13)
            c.rect(cx - 2, cy + 7, 5, 1, 12)
        else:
            # Classic smug Doge 'w' smirk
            c.px(cx, cy + 4, 5)
            c.px(cx - 1, cy + 5, 5)
            c.px(cx + 1, cy + 5, 5)
            c.rect(cx - 4, cy + 6, 3, 1, 5)
            c.rect(cx + 2, cy + 6, 3, 1, 5)
            c.px(cx - 5, cy + 5, 5)
            c.px(cx + 5, cy + 5, 5)

    def _draw_desk(
        self,
        c: PixelCanvas,
        tick: int,
        *,
        speaking: bool,
        working: bool,
    ) -> None:
        # Warm wooden desk slab
        c.rect(0, 56, GRID_W, 20, 17)
        c.rect(0, 56, GRID_W, 1, 5)
        c.rect(0, 57, GRID_W, 1, 8)
        c.rect(0, 72, GRID_W, 4, 18)

        # Left-side retro monitor / laptop showing live code or waveform
        c.rect(8, 36, 36, 23, 5)
        c.rect(9, 37, 34, 21, 19)
        c.rect(11, 39, 30, 17, 21)
        # Monitor stand
        c.rect(22, 59, 8, 3, 19)
        c.rect(18, 61, 16, 2, 20)
        if working:
            # Fast-scrolling green code lines
            offset = tick % 6
            for row in range(0, 14, 3):
                y = 40 + ((row + offset) % 14)
                length = 10 + ((row * 7 + tick) % 15)
                c.rect(13, y, min(length, 25), 1, 22)
        elif speaking:
            # Live pixel equalizer bars synced to mouth level
            for i in range(7):
                phase = math.sin(tick * 0.6 + i * 0.9) * 0.35 + 0.65
                bh = max(2, min(13, int(self._mouth_level * 14 * phase)))
                col = 22 if bh < 8 else (23 if bh < 11 else 24)
                c.rect(13 + i * 4, 54 - bh, 3, bh, col)
        else:
            # Idle blinking cursor
            c.rect(13, 42, 8, 1, 16)
            c.rect(13, 45, 14, 1, 30)
            if (tick // 8) % 2 == 0:
                c.rect(13, 48, 3, 4, 22)

        # Mechanical keyboard in front of Doge
        c.rect(53, 59, 54, 11, 5)
        c.rect(54, 60, 52, 9, 19)
        c.rect(56, 61, 48, 7, 21)
        # Keycaps
        for row in range(2):
            for col in range(11):
                kx = 57 + col * 4
                ky = 62 + row * 3
                lit = working and ((col + row + tick) % 4 == 0)
                c.rect(kx, ky, 3, 2, 16 if lit else 20)

        # Doge paws resting or frantically smashing keyboard!
        if working:
            left_y = 55 if (tick % 2 == 0) else 59
            right_y = 59 if (tick % 2 == 0) else 55
            # Left & right Shiba paws
            c.ellipse(66, left_y, 6, 4, 5)
            c.ellipse(66, left_y, 5, 3, 6)
            c.ellipse(66, left_y + 1, 3, 2, 9)
            c.ellipse(94, right_y, 6, 4, 5)
            c.ellipse(94, right_y, 5, 3, 6)
            c.ellipse(94, right_y + 1, 3, 2, 9)
            # Flying pixel sparks off the keyboard!
            spark_coords = [
                (58 + (tick * 3) % 9, 54 - (tick % 5)),
                (76 + (tick * 5) % 11, 52 - ((tick + 2) % 6)),
                (98 + (tick * 4) % 8, 53 - ((tick + 1) % 5)),
                (68 - (tick % 6), 51 - ((tick + 3) % 4)),
            ]
            for idx, (sx, sy) in enumerate(spark_coords):
                col = 4 if (idx + tick) % 2 == 0 else 23
                c.px(sx, sy, col)
                c.px(sx + 1, sy, col)
                c.px(sx, sy + 1, 11)
        else:
            # Relaxed paws resting by keyboard
            c.ellipse(64, 62, 6, 3, 5)
            c.ellipse(64, 62, 5, 2, 9)
            c.ellipse(96, 62, 6, 3, 5)
            c.ellipse(96, 62, 5, 2, 9)

        # Boba milk tea cup on right side of desk!
        c.rect(134, 46, 12, 17, 5)
        c.rect(135, 47, 10, 15, 11)
        c.rect(135, 50, 10, 12, 26)
        # Boba tapioca pearls at bottom
        for px in (136, 139, 142, 137, 141):
            c.px(px, 60, 5)
            c.px(px + 1, 59, 5)
        # Lid & chunky teal straw
        c.rect(133, 45, 14, 2, 16)
        c.rect(139, 39, 2, 7, 14)

    def _draw_status_bar(
        self,
        c: PixelCanvas,
        tick: int,
        *,
        speaking: bool,
        working: bool,
        chat_flash: bool,
    ) -> None:
        # Classic GBA dialogue / HUD bar at bottom 14 px (y=76..89)
        c.rect(0, 76, GRID_W, 14, 29)
        c.frame_rect(1, 77, GRID_W - 2, 12, 11)
        c.frame_rect(2, 78, GRID_W - 4, 10, 30)

        # Status dot + label
        if chat_flash:
            dot_col = 4
            label = "DROPPED IN CHAT!"
            text_col = 4
        elif working:
            dot_col = 23 if (tick // 3) % 2 == 0 else 4
            label = f"WORKING {self._working_label}"[:18].strip()
            text_col = 23
        elif speaking:
            dot_col = 22
            label = "SPEAKING"
            text_col = 22
        else:
            dot_col = 22 if (tick // 12) % 2 == 0 else 14
            label = "LISTENING"
            text_col = 16

        c.rect(6, 81, 3, 4, dot_col)
        c.text(12, 81, "STEVIN", 11)
        c.text(40, 81, label, text_col)

        # Right-side mini GBA bar: animated progress bar when working, VU meter when speaking
        bar_x = 122
        c.frame_rect(bar_x, 80, 32, 6, 30)
        if working:
            pos = (tick * 2) % 22
            c.rect(bar_x + 2 + pos, 82, 8, 2, 23)
        elif speaking:
            bars = max(1, min(7, int(self._mouth_level * 8)))
            for i in range(bars):
                col = 22 if i < 4 else (23 if i < 6 else 24)
                c.rect(bar_x + 2 + i * 4, 82, 3, 2, col)
        else:
            c.rect(bar_x + 2, 82, 4, 2, 14)
