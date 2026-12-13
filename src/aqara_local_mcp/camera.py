"""Camera PTZ (pan, tilt, zoom, presets) and speaker, both local.

PTZ uses the camera P2P plane (CS2/PPPP), ported from Aqara LANLink: the cloud only
hands out the session key and a signature, the commands go straight to the camera
over UDP on the LAN. The speaker uses the LAN talk protocol (TCP 54324 + RTP on UDP
54323) and plays an AAC (ADTS) file as is: no ffmpeg, no transcoding.

Both need the camera's LAN IP. It comes from AQARA_CAMERA_IPS, or else from the
camera's RTSP URL trait read in the cloud; only the host is kept, never the user
name or password of the URL.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .ptz import commands as ptz_cmd
from .ptz.controller import PtzController, PtzError
from .talk.const import AAC_FRAME_SAMPLES, FRAME_DURATION, MAX_AAC_FILE_BYTES, PLAYBACK_DRAIN_DELAY
from .talk.protocol import extract_adts_frames
from .talk.talk import AqaraLanTalkClient

if TYPE_CHECKING:
    from .service import AqaraLocal, DeviceInfo

_LOGGER = logging.getLogger(__name__)

# PTZ features per model. From Aqara LANLink (device/models/*/overrides.py, CAPABILITIES["ptz"]),
# plus the E1 (acn006), a pan/tilt camera upstream does not declare: same app module, not verified.
PTZ_MODELS: dict[str, frozenset[str]] = {
    "lumi.camera.gwpgl1": frozenset({ptz_cmd.PAN_TILT, ptz_cmd.PRESETS}),     # G3
    "lumi.camera.gwpagl01": frozenset({ptz_cmd.PAN_TILT, ptz_cmd.PRESETS}),   # G3 (global)
    "lumi.camera.acn007": frozenset({ptz_cmd.PAN_TILT, ptz_cmd.PRESETS}),
    "lumi.camera.agl010": frozenset({ptz_cmd.PAN_TILT, ptz_cmd.ZOOM, ptz_cmd.PRESETS}),
    "lumi.camera.acn006": frozenset({ptz_cmd.PAN_TILT}),                      # E1, unverified
}
UNVERIFIED_PTZ = {"lumi.camera.acn006"}

# The RTSP URL trait: <endpoint>.136.20368. LANLink uses 7.136.20368 for every camera;
# 2.136 is where our catalogue sees the other camera traits.
RTSP_URL_PATHS = ("7.136.20368", "2.136.20368", "8.136.20368")

MAX_MOVE_SECONDS = 10.0
DIRECTIONS = ptz_cmd.NUDGE_ACTIONS


def host_from_rtsp(raw: Any) -> str | None:
    """Private LAN IP of the first rtsp:// URL in a trait value, or None. Credentials are dropped."""
    if raw in (None, ""):
        return None
    text = raw if isinstance(raw, str) else json.dumps(raw)
    for url in re.findall(r"rtsp://[^\s\"'\\]+", text, flags=re.IGNORECASE):
        try:
            host = urlsplit(url).hostname
            addr = ipaddress.ip_address(host or "")
        except ValueError:
            continue
        if addr.is_private:
            return str(addr)
    return None


def is_camera(device: DeviceInfo) -> bool:
    return device.model.lower().startswith("lumi.camera.")


class _CloudAdapter:
    """What ptz.bootstrap expects (``fn(token, did, ...)``), routed through the service token refresh."""

    def __init__(self, service: AqaraLocal) -> None:
        self._s = service

    async def query_camera_p2p_info(self, _token: str, did: str) -> dict[str, Any]:
        assert self._s._cloud is not None  # noqa: SLF001
        return await self._s._cloud_call(self._s._cloud.query_camera_p2p_info, did)  # noqa: SLF001

    async def request_camera_p2p_sign(self, _token: str, did: str, pub_hex: str) -> dict[str, Any]:
        assert self._s._cloud is not None  # noqa: SLF001
        return await self._s._cloud_call(self._s._cloud.request_camera_p2p_sign, did, pub_hex)  # noqa: SLF001


