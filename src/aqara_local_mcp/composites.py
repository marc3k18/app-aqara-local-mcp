# The codecs below come from Aqara LANLink by Dan Gibson (absent42), MIT license.
# Source : https://github.com/absent42/Aqara-LANLink (commit 4f972bb1899e0bf0fd351e7ab3aceea7dc66b016)
# custom_components/aqara_lanlink/device/composites/codecs.py, adapted: no Home Assistant,
# times are "HH:MM" strings instead of datetime.time. See NOTICE.md.

"""Composite settings: one resource id that packs several fields.

Camera schedules (``{"starttime","endtime","repeat"}``), indicator light windows
packed in one integer, detection regions (``{"detect_region": ...}``)... The
catalogue marks such a setting with ``"composite": "<codec>"``. Each codec turns
the wire value into a dict of named fields and back, so a client can change one
field (``{"start": "22:00"}``) without rebuilding the whole value by hand.

The bit layouts are the ones upstream verified on live devices: do not change them.
"""

from __future__ import annotations

import json
import re
from typing import Any

_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_REPEAT = re.compile(r"^[01]{7}$")


def _mins_to_hhmm(m: int) -> str:
    h, mm = divmod(int(m), 60)
    return f"{h % 24:02d}:{mm:02d}"


def _hhmm_to_mins(value: Any) -> int:
    m = _HHMM.match(str(value).strip())
    if not m:
        raise ValueError(f"time must be HH:MM, got {value!r}")
    return int(m.group(1)) * 60 + int(m.group(2))


def _hhmm(value: Any) -> str:
    return _mins_to_hhmm(_hhmm_to_mins(value))


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    low = str(value).strip().lower()
    if low in ("1", "true", "on", "yes"):
        return True
    if low in ("0", "false", "off", "no"):
        return False
    raise ValueError(f"expected true or false, got {value!r}")


def _int(value: Any, lo: int, hi: int, name: str) -> int:
    v = int(value)
    if not lo <= v <= hi:
        raise ValueError(f"{name} must be between {lo} and {hi}, got {v}")
    return v


class Codec:
    name = ""
    fields: dict[str, str] = {}  # field -> short description

    def decode(self, wire: str) -> dict[str, Any]:
        raise NotImplementedError

    def encode(self, f: dict[str, Any]) -> str:
        raise NotImplementedError

    def defaults(self) -> dict[str, Any]:
        raise NotImplementedError


class PackedPeriod(Codec):
    """Time window in one integer: ``(start_min << 12) | (end_min << 1) | disabled``."""

    name = "packed_period"
    fields = {"start": "HH:MM", "end": "HH:MM", "enabled": "true or false"}

    def decode(self, wire: str) -> dict[str, Any]:
        w = int(wire)
        return {"start": _mins_to_hhmm(w >> 12), "end": _mins_to_hhmm((w >> 1) & 0x7FF), "enabled": (w & 1) == 0}

    def encode(self, f: dict[str, Any]) -> str:
        return str((_hhmm_to_mins(f["start"]) << 12) | (_hhmm_to_mins(f["end"]) << 1) | (0 if _bool(f["enabled"]) else 1))

    def defaults(self) -> dict[str, Any]:
        return {"start": "00:00", "end": "23:59", "enabled": True}


class Brightness(Codec):
    """Colour and black and white brightness in one integer: ``(bw << 16) | colour``, 0 = auto."""

    name = "brightness"
    fields = {"auto": "true or false", "colour": "0 to 100 (%)", "bw": "0 to 100 (%)"}

    def decode(self, wire: str) -> dict[str, Any]:
        w = int(wire)
        if w == 0:
            return {**self.defaults(), "auto": True}
        return {"auto": False, "colour": w & 0xFFFF, "bw": (w >> 16) & 0xFFFF}

    def encode(self, f: dict[str, Any]) -> str:
        if _bool(f.get("auto", False)):
            return "0"
        colour = _int(f["colour"], 0, 100, "colour")
        bw = _int(f["bw"], 0, 100, "bw")
        return str((bw << 16) | colour)

    def defaults(self) -> dict[str, Any]:
        return {"auto": True, "colour": 100, "bw": 100}


class ScheduleJson(Codec):
    """Weekly schedule: ``{"starttime": "HH:MM", "endtime": "HH:MM", "repeat": [7 x 0/1]}``."""

    name = "schedule_json"
    fields = {"start": "HH:MM", "end": "HH:MM",
              "repeat": "7 characters of 0/1, one per day (as the device orders them, usually Monday first)"}

    def decode(self, wire: str) -> dict[str, Any]:
        d = json.loads(wire)
        repeat = "".join(str(int(b)) for b in d["repeat"])
        if not _REPEAT.match(repeat):
            raise ValueError(f"repeat must be 7 characters of 0/1, got {repeat!r}")
        return {"start": _hhmm(d["starttime"]), "end": _hhmm(d["endtime"]), "repeat": repeat}

    def encode(self, f: dict[str, Any]) -> str:
        repeat = str(f["repeat"])
        if not _REPEAT.match(repeat):
            raise ValueError(f"repeat must be 7 characters of 0/1, got {repeat!r}")
        return json.dumps({"starttime": _hhmm(f["start"]), "endtime": _hhmm(f["end"]),
                           "repeat": [int(c) for c in repeat]})

    def defaults(self) -> dict[str, Any]:
        return {"start": "00:00", "end": "23:59", "repeat": "1111111"}


