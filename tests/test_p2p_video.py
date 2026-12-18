"""Offline tests: the live picture over the camera P2P plane (ptz/video.py)."""

import asyncio
import io
import json
import struct
from fractions import Fraction

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from aqara_local_mcp import media
from aqara_local_mcp.ptz import cs2, video
from aqara_local_mcp.ptz import ioctl as lumi
from aqara_local_mcp.ptz.bootstrap import Creds

CIPHER = "aqaraus19kn"
KEY = bytes(range(32))


def test_hsalsa20_matches_the_nacl_vector():
    shared = bytes.fromhex("4a5d9d5ba4ce2de1728e3bf480350f25e07e21c947d19e3376f09b3c1e161742")
    assert video.hsalsa20(shared).hex() == "1b27556473e985d462cd51197a9a46c76009549eac6474f206c4ee0844f68389"
    with pytest.raises(ValueError):
        video.hsalsa20(b"short")


def test_frame_key_is_the_same_on_both_sides():
    app, cam = X25519PrivateKey.generate(), X25519PrivateKey.generate()
    pub = lambda k: k.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()  # noqa: E731
    assert video.frame_key(app, pub(cam)) == video.frame_key(cam, pub(app))
    with pytest.raises(video.VideoError):
        video.frame_key(app, "")


def _payload(nals: list[bytes], nonce: bytes = b"\x01\x02\x03\x04\x05\x06\x07\x08") -> bytes:
    table, tail = b"", b""
    for nal in nals:
        table += struct.pack("<II", len(tail), len(nal))
        tail += nal
    return nonce + bytes([len(nals)]) + table + tail


def _frame(payload: bytes, codec: int = video.CODEC_H264, key_frame: bool = True, size=(1920, 1080)) -> bytes:
    head = struct.pack("<HH4xII", codec, 1 if key_frame else 0, 123, 456) + struct.pack("<H2xH6xI", *size, len(payload))
    assert len(head) == 32
    return head + payload


def test_video_payload_encryption_is_partial_and_reversible():
    nals = [b"\x67" + bytes(range(40)), b"\x65" + bytes(200) + bytes(range(100))]
    clear = _payload(nals)
    secret = video.decrypt_video_payload(clear, KEY)
    assert secret != clear and video.decrypt_video_payload(secret, KEY) == clear
    changed = [i for i, (a, b) in enumerate(zip(clear, secret)) if a != b]
    table_end = 9 + 2 * 8
    assert set(changed) <= set(range(table_end + 41 + 32, table_end + 41 + 48)) | set(range(table_end + 41 + 192, table_end + 41 + 208))
    assert video.payload_to_annexb(clear) == b"\x00\x00\x00\x01" + nals[0] + b"\x00\x00\x00\x01" + nals[1]
    assert video.decrypt_video_payload(b"short", KEY) == b"short"


def test_reassembler_reorders_and_skips_audio_and_junk():
    idr = _frame(video.decrypt_video_payload(_payload([b"\x67abc", b"\x65" + bytes(300)]), KEY))
    delta = _frame(video.decrypt_video_payload(_payload([b"\x41" + bytes(50)]), KEY), key_frame=False)
    audio = struct.pack("<HH24xI", 0x0088, 0x000E, 20) + bytes(20)
    stream = b"junkjunk" + delta + audio + idr
    parts = [stream[i:i + 90] for i in range(0, len(stream), 90)]
    r = video.Reassembler(KEY)
    order = list(range(len(parts)))
    order[1], order[2] = order[2], order[1]
    for i in order:
        r.push(1, (65534 + i) & 0xFFFF, parts[i])       # the sequence wraps around
        r.push(1, (65534 + i) & 0xFFFF, parts[i])       # duplicates are ignored
    assert r.key_frame is not None and r.key_frame.codec == "h264" and r.key_frame.width == 1920
    assert r.key_frame.annexb == b"\x00\x00\x00\x01\x67abc\x00\x00\x00\x01\x65" + bytes(300)


class _FakeTransport:
    """Plays the camera: answers AUTH, the stream start and the key frame request."""

    def __init__(self, queue, key, accept=True, asleep=False, small=None):
        self.queue, self.key, self.accept, self.asleep = queue, key, accept, asleep
        self.size = (640, 360) if small else (1920, 1080)
        self.small = small
        self.sent, self.acks, self.seq = [], [], 0

    def _reply(self, channel, data):
        self.queue.put_nowait((video.drw_packet(CIPHER, channel, self.seq, data), ("10.0.0.9", 1)))
        self.seq += 1

    def sendto(self, wire, _peer):
        inner = cs2.decrypt(CIPHER, wire)
        if inner[1] == 0xD1:
            self.acks.append(inner[4:])
            return
        channel, _seq, data = video.parse_drw(CIPHER, wire)
        kind, _ident, body = lumi.parse(data) if data[16:] else (struct.unpack_from("<I", data, 4)[0], 0, {})
        self.sent.append((channel, kind, body))
        if kind == 0x1000:
            self._reply(0, lumi.build(0x1001, {"code": 0 if self.accept else 5}, id=1))
        elif kind == 0x101C:
            records = b"".join(struct.pack("<IHBB", 1797500000 + i * 60, 12, 0, i % 2) for i in range(300))
            blob = struct.pack("<IIII", 0, 0x101D, 0, len(records)) + records
            parts = [blob[i:i + 1000] for i in range(0, len(blob), 1000)]
            for n in (1, 0, 2):      # out of order
                self.queue.put_nowait((video.drw_packet(CIPHER, 3, n, parts[n]), ("10.0.0.9", 1)))
        elif kind == 0x1002:
            self._reply(0, lumi.build(0x1003, {"code": -2, "message": "device is sleep"} if self.asleep else {"code": 0}, id=2))
        elif kind == 0x100E and self.small == "switches":
            self.size = (1920, 1080)
        elif kind == 0x1018:
            frame = _frame(video.decrypt_video_payload(_payload([b"\x67sps", b"\x65" + bytes(500)]), self.key), size=self.size)
            for i in range(0, len(frame), 200):
                self._reply(1, frame[i:i + 200])