class Cameras:
    """PTZ controllers and speaker playback for the service."""

    def __init__(self, service: AqaraLocal) -> None:
        self._s = service
        self._ips: dict[str, str] = {}
        self._ptz: dict[str, PtzController] = {}
        self._talk_lock = asyncio.Lock()

    # ------------------------------------------------------------------ IP

    async def camera_ip(self, device: DeviceInfo) -> str | None:
        if device.did in self._s.s.camera_ips:
            return self._s.s.camera_ips[device.did]
        if device.did in self._ips:
            return self._ips[device.did]
        cloud = self._s._cloud  # noqa: SLF001
        if cloud is None:
            return None
        try:
            traits = await self._s._cloud_call(cloud.query_device_traits, device.did, list(RTSP_URL_PATHS))  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("RTSP URL read failed for %s: %s", device.did, type(exc).__name__)
            return None
        for t in traits:
            ip = host_from_rtsp(t.get("value"))
            if ip:
                self._ips[device.did] = ip
                return ip
        return None

    async def _require_ip(self, device: DeviceInfo) -> str:
        ip = await self.camera_ip(device)
        if not ip:
            raise PtzError(
                f"{device.name}: LAN IP unknown (RTSP off or not reported). "
                "Add it to AQARA_CAMERA_IPS as did=ip.")
        return ip

    # ------------------------------------------------------------------ PTZ

    def ptz_features(self, device: DeviceInfo) -> frozenset[str]:
        return PTZ_MODELS.get(device.model, frozenset())

    def _controller(self, device: DeviceInfo) -> PtzController:
        ctl = self._ptz.get(device.did)
        if ctl is None:
            features = self.ptz_features(device)
            if not features:
                raise PtzError(f"{device.name} ({device.model}) has no known PTZ")

            async def ip_provider() -> str | None:
                return await self.camera_ip(device)

            ctl = PtzController(
                cloud_client=_CloudAdapter(self._s), token="", user_id=self._s._user_id,  # noqa: SLF001
                did=device.did, camera_ip_provider=ip_provider, features=features)
            self._ptz[device.did] = ctl
        return ctl

    async def ptz_presets(self, device: DeviceInfo) -> list[dict[str, Any]]:
        """Saved positions (stored in the Aqara account). Read only."""
        cloud = self._s._cloud  # noqa: SLF001
        assert cloud is not None
        raw = await self._s._cloud_call(cloud.query_ptz_positions, device.did)  # noqa: SLF001
        return [{"name": p.get("name", ""), "position": str(p.get("position", ""))} for p in raw]

    async def ptz(self, device: DeviceInfo, command: str, value: str = "", duration: float = 0.0) -> str:
        """Run one PTZ command. Goes through every write safeguard first."""
        command = command.strip().lower()
        if command not in ptz_cmd.PTZ_COMMANDS:
            raise LookupError(f"command must be one of {list(ptz_cmd.PTZ_COMMANDS)}")
        ctl = self._controller(device)
        self._s.check_write(device, {"name": "PTZ"})
        detail: str = command
        if command in DIRECTIONS:
            if duration and duration > 0:
                secs = min(float(duration), MAX_MOVE_SECONDS)
                await ctl.ptz_move(command, continuous=True, duration=secs)
                detail = f"{command} for {secs:g}s"
            else:
                await ctl.ptz_move(command)
        elif command == ptz_cmd.STOP_ACTION:
            await ctl.ptz_stop()
        elif command in ("zoom_in", "zoom_out"):
            step = ptz_cmd.ZOOM_BUTTON_STEP if command == "zoom_in" else -ptz_cmd.ZOOM_BUTTON_STEP
            await ctl.zoom_step(step)
            detail = f"zoom {ctl.current_zoom:.1f}x"
        elif command == "zoom":
            try:
                scale = float(value)
            except ValueError:
                raise LookupError(f"zoom needs a number between {ptz_cmd.ZOOM_MIN} and {ptz_cmd.ZOOM_MAX}") from None
            await ctl.ptz_zoom(scale)
            detail = f"zoom {ctl.current_zoom:.1f}x"
        else:  # preset
            presets = await self.ptz_presets(device)
            wanted = value.strip().lower()
            match = [p for p in presets if wanted and wanted in (p["name"].lower(), p["position"].lower())]
            if not match:
                raise LookupError(f"{device.name}: no preset {value!r}. Presets: {[p['name'] for p in presets]}")
            await ctl.goto_preset(match[0]["position"])
            detail = f"preset {match[0]['name']!r}"
        self._s._audit({"action": "ptz", "did": device.did, "name": device.name, "command": detail})  # noqa: SLF001
        return detail

    # ------------------------------------------------------------------ speaker

    def sound_path(self, name: str) -> Path:
        """Resolve a file inside AQARA_SOUNDS_DIR; anything outside it is refused."""
        base = self._s.s.sounds_dir
        if base is None:
            raise PermissionError("AQARA_SOUNDS_DIR is not set")
        base = base.resolve()
        path = (base / name).resolve()
        if base not in path.parents:
            raise PermissionError(f"only files inside {base} can be played")
        return path

    def list_sounds(self) -> list[str]:
        base = self._s.s.sounds_dir
        if base is None or not base.is_dir():
            return []
        return sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file() and p.suffix.lower() in (".aac", ".adts"))

    async def play_sound(self, device: DeviceInfo, name: str) -> float:
        """Play an AAC (ADTS, 16 kHz mono) file on the camera speaker. Returns the seconds played."""
        if not is_camera(device):
            raise LookupError(f"{device.name} ({device.model}) is not a camera")
        self._s.check_write(device, {"name": "Speaker"})
        path = self.sound_path(name)
        size = (await asyncio.to_thread(path.stat)).st_size
        if size > MAX_AAC_FILE_BYTES:
            raise ValueError(f"file too large ({size} bytes, maximum {MAX_AAC_FILE_BYTES})")
        frames = extract_adts_frames(await asyncio.to_thread(path.read_bytes))
        if not frames:
            raise ValueError(f"{name}: no AAC (ADTS) frame found. Convert it first to AAC-LC, 16 kHz, mono, ADTS.")
        ip = await self._require_ip(device)
        async with self._talk_lock:
            client = AqaraLanTalkClient(camera_ip=ip)
            if not await client.connect():
                raise ConnectionError(f"{device.name}: the camera refused the talk session")
            sent = 0
            try:
                loop = asyncio.get_running_loop()
                start = loop.time()
                for i, frame in enumerate(frames):
                    if not client.is_connected:
                        break
                    client.send_audio_frame(frame, i * AAC_FRAME_SAMPLES)
                    sent += 1
                    delay = start + (i + 1) * FRAME_DURATION - loop.time()
                    if delay > 0:
                        await asyncio.sleep(delay)
                await asyncio.sleep(PLAYBACK_DRAIN_DELAY)
            finally:
                await client.disconnect()
        seconds = round(sent * FRAME_DURATION, 1)
        self._s._audit({"action": "play_sound", "did": device.did, "name": device.name,  # noqa: SLF001
                        "file": name, "seconds": seconds})
        return seconds

    async def shutdown(self) -> None:
        for ctl in self._ptz.values():
            try:
                await ctl.async_shutdown()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("PTZ shutdown failed", exc_info=True)
        self._ptz.clear()
