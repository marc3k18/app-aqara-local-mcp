"""Offline tests: camera IP, PTZ and speaker (no network, fake controller and talk client)."""

import json

import pytest

from aqara_local_mcp import camera
from aqara_local_mcp.config import Settings, _parse_camera_ips, _parse_hubs
from aqara_local_mcp.service import AqaraLocal, DeviceInfo, WriteRefused


def _settings(tmp_path, **over):
    base = dict(
        email="a@b.c", password="secret-pass", region="US", hubs=_parse_hubs(["lumi1.aa=10.0.0.2"]),
        state_dir=tmp_path, phone_id="X",
        allow_write=True, allow_sensitive=False, write_allowlist=[], port_scan=False,
        http_host="127.0.0.1", http_port=8790, http_token="t" * 43, audit_log=None,
        sensitive_allowlist=["lumi.cam"], sounds_dir=tmp_path / "sounds",
    )
    base.update(over)
    return Settings(**base)


def _cam(model="lumi.camera.gwpgl1", did="lumi.cam"):
    return DeviceInfo(did=did, name="Salon", model=model, room="", categories=[], parent="lumi1.aa",
                      online=True, firmware="")


class _Cloud:
    def __init__(self, traits=None, presets=None):
        self.traits = traits or []
        self.presets = presets or []
        self.trait_calls = []

    async def query_device_traits(self, token, did, paths):
        self.trait_calls.append(paths)
        return self.traits

    async def query_ptz_positions(self, token, did):
        return self.presets


def _svc(tmp_path, cloud=None, **over):
    svc = AqaraLocal(_settings(tmp_path, **over))
    svc._cloud = cloud or _Cloud()
    return svc


class _FakeCtl:
    def __init__(self):
        self.calls = []
        self.current_zoom = 1.0

    async def ptz_move(self, direction, *, continuous=False, duration=None):
        self.calls.append(("move", direction, continuous, duration))

    async def ptz_stop(self):
        self.calls.append(("stop",))

    async def goto_preset(self, position):
        self.calls.append(("preset", position))

    async def async_shutdown(self):
        pass


# ------------------------------------------------------------------ IP


def test_host_from_rtsp_keeps_only_the_private_ip():
    raw = json.dumps({"1536p": "rtsp://user:pa55@192.168.20.31:8554/ch1", "480p": "rtsp://user:pa55@192.168.20.31:8554/ch3"})
    assert camera.host_from_rtsp(raw) == "192.168.20.31"
    assert camera.host_from_rtsp("rtsp://u:p@8.8.8.8/ch1") is None
    assert camera.host_from_rtsp("") is None
    assert camera.host_from_rtsp("not a url") is None


def test_camera_ips_parsing_ignores_public_and_malformed():
    assert _parse_camera_ips(["lumi.a=192.168.1.5", "lumi.b=8.8.8.8", "junk", "lumi.c=nope"]) == {"lumi.a": "192.168.1.5"}


async def test_camera_ip_from_config_then_cloud(tmp_path):
    svc = _svc(tmp_path, camera_ips={"lumi.cam": "10.1.1.9"})
    assert await svc.cameras.camera_ip(_cam()) == "10.1.1.9"
    cloud = _Cloud(traits=[{"path": "7.136.20368", "value": "rtsp://u:p@192.168.5.7:8554/ch1"}])
    svc2 = _svc(tmp_path, cloud=cloud)
    assert await svc2.cameras.camera_ip(_cam()) == "192.168.5.7"
    assert await svc2.cameras.camera_ip(_cam()) == "192.168.5.7"
    assert len(cloud.trait_calls) == 1  # cached


# ------------------------------------------------------------------ PTZ


def test_ptz_features_known_models():
    cams = camera.Cameras.__new__(camera.Cameras)
    assert camera.ptz_cmd.PAN_TILT in cams.ptz_features(_cam("lumi.camera.gwpgl1"))
    assert cams.ptz_features(_cam("lumi.camera.agl002")) == frozenset()


