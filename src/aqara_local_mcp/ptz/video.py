"""One live picture over the camera P2P plane (CS2/PPPP), for cameras without RTSP.

The session, its discovery and the AUTH request are the ones PTZ already uses (ported from
Aqara LANLink). What is added here is the live stream on top of it, written in Python from
the protocol notes and the Swift client of nxm/aqara-doorbell (MIT), itself ported from
resonaura/aqara-g5pro-mqtt (MIT):

- after AUTH, ``0x101C`` on channel 3 and ``0x1002`` on channel 0 start the stream, ``0x1003``
  says it is ready, ``0x1018`` asks for a key frame, ``0x1004`` ends the session;
- video arrives on DRW channels 1, 4 and 5, every datagram is acknowledged;
- a frame is a 32-byte header (codec, flags, time, size, payload length) and a payload:
  nonce (8), NAL count (1), a table of (offset, length), then the NAL units;
- the frame key is HSalsa20 of the X25519 secret shared with the camera; in each NAL unit
  16 bytes at offsets 32, 192, 352... are XORed with the start of a ChaCha20 key stream.

Only the first key frame is kept, as Annex-B.

The answer to ``0x101C`` on channel 3 is the index of the recordings on the camera's SD card
(type ``0x101D``): 8 bytes per entry, start time (Unix seconds), length in seconds, a zero
byte and a kind (0 or 1). No other project documents it; the layout was read on a G3, where
most recordings appear once with each kind. It is sent even when the camera is switched off.
Playing a recording back is not known.

Tried on a G3: the session, the AUTH, the recording index and the "camera is asleep" answer.
The video frames themselves were not seen yet (that camera was switched off).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import struct
from dataclasses import dataclass

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms

from . import cs2, framing
from . import ioctl as lumi
from .commands import AUTH_IOTYPE, AUTH_REPLY_IOTYPE

_LOGGER = logging.getLogger(__name__)

SESSION_START = 0x1002
SESSION_READY = 0x1003
SESSION_STOP = 0x1004
KEYFRAME_REQ = 0x1018
SET_QUALITY = 0x100E
LOW_HEIGHT = 700            # a first picture under this height is the small stream: ask for the full one
UPGRADE_WAIT = 4.0
STREAM_START = 0x101C
RECORD_LIST = 0x101D
MAX_RECORD_LIST = 8 * 1024 * 1024

CODEC_H264 = 0x004E
CODEC_HEVC = 0x004F
_VIDEO_CODECS = (CODEC_H264, CODEC_HEVC, 0x0050)
_AUDIO_CODEC = 0x0088
VIDEO_CHANNELS = (1, 4, 5)
_DRW_TYPES = (0xD0, 0xD8, 0x82)
_DRW_ACK = 0xD1
_MARKER = 0xD1
MAX_FRAME = 2 * 1024 * 1024
MAX_BUFFER = 4 * 1024 * 1024


class VideoError(RuntimeError):
    """No picture could be read from the camera."""


@dataclass
class KeyFrame:
    codec: str          # "h264" or "hevc"
    width: int
    height: int
    annexb: bytes


# --------------------------------------------------------------------------- keys


def _rotl(value: int, count: int) -> int:
    return ((value << count) | (value >> (32 - count))) & 0xFFFFFFFF


def hsalsa20(shared: bytes) -> bytes:
    """HSalsa20 with a zero nonce: the 32-byte frame key from the X25519 shared secret."""
    if len(shared) != 32:
        raise ValueError("the shared secret must be 32 bytes")
    k = struct.unpack("<8I", shared)
    x = [0x61707865, k[0], k[1], k[2], k[3], 0x3320646E, 0, 0, 0, 0, 0x79622D32, k[4], k[5], k[6], k[7], 0x6B206574]

    def quarter(a: int, b: int, c: int, d: int) -> None:
        x[b] ^= _rotl((x[a] + x[d]) & 0xFFFFFFFF, 7)
        x[c] ^= _rotl((x[b] + x[a]) & 0xFFFFFFFF, 9)
        x[d] ^= _rotl((x[c] + x[b]) & 0xFFFFFFFF, 13)
        x[a] ^= _rotl((x[d] + x[c]) & 0xFFFFFFFF, 18)

    for _ in range(10):
        quarter(0, 4, 8, 12)
        quarter(5, 9, 13, 1)
        quarter(10, 14, 2, 6)
        quarter(15, 3, 7, 11)
        quarter(0, 1, 2, 3)
        quarter(5, 6, 7, 4)
        quarter(10, 11, 8, 9)
        quarter(15, 12, 13, 14)
    return struct.pack("<8I", x[0], x[5], x[10], x[15], x[6], x[7], x[8], x[9])


def frame_key(app_private, device_public_hex: str) -> bytes:
    try:
        public = X25519PublicKey.from_public_bytes(bytes.fromhex(device_public_hex))
    except ValueError as exc:
        raise VideoError("the cloud gave no usable camera key for the live stream") from exc
    return hsalsa20(app_private.exchange(public))


def _keystream16(key: bytes, nonce8: bytes) -> bytes:
    # Original ChaCha20 (64-bit counter, 64-bit nonce): counter 0 then the nonce.
    return Cipher(algorithms.ChaCha20(key, bytes(8) + nonce8), mode=None).encryptor().update(bytes(16))


def decrypt_video_payload(payload: bytes, key: bytes) -> bytes:
    """Undo the partial encryption of a video payload. Malformed payloads are returned as they are."""
    if len(payload) < 10:
        return payload
    count = payload[8]
    table_end = 9 + count * 8
    if count == 0 or table_end >= len(payload):
        return payload
    stream = _keystream16(key, payload[:8])
    out = bytearray(payload)
    tail_len = len(payload) - table_end
    for i in range(count):
        offset, length = struct.unpack_from("<II", payload, 9 + i * 8)
        pos = 32
        while pos + 16 <= length:
            start = offset + pos
            if start + 16 > tail_len:
                break
            for j in range(16):
                out[table_end + start + j] ^= stream[j]
            pos += 160
    return bytes(out)


# --------------------------------------------------------------------------- frames


def _has_start_code(data: bytes, offset: int) -> bool:
    return data[offset:offset + 3] == b"\x00\x00\x01" or data[offset:offset + 4] == b"\x00\x00\x00\x01"


def payload_to_annexb(payload: bytes) -> bytes:
    """NAL units of a decrypted payload, each behind a start code."""
    count = payload[8] if len(payload) >= 9 else 0
    table_end = 9 + count * 8
    start = b"\x00\x00\x00\x01"
    if table_end <= len(payload) and _has_start_code(payload, table_end):
        return payload[table_end:]
    if count == 0 or table_end >= len(payload):
        return payload if _has_start_code(payload, 0) else start + payload
    tail = payload[table_end:]
    out = bytearray()
    first = struct.unpack_from("<I", payload, 9)[0]
    if 0 < first < len(tail):
        out += (b"" if _has_start_code(tail, 0) else start) + tail[:first]
    for i in range(count):
        offset, length = struct.unpack_from("<II", payload, 9 + i * 8)
        if length == 0 or offset + length > len(tail):
            continue
        out += (b"" if _has_start_code(tail, offset) else start) + tail[offset:offset + length]
    return bytes(out)


def _is_key_frame(annexb: bytes, hevc: bool) -> bool:
    i, n = 0, len(annexb)
    while i + 4 < n:
        if annexb[i] == 0 and annexb[i + 1] == 0 and (annexb[i + 2] == 1 or (annexb[i + 2] == 0 and annexb[i + 3] == 1)):
            head = i + (3 if annexb[i + 2] == 1 else 4)
            if head < n:
                kind = (annexb[head] >> 1) & 0x3F if hevc else annexb[head] & 0x1F
                if (19 <= kind <= 21) if hevc else kind == 5:
                    return True
            i = head
        else:
            i += 1
    return False


def _header_kind(buf: bytes | bytearray, offset: int) -> str | None:
    if len(buf) - offset < 32:
        return None
    codec, flags = struct.unpack_from("<HH", buf, offset)
    length = struct.unpack_from("<I", buf, offset + 28)[0]
    if codec in _VIDEO_CODECS and 16 <= length <= MAX_FRAME:
        return "video"
    if codec == _AUDIO_CODEC and flags == 0x000E and 8 < length <= 4096:
        return "audio"
    return None


class Reassembler:
    """Puts the datagrams of the video channels back in order and cuts them into frames."""

    def __init__(self, key: bytes) -> None:
        self._key = key
        self._expected: dict[int, int] = {}
        self._waiting: dict[int, dict[int, bytes]] = {}
        self._buffers: dict[int, bytearray] = {}
        self.key_frame: KeyFrame | None = None
        self.lost = False

    def push(self, channel: int, seq: int, data: bytes) -> None:
        if not data or self.key_frame is not None:
            return
        expected = self._expected.setdefault(channel, seq)
        waiting = self._waiting.setdefault(channel, {})
        diff = (seq - expected) & 0xFFFF
        if diff >= 0x8000:          # already seen
            return
        if diff:
            waiting.setdefault(seq, data)
            if len(waiting) < 16 and diff < 64:
                return
            # Too much is missing: drop what was being built and start again from what we hold.
            self.lost = True
            self._buffers.pop(channel, None)
            expected = min(waiting, key=lambda s: (s - expected) & 0xFFFF)
            data = waiting.pop(expected)
        self._append(channel, data)
        expected = (expected + 1) & 0xFFFF
        while expected in waiting:
            self._append(channel, waiting.pop(expected))
            expected = (expected + 1) & 0xFFFF
        self._expected[channel] = expected

    def _append(self, channel: int, data: bytes) -> None:
        buf = self._buffers.setdefault(channel, bytearray())
        if len(buf) + len(data) > MAX_BUFFER:
            buf.clear()
            self.lost = True
        buf += data
        while len(buf) >= 32 and self.key_frame is None:
            kind = _header_kind(buf, 0)
            if kind is None:
                skip = next((i for i in range(1, len(buf) - 31) if _header_kind(buf, i)), len(buf) - 31)
                del buf[:skip]
                continue
            size = 32 + struct.unpack_from("<I", buf, 28)[0]
            if size > len(buf):
                return
            frame = bytes(buf[:size])
            del buf[:size]
            if kind == "video":
                self._video(frame)

    def _video(self, frame: bytes) -> None:
        codec, flags = struct.unpack_from("<HH", frame, 0)
        width, height = struct.unpack_from("<H", frame, 16)[0], struct.unpack_from("<H", frame, 20)[0]
        annexb = payload_to_annexb(decrypt_video_payload(frame[32:], self._key))
        hevc = codec == CODEC_HEVC
        if annexb and (flags & 1 or _is_key_frame(annexb, hevc)):
            self.key_frame = KeyFrame("hevc" if hevc else "h264", width, height, annexb)


# --------------------------------------------------------------------------- session


def lumi_frame(kind: int, ident: int, body: bytes = b"") -> bytes:
    return lumi.TAG + struct.pack("<III", kind, ident, len(body)) + body


def drw_packet(key: str, channel: int, seq: int, payload: bytes) -> bytes:
    body = bytes([_MARKER, channel & 0xFF]) + (seq & 0xFFFF).to_bytes(2, "big") + payload
    return cs2.encrypt(key, bytes([0xF1, 0xD0]) + len(body).to_bytes(2, "big") + body)


def ack_packet(key: str, channel: int, seq: int) -> bytes:
    return framing.build_control(key, _DRW_ACK, bytes([_MARKER, channel & 0xFF, 0, 1]) + (seq & 0xFFFF).to_bytes(2, "big"))


def parse_drw(key: str, wire: bytes) -> tuple[int, int, bytes] | None:
    """(channel, seq, data) of a data datagram, None for anything else."""
    try:
        inner = cs2.decrypt(key, wire)
    except (ValueError, AssertionError):
        return None
    if len(inner) < 8 or inner[0] != 0xF1 or inner[1] not in _DRW_TYPES or inner[4] != _MARKER:
        return None
    length = int.from_bytes(inner[2:4], "big")
    body = inner[4:4 + length]
    if len(body) < 4:
        return None
    return body[1], int.from_bytes(body[2:4], "big"), bytes(body[4:])


def _lumi_frames(data: bytes):
    offset = 0
    while offset + 16 <= len(data) and data[offset:offset + 4] == lumi.TAG:
        kind, _ident, length = struct.unpack_from("<III", data, offset + 4)
        if offset + 16 + length > len(data):
            return
        yield kind, data[offset + 16:offset + 16 + length]
        offset += 16 + length


def parse_record_list(blob: bytes) -> list[tuple[int, int, int]] | None:
    """(start, seconds, kind) of each SD card recording, or None while the list is incomplete."""
    if len(blob) < 16:
        return None
    _zero, kind, _ident, length = struct.unpack_from("<IIII", blob, 0)
    if kind != RECORD_LIST or length > MAX_RECORD_LIST:
        raise VideoError("the camera sent no recording index")
    if len(blob) < 16 + length:
        return None
    return [(start, seconds, flag) for start, seconds, _pad, flag in struct.iter_unpack("<IHBB", blob[16:16 + length - length % 8])]


async def grab_key_frame(session, creds, did: str, *, timeout: float = 12.0) -> KeyFrame:
    """Open the live stream on a connected session and return its first key frame.

    ``session`` is a :class:`PtzSession` that is connected but not authenticated yet; it is
    used up: the caller closes it afterwards.
    """
    return await _run(session, creds, did, timeout, want_records=False)


async def fetch_record_list(session, creds, did: str, *, timeout: float = 15.0) -> list[tuple[int, int, int]]:
    """The index of the recordings on the camera's SD card. Same rules as :func:`grab_key_frame`."""
    return await _run(session, creds, did, timeout, want_records=True)


