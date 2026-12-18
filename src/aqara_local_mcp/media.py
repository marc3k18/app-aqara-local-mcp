"""Camera pictures and clips: the events stored in the Aqara cloud, and a live frame over RTSP.

Cloud events. The app lists them with ``/devex/camera/video/intelligent/query``. Each event
names a snapshot (JPEG) and a clip (MP4) in an object store, with temporary credentials to
fetch them and a per-event key. Both files are AES-128-CBC encrypted: the key is the event's
``key`` (hex), the IV is a constant of the app, the padding is PKCS7. The object store depends
on the region: Alibaba OSS for the US (worked out and checked on a real account), Tencent COS
with the S3 API elsewhere (as documented by nxm/aqara-doorbell, MIT; not checked here).

The temporary credentials, the event key and the camera's RTSP credentials never leave this
module: they are not returned, logged or written to disk.

Live frame. Cameras with an RTSP server (G5 Pro, G400, G410...) publish their stream URL in a
trait. The others (G3, E1, G4...) are asked for one key frame of their own live stream over
the P2P plane PTZ already uses (``ptz/video.py``). Either way the frame is decoded with PyAV
(optional dependency, ``pip install aqara-local-mcp[video]``); no system ffmpeg is needed.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import time
from email.utils import formatdate
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

import aiohttp
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

if TYPE_CHECKING:
    from .service import AqaraLocal, DeviceInfo

# IV the app uses for every event file (it is the example key of the AES standard, FIPS-197).
EVENT_IV = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_CLIP_BYTES = 200 * 1024 * 1024
DOWNLOAD_TIMEOUT = 120
RTSP_TIMEOUT = 10.0
MAX_FRAMES = 8
DEFAULT_WIDTH = 1280

# Stream names of the RTSP URL trait, best first, when the trait is a JSON object.
_RTSP_ORDER = ("1536p", "1520p", "1296p", "1080p", "960p", "720p", "480p", "360p")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")


class MediaError(Exception):
    """A picture or a clip could not be fetched or decoded."""


# --------------------------------------------------------------------------- cloud events


def decrypt_event_file(data: bytes, key_hex: str) -> bytes:
    """Decrypt a snapshot or a clip of a cloud event."""
    try:
        key = bytes.fromhex(key_hex or "")
    except ValueError:
        key = b""
    if len(key) != 16:
        raise MediaError("this event has no usable file key")
    if not data or len(data) % 16:
        raise MediaError("the stored file is not a whole number of AES blocks")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(EVENT_IV)).decryptor()
    unpadder = padding.PKCS7(128).unpadder()
    try:
        return unpadder.update(decryptor.update(data) + decryptor.finalize()) + unpadder.finalize()
    except ValueError as exc:
        raise MediaError("the stored file could not be decrypted (wrong key or format)") from exc


def looks_like(data: bytes, kind: str) -> bool:
    if kind == "jpeg":
        return data[:3] == b"\xff\xd8\xff"
    return data[4:8] == b"ftyp"


def storage_request(sts: dict[str, Any], bucket: str, key: str, *, now: float | None = None) -> tuple[str, dict[str, str]]:
    """URL and signed headers of the GET that fetches an event file, for the store the cloud names."""
    endpoint = str(sts.get("endpoint") or "").removeprefix("https://").strip("/")
    sts = {**sts, "endpoint": endpoint}
    if endpoint.endswith(".myqcloud.com"):
        return s3_request(sts, bucket, key, now=now)
    return oss_request(sts, bucket, key, now=now)


def _checked(sts: dict[str, Any], bucket: str, host_pattern: str) -> tuple[str, str, str, str]:
    endpoint = str(sts.get("endpoint") or "")
    access, secret, token = (str(sts.get(k) or "") for k in ("awsAccessKey", "awsSecretKey", "sessionToken"))
    if not re.fullmatch(host_pattern, endpoint):
        raise MediaError("the files of this account are kept in a storage this server cannot read yet "
                         "(Alibaba OSS and Tencent COS are known)")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", bucket or ""):
        raise MediaError("unexpected storage bucket name")
    if not (access and secret and token):
        raise MediaError("the cloud gave no storage credentials for this event")
    return endpoint, access, secret, token


def s3_request(sts: dict[str, Any], bucket: str, key: str, *, now: float | None = None) -> tuple[str, dict[str, str]]:
    """Signed GET on Tencent COS through its S3 API (AWS signature version 4, temporary credentials)."""
    endpoint, access, secret, token = _checked(sts, bucket, r"cos\.[a-z0-9-]+\.myqcloud\.com")
    region = str(sts.get("region") or "")
    if not re.fullmatch(r"[a-z0-9-]{1,40}", region):
        raise MediaError("unexpected storage region")
    host = f"{bucket}.{endpoint}"
    path = "/" + quote(key, safe="/-_.~")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    day = stamp[:8]
    empty = hashlib.sha256(b"").hexdigest()
    signed = "host;x-amz-content-sha256;x-amz-date;x-amz-security-token"
    canonical = (f"GET\n{path}\n\nhost:{host}\nx-amz-content-sha256:{empty}\nx-amz-date:{stamp}\n"
                 f"x-amz-security-token:{token}\n\n{signed}\n{empty}")
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    k = ("AWS4" + secret).encode()
    for part in (day, region, "s3", "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"https://{host}{path}", {
        "x-amz-content-sha256": empty, "x-amz-date": stamp, "x-amz-security-token": token,
        "Authorization": f"AWS4-HMAC-SHA256 Credential={access}/{scope}, SignedHeaders={signed}, Signature={signature}"}


def oss_request(sts: dict[str, Any], bucket: str, key: str, *, now: float | None = None) -> tuple[str, dict[str, str]]:
    """URL and signed headers of a GET on Alibaba OSS (signature version 1, temporary credentials)."""
    endpoint, access, secret, token = _checked(sts, bucket, r"oss-[a-z0-9-]+\.aliyuncs\.com")
    date = formatdate(now, usegmt=True)
    to_sign = f"GET\n\n\n{date}\nx-oss-security-token:{token}\n/{bucket}/{key}"
    signature = base64.b64encode(hmac.new(secret.encode(), to_sign.encode(), hashlib.sha1).digest()).decode()
    url = f"https://{bucket}.{endpoint}/{quote(key, safe='/')}"
    return url, {"Date": date, "x-oss-security-token": token, "Authorization": f"OSS {access}:{signature}"}


async def _download(url: str, headers: dict[str, str], limit: int) -> bytes:
    timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session, \
                session.get(url, headers=headers, allow_redirects=False) as resp:
            if resp.status != 200:
                # The error body can echo the access key: keep only the status.
                raise MediaError(f"the storage answered HTTP {resp.status}")
            chunks, size = [], 0
            async for chunk in resp.content.iter_chunked(1 << 16):
                size += len(chunk)
                if size > limit:
                    raise MediaError(f"file larger than {limit // (1024 * 1024)} MB, not fetched")
                chunks.append(chunk)
            return b"".join(chunks)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise MediaError(f"download failed: {type(exc).__name__}") from exc


class Media:
    """Pictures and clips for the service."""

    def __init__(self, service: AqaraLocal) -> None:
        self._s = service
        self._p2p_lock = asyncio.Lock()

    # ------------------------------------------------------------------ cloud events

    async def find_event(self, home_id: str, did: str, clip: str, start_ms: int, end_ms: int) -> dict[str, Any]:
        """The raw event (with its credentials) named ``clip``, or the newest one when empty."""
        wanted = clip.strip().lower().removesuffix(".mp4").removesuffix(".jpg")
        index = 0
        while index < 1000:
            result = await self._s.home.get(
                "/devex/camera/video/intelligent/query", aiDataType=0, aiSortType=0, aiTagList="[]",
                deviceIds=json.dumps([did]) if did else "[]", endTime=int(end_ms), positionId=home_id, reversed=1,
                size=100, startIndex=index, startTime=int(start_ms), videoTypeList="[]") or {}
            items = [i for i in result.get("cameraFileList") or [] if isinstance(i, dict)]
            for item in items:
                names = {str(item.get(k) or "").lower().rsplit(".", 1)[0] for k in ("videoName", "snapshotName")}
                if not wanted or wanted in names:
                    if not item.get("awsStsFile"):
                        item["awsStsFile"] = result.get("defaultAwsStsFile") or {}
                    return item
            if len(items) < 100 or not wanted:
                break
            index += 100
        if wanted:
            raise LookupError(f"no event named {clip!r} in that period (see aqara_camera_events)")
        raise LookupError("no recorded event in that period")

    async def event_file(self, event: dict[str, Any], kind: str) -> bytes:
        """Download and decrypt the snapshot (``jpeg``) or the clip (``mp4``) of an event."""
        name = str(event.get("snapshotName" if kind == "jpeg" else "videoName") or "")
        if not _SAFE_NAME.match(name):
            raise MediaError("this event has no " + ("picture" if kind == "jpeg" else "clip"))
        if event.get("isSliced"):
            raise MediaError("this event is stored in segments, a format this server does not read yet")
        url, headers = storage_request(event.get("awsStsFile") or {}, str(event.get("bucket") or ""),
                                   str(event.get("path") or "") + name)
        raw = await _download(url, headers, MAX_IMAGE_BYTES if kind == "jpeg" else MAX_CLIP_BYTES)
        clear = await asyncio.to_thread(decrypt_event_file, raw, str(event.get("key") or ""))
        if not looks_like(clear, kind):
            raise MediaError("the decrypted file is not a " + ("JPEG picture" if kind == "jpeg" else "MP4 video"))
        return clear

    def save(self, name: str, data: bytes) -> Path:
        """Write a file into AQARA_MEDIA_DIR (owner only). The name cannot leave the folder."""
        base = self._s.s.media_dir
        if base is None:
            raise MediaError("AQARA_MEDIA_DIR is not set")
        if not _SAFE_NAME.match(name):
            raise MediaError("unexpected file name")
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = base / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return path

    # ------------------------------------------------------------------ live frame

    async def rtsp_url(self, device: DeviceInfo) -> str:
        """Best RTSP URL of a camera, from its trait. Holds credentials: never return or log it."""
        from .camera import RTSP_URL_PATHS
        cloud = self._s._cloud  # noqa: SLF001
        if cloud is None:
            raise MediaError("the Aqara cloud session is not started")
        traits = await self._s._cloud_call(cloud.query_device_traits, device.did, list(RTSP_URL_PATHS))  # noqa: SLF001
        for trait in traits:
            url = pick_rtsp_url(trait.get("value"))
            if url:
                return url
        raise MediaError(f"{device.name} ({device.model}) publishes no RTSP address. Turn on RTSP (LAN preview) "
                         "in the Aqara app if the camera has it; G3, E1 and G4 have none.")

    async def snapshot(self, device: DeviceInfo, width: int = DEFAULT_WIDTH, source: str = "") -> tuple[str, bytes]:
        """A live JPEG and where it came from: RTSP when the camera has it, else the P2P stream."""
        _av()
        source = source.strip().lower()
        if source not in ("", "rtsp", "p2p"):
            raise LookupError("source must be 'rtsp', 'p2p' or empty")
        if source != "p2p":
            try:
                url = await self.rtsp_url(device)
            except MediaError:
                if source == "rtsp":
                    raise
            else:
                try:
                    return "RTSP", await asyncio.wait_for(asyncio.to_thread(rtsp_jpeg, url, width), RTSP_TIMEOUT * 3)
                except asyncio.TimeoutError as exc:
                    raise MediaError(f"{device.name}: no picture received in time") from exc
        return "P2P", await self.p2p_snapshot(device, width)

    async def _p2p(self, device: DeviceInfo, job: str) -> Any:
        """Open a P2P session of its own with the camera (not the PTZ one) and run one job on it."""
        from .camera import _CloudAdapter
        from .ptz import video
        from .ptz.bootstrap import bootstrap
        from .ptz.session import PptzTimeout, PtzSession
        ip = await self._s.cameras.camera_ip(device)
        if not ip:
            raise MediaError(f"{device.name}: LAN IP unknown. Add it to AQARA_CAMERA_IPS as did=ip.")
        async with self._p2p_lock:
            creds = await bootstrap(_CloudAdapter(self._s), "", self._s._user_id, device.did)  # noqa: SLF001
            session = PtzSession(creds.cipher_key, creds.did_blob, ip)
            try:
                await session.connect()
                return await getattr(video, job)(session, creds, device.did)
            except video.VideoError as exc:
                raise MediaError(f"{device.name}: {exc}") from exc
            except (PptzTimeout, OSError) as exc:
                raise MediaError(f"{device.name}: no answer from the camera on the LAN ({type(exc).__name__})") from exc
            finally:
                await session.close()

    async def p2p_snapshot(self, device: DeviceInfo, width: int = DEFAULT_WIDTH) -> bytes:
        """One key frame of the camera's own live stream, over the LAN (see ptz/video.py)."""
        frame = await self._p2p(device, "grab_key_frame")
        return await asyncio.to_thread(annexb_jpeg, frame.annexb, frame.codec, width)

    async def sd_recordings(self, device: DeviceInfo) -> list[dict[str, int]]:
        """Recordings on the camera's SD card, oldest first: start (Unix seconds) and length in seconds."""
        merged: dict[int, int] = {}
        for start, seconds, _kind in await self._p2p(device, "fetch_record_list"):
            merged[start] = max(merged.get(start, 0), seconds)
        return [{"start": start, "seconds": merged[start]} for start in sorted(merged)]