def _session(accept=True, asleep=False, small=None):
    app, cam = X25519PrivateKey.generate(), X25519PrivateKey.generate()
    cam_pub = cam.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    creds = Creds(cipher_key=CIPHER, p2p_id="A-1-B", did_blob=b"", app_priv=app, app_pub_hex="aa", sign="SIGN",
                  time="1", dev_pub_hex=cam_pub)
    queue = asyncio.Queue()
    transport = _FakeTransport(queue, video.frame_key(app, cam_pub), accept, asleep, small)

    class Session:
        key, peer = CIPHER, ("10.0.0.9", 1)
        _transport = transport
        _proto = type("P", (), {"queue": queue})()
    return Session(), creds, transport


async def test_grab_key_frame_runs_the_whole_exchange():
    session, creds, transport = _session()
    frame = await video.grab_key_frame(session, creds, "lumi1.cam", timeout=3)
    assert frame.annexb == b"\x00\x00\x00\x01\x67sps\x00\x00\x00\x01\x65" + bytes(500)
    kinds = [(channel, kind) for channel, kind, _body in transport.sent]
    assert kinds == [(0, 0x1000), (3, 0x101C), (0, 0x1002), (0, 0x1018), (0, 0x1004)]
    assert transport.sent[0][2] == {"app_public_key": "aa", "app_sign": "SIGN", "device_id": "lumi1.cam", "timestamp": "1"}
    assert len(transport.acks) >= 5 and transport.acks[0][:4] == bytes([0xD1, 0, 0, 1])


async def test_small_first_picture_asks_for_the_full_one(monkeypatch):
    session, creds, transport = _session(small="switches")
    frame = await video.grab_key_frame(session, creds, "lumi1.cam", timeout=3)
    assert (frame.width, frame.height) == (1920, 1080)
    kinds = [kind for _channel, kind, _body in transport.sent]
    assert kinds == [0x1000, 0x101C, 0x1002, 0x1018, 0x100E, 0x1018, 0x1004]
    assert transport.sent[4][2] == {"channel": 0}

    monkeypatch.setattr(video, "UPGRADE_WAIT", 0.3)
    session, creds, transport = _session(small="stays")       # the camera keeps the small stream
    frame = await video.grab_key_frame(session, creds, "lumi1.cam", timeout=3)
    assert (frame.width, frame.height) == (640, 360)
    assert [kind for _channel, kind, _body in transport.sent].count(0x100E) == 1


async def test_grab_key_frame_refused_or_silent():
    session, creds, _transport = _session(accept=False)
    with pytest.raises(video.VideoError, match="refused"):
        await video.grab_key_frame(session, creds, "lumi1.cam", timeout=2)
    session, creds, transport = _session()
    transport.sendto = lambda wire, peer: None
    with pytest.raises(video.VideoError, match="did not accept"):
        await video.grab_key_frame(session, creds, "lumi1.cam", timeout=0.3)


async def test_asleep_camera_and_recording_index():
    session, creds, _transport = _session(asleep=True)
    with pytest.raises(video.VideoError, match="asleep"):
        await video.grab_key_frame(session, creds, "lumi1.cam", timeout=2)
    session, creds, transport = _session()
    records = await video.fetch_record_list(session, creds, "lumi1.cam", timeout=2)
    assert len(records) == 300 and records[0] == (1797500000, 12, 0) and records[-1] == (1797517940, 12, 1)
    assert [(c, k) for c, k, _b in transport.sent] == [(0, 0x1000), (3, 0x101C)]     # no live session opened
    assert video.parse_record_list(b"short") is None
    with pytest.raises(video.VideoError):
        video.parse_record_list(struct.pack("<IIII", 0, 0x1234, 0, 8) + bytes(8))


def test_annexb_key_frame_decodes_to_jpeg():
    av = pytest.importorskip("av")
    encoder = av.CodecContext.create("libx264", "w")
    encoder.width, encoder.height, encoder.pix_fmt, encoder.time_base = 320, 180, "yuv420p", Fraction(1, 25)
    encoder.options = {"tune": "zerolatency"}
    picture = av.VideoFrame(320, 180, "yuv420p")
    for plane in picture.planes:
        plane.update(bytes([90]) * plane.buffer_size)
    picture.pts = 0
    annexb = b"".join(bytes(p) for p in encoder.encode(picture) + encoder.encode(None))
    jpeg = media.annexb_jpeg(annexb, "h264", 160)
    with av.open(io.BytesIO(jpeg), format="mjpeg") as container:
        assert next(container.decode(video=0)).width == 160
    with pytest.raises(media.MediaError):
        media.annexb_jpeg(b"\x00\x00\x00\x01junk", "h264")
    assert json.dumps("ok")
