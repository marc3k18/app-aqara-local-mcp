"""Offline tests: catalogue content from Aqara LANLink 0.5.4 and the local override folder."""

import importlib.util
import json
import pathlib

import pytest

from aqara_local_mcp import catalogue
from aqara_local_mcp.lanlink.coordinator import HubCoordinator
from aqara_local_mcp.lanlink.protocol import LANReport

ROOT = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_overrides():
    catalogue.apply_local_overrides(None)
    yield
    catalogue.apply_local_overrides(None)


def test_g350_privacy_toggle_is_a_button():
    meta = catalogue.describe("lumi.camera.agl010", "14.62.85")
    assert meta["known"] and meta["name"] == "Toggle privacy mode"
    assert catalogue.is_button(meta) and meta["press_value"] == "1" and meta["writable"]


@pytest.mark.parametrize("model", ["lumi.camera.agl005", "lumi.camera.agl010", "lumi.camera.agl013"])
def test_scheduled_sleep_switch_renamed(model):
    meta = catalogue.describe(model, "14.125.85")
    assert meta["name"] == "Scheduled sleep switch"
    assert meta["resource_code"] == "time_sleep_enable"


def test_g510_provisional_model_present():
    assert catalogue.model_entry("lumi.camera.agl017") is not None


def test_shipped_override_drops_apply():
    # switch_aus001 overrides.py drops the occupancy trait 6.160.33000.
    assert not catalogue.describe("lumi.switch.aus001", "6.160.33000")["known"]


def _write(folder, name, data):
    (folder / name).write_text(json.dumps(data) if not isinstance(data, str) else data)


def test_local_overrides(tmp_path):
    _write(tmp_path, "lumi.plug.maus01.json", {
        "traits": {"2.132.32920": {"name": "Relay"}},
        "settings": {"8.0.2096": None},
    })
    _write(tmp_path, "lumi.newthing.x1.json", {
        "display_name": "New thing", "traits": {"0.1.85": {"name": "Temperature", "unit": "C"}},
    })
    _write(tmp_path, "lumi.bad.json", "{not json")
    _write(tmp_path, "lumi.plug.maeu01.json", {"traits": {"2.132.32920": {"evil": 1}}})
    report = catalogue.apply_local_overrides(tmp_path)
    assert report.applied == ["lumi.newthing.x1.json", "lumi.plug.maus01.json"]
    assert report.new_models == ["lumi.newthing.x1"]
    assert set(report.errors) == {"lumi.bad.json", "lumi.plug.maeu01.json"}
    meta = catalogue.describe("lumi.plug.maus01", "2.132.32920.1")
    assert meta["name"] == "Relay" and meta["trait_code"]  # merged, not replaced
    assert not catalogue.describe("lumi.plug.maus01", "8.0.2096")["known"]
    assert catalogue.describe("lumi.newthing.x1", "0.1.85")["unit"] == "C"
    # Reapplying starts again from the shipped catalogue.
    catalogue.apply_local_overrides(None)
    assert catalogue.describe("lumi.plug.maus01", "2.132.32920")["name"] != "Relay"


def test_local_override_does_not_leak_to_sibling_models(tmp_path):
    shared = [m for m, e in catalogue._shipped()["models"].items()  # noqa: SLF001
              if e is catalogue._shipped()["models"].get("lumi.camera.agl010")]  # noqa: SLF001
    _write(tmp_path, "lumi.camera.agl010.json", {"settings": {"14.62.85": {"name": "Privacy"}}})
    catalogue.apply_local_overrides(tmp_path)
    assert catalogue.describe("lumi.camera.agl010", "14.62.85")["name"] == "Privacy"
    for other in shared:
        if other != "lumi.camera.agl010":
            assert catalogue.describe(other, "14.62.85")["name"] == "Toggle privacy mode"


def test_missing_folder_is_fine(tmp_path):
    report = catalogue.apply_local_overrides(tmp_path / "absent")
    assert report.applied == [] and report.errors == {}


def test_build_script_reads_overrides_without_running_them(tmp_path):
    spec = importlib.util.spec_from_file_location("build_catalogue", ROOT / "scripts" / "build_catalogue.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    f = tmp_path / "overrides.py"
    f.write_text(
        "import os\nos.system('false')\n"
        "OVERRIDES = {'5.160.33001': None}\n"
        "SETTINGS_OVERRIDES: dict = {'14.62.85': SettingSpec(rid='14.62.85', name='Toggle privacy mode', "
        "platform='button', press_value='1')}\n"
    )
    out = mod.read_overrides(f)
    assert out["traits"] == {"5.160.33001": None}
    assert out["settings"]["14.62.85"]["platform"] == "button"


def test_coordinator_tracks_first_report():
    hub = HubCoordinator("127.0.0.1", 1, "lumi1.aa", "u", "t")
    assert hub.has_received_report is False
    hub._dispatch_report(LANReport(did="lumi1.aa", sdid="", src="", time=0, values={}))  # noqa: SLF001
    assert hub.has_received_report is True


def test_camera_detection_settings_are_listed():
    rids = catalogue.model_settings("lumi.camera.agl010")
    assert "14.104.85" in rids and "14.136.85" in rids and "14.70.85" in rids
    assert "14.62.85" not in rids  # the privacy toggle is a button, it has no value
    meta = catalogue.describe("lumi.camera.agl010", "14.136.85")
    assert meta["name"] == "Person Detection Sensitivity"
    assert catalogue.options(meta) == ["Low", "Medium", "High"]


def test_switch_setting_on_off():
    meta = catalogue.describe("lumi.camera.agl010", "14.70.85")  # Motion detection switch
    assert catalogue.to_wire(meta, "on") == str(meta["on_value"])
    assert catalogue.to_wire(meta, "off") == str(meta["off_value"])
    assert catalogue.label_value(meta, meta["on_value"]).startswith("on")
    assert catalogue.to_wire(meta, "42") == "42"


def test_bundled_overrides_json_adds_settings_without_leaking():
    extra = json.loads((ROOT / "src/aqara_local_mcp/data/overrides.json").read_text())
    model, traits = next(iter(extra["models"].items()))
    rid = next(iter(traits))
    assert catalogue.describe(model, rid)["known"]
    shipped = json.loads((ROOT / "src/aqara_local_mcp/data/catalogue.json").read_text())["models"]
    # A model that shares its catalogue entry with others does not lend them its additions.
    for m, entry in extra["models"].items():
        for other, e in shipped.items():
            if other != m and other not in extra["models"] and m in shipped and e == shipped[m]:
                for r in entry:
                    assert not catalogue.describe(other, r)["known"] or r in shipped[other]["traits"]
