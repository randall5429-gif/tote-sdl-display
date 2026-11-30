"""Small stdlib-only protocol shared with the portable capture-forwarder.

The local bus is NOT a tote connection. Only the existing REcom TCP session
is forwarded, byte for byte; its inbound frames are copied to this bus.
"""
from __future__ import annotations

import struct

MAGIC = b"TUP1"
HEADER = struct.Struct("!4s16sQdB")
MAX_FRAME = 65507 - HEADER.size


def pack_frame(session: str, sequence: int, stamp: float, frame: bytes, gap=False) -> bytes:
    if len(frame) > MAX_FRAME:
        raise ValueError("Frame exceeds local UDP limit")
    return HEADER.pack(MAGIC, bytes.fromhex(session), sequence, stamp, int(gap)) + frame


def unpack_frame(packet: bytes):
    if len(packet) < HEADER.size + 10:
        raise ValueError("Short upstream packet")
    magic, session, sequence, stamp, flags = HEADER.unpack_from(packet)
    frame = packet[HEADER.size:]
    if magic != MAGIC or flags not in (0, 1) or int.from_bytes(frame[:2], "little") != len(frame):
        raise ValueError("Invalid upstream packet")
    return session.hex(), sequence, stamp, frame, bool(flags)


class FrameStream:
    """Length-framed TCP reassembly, bounded to one 64-KiB partial frame.

The supplied capture consistently uses a CR/S header signature at offsets
7/8. After a capture/queue gap, seek that signature rather than treating a
random byte boundary as a new frame. The receiver is told to discard partial
drawing pages whenever recovery was needed.
"""
    def __init__(self):
        self.buffer = bytearray()
        self.offset = None
        self.gaps = 0
        self.discarded = 0

    def feed(self, raw: bytes, offset: int) -> list[bytes]:
        if self.offset is not None and offset != self.offset:
            self.buffer.clear()
            self.gaps += 1
        elif self.offset is None and offset:
            self.gaps += 1
        self.offset = offset + len(raw)
        self.buffer.extend(raw)
        frames = []
        at = 0
        while len(self.buffer) - at >= 10:
            size = int.from_bytes(self.buffer[at:at + 2], "little")
            if size < 10 or self.buffer[at + 7:at + 9] != b"\rS":
                at += 1
                self.discarded += 1
                continue
            if len(self.buffer) - at < size:
                break
            frames.append(bytes(self.buffer[at:at + size]))
            at += size
        if at:
            del self.buffer[:at]
        return frames


def drawing_datagram(frame: bytes) -> bytes | None:
    """Extract a VGS drawing segment, not the TCP transport's trailing bytes.

In the October captures a 255-byte frame carries a 242-byte segment: ten
header bytes and three non-drawing trailing bytes must be excluded. Including
those bytes fabricates runners/prices at segment boundaries.
"""
    if len(frame) < 14 or frame[2:4] != b"\x20\x07":
        return None
    gdi, body = frame[4], frame[10:-3]
    if gdi not in (1, 2, 3) or not 1 <= len(body) <= 242 or not 65 <= body[0] <= 90:
        raise ValueError("Invalid upstream drawing segment")
    return struct.pack(">II", gdi, len(body)) + body
