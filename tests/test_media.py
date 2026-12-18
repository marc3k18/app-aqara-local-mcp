"""Offline tests: camera event pictures and clips (cloud storage), live RTSP frame."""

import base64
import hashlib
import hmac
import io
import json
from fractions import Fraction

import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from aqara_local_mcp import media, server
from aqara_local_mcp.service import AqaraLocal
from test_home import HOME, FakeCloud, _device, _settings

KEY = "000102030405060708090a0b0c0d0e0f"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"picture" * 40 + b"\xff\xd9"
MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"video" * 100
STS = {"endpoint": "oss-us-west-1.aliyuncs.com", "awsAccessKey": "AK-SECRET", "awsSecretKey": "SK-SECRET",
       "sessionToken": "TOKEN-SECRET", "bucketName": "aiot-camera-usa"}


def _encrypt(data: bytes, key_hex: str = KEY) -> bytes:
    padder = padding.PKCS7(128).padder()
    enc = Cipher(algorithms.AES(bytes.fromhex(key_hex)), modes.CBC(media.EVENT_IV)).encryptor()
    return enc.update(padder.update(data) + padder.finalize()) + enc.finalize()


def _event(n: int, **over):
    base = {"triggerTime": 1797565968789 + n, "deviceId": "lumi1.cam", "deviceName": "Cam", "bucket": "aiot-camera-usa",
            "path": "1.2/lumi1.cam/6/1797/", "videoName": f"camera_{n}.mp4", "snapshotName": f"camera_{n}.jpg",
            "videoLen": 30, "videoEventName": "Motion detected", "videoAITitle": "A car moves", "key": KEY,
            "awsStsFile": dict(STS), "typeListInfo": [{"videoType": 6}]}
    base.update(over)
    return base


@pytest.fixture
def svc(monkeypatch, tmp_path):
    service = AqaraLocal(_settings(state_dir=tmp_path, media_dir=tmp_path / "media"))
    service._cloud = FakeCloud()
    service._token = "tok"
    service._started = True
    service.devices = {"lumi1.cam": _device("lumi1.cam", "Cam", "lumi.camera.acn010", parent=""),
                       "lumi.plug": _device("lumi.plug", "Plug")}
    service._cloud.answers["/app/position/query/detail"] = {"code": 0, "result": {}}
    service._cloud.answers["/devex/camera/video/intelligent/query"] = {"code": 0, "result": {
        "defaultAwsStsFile": dict(STS), "awsSecretKey": "SK-SECRET",
        "cameraFileList": [_event(2), _event(1)]}}
    fetched = []

    async def fake_download(url, headers, limit):
        fetched.append((url, headers))
        return _encrypt(JPEG if url.endswith(".jpg") else MP4)
    monkeypatch.setattr(media, "_download", fake_download)
    monkeypatch.setattr(server, "service", service)
    monkeypatch.setattr(server, "settings", service.s)

    async def one_home(_home=""):
        return {"id": HOME, "name": "Home"}
    monkeypatch.setattr(service.home, "one_home", one_home)
    service.fetched = fetched
    return service


def test_decrypt_round_trip_and_errors():
    assert media.decrypt_event_file(_encrypt(JPEG), KEY) == JPEG
    with pytest.raises(media.MediaError):
        media.decrypt_event_file(_encrypt(JPEG), "zz")
    with pytest.raises(media.MediaError):
        media.decrypt_event_file(_encrypt(JPEG)[:-3], KEY)
    with pytest.raises(media.MediaError):                      # wrong key: the padding does not check
        media.decrypt_event_file(_encrypt(JPEG), "ff" * 16)


def test_oss_request_signature_and_host_checks():
    url, headers = media.oss_request(STS, "aiot-camera-usa", "a/b/camera_1.jpg", now=0)
    assert url == "https://aiot-camera-usa.oss-us-west-1.aliyuncs.com/a/b/camera_1.jpg"
    assert headers["Date"] == "Thu, 01 Jan 1970 00:00:00 GMT"
    assert headers["x-oss-security-token"] == "TOKEN-SECRET"
    to_sign = "GET\n\n\nThu, 01 Jan 1970 00:00:00 GMT\nx-oss-security-token:TOKEN-SECRET\n/aiot-camera-usa/a/b/camera_1.jpg"
    expected = base64.b64encode(hmac.new(b"SK-SECRET", to_sign.encode(), hashlib.sha1).digest()).decode()
    assert headers["Authorization"] == f"OSS AK-SECRET:{expected}"
    for bad in ({**STS, "endpoint": "evil.example.com"}, {**STS, "endpoint": "oss-x.aliyuncs.com.evil.net"},
                {**STS, "sessionToken": ""}):
        with pytest.raises(media.MediaError):
            media.oss_request(bad, "aiot-camera-usa", "k")
    with pytest.raises(media.MediaError):
        media.oss_request(STS, "bad/bucket", "k")


