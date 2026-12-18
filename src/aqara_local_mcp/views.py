"""Read the page layouts the Aqara app draws its device pages from.

The cloud sends the control and settings pages of many devices as a layout
(``GET /app/view/config/query?subjectId=<did>&viewId=control|detail``). Each row names the
resource id it reads or writes, its title, and the values it accepts: this is the app's own
list of what a device offers. Devices whose page is a separate module of the app (locks,
thermostats, some hubs and lights) have no layout; the cloud answers code 3301 for them.

A row with a list of values, a picker or a range is a setting the app writes. A row that only
shows a value (battery, signal strength, power) is read-only. Rows that open another screen of
the app (zones, schedules, charts) are read-only too: their value is not a plain number.
"""
from __future__ import annotations

import json
import re

SOURCE = "Aqara app device page"
_RID = re.compile(r"^\d+\.\d+\.\d+$")
_LABEL = re.compile(r"#\{[^{}:]*?\\?:([^{}]*)\}")
_VAR = re.compile(r"[$T]\{[^{}]*\}")
# Screens of the app that edit something a plain write cannot express, or only display.
_READ_ONLY_PAGES = ("device_zigbee", "push_device_chart", "page_current_power", "next_widget_page",
                    "show_matter_pairing_code_page", "pushToH5Page", "setting_detect_region",
                    "setting_camera_per", "setting_camera_privacy", "setting_camera_gesture", "edit_feed_plan",
                    "push_", "create_curtain", "show_light_linkage", "curtain_direct_setting", "RNEntrance",
                    "dialog_confirm", "push_doorbell")
# Titles the layout leaves empty, or words badly on its own.
NAMES = {"8.0.9002": "Zigbee signal strength", "8.0.9001": "Battery state", "8.0.2001": "Battery level",
         "8.1.2001": "Battery level", "8.0.2007": "Zigbee signal strength", "0.12.85": "Current power",
         "8.0.9006": "Doorbell signal strength"}
# Rows that show a state the device reports, whatever the layout says about them.
DISPLAY_ONLY = frozenset(NAMES)


def clean(text) -> str:
    """``#{key\\:Words}`` -> ``Words``; drop ``${value}`` placeholders."""
    if isinstance(text, dict):
        text = text.get("default") or text.get("value") or ""
    if not isinstance(text, str):
        return ""
    text = _LABEL.sub(lambda m: m.group(1), text)
    return _VAR.sub("", text).strip(" -:")


def _page(row: dict) -> str:
    nxt = row.get("nextPage")
    if isinstance(nxt, dict):
        return json.dumps({k: nxt[k] for k in ("action", "RNEntrance") if k in nxt}) if \
            ("action" in nxt or "RNEntrance" in nxt) else ""
    return nxt if isinstance(nxt, str) else ""


def _options(row: dict) -> dict[str, str]:
    """{value: label} from the row's own list or from the picker it opens."""
    out: dict[str, str] = {}
    for item in row.get("valueList") or []:
        if isinstance(item, dict) and "value" in item:
            out[str(item["value"])] = clean(item.get("name")) or ""
    nxt = row.get("nextPage")
    if not out and isinstance(nxt, dict):
        for line in (nxt.get("params") or {}).get("rows") or []:
            for item in line.get("datas") or []:
                if isinstance(item, dict) and "value" in item:
                    out[str(item["value"])] = clean(item.get("title")) or str(item["value"])
    return out


def rows(layout) -> list[dict]:
    """Every row of a layout that names a resource id."""
    found: list[dict] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("dataKey"), str) and _RID.match(node["dataKey"]):
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(layout)
    return found


def entry(rid: str, items: list[dict]) -> dict | None:
    options: dict[str, str] = {}
    chosen = None
    for item in items:
        if not options and (options := _options(item)):
            chosen = item
    titles = [clean(i.get("title")) for i in ([chosen] if chosen else []) + items]
    title = NAMES.get(rid) or next((t for t in titles if t), "")
    if not title:
        return None
    pages = [p for p in (_page(i) for i in items) if p]
    blocked = next((p for p in pages if any(word in p for word in _READ_ONLY_PAGES)), "")
    low = next((i["minValue"] for i in items if isinstance(i.get("minValue"), (int, float))), None)
    high = next((i["maxValue"] for i in items if isinstance(i.get("maxValue"), (int, float))), None)
    out: dict = {"name": title[:110], "kind": "setting"}
    switch = set(options) == {"0", "1"} and not any(options.values())
    if switch:
        out.update(on_value="1", off_value="0")
    elif options and all(options.values()) and (low is None or high is None):
        out["enum_values"] = options
    if low is not None and high is not None:
        out.update(min_value=low, max_value=high)
        unit = next((clean(i.get("unit")) for i in items if i.get("unit")), "")
        if unit:
            out["unit"] = unit
    out["writable"] = bool(not blocked and rid not in DISPLAY_ONLY
                           and (options or (low is not None and high is not None)))
    out["source"] = SOURCE + (f" (opens {blocked.strip('{}')[:60]}; not a plain value)" if blocked else "")
    return out


def build(dump: dict, known: dict) -> dict:
    result: dict[str, dict] = {}
    for model, views in sorted(dump.items()):
        have = set(known.get(model) or [])
        by_rid: dict[str, list[dict]] = {}
        for layout in (views or {}).values():
            for row in rows(layout):
                if row["dataKey"] not in have:
                    by_rid.setdefault(row["dataKey"], []).append(row)
        entries = {rid: made for rid, items in sorted(by_rid.items()) if (made := entry(rid, items))}
        if entries:
            result[model] = entries
    return result


def describe(layouts: dict) -> list[dict]:
    """Rows of the given layouts ({view: layout}) as plain entries, one per resource id."""
    by_rid: dict[str, list[dict]] = {}
    where: dict[str, str] = {}
    for view, layout in layouts.items():
        for row in rows(layout):
            by_rid.setdefault(row["dataKey"], []).append(row)
            where.setdefault(row["dataKey"], view)
    out = []
    for rid, items in sorted(by_rid.items()):
        made = entry(rid, items)
        if made:
            made.pop("kind", None)
            out.append({"resource": rid, "page": where[rid], **made})
    return out