async def test_ptz_nudge_move_and_presets(tmp_path):
    svc = _svc(tmp_path, cloud=_Cloud(presets=[{"name": "Porte", "position": "abc"}]))
    ctl = _FakeCtl()
    svc.cameras._ptz["lumi.cam"] = ctl
    assert await svc.cameras.ptz(_cam(), "left") == "left"
    assert await svc.cameras.ptz(_cam(), "up", duration=60) == "up for 10s"
    assert await svc.cameras.ptz(_cam(), "preset", "porte") == "preset 'Porte'"
    assert ctl.calls == [("move", "left", False, None), ("move", "up", True, 10.0), ("preset", "abc")]
    with pytest.raises(LookupError):
        await svc.cameras.ptz(_cam(), "preset", "garage")
    with pytest.raises(LookupError):
        await svc.cameras.ptz(_cam(), "spin")


async def test_ptz_refused_without_write_rights(tmp_path):
    svc = _svc(tmp_path, allow_write=False)
    svc.cameras._ptz["lumi.cam"] = _FakeCtl()
    with pytest.raises(WriteRefused):
        await svc.cameras.ptz(_cam(), "left")
    svc2 = _svc(tmp_path, sensitive_allowlist=[])
    svc2.cameras._ptz["lumi.cam"] = _FakeCtl()
    with pytest.raises(WriteRefused):
        await svc2.cameras.ptz(_cam(), "left")


async def test_ptz_unknown_model_refused(tmp_path):
    svc = _svc(tmp_path)
    with pytest.raises(camera.PtzError):
        await svc.cameras.ptz(_cam("lumi.camera.agl002"), "left")


# ------------------------------------------------------------------ speaker


def _adts_frame(payload=b"\x00" * 10):
    length = 7 + len(payload)
    # AAC-LC, 16 kHz (index 8), mono, no CRC.
    header = bytes([0xFF, 0xF1, (1 << 6) | (8 << 2), (1 << 6) | ((length >> 11) & 0x3),
                    (length >> 3) & 0xFF, ((length & 0x7) << 5) | 0x1F, 0xFC])
    return header + payload


class _FakeTalk:
    instances = []

    def __init__(self, camera_ip):
        self.ip = camera_ip
        self.frames = []
        self.closed = False
        _FakeTalk.instances.append(self)

    @property
    def is_connected(self):
        return not self.closed

    async def connect(self):
        return True

    def send_audio_frame(self, frame, ts):
        self.frames.append((frame, ts))

    async def disconnect(self):
        self.closed = True


async def test_play_sound_sends_frames(tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "AqaraLanTalkClient", _FakeTalk)
    monkeypatch.setattr(camera, "PLAYBACK_DRAIN_DELAY", 0)
    monkeypatch.setattr(camera, "FRAME_DURATION", 0)
    svc = _svc(tmp_path, camera_ips={"lumi.cam": "10.1.1.9"})
    (tmp_path / "sounds").mkdir()
    (tmp_path / "sounds" / "bip.aac").write_bytes(_adts_frame() * 3)
    assert svc.cameras.list_sounds() == ["bip.aac"]
    await svc.cameras.play_sound(_cam(), "bip.aac")
    talk = _FakeTalk.instances[-1]
    assert talk.ip == "10.1.1.9" and len(talk.frames) == 3 and talk.closed
    assert [ts for _, ts in talk.frames] == [0, 1024, 2048]


async def test_play_sound_refuses_paths_outside_and_non_aac(tmp_path):
    svc = _svc(tmp_path, camera_ips={"lumi.cam": "10.1.1.9"})
    (tmp_path / "sounds").mkdir()
    (tmp_path / "secret.aac").write_bytes(_adts_frame())
    (tmp_path / "sounds" / "song.mp3").write_bytes(b"ID3" + b"\x00" * 50)
    with pytest.raises(PermissionError):
        await svc.cameras.play_sound(_cam(), "../secret.aac")
    with pytest.raises(ValueError):
        await svc.cameras.play_sound(_cam(), "song.mp3")
    with pytest.raises(LookupError):
        await svc.cameras.play_sound(_cam("lumi.plug.maus01"), "song.mp3")


async def test_play_sound_refused_when_writes_off(tmp_path):
    svc = _svc(tmp_path, allow_write=False)
    with pytest.raises(WriteRefused):
        await svc.cameras.play_sound(_cam(), "bip.aac")


def test_adts_helper_is_valid():
    from aqara_local_mcp.talk.protocol import extract_adts_frames
    assert len(extract_adts_frames(_adts_frame() * 2)) == 2
