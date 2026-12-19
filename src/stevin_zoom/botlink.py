"""Wire protocol between the C++ Zoom bot and this process, over one Unix socket.

Frame: 1 byte kind, 4 bytes big-endian payload length, payload.
  b"J"  UTF-8 JSON event (bot -> sidecar) or command (sidecar -> bot)
  b"A"  4 bytes big-endian Zoom user id, then PCM16 little-endian mono 32 kHz (bot -> sidecar)
  b"V"  4 bytes BE Zoom user id, 1 byte kind (0=cam, 1=share), then JPEG (bot -> sidecar)
  b"O"  PCM16 little-endian mono 16 kHz outgoing virtual-mic audio (sidecar -> bot)
"""

import asyncio
import json
import struct

HEADER = struct.Struct(">cI")
MAX_PAYLOAD = 1 << 20


async def read_frame(reader: asyncio.StreamReader) -> tuple[bytes, bytes] | None:
    try:
        kind, length = HEADER.unpack(await reader.readexactly(HEADER.size))
        if length > MAX_PAYLOAD:
            raise ValueError(f"frame of {length} bytes exceeds the protocol limit")
        return kind, await reader.readexactly(length)
    except asyncio.IncompleteReadError:
        return None


def encode_command(command: dict) -> bytes:
    payload = json.dumps(command, ensure_ascii=False).encode()
    return HEADER.pack(b"J", len(payload)) + payload


def encode_audio_out(pcm: bytes) -> bytes:
    return HEADER.pack(b"O", len(pcm)) + pcm


def decode_audio(payload: bytes) -> tuple[int, bytes]:
    return struct.unpack(">I", payload[:4])[0], payload[4:]


def decode_video(payload: bytes) -> tuple[int, int, bytes]:
    user_id, stream_kind = struct.unpack(">IB", payload[:5])
    return user_id, stream_kind, payload[5:]
