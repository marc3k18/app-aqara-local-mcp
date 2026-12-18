"""Offline tests: composite settings, settings borrowed from other projects, light effects."""

import asyncio
import json

import pytest

from aqara_local_mcp import catalogue, composites
from aqara_local_mcp.config import Settings, _parse_hubs
from aqara_local_mcp.lanlink._compat import Effect
from aqara_local_mcp.service import AqaraLocal, DeviceInfo, WriteRefused


def _settings(**over):
    base = dict(
        email="a@b.c", password="secret-pass", region="US", hubs=_parse_hubs(["lumi1.aa=10.0.0.2"]),
        state_dir=__import__("pathlib").Path("/tmp/aqara-test"), phone_id="X",
        allow_write=False, allow_sensitive=False, write_allowlist=[], port_scan=False,
        http_host="127.0.0.1", http_port=8790, http_token="t" * 43, audit_log=None,
    )
    base.update(over)
    return Settings(**base)


def _device(model, did="lumi.1"):
    return DeviceInfo(did=did, name="Dev", model=model, room="", categories=[], parent="lumi1.aa",
                      online=True, firmware="")


class _Hub:
    did = "lumi1.aa"
    connected = True

    def __init__(self):
        self.sent = []

    async def async_write(self, did, model, values, parent_did=""):
        self.sent.extend((spec.name, v) for spec, v in values.items())


# ---------------------------------------------------------------- composites

def test_packed_period_round_trip():
    meta = {"composite": "packed_period"}
    wire = composites.CODECS["packed_period"].encode({"start": "22:00", "end": "06:30", "enabled": True})
    assert int(wire) == (22 * 60 << 12) | (6 * 60 + 30 << 1)
    assert composites.decode(meta, wire) == {"start": "22:00", "end": "06:30", "enabled": True}
    off = composites.merge(meta, wire, {"enabled": False})
    assert composites.decode(meta, off) == {"start": "22:00", "end": "06:30", "enabled": False}


def test_schedule_json_merge_keeps_other_fields():
    meta = {"composite": "schedule_json"}
    cur = json.dumps({"starttime": "08:00", "endtime": "18:00", "repeat": [1, 1, 1, 1, 1, 0, 0]})
    new = json.loads(composites.merge(meta, cur, {"end": "20:15"}))
    assert new == {"starttime": "08:00", "endtime": "20:15", "repeat": [1, 1, 1, 1, 1, 0, 0]}
    with pytest.raises(ValueError):
        composites.merge(meta, cur, {"repeat": "11"})
    with pytest.raises(ValueError):
        composites.merge(meta, cur, {"start": "25:00"})
    with pytest.raises(ValueError):
        composites.merge(meta, cur, {"colour": 3})


def test_merge_refuses_partial_change_when_current_unknown():
    meta = {"composite": "schedule_json"}
    with pytest.raises(ValueError, match="current value unknown"):
        composites.merge(meta, None, {"start": "22:00"})
    full = composites.merge(meta, None, {"start": "22:00", "end": "23:00", "repeat": "1111111"})
    assert json.loads(full)["starttime"] == "22:00"


def test_region_json_only_unwraps():
    meta = {"composite": "region_json"}
    assert composites.decode(meta, '{"detect_region": "ffff00"}') == {"region": "ffff00"}
    assert json.loads(composites.merge(meta, None, {"region": "[1, 2]"})) == {"detect_region": [1, 2]}


def test_field_changes_tells_fields_from_a_whole_value():
    meta = {"composite": "region_json"}
    assert composites.field_changes(meta, '{"region": "00"}') == {"region": "00"}
    # A whole value copied from another camera is written as is.
    assert composites.field_changes(meta, '{"detect_region": "00"}') is None
    assert composites.field_changes({"name": "x"}, '{"region": "00"}') is None


def test_brightness_codec():
    meta = {"composite": "brightness"}
    assert composites.decode(meta, "0")["auto"] is True
    wire = composites.merge(meta, "0", {"auto": False, "colour": 40, "bw": 70})
    assert composites.decode(meta, wire) == {"auto": False, "colour": 40, "bw": 70}