class RegionJson(Codec):
    """Detection region bitmap: ``{"detect_region": <hex string or int array>}``.

    Only the envelope is removed: the bitmap itself is a grid, not something to
    edit field by field. Copy a region from one camera to another, or back it up.
    """

    name = "region_json"
    fields = {"region": "the bitmap: a hex string, or a JSON array of integers"}

    def decode(self, wire: str) -> dict[str, Any]:
        inner = json.loads(wire)["detect_region"]
        return {"region": inner if isinstance(inner, str) else json.dumps(inner)}

    def encode(self, f: dict[str, Any]) -> str:
        v = f["region"]
        if isinstance(v, (list, dict)):
            return json.dumps({"detect_region": v})
        v = str(v).strip()
        return json.dumps({"detect_region": json.loads(v) if v[:1] in "[{" else v})

    def defaults(self) -> dict[str, Any]:
        return {"region": ""}


class BboxRegionJson(Codec):
    """Rectangle region in grid units: ``{"x_begin","x_end","y_begin","y_end"}`` (0 to 15)."""

    name = "bbox_region_json"
    _KEYS = ("x_begin", "x_end", "y_begin", "y_end")
    fields = {k: "0 to 15 (grid units)" for k in _KEYS}

    def decode(self, wire: str) -> dict[str, Any]:
        d = json.loads(wire)
        return {k: int(d[k]) for k in self._KEYS}

    def encode(self, f: dict[str, Any]) -> str:
        return json.dumps({k: _int(f[k], 0, 15, k) for k in self._KEYS})

    def defaults(self) -> dict[str, Any]:
        return {"x_begin": 0, "x_end": 8, "y_begin": 0, "y_end": 8}


class PtzPresetJson(Codec):
    """Pan and tilt preset position: ``{"mode","x","y"}`` (x and y 999 = not set)."""

    name = "ptz_preset_json"
    fields = {"mode": "0 to 10", "x": "0 to 999", "y": "0 to 999"}

    def decode(self, wire: str) -> dict[str, Any]:
        d = json.loads(wire)
        return {k: int(d[k]) for k in ("mode", "x", "y")}

    def encode(self, f: dict[str, Any]) -> str:
        return json.dumps({"mode": _int(f["mode"], 0, 10, "mode"), "x": _int(f["x"], 0, 999, "x"),
                           "y": _int(f["y"], 0, 999, "y")})

    def defaults(self) -> dict[str, Any]:
        return {"mode": 0, "x": 999, "y": 999}


class MaskRegionsJson(Codec):
    """Privacy masks: ``{"regions": [{"color": <int>, "rect": [x, y, width, height]}], "visible": 0|1}``.

    Rectangles are in pixels of the camera picture (seen on a Doorbell G4: 1920 x 1080).
    ``masks`` replaces the whole list; an empty list removes every mask.
    """

    name = "mask_regions_json"
    fields = {"masks": "list of [x, y, width, height] in picture pixels; replaces all masks, [] removes them",
              "visible": "true or false: masks applied to the picture"}
    _BLACK = -16777216
    _MAX = 10

    def decode(self, wire: str) -> dict[str, Any]:
        d = json.loads(wire)
        return {"masks": [[int(n) for n in r["rect"]] for r in d.get("regions") or []],
                "visible": bool(int(d.get("visible", 1)))}

    def encode(self, f: dict[str, Any]) -> str:
        masks = f["masks"]
        if isinstance(masks, str):
            masks = json.loads(masks)
        if not isinstance(masks, list) or len(masks) > self._MAX:
            raise ValueError(f"masks must be a list of at most {self._MAX} rectangles")
        regions = []
        for rect in masks:
            if not isinstance(rect, (list, tuple)) or len(rect) != 4:
                raise ValueError("each mask is [x, y, width, height]")
            x, y = _int(rect[0], 0, 8192, "x"), _int(rect[1], 0, 8192, "y")
            w, h = _int(rect[2], 1, 8192, "width"), _int(rect[3], 1, 8192, "height")
            regions.append({"color": self._BLACK, "rect": [x, y, w, h]})
        return json.dumps({"regions": regions, "visible": 1 if _bool(f.get("visible", True)) else 0},
                          separators=(",", ":"))

    def defaults(self) -> dict[str, Any]:
        return {"masks": [], "visible": True}