async def test_event_image_is_decrypted_and_hides_credentials(svc):
    out = await server.aqara_camera_event_image("Cam", width=0)
    info = json.loads(out[0])
    assert info["clip"] == "camera_2.mp4" and info["summary"] == "A car moves" and info["seconds"] == 30
    assert out[1].data == JPEG
    assert "SECRET" not in out[0] and KEY not in out[0]
    assert svc.fetched[0][0].endswith("/1.2/lumi1.cam/6/1797/camera_2.jpg")


async def test_event_by_name_save_and_missing(svc, tmp_path):
    out = await server.aqara_camera_event_image("Cam", clip="camera_1.mp4", width=0, save=True)
    saved = json.loads(out[0])["saved"]
    assert saved == str(tmp_path / "media" / "camera_1.jpg")
    assert (tmp_path / "media" / "camera_1.jpg").read_bytes() == JPEG
    assert (tmp_path / "media" / "camera_1.jpg").stat().st_mode & 0o077 == 0
    out = await server.aqara_camera_event_image("Cam", clip="camera_9")
    assert len(out) == 1 and "no event named" in out[0]


async def test_event_clip_saved_without_frames(svc, tmp_path):
    out = await server.aqara_camera_event_clip("Cam", frames=0)
    info = json.loads(out[0])
    assert info["bytes"] == len(MP4) and (tmp_path / "media" / "camera_2.mp4").read_bytes() == MP4
    assert len(out) == 1


async def test_default_credentials_and_bad_names(svc):
    answer = svc._cloud.answers["/devex/camera/video/intelligent/query"]["result"]
    answer["cameraFileList"] = [_event(3, awsStsFile=None)]
    out = await server.aqara_camera_event_image("Cam", width=0)
    assert out[1].data == JPEG
    answer["cameraFileList"] = [_event(4, snapshotName="../../etc/passwd")]
    out = await server.aqara_camera_event_image("Cam")
    assert out == ["this event has no picture"]
    answer["cameraFileList"] = [_event(5, awsStsFile={**STS, "endpoint": "s3.us-west-2.amazonaws.com"})]
    assert "cannot read yet" in (await server.aqara_camera_event_image("Cam"))[0]


def test_s3_request_for_tencent_cos():
    sts = {**STS, "endpoint": "https://cos.eu-frankfurt.myqcloud.com/", "region": "eu-frankfurt"}
    url, headers = media.storage_request(sts, "lumi-camera-1250000000", "a/b c/camera_1.jpg", now=0)
    assert url == "https://lumi-camera-1250000000.cos.eu-frankfurt.myqcloud.com/a/b%20c/camera_1.jpg"
    assert headers["x-amz-date"] == "19700101T000000Z" and headers["x-amz-security-token"] == "TOKEN-SECRET"
    auth = headers["Authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AK-SECRET/19700101/eu-frankfurt/s3/aws4_request, "
                           "SignedHeaders=host;x-amz-content-sha256;x-amz-date;x-amz-security-token, Signature=")
    assert len(auth.rsplit("=", 1)[1]) == 64 and "SK-SECRET" not in auth
    # Vector of nxm/aqara-doorbell (EventMediaTests.swift), itself checked against an independent signer.
    vector = {"awsAccessKey": "test-access", "awsSecretKey": "test-secret", "sessionToken": "test-token",
              "region": "eu-frankfurt", "endpoint": "cos.eu-frankfurt.myqcloud.com"}
    url, headers = media.storage_request(vector, "test-bucket", "folder/a b+c.jpg", now=1791878400)
    assert url == "https://test-bucket.cos.eu-frankfurt.myqcloud.com/folder/a%20b%2Bc.jpg"
    assert headers["x-amz-date"] == "20261013T080000Z"
    assert headers["Authorization"].endswith("Signature=675b79b3ad63be3c3869de7ea0d245144a8aea4f256bf99c30fb83e640752f05")
    with pytest.raises(media.MediaError):
        media.storage_request({**sts, "endpoint": "cos.eu.myqcloud.com.evil.net"}, "b1", "k")
    with pytest.raises(media.MediaError):
        media.storage_request({**sts, "region": "eu/../x"}, "b1", "k")


async def test_sliced_events_are_refused(svc):
    svc._cloud.answers["/devex/camera/video/intelligent/query"]["result"]["cameraFileList"] = [_event(6, isSliced=True)]
    assert "segments" in (await server.aqara_camera_event_clip("Cam"))[0]


async def test_wrong_content_is_refused(svc, monkeypatch):
    async def junk(url, headers, limit):
        return _encrypt(b"not a picture at all" * 4)
    monkeypatch.setattr(media, "_download", junk)
    assert (await server.aqara_camera_event_image("Cam"))[0] == "the decrypted file is not a JPEG picture"