@pytest.mark.parametrize("model,rid,codec", [
    ("lumi.camera.acn010", "14.106.85", "region_json"),
    ("lumi.camera.acn010", "14.107.85", "schedule_json"),
    ("lumi.camera.agl005", "14.21.85", "packed_period"),
    ("lumi.camera.agl005", "4.190.700", "schedule_json"),
])
def test_catalogue_marks_composites(model, rid, codec):
    meta = catalogue.describe(model, rid)
    assert meta["known"] and meta["kind"] == "setting" and meta["composite"] == codec and meta["writable"]
    assert rid in catalogue.model_settings(model)


def test_local_override_accepts_known_codec_only(tmp_path):
    (tmp_path / "lumi.camera.acn010.json").write_text(json.dumps(
        {"settings": {"14.21.85": {"name": "LED off window", "composite": "packed_period"}}}))
    (tmp_path / "lumi.camera.agl005.json").write_text(json.dumps(
        {"settings": {"14.21.85": {"composite": "nope"}}}))
    report = catalogue.apply_local_overrides(tmp_path)
    try:
        assert report.applied == ["lumi.camera.acn010.json"]
        assert "lumi.camera.agl005.json" in report.errors
        assert catalogue.describe("lumi.camera.acn010", "14.21.85")["composite"] == "packed_period"
    finally:
        catalogue.apply_local_overrides(None)


def test_composite_write_goes_through_safeguards():
    svc = AqaraLocal(_settings(allow_write=True, sensitive_allowlist=["lumi.1"]))
    hub = _Hub()
    svc.hubs = {"lumi1.aa": hub}
    cam = _device("lumi.camera.agl005")
    meta = catalogue.describe(cam.model, "14.21.85")
    wire = composites.merge(meta, None, {"start": "21:00", "end": "07:00", "enabled": True})
    asyncio.run(svc.write(cam, "14.21.85", meta, wire))
    assert hub.sent == [("14.21.85", wire)]
    # Same camera, not allowed as a sensitive device: refused.
    svc = AqaraLocal(_settings(allow_write=True))
    svc.hubs = {"lumi1.aa": _Hub()}
    with pytest.raises(WriteRefused):
        asyncio.run(svc.write(cam, "14.21.85", meta, wire))


# ------------------------------------------------- settings from other projects

@pytest.mark.parametrize("model,rid,writable", [
    ("lumi.camera.gwpgl1", "14.1.111", True),       # G3 ring alarm bell (ha-aqara-devices)
    ("lumi.camera.gwpgl1", "14.121.85", True),      # G3 cruise
    ("lumi.camera.gwpgl1", "13.96.85", False),      # G3 last gesture
    ("lumi.camera.agl002", "14.68.85", True),       # G4 image flip
    ("lumi.camera.agl002", "13.12.85", False),      # G4 doorbell ring event
    ("lumi.gateway.agl004", "14.1.111", False),     # M3 alarm status
    ("lumi.sensor_smoke.acn03", "8.0.2232", False),
    ("lumi.sensor_smoke.acn03", "0.5.85", False),
    ("lumi.sensor_magnet.aq2", "8.0.2001", False),  # battery level (XiaomiGateway3)
    ("lumi.motion.agl001", "4.72.85", False),       # FP2 AI person detection
])
def test_borrowed_settings(model, rid, writable):
    meta = catalogue.describe(model, rid)
    assert meta["known"] and meta["kind"] == "setting" and bool(meta["writable"]) is writable
    assert meta["source"]
    assert rid in catalogue.model_settings(model)


def test_borrowed_settings_stay_on_their_model():
    assert not catalogue.describe("lumi.camera.acn010", "14.121.85")["known"]
    assert not catalogue.describe("lumi.plug.maeu01", "8.0.2001")["known"]


def test_read_only_borrowed_setting_is_refused():
    svc = AqaraLocal(_settings(allow_write=True))
    with pytest.raises(WriteRefused, match="read-only"):
        svc.check_write(_device("lumi.sensor_smoke.acn03"), catalogue.describe("lumi.sensor_smoke.acn03", "8.0.2232"))


# ---------------------------------------------------------------- light effects

