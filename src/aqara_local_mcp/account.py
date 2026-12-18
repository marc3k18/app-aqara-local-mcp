"""Account pages of the Aqara app that are not about one device trait: the home (time zone,
members, device health), the account itself, messages and notification switches, the network
a device is on, why a device is offline, the Thread networks, the weather of the home, what a
model can do, and firmware updates (start one, automatic updates).

The addresses come from the list of addresses the app itself carries, from probing which of
them answer on a real account, and from niceboygithub/python-aiot (``/app/dev/query/online``,
``/ota/upgrade/firmware``); see NOTICE.md. Reads were checked on a real account (US region).
The writes follow the same safeguards as every account write. ``set_auto_upgrade`` and
``set_push_switch`` send the fields the matching read returns; both were accepted by a real
account with unchanged values. Starting a firmware update was not tried (none on offer).
"""

from __future__ import annotations

import html
import json
import re
from typing import TYPE_CHECKING, Any

from .home import HomeError, _masked

if TYPE_CHECKING:
    from .home import Home
    from .service import DeviceInfo

_PAGE = 200


def _mac(value: Any) -> str | None:
    text = str(value or "").replace(":", "").replace("-", "").upper()
    if len(text) != 12:
        return str(value) if value else None
    return ":".join(text[i:i + 2] for i in range(0, 12, 2))


async def devices_of_home(home: Home, home_id: str) -> list[dict[str, Any]]:
    """Every device the app lists for a home, cloud-only ones included."""
    rows: list[dict[str, Any]] = []
    while True:
        result = await home.get("/app/position/device/query", positionId=home_id, size=_PAGE,
                                startIndex=len(rows)) or {}
        page = result.get("devices") or []
        rows.extend(page)
        if len(page) < _PAGE or len(rows) >= int(result.get("count") or 0):
            return rows


def _member(row: dict[str, Any]) -> dict[str, Any]:
    accounts = row.get("accounts") if isinstance(row.get("accounts"), dict) else {}
    return {"name": row.get("nickName") or row.get("remark") or "", "remark": row.get("remark") or "",
            "account": _masked(accounts.get("email") or accounts.get("phone") or accounts.get("account")),
            "owner": bool(row.get("owner")), "permission": row.get("permission"), "state": row.get("state"),
            "since_ms": row.get("createTime"), "share_id": row.get("shareId")}


async def home_overview(home: Home, name: str = "") -> list[dict[str, Any]]:
    """Per home: time zone, the people it is shared with, and the devices that need attention."""
    out = []
    for h in await home.pick_homes(name):
        detail = await home.get("/app/position/query/detail", positionId=h["id"]) or {}
        info = detail.get("positionInfo") or {}
        devices = await devices_of_home(home, h["id"])
        firmware: dict[str, set[str]] = {}
        for d in devices:
            version = str(d.get("firmwareVersion") or "")
            if version and not d.get("parentDeviceId") and not str(d.get("did", "")).startswith(("group.", "ir.")):
                firmware.setdefault(str(d.get("model")), set()).add(version)
        out.append({
            "home": h["name"], "id": h["id"], "owner": h.get("owner"),
            "time_zone": info.get("gmtTimeZone") or info.get("timeZone"), "time_zone_city": info.get("timeZoneCity") or None,
            "daylight_saving_auto": bool(info.get("summerTimeZoneAutoSwitch")) if "summerTimeZoneAutoSwitch" in info else None,
            "location_id": info.get("locationId") or None, "background": info.get("background") or None,
            "created_ms": info.get("createTime"), "rooms": len(h.get("rooms") or []),
            "members": [_member(m) for m in detail.get("shareInfo") or [] if isinstance(m, dict)],
            "devices": {
                "total": len(devices),
                "offline": sorted(str(d.get("deviceName")) for d in devices if d.get("state") != 1),
                "low_battery": sorted(str(d.get("deviceName")) for d in devices if d.get("lowBatteryFlag")),
                "mixed_firmware": {m: sorted(v) for m, v in sorted(firmware.items()) if len(v) > 1},
            },
        })
    return out


async def device_network(home: Home, did: str) -> dict[str, Any]:
    """What the cloud knows of the network of a device with its own connection (hub, camera)."""
    raw = await home.get("/app/dev/query/online", did=did) or {}
    if not isinstance(raw, dict) or not raw:
        return {}
    bssid = _mac(raw.get("bssid"))
    return {"lan_ip": raw.get("lanIp") or None, "mac": _mac(raw.get("hwMac") or raw.get("mac")),
            "wifi_name": raw.get("ssid") or None, "access_point": bssid, "router": _mac(raw.get("router")),
            "public_ip": raw.get("localIp") or None}


async def model_info(home: Home, models: list[str]) -> list[dict[str, Any]]:
    result = await home.get("/app/model/info", models=json.dumps(models))
    return [r for r in result or [] if isinstance(r, dict)]