def test_pick_rtsp_url():
    by_quality = json.dumps({"480p": "rtsp://a:b@10.0.0.9:8554/ch3", "1536p": "rtsp://a:b@10.0.0.9:8554/ch1"})
    assert media.pick_rtsp_url(by_quality) == "rtsp://a:b@10.0.0.9:8554/ch1"
    assert media.pick_rtsp_url("rtsp://a:b@192.168.1.5:8554/1080p") == "rtsp://a:b@192.168.1.5:8554/1080p"
    assert media.pick_rtsp_url("rtsp://a:b@8.8.8.8:8554/ch1") is None
    assert media.pick_rtsp_url("") is None and media.pick_rtsp_url({"x": "http://10.0.0.1/"}) is None


async def test_snapshot_errors_never_show_the_rtsp_url(svc, monkeypatch):
    async def traits(_token, _did, _paths):
        return [{"value": "rtsp://user:PASSWORD@10.0.0.9:8554/ch1"}]
    svc._cloud.query_device_traits = traits

    async def cloud_call(fn, *args):
        return await fn("tok", *args)
    monkeypatch.setattr(svc, "_cloud_call", cloud_call)

    monkeypatch.setattr(media, "_av", lambda: None)

    def boom(url, width):
        raise media.MediaError("the camera stream could not be read (ConnectionRefusedError)")
    monkeypatch.setattr(media, "rtsp_jpeg", boom)
    out = await server.aqara_camera_snapshot("Cam")
    assert out == ["the camera stream could not be read (ConnectionRefusedError)"]
    monkeypatch.setattr(media, "rtsp_jpeg", lambda url, width: JPEG)
    out = await server.aqara_camera_snapshot("Cam")
    assert out[1].data == JPEG and "PASSWORD" not in out[0]
    assert "is not a camera" in (await server.aqara_camera_snapshot("Plug"))[0]

    async def none(_token, _did, _paths):
        return [{"value": ""}]
    svc._cloud.query_device_traits = none
    assert "publishes no RTSP address" in (await server.aqara_camera_snapshot("Cam", source="rtsp"))[0]
    assert "source must be" in (await server.aqara_camera_snapshot("Cam", source="x"))[0]

    async def p2p(device, width):
        return JPEG
    monkeypatch.setattr(svc.media, "p2p_snapshot", p2p)
    out = await server.aqara_camera_snapshot("Cam")        # no RTSP address: falls back to P2P
    assert json.loads(out[0])["source"] == "live, P2P on the LAN" and out[1].data == JPEG


def _make_mp4(seconds: int = 4) -> bytes:
    av = pytest.importorskip("av")
    buf = io.BytesIO()
    with av.open(buf, "w", format="mp4") as container:
        stream = container.add_stream("mpeg4", rate=5)
        ctx = stream.codec_context
        ctx.width, ctx.height, ctx.pix_fmt, ctx.gop_size = 320, 180, "yuv420p", 5
        for i in range(seconds * 5):
            frame = av.VideoFrame(320, 180, "yuv420p")
            for plane in frame.planes:
                plane.update(bytes([(i * 9) % 256]) * plane.buffer_size)
            frame.pts = i
            frame.time_base = Fraction(1, 5)
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)
    return buf.getvalue()


def test_clip_frames_and_resize():
    clip = _make_mp4()
    shots = media.clip_frames(clip, 3, width=160)
    assert len(shots) == 3 and [at for at, _ in shots] == sorted(at for at, _ in shots)
    assert all(jpeg[:3] == b"\xff\xd8\xff" for _at, jpeg in shots)
    small = media.resize_jpeg(shots[0][1], 80)
    assert small[:3] == b"\xff\xd8\xff" and small != shots[0][1]
    assert media.resize_jpeg(shots[0][1], 4000) == shots[0][1]
    assert media.resize_jpeg(b"junk", 80) == b"junk"
    with pytest.raises(media.MediaError):
        media.clip_frames(b"junk" * 50, 2)


async def test_event_clip_with_frames(svc, monkeypatch):
    clip = _make_mp4()

    async def download(url, headers, limit):
        return _encrypt(clip)
    monkeypatch.setattr(media, "_download", download)
    out = await server.aqara_camera_event_clip("Cam", frames=2, save=False)
    info = json.loads(out[0])
    assert len(info["frames_at_seconds"]) == 2 and "saved" not in info and len(out) == 3


async def test_sd_recordings_tool(svc, monkeypatch):
    import time as _time
    now = int(_time.time())

    async def p2p(device, job):
        assert job == "fetch_record_list"
        return [(now - 7200, 12, 1), (now - 7200, 12, 0), (now - 60, 30, 0), (now - 90000, 5, 1)]
    monkeypatch.setattr(svc.media, "_p2p", p2p)
    out = json.loads(await server.aqara_camera_recordings("Cam", hours=3))
    assert out["card"]["recordings"] == 3 and out["in_period"] == 2
    assert [r["seconds"] for r in out["recordings"]] == [30, 12]
    assert "is not a camera" in await server.aqara_camera_recordings("Plug")