class _Cloud:
    def __init__(self):
        self.runs = []

    async def query_custom_actions(self, token, action_id, *, device_model, user_device_id):
        if action_id == "new_dynamic_scene_mode":
            return {"DefaultCustomActions": [
                {"customName": "Reading", "seqId": None,
                 "value": json.dumps({"colour_temperature": 250, "light_level": 80})}]}
        return {"UserCustomActions": [{"customName": "Rainbow", "seqId": 12}], "DefaultCustomActions": []}

    async def run_sequence(self, token, *, did, seq_id):
        self.runs.append((did, seq_id))


def _light_service(**over):
    svc = AqaraLocal(_settings(**over))
    svc._cloud = _Cloud()  # noqa: SLF001
    svc._token = "tok"  # noqa: SLF001
    hub = _Hub()
    svc.hubs = {"lumi1.aa": hub}
    return svc, hub


def test_light_effects_listed():
    svc, _ = _light_service()
    effects = asyncio.run(svc.light_effects(_device("lumi.light.agl005")))
    assert [(e.name, e.seq_id) for e in effects] == [("Reading", None), ("Rainbow", "12")]
    assert effects[0].color_temp_kelvin == 4000 and effects[0].brightness_pct == 80
    with pytest.raises(LookupError):
        asyncio.run(svc.light_effects(_device("lumi.sensor_magnet.aq2")))


def test_static_effect_written_over_lan():
    svc, hub = _light_service(allow_write=True)
    via = asyncio.run(svc.run_light_effect(_device("lumi.light.agl005"),
                                           Effect(name="Reading", color_temp_kelvin=4000, brightness_pct=80)))
    assert via == "lan"
    assert hub.sent == [("2.132.32920", "1"), ("2.134.32927", "250"), ("2.133.32923", "80")]
    assert svc._cloud.runs == []  # noqa: SLF001


def test_dynamic_effect_runs_in_cloud_after_lan_on():
    svc, hub = _light_service(allow_write=True)
    via = asyncio.run(svc.run_light_effect(_device("lumi.light.agl005"), Effect(name="Rainbow", seq_id="12")))
    assert via == "cloud"
    assert hub.sent == [("2.132.32920", "1")]
    assert svc._cloud.runs == [("lumi.1", "12")]  # noqa: SLF001


def test_effect_refused_when_writes_disabled():
    svc, hub = _light_service()
    with pytest.raises(WriteRefused):
        asyncio.run(svc.run_light_effect(_device("lumi.light.agl005"), Effect(name="Rainbow", seq_id="12")))
    assert hub.sent == [] and svc._cloud.runs == []  # noqa: SLF001


def test_mask_regions_json():
    meta = {"composite": "mask_regions_json"}
    wire = '{"regions":[{"color":-16777216,"rect":[1680,360,120,120]}],"visible":1}'
    assert composites.decode(meta, wire) == {"masks": [[1680, 360, 120, 120]], "visible": True}
    out = json.loads(composites.merge(meta, wire, {"masks": [[0, 0, 100, 50], [10, 20, 30, 40]]}))
    assert out == {"regions": [{"color": -16777216, "rect": [0, 0, 100, 50]},
                               {"color": -16777216, "rect": [10, 20, 30, 40]}], "visible": 1}
    assert json.loads(composites.merge(meta, wire, {"visible": False}))["visible"] == 0
    assert json.loads(composites.merge(meta, wire, {"masks": []}))["regions"] == []
    with pytest.raises(ValueError):
        composites.merge(meta, wire, {"masks": [[0, 0, 0, 10]]})
    with pytest.raises(ValueError):
        composites.merge(meta, wire, {"masks": [[0, 0, 10]]})
    assert composites.field_changes(meta, '{"masks": []}') == {"masks": []}
    # A whole value is still written as is.
    assert composites.field_changes(meta, wire) is None
    from aqara_local_mcp import catalogue
    models = catalogue._shipped()["models"]
    for model in ("lumi.camera.acn010", "lumi.camera.agl002", "lumi.camera.agl005"):
        assert models[model]["traits"]["14.127.85"]["composite"] == "mask_regions_json"
