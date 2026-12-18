#!/usr/bin/env python3
"""Turn the Aqara app automation catalogue into ``overrides.json`` entries.

The Aqara app lists, for every device, the triggers and actions it offers to
automations (``aqara_automation_catalog`` shows them). Each one names the
resource ids it reads or writes. This script keeps the resource ids the MCP
does not know yet for a model and writes one catalogue entry for each.

Input (``--dump``): ``{model: [[kind, definition_id, name, [rids], [params]], ...]}``
with kind "t" (trigger) or "a" (action) and params ``{"n": name, "e": enum JSON,
"lo": min, "hi": max, "u": unit, "id": param id}``.
``--known``: ``{model: [resource ids the MCP already shows]}``.
Output: ``{model: {rid: entry}}`` ready to merge under ``models`` in overrides.json.

Triggers become read-only entries. Actions become writable entries; the value
to write is taken from the app's own option list when it gives one, and is
otherwise left to the caller (the ``source`` field says so).
"""
from __future__ import annotations

import argparse
import json
import re
import sys

SOURCE = "Aqara app automation catalogue"
# Option lists that are the same for every account. Others (playlists, faces, users) are personal.
PUBLIC_ENUMS = {"PD.enum", "PD.alarmIndex", "PD.musicIndex", "PD.custom_handle"}
# Names for resource ids that several actions share, or whose app wording reads badly on its own.
NAMES = {
    "14.1.111": "Alarm sound playing",
    "14.3.111": "Ringtone playing",
    "14.9.111": "Stop ringtone and light",
    "14.7.111": "Night light",
    "8.0.2385": "Interrupt delayed actions",
    "8.0.2108": "Restart the device",
    "4.9.85": "Away mode",
    "4.18.85": "Do Not Disturb mode",
    "4.17.85": "Linked lock/unlock",
    "4.19.85": "Mouth and nose covering detection (AI Lab)",
    "4.73.85": "Screen",
    "4.160.85": "Music sync",
    "4.66.85": "Reset to no presence",
    "4.190.85": "Night vision mode (auto, always on, warm light full color)",
    "1.25.85": "Spotlight brightness",
    "1.7.601": "Preset brightness",
    "1.7.602": "Brightness step (+/-)",
    "1.9.602": "Color temperature step (+/-)",
    "14.55.85": "Portions for one feeding",
    "4.21.85": "Feed now",
    "4.21.700": "Feed event",
    "14.122.85": "Person tracking",
    "14.123.85": "Animal tracking",
    "14.76.85": "Detection or tracking target",
    "14.8.701": "Custom audio played on the doorbell",
    "14.102.85": "Thermostat mode",
    "14.164.85": "Fan mode",
    "13.167.700": "Preset scene",
    "14.201.85": "Temperature data source",
    "14.202.85": "Humidity data source",
    "14.98.85": "Mute alarm",
    "13.18.85": "Unlock event (method)",
    "13.42.85": "Unlock by fingerprint (user)",
    "13.43.85": "Unlock by password (user)",
    "13.44.85": "Unlock by NFC card (user)",
    "13.46.85": "Unlock by temporary password",
    "13.54.85": "Away mode event",
    "13.90.85": "Voice assistant unlock",
    "13.95.85": "Face recognized event",
    "13.108.85": "Stranger face event",
    "13.97.85": "Human detected event",
    "13.98.85": "Pet detected event",
    "3.21.85": "Motion detected event",
    "3.73.85": "Package event",
    "3.23.85": "Lingerer (PIR) event",
}
# Same resource id, different meaning from one device family to the next: (text in the model id, rid, name).
MODEL_NAMES = [
    ("lock", "13.17.85", "Lock timeout event"),
    ("lock", "13.31.85", "Lock event"),
    ("lock", "13.32.85", "Lock alert event"),
    ("camera", "13.31.85", "Mouth and nose covered event (AI Lab)"),
    ("camera", "13.32.85", "Fence event (someone entering or leaving)"),
    ("airrtc", "1.9.85", "Heating set temperature"),
    ("light", "1.9.85", "Color temperature (mired)"),
    ("light", "14.2.85", "Color temperature (mired)"),
    ("light", "14.8.85", "RGB color (packed integer)"),
    ("valve", "4.1.85", "Valve"),
    ("speaker", "4.1.85", "Play or pause"),
    ("speaker", "4.2.85", "Next track"),
    ("speaker", "4.3.85", "Previous track"),
    ("speaker", "4.4.85", "Mute"),
    ("speaker", "0.1.85", "Volume step (+/-)"),
    ("speaker", "1.1.85", "Volume"),
    ("speaker", "14.3.85", "Play playlist"),
    ("speaker", "14.4.85", "Play song (search)"),
    ("magnet", "0.2.85", "Time open or closed"),
    ("motion", "0.2.85", "Time without motion"),
]
MODEL_ON_OFF = {("valve", "4.1.85"), ("speaker", "4.4.85")}
SHARED = {"14.1.85": "Alarm ringtone", "14.1.1000": "Alarm volume", "14.1.113": "Alarm duration",
          "14.3.85": "Ringtone to play", "14.3.1000": "Ringtone volume", "14.3.113": "Ringtone duration"}