def pick_rtsp_url(raw: Any) -> str | None:
    """Best private-LAN ``rtsp://`` URL in a trait value (a URL, or a JSON object of URLs by quality)."""
    import ipaddress
    if raw in (None, ""):
        return None
    urls: list[str] = []
    data: Any = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw
    if isinstance(data, dict):
        ranked = sorted(data.items(), key=lambda kv: _RTSP_ORDER.index(kv[0]) if kv[0] in _RTSP_ORDER else len(_RTSP_ORDER))
        urls = [str(v) for _k, v in ranked]
    else:
        urls = re.findall(r"rtsp://[^\s\"'\\]+", str(data), flags=re.IGNORECASE)
    for url in urls:
        try:
            parts = urlsplit(url)
            if parts.scheme.lower() == "rtsp" and ipaddress.ip_address(parts.hostname or "").is_private:
                return url
        except ValueError:
            continue
    return None


# --------------------------------------------------------------------------- decoding (PyAV)


def _av():
    try:
        import av  # noqa: PLC0415
    except ImportError as exc:
        raise MediaError("decoding video needs PyAV: pip install 'aqara-local-mcp[video]'") from exc
    return av


def have_av() -> bool:
    try:
        import av  # noqa: F401, PLC0415
    except ImportError:
        return False
    return True