async def upgrade_firmware(home: Home, device: DeviceInfo, send: bool = False) -> dict[str, Any]:
    """Start the update the cloud offers for a device (``POST /ota/upgrade/firmware``)."""
    offers = await home.firmware(device.did)
    out: dict[str, Any] = {"device": device.name, "did": device.did, "installed": device.firmware,
                           "updates": offers, "sent": False}
    if not offers or not send:
        return out
    home.svc.check_write(device, {})
    if any(o.get("type") is None for o in offers):
        raise HomeError("the cloud did not say which firmware type to update; nothing sent")
    started = []
    for kind in dict.fromkeys(str(o["type"]) for o in offers):
        await home.post("/ota/upgrade/firmware", {"dids": [device.did], "type": kind})
        started.append(kind)
    home.svc._audit({"action": "firmware_upgrade", "did": device.did, "name": device.name,  # noqa: SLF001
                     "types": started, "to": [o.get("available") for o in offers]})
    out["sent"] = True
    out["started_types"] = started
    return out


# --------------------------------------------------------------------------- firmware


async def firmware_overview(home: Home) -> dict[str, Any]:
    """Every update the cloud offers on the account, and the automatic update window."""
    pending = []
    for entry in await home.get("/ota/query/firmware") or []:
        if not isinstance(entry, dict):
            continue
        new = entry.get("upgradeFirmware") or {}
        pending.append({"did": entry.get("did"), "name": entry.get("deviceName"), "model": entry.get("model"),
                        "type": entry.get("firmwareType"), "installed": entry.get("firmwareVersion"),
                        "available": new.get("firmwareVersion"),
                        "mandatory": bool(new.get("isForce") or new.get("isNecessary"))})
    auto = await home.get("/ota/auto-upgrade/query") or {}
    dot = await home.get("/ota/query/firmware/red/dot") or {}
    return {"pending": pending, "badge": str(dot.get("redDot")) not in ("0", "None", ""),
            "auto_update": {"enabled": bool(auto.get("isEnabled")), "from": _clock(auto.get("startTime")),
                            "to": _clock(auto.get("endTime"))}}


def _clock(seconds: Any) -> str | None:
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return None
    return f"{total // 3600 % 24:02d}:{total % 3600 // 60:02d}"


def _seconds(clock: str) -> int:
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", clock or "")
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        raise LookupError(f"{clock!r} is not a time of day; write it as HH:MM.")
    return int(match[1]) * 3600 + int(match[2]) * 60


async def set_auto_upgrade(home: Home, enabled: bool | None = None, start: str = "", end: str = "",
                           send: bool = False) -> dict[str, Any]:
    """Turn automatic firmware updates on or off, or move their time window."""
    raw = await home.get("/ota/auto-upgrade/query") or {}
    new = {"isEnabled": int(bool(raw.get("isEnabled"))), "startTime": raw.get("startTime"),
           "endTime": raw.get("endTime")}
    before = dict(new)
    if enabled is not None:
        new["isEnabled"] = int(bool(enabled))
    if start:
        new["startTime"] = _seconds(start)
    if end:
        new["endTime"] = _seconds(end)
    names = {"isEnabled": "enabled", "startTime": "from", "endTime": "to"}
    show = {"isEnabled": bool, "startTime": _clock, "endTime": _clock}
    changes = [{"setting": names[k], "from": show[k](before[k]), "to": show[k](new[k])}
               for k in new if new[k] != before[k]]
    out: dict[str, Any] = {"changes": changes, "sent": False}
    if not changes or not send:
        return out
    home._check_account_write()  # noqa: SLF001
    await home.post("/ota/auto-upgrade/update", new)
    home.svc._audit({"action": "firmware_auto_update", "changes": changes})  # noqa: SLF001
    out["sent"] = True
    after = await home.get("/ota/auto-upgrade/query") or {}
    out["now"] = {"enabled": bool(after.get("isEnabled")), "from": _clock(after.get("startTime")),
                  "to": _clock(after.get("endTime"))}
    return out


# --------------------------------------------------------------------------- messages, notifications

# The cloud names the general switches in Chinese whatever the language of the account.
PUSH_NAMES = {0: "system notifications", 1: "device messages", 2: "automation push messages",
              11: "energy reminders"}


async def messages(home: Home) -> dict[str, Any]:
    """The message centre of the app: unread counts per tab and per home, and the latest entries."""
    unread = await home.get("/app/message/unread/query") or {}
    tabs = await home.get("/app/message/tab/list/query") or {}
    homes = (unread.get("familys") or {}).get("list") if isinstance(unread.get("familys"), dict) else None
    rows = []
    for m in tabs.get("messageList") or []:
        if isinstance(m, dict):
            rows.append({"type": m.get("messageType") or m.get("msgType"), "text": m.get("text"),
                         "time_ms": m.get("time") or m.get("createTime"), "unread": m.get("unread")})
    return {"unread": unread.get("unread"),
            "tabs": [{"tab": t.get("name"), "unread": t.get("unread"), "has_messages": bool(t.get("hasMessage"))}
                     for t in unread.get("tabs") or [] if isinstance(t, dict)],
            "homes": [{"home_id": r.get("positionId"), "unread": r.get("unread")}
                      for r in homes or [] if isinstance(r, dict)],
            "latest": rows}