class FeederPlan(Codec):
    """Pet feeder schedule: comma separated entries of 10 hex digits, ``DDHHMMPP00``.

    ``DD`` is a bit mask of the days (Monday = bit 0 ... Sunday = bit 6, ``7F`` = every day),
    ``HH`` and ``MM`` the time, ``PP`` the number of portions. Layout documented by zigbee2mqtt
    for the Aqara feeder C1 and seen as such in the Aqara app page of the device.
    ``plan`` replaces the whole schedule; an empty list removes every feeding.
    """

    name = "feeder_plan"
    fields = {"plan": 'list of {"days": "everyday" or a list among mon tue wed thu fri sat sun, '
                      '"time": "HH:MM", "portions": 1 to 60}; replaces the whole schedule'}
    _DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    _MAX = 32

    def decode(self, wire: str) -> dict[str, Any]:
        plan = []
        for part in filter(None, (p.strip() for p in wire.split(","))):
            if not re.fullmatch(r"[0-9A-Fa-f]{10}", part):
                raise ValueError(f"bad feeder plan entry {part!r}")
            mask, hour, minute, portions = (int(part[i:i + 2], 16) for i in (0, 2, 4, 6))
            days: Any = "everyday" if mask & 0x7F == 0x7F else [d for i, d in enumerate(self._DAYS) if mask >> i & 1]
            plan.append({"days": days, "time": f"{hour:02d}:{minute:02d}", "portions": portions})
        return {"plan": plan}

    def encode(self, f: dict[str, Any]) -> str:
        plan = f["plan"]
        if isinstance(plan, str):
            plan = json.loads(plan)
        if not isinstance(plan, list) or len(plan) > self._MAX:
            raise ValueError(f"plan must be a list of at most {self._MAX} feedings")
        out = []
        for entry in plan:
            if not isinstance(entry, dict) or "time" not in entry or "portions" not in entry:
                raise ValueError('each feeding is {"days": ..., "time": "HH:MM", "portions": n}')
            days = entry.get("days", "everyday")
            if isinstance(days, str):
                days = list(self._DAYS) if days.strip().lower() in ("everyday", "every day", "all") \
                    else [d for d in re.split(r"[,\s]+", days.strip().lower()) if d]
            mask = 0
            for day in days:
                key = str(day).strip().lower()[:3]
                if key not in self._DAYS:
                    raise ValueError(f"unknown day {day!r}; days are {list(self._DAYS)}")
                mask |= 1 << self._DAYS.index(key)
            if not mask:
                raise ValueError("a feeding needs at least one day")
            mins = _hhmm_to_mins(entry["time"])
            out.append(f"{mask:02X}{mins // 60:02X}{mins % 60:02X}{_int(entry['portions'], 1, 60, 'portions'):02X}00")
        return ",".join(out)

    def defaults(self) -> dict[str, Any]:
        return {"plan": []}


CODECS: dict[str, Codec] = {c.name: c for c in (PackedPeriod(), Brightness(), ScheduleJson(), RegionJson(),
                                                 BboxRegionJson(), PtzPresetJson(), MaskRegionsJson(), FeederPlan())}


def codec_for(meta: dict[str, Any]) -> Codec | None:
    return CODECS.get(str(meta.get("composite") or ""))


def decode(meta: dict[str, Any], wire: Any) -> dict[str, Any] | None:
    """Fields of a composite value, or None when the value does not decode."""
    codec = codec_for(meta)
    if codec is None or wire in (None, ""):
        return None
    try:
        return codec.decode(str(wire))
    except (ValueError, KeyError, TypeError):
        return None


def merge(meta: dict[str, Any], current: Any, changes: dict[str, Any]) -> str:
    """Wire value with ``changes`` applied over the current fields.

    When the current value is unknown (never read, or does not decode), every field
    must be given: guessing the others could, for example, widen a camera schedule.
    Raises ValueError on an unknown or missing field or a bad value.
    """
    codec = codec_for(meta)
    if codec is None:
        raise ValueError("not a composite setting")
    unknown = sorted(set(changes) - set(codec.fields))
    if unknown:
        raise ValueError(f"unknown field(s) {unknown}; fields are {sorted(codec.fields)}")
    base = decode(meta, current)
    if base is None:
        missing = sorted(set(codec.fields) - set(changes))
        if missing:
            raise ValueError(f"current value unknown: give every field, missing {missing}")
        base = {}
    return codec.encode({**base, **changes})


def field_changes(meta: dict[str, Any], value: str) -> dict[str, Any] | None:
    """Parse ``value`` as a field change for a composite setting.

    Returns the dict when ``value`` is a JSON object whose keys are all fields of the
    setting's codec; otherwise None (the value is then written as is, for example a
    whole ``{"detect_region": ...}`` copied from another camera).
    """
    codec = codec_for(meta)
    if codec is None or not str(value).strip().startswith("{"):
        return None
    try:
        obj = json.loads(value)
    except ValueError:
        return None
    if isinstance(obj, dict) and obj and set(obj) <= set(codec.fields):
        return obj
    return None