def _encode_jpeg(av: Any, frame: Any, width: int) -> bytes:
    w, h = frame.width, frame.height
    if width and 0 < width < w:
        h = max(2, round(h * width / w / 2) * 2)
        w = max(2, width // 2 * 2)
    frame = frame.reformat(width=w, height=h, format="yuvj420p")
    encoder = av.CodecContext.create("mjpeg", "w")
    encoder.width, encoder.height, encoder.pix_fmt = w, h, "yuvj420p"
    encoder.time_base = Fraction(1, 25)
    encoder.qmin = encoder.qmax = 4   # fixed quantizer: sharp enough to read a plate, about 150 KB at 1280
    frame.pts = 0
    return b"".join(bytes(p) for p in encoder.encode(frame) + encoder.encode(None))


def rtsp_jpeg(url: str, width: int = DEFAULT_WIDTH) -> bytes:
    """First key frame of an RTSP stream as JPEG. Errors never quote the URL (it holds credentials)."""
    av = _av()
    try:
        with av.open(url, options={"rtsp_transport": "tcp"}, timeout=RTSP_TIMEOUT) as container:
            stream = container.streams.video[0]
            stream.codec_context.skip_frame = "NONKEY"
            frame = next(container.decode(stream))
            return _encode_jpeg(av, frame, width)
    except MediaError:
        raise
    except StopIteration as exc:
        raise MediaError("the camera stream gave no picture") from exc
    except Exception as exc:  # noqa: BLE001
        raise MediaError(f"the camera stream could not be read ({type(exc).__name__})") from exc


def annexb_jpeg(data: bytes, codec: str, width: int = DEFAULT_WIDTH) -> bytes:
    """Decode one key frame (Annex-B H.264 or HEVC) to JPEG."""
    av = _av()
    try:
        decoder = av.CodecContext.create("hevc" if codec == "hevc" else "h264", "r")
        frames = []
        for packet in [*decoder.parse(data), *decoder.parse(None)]:
            frames += decoder.decode(packet)
        frames += decoder.decode(None)
        if not frames:
            raise MediaError("the camera picture could not be decoded")
        return _encode_jpeg(av, frames[0], width)
    except MediaError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise MediaError(f"the camera picture could not be decoded ({type(exc).__name__})") from exc


def resize_jpeg(data: bytes, width: int) -> bytes:
    """Smaller copy of a JPEG. Returns the original when PyAV is missing or the picture is already small."""
    if not width or not have_av():
        return data
    av = _av()
    import io  # noqa: PLC0415
    try:
        with av.open(io.BytesIO(data), format="mjpeg") as container:
            frame = next(container.decode(video=0))
            if frame.width <= width:
                return data
            return _encode_jpeg(av, frame, width)
    except Exception:  # noqa: BLE001
        return data


def clip_frames(data: bytes, count: int, width: int = 960) -> list[tuple[float, bytes]]:
    """``count`` pictures spread over an MP4 clip, as (seconds from the start, JPEG)."""
    av = _av()
    import io  # noqa: PLC0415
    count = max(1, min(int(count), MAX_FRAMES))
    out: list[tuple[float, bytes]] = []
    try:
        with av.open(io.BytesIO(data)) as container:
            stream = container.streams.video[0]
            stream.codec_context.skip_frame = "NONKEY"
            duration = float(container.duration or 0) / av.time_base
            targets = [duration * (i + 0.5) / count for i in range(count)] if duration > 0 else [0.0]
            last = -1.0
            for target in targets:
                container.seek(int(target * av.time_base), backward=True)
                frame = next(container.decode(stream), None)
                if frame is None:
                    continue
                at = float(frame.time or 0.0)
                if at <= last:
                    continue
                last = at
                out.append((round(at, 1), _encode_jpeg(av, frame, width)))
    except MediaError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise MediaError(f"the clip could not be decoded ({type(exc).__name__})") from exc
    if not out:
        raise MediaError("the clip holds no decodable picture")
    return out