def _switches(rows: Any) -> list[dict[str, Any]]:
    return [{"code": r.get("configCode"), "name": PUSH_NAMES.get(r.get("configCode"), r.get("configName")),
             "on": bool(r.get("status"))} for r in rows or [] if isinstance(r, dict)]


async def push_settings(home: Home) -> dict[str, Any]:
    """The notification switches of the account (Profile > Settings > Notifications)."""
    per_home = await home.get("/app/position/usersetting/list") or {}
    devices: list[dict[str, Any]] = []
    counted = 0
    for h in await home.homes():
        rows = await home.get("/app/dev/usersetting/list", positionId=h["id"]) or []
        for d in rows:
            if not isinstance(d, dict):
                continue
            counted += 1
            if not d.get("enablePush") or d.get("pauseEndTime"):
                devices.append({"name": d.get("deviceName"), "home": h["name"], "did": d.get("deviceId"),
                                "push": bool(d.get("enablePush")), "paused_until_ms": d.get("pauseEndTime") or None})
    return {
        "general": _switches(await home.get("/app/push/message/config/query")),
        "alarm": _switches(await home.get("/app/push/alarm/message/config/query")),
        "homes": [{"home": p.get("positionName"), "push": bool(p.get("enablePush"))}
                  for p in per_home.get("position") or [] if isinstance(p, dict)],
        "devices_with_a_push_switch": counted,
        "devices_off_or_paused": devices,
    }


async def set_push_switch(home: Home, code: int, on: bool, send: bool = False) -> dict[str, Any]:
    """Turn one general notification switch on or off, by its code."""
    rows = _switches(await home.get("/app/push/message/config/query"))
    row = next((r for r in rows if r["code"] == code), None)
    if row is None:
        raise LookupError(f"No notification switch with code {code}. Known: "
                          + ", ".join(f"{r['code']} ({r['name']})" for r in rows))
    out: dict[str, Any] = {"switch": row["name"], "code": code, "from": row["on"], "to": bool(on), "sent": False}
    if row["on"] == bool(on) or not send:
        return out
    home._check_account_write()  # noqa: SLF001
    await home.post("/app/push/message/config/update", {"configCode": code, "status": bool(on)})
    home.svc._audit({"action": "push_switch", "code": code, "to": bool(on)})  # noqa: SLF001
    out["sent"] = True
    after = next((r for r in _switches(await home.get("/app/push/message/config/query")) if r["code"] == code), {})
    out["now"] = after.get("on")
    return out


# --------------------------------------------------------------------------- account, diagnostics


async def account_info(home: Home) -> dict[str, Any]:
    """The account without what identifies its owner: region, kind, phones signed in, flags, counts."""
    user = await home.get("/user/desensitize/info") or {}
    phones = await home.get("/user/show/mobileList") or []
    flags = await home.get("/app/additional/config/get") or []
    counts = []
    for h in await home.homes():
        c = await home.get("/position/statisticData/query", positionId=h["id"]) or {}
        counts.append({"home": h["name"], "devices": c.get("deviceCount"), "automations": c.get("linkageCount"),
                       "scenes": c.get("sceneCount")})
    return {
        "area": user.get("area") or None, "group": user.get("userGroup") or None,
        "server": user.get("registerHomeServer") or None, "state": user.get("state"),
        "phones": [{"name": str(p.get("name") or "").split("##")[0], "this_session": bool(p.get("isMe"))}
                   for p in phones if isinstance(p, dict)],
        "flags": {str(f.get("key")) if f.get("type") in ("aqara-APP", f.get("key")) else str(f.get("type")):
                  f.get("value") for f in flags if isinstance(f, dict)},
        "homes": counts,
    }


def _plain(text: Any) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", str(text or ""))).split())


async def offline_reason(home: Home, did: str) -> dict[str, Any]:
    """What the app shows when an offline device is opened: the likely cause and what to try."""
    raw = await home.get("/app/dev/query/offline/infer", did=did) or {}
    if not isinstance(raw, dict) or not raw:
        return {}
    where = raw.get("offlineDevice") if isinstance(raw.get("offlineDevice"), dict) else {}
    return {"cause": raw.get("infer"), "room": where.get("position"), "advice": _plain(raw.get("details"))[:1500]}


async def thread_networks(home: Home, home_id: str) -> list[dict[str, Any]]:
    """The Thread networks of the home. The credentials (operational dataset) are never returned."""
    rows = await home.get("/dev/thread/network", positionId=home_id) or []
    return [{"name": r.get("networkName"), "pan_id": r.get("panId"), "created_ms": r.get("createTime")}
            for r in rows if isinstance(r, dict)]


async def weather(home: Home, home_id: str) -> dict[str, Any]:
    """The hourly forecast the app shows for the city of the home."""
    raw = await home.get("/app/layout/subject/weather/city", positionId=home_id) or {}
    hours = [{"time": h.get("time"), "text": h.get("text"), "temperature": h.get("temperature"),
              "humidity": h.get("humidity")} for h in raw.get("hourlyForecasts") or [] if isinstance(h, dict)]
    return {"hours": hours}