async def _run(session, creds, did: str, timeout: float, *, want_records: bool):
    key = frame_key(creds.app_priv, creds.dev_pub_hex)
    records: dict[int, bytes] = {}
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    transport, peer, cipher = session._transport, session.peer, session.key  # noqa: SLF001
    seqs = {0: 0, 3: 0}
    ident = 1

    def send(kind: int, body: bytes = b"", channel: int = 0) -> None:
        nonlocal ident
        transport.sendto(drw_packet(cipher, channel, seqs[channel], lumi_frame(kind, ident, body)), peer)
        seqs[channel] += 1
        ident += 1

    auth = lumi.build(AUTH_IOTYPE, {"app_public_key": creds.app_pub_hex, "app_sign": creds.sign,
                                    "device_id": did, "timestamp": creds.time}, id=ident)[16:]
    send(AUTH_IOTYPE, auth)
    frames = Reassembler(key)
    state = "auth"
    last_request = 0.0
    small: KeyFrame | None = None
    try:
        while True:
            found = frames.key_frame
            if found is not None:
                if found.height >= LOW_HEIGHT:
                    return found
                # The stream opens on the small picture (640x360 on an E1). Ask once for the full one
                # and keep the small picture in case the camera does not switch.
                if small is None:
                    send(SET_QUALITY, b'{"channel":0}')
                    deadline = min(deadline, loop.time() + UPGRADE_WAIT)
                small = found
                frames = Reassembler(key)
                last_request = loop.time()
                send(KEYFRAME_REQ)
            remaining = deadline - loop.time()
            if remaining <= 0:
                if small is not None:
                    return small
                if want_records:
                    raise VideoError("the camera did not send its recording index (no SD card?)")
                raise VideoError({"auth": "the camera did not accept the session",
                                  "start": "the camera did not start its live stream",
                                  "video": "the camera sent no complete picture in time"}[state])
            try:
                wire, _addr = await asyncio.wait_for(session._proto.queue.get(), min(remaining, 1.5))  # noqa: SLF001
            except (asyncio.TimeoutError, TimeoutError):
                wire = None
            now = loop.time()
            if state == "video" and (frames.lost or now - last_request > 1.5):
                frames.lost = False
                last_request = now
                send(KEYFRAME_REQ)
            if wire is None:
                continue
            parsed = parse_drw(cipher, wire)
            if parsed is None:
                continue
            channel, seq, data = parsed
            transport.sendto(ack_packet(cipher, channel, seq), peer)
            if channel == 0:
                for kind, body in _lumi_frames(data):
                    if kind == AUTH_REPLY_IOTYPE and state == "auth":
                        if b'"code":0' not in body.replace(b" ", b""):
                            raise VideoError("the camera refused the session")
                        state = "start"
                        send(STREAM_START, channel=3)
                        if not want_records:
                            send(SESSION_START)
                    elif kind == SESSION_READY and state == "start":
                        # The E1 answers with an empty body; the G3 with a JSON code.
                        if body.strip() and b'"code":0' not in body.replace(b" ", b""):
                            if b"sleep" in body:
                                raise VideoError("the camera is asleep (switched off in the app, or in privacy mode): "
                                                 "it gives no live picture until it is switched on")
                            raise VideoError("the camera refused to start its live stream")
                        state = "video"
                        last_request = now
                        send(KEYFRAME_REQ)
            elif channel == 3 and want_records and state != "auth":
                records.setdefault(seq, data)
                ordered = []
                for i in range(len(records)):
                    if i not in records:
                        break
                    ordered.append(records[i])
                parsed_list = parse_record_list(b"".join(ordered))
                if parsed_list is not None:
                    return parsed_list
            elif channel in VIDEO_CHANNELS and not want_records:
                if state != "auth":
                    state = "video"
                frames.push(channel, seq, data)
    finally:
        if state != "auth" and not want_records:
            with contextlib.suppress(Exception):
                send(SESSION_STOP)
