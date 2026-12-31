"""Offline tests: names from Aqara's data model specification, and hidden secrets."""

import json
import pathlib

import pytest

from aqara_local_mcp import catalogue

ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA = ROOT / "src" / "aqara_local_mcp" / "data" / "official_traits.json"


@pytest.fixture(autouse=True)
def _reset_overrides():
    catalogue.apply_local_overrides(None)
    yield
    catalogue.apply_local_overrides(None)


def test_table_is_shipped_and_sourced():
    data = json.loads(DATA.read_text(encoding="utf-8"))
    assert "aqara-developer-docs" in data["_source"]
    assert len(data["traits"]) > 1000


@pytest.mark.parametrize(("trait_id", "code"), [
    (20581, "RadarWakeupEnable"), (20712, "MotionAlarmEvent"), (20713, "MotionAlarmEnable"),
    (20714, "StayDetectionEvent"), (20715, "StayDetectionEnable"), (20738, "SmartWakeEnabled"),
    (21144, "DetectionDistanceRange"), (21145, "DeviceBaseType"), (21146, "DNDMinTimeDiff"),
    (21147, "AutoMotorStrengthEnabled"), (21148, "WakeDistanceAutoAdjust"),
    (21149, "AutomaticTravelCalibration"), (21150, "ScreenShape"), (21151, "ScreenResolution"),
])
def test_traits_added_in_december_2026(trait_id, code):
    assert catalogue.official(trait_id)["trait_code"] == code


def test_unknown_path_named_from_official_table_read_only():
    # Seen on a G5 Pro family camera (lumi.models.4447_12321), not in the LANLink catalogue.
    meta = catalogue.describe("lumi.models.4447_12321", "14.280.20714")
    assert meta["known"] and meta["official"]
    assert meta["trait_code"] == "StayDetectionEvent"
    assert meta["writable"] is False


def test_official_enum_labels():
    meta = catalogue.describe("lumi.models.4447_12321", "2.120.20426")
    assert meta["trait_code"] == "InfraredNightVisionSetting"
    assert catalogue.label_value(meta, "2").startswith("Auto")


def test_official_boolean_shown_as_on_off():
    meta = catalogue.describe("lumi.models.4447_12321", "2.120.20500")
    assert meta["data_type"] == "bool"
    assert catalogue.label_value(meta, "1") == "on (1)"


def test_catalogue_wins_over_official_table():
    meta = catalogue.describe("lumi.camera.agl010", "14.62.85")
    assert meta["name"] == "Toggle privacy mode" and not meta.get("official")


def test_generic_lanlink_name_wins_over_official_table():
    generic = catalogue._data()["generic_by_group_resource"]  # noqa: SLF001
    key = next(iter(generic))
    meta = catalogue.describe("no.such.model", f"1.{key}")
    assert not meta.get("official") and not meta["known"]


@pytest.mark.parametrize("path", ["1.0.20300", "7.136.20368", "2.0.20454", "1.0.20308"])
def test_secret_values_are_hidden(path):
    meta = catalogue.describe("lumi.models.4447_12321", path)
    assert meta.get("secret")
    assert catalogue.label_value(meta, "rtsp://user:pass@192.168.1.2/live") == catalogue.HIDDEN


def test_secret_hidden_even_without_any_name():
    meta = catalogue.describe("no.such.model", "9.9.20300")
    assert catalogue.label_value(meta, "00112233445566778899") == catalogue.HIDDEN


def test_wifi_hotspot_password_setting_hidden():
    hits = [(m, p) for m, e in catalogue._data()["models"].items()  # noqa: SLF001
            for p, t in e["traits"].items() if t.get("resource_code") == "WiFi_hotspot_password"]
    assert hits
    model, path = hits[0]
    assert catalogue.label_value(catalogue.describe(model, path), "hunter22") == catalogue.HIDDEN


def test_harmless_lookalikes_not_hidden():
    for trait_id in (32972, 21109, 20718, 20882):  # IRKey, MaxAqaraPINCodeLength, PasswordReminder, level
        meta = catalogue.describe("no.such.model", f"1.0.{trait_id}")
        assert not meta.get("secret"), trait_id
    assert catalogue.label_value(catalogue.describe("no.such.model", "1.0.20095"), "41.5") == "41.5"