ON_OFF = {"4.9.85", "4.18.85", "4.19.85", "4.73.85", "4.160.85", "14.1.111", "14.3.111", "14.7.111"}
ENUMS = {"4.17.85": {"0": "Lock", "1": "Unlock"}}
_RID = re.compile(r"^\d+\.\d+\.\d+$")


def _name(model: str, rid: str, items: list) -> str:
    for part, key, name in MODEL_NAMES:
        if key == rid and part in model:
            return name
    if rid in SHARED and len({i[1] for i in items}) >= 1 and all(len(i[3]) > 1 for i in items):
        return SHARED[rid]
    if rid in NAMES:
        return NAMES[rid]
    names = list(dict.fromkeys(i[2] for i in items if i[2]))
    params = [i[4][0] for i in items if i[4]]
    if len(names) > 1 and len(params) == len(items) and all("lo" in p for p in params):
        first = {p["n"].strip().lower() for p in params}
        if len(first) == 1:
            return first.pop().capitalize()
    if len(names) == 1:
        return names[0]
    text = " / ".join(names[:3])
    if len(names) > 3:
        text += " ..."
    return ("Event: " if all(i[0] == "t" for i in items) else "") + text[:110]


def build(dump: dict, known: dict) -> dict:
    out: dict[str, dict] = {}
    for model, rows in sorted(dump.items()):
        have = set(known.get(model) or [])
        by_rid: dict[str, list] = {}
        for row in rows:
            for rid in row[3]:
                if _RID.match(rid) and rid not in have:
                    by_rid.setdefault(rid, []).append(row)
        entries = {}
        for rid, items in sorted(by_rid.items()):
            actions = [i for i in items if i[0] == "a"]
            entry: dict = {"name": _name(model, rid, items), "kind": "setting", "writable": bool(actions)}
            note = SOURCE + " (" + ", ".join(list(dict.fromkeys(i[1] for i in items))[:4]) + ")"
            alone = [a for a in actions if a[3] == [rid] and len(a[4]) == 1]
            enum = next((a[4][0] for a in alone if a[4][0].get("e") and a[4][0].get("id") in PUBLIC_ENUMS), None)
            rng = next((a[4][0] for a in alone if "lo" in a[4][0] and "hi" in a[4][0]), None)
            if not actions:
                unit = next((i[4][0].get("u") for i in items if i[4] and i[4][0].get("u")), None)
                if unit and not entry["name"].startswith("Event:") and len(items) > 1:
                    entry["unit"] = unit.strip()
            elif rid in ENUMS:
                entry["enum_values"] = ENUMS[rid]
                note += "; values assumed from the same resource on another lock"
            elif enum:
                try:
                    entry["enum_values"] = {str(v): k for k, v in json.loads(enum["e"]).items()}
                except (ValueError, AttributeError):
                    pass
            elif rng and rng.get("id") != "PD.playlistIndex":
                entry["name"] += f" ({rng['lo']:g} to {rng['hi']:g})"
                if rng.get("u") and rng["u"].strip().lower() != "k":
                    entry["unit"] = rng["u"].strip()
            elif rid in ON_OFF or any(part in model and key == rid for part, key in MODEL_ON_OFF):
                entry["on_value"], entry["off_value"] = "1", "0"
                note += "; on=1 off=0 assumed, write not tested"
            else:
                note += "; value to write not given by the app, write not tested"
            entry["source"] = note
            entries[rid] = entry
        if entries:
            out[model] = entries
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dump", required=True)
    ap.add_argument("--known", required=True)
    ap.add_argument("--out", default="-")
    args = ap.parse_args()
    with open(args.dump, encoding="utf-8") as fh:
        dump = json.load(fh)
    with open(args.known, encoding="utf-8") as fh:
        known = json.load(fh)
    text = json.dumps(build(dump, known), ensure_ascii=False, indent=1)
    if args.out == "-":
        print(text)
    else:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
