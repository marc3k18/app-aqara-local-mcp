"""The Energy page of the Aqara app (Entire-Home Energy Consumption) and its settings.

The page is a web page inside the app; its addresses and the shape of each request were read
from the page's own script (see NOTICE.md). Every read below was checked on a real account
(US region). The writes send what the page sends and follow the safeguards of every account
write. Price, reminder limits, statistics flags and bound devices were sent once with the
value just read and accepted; a real change, the power settings and the counted devices were
not tried, and the dynamic price switch was refused (302) where the location has none.
"""

from __future__ import annotations

import copy
import time
from datetime import date as _date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from .home import HomeError

if TYPE_CHECKING:
    from .home import Home

PRICE = "/app/energy/price"
PRICE_KEYS = ("currency", "type", "detail")
VIEWS = ("overview", "trend", "rooms", "types", "devices", "hours", "savings", "load_power",
         "bound_devices", "settings")
SETTING_KEYS = ("daily_limit_kwh", "monthly_limit_kwh", "statistics_flags", "dynamic_price",
                "load_power", "bound_devices", "device_statistics")
_ROWS = 300
ENERGY, COST = 0, 1  # the "type" of the per-device and per-room lists


def _day(text: str, default: _date) -> _date:
    text = (text or "").strip()
    if not text:
        return default
    try:
        return _date.fromisoformat(text)
    except ValueError as exc:
        raise LookupError(f"{text!r} is not a date; write it as YYYY-MM-DD.") from exc


def _span(start: str, end: str, days: int = 7) -> tuple[_date, _date]:
    last = _day(end, _date.today())
    first = _day(start, last - timedelta(days=days - 1))
    if first > last:
        raise LookupError("The start date is after the end date.")
    return first, last


def _ms(day: _date, end: bool = False) -> int:
    moment = datetime.combine(day + timedelta(days=1) if end else day, datetime.min.time())
    return int(time.mktime(moment.timetuple()) * 1000) - (1 if end else 0)


def _num(value: Any, digits: int = 3) -> Any:
    return round(value, digits) if isinstance(value, (int, float)) and not isinstance(value, bool) else value


def _rows(result: Any) -> list[dict[str, Any]]:
    data = result.get("data") if isinstance(result, dict) else result
    return [r for r in data or [] if isinstance(r, dict)]


def _device(row: dict[str, Any], unit: str) -> dict[str, Any]:
    out = {"name": row.get("deviceName"), "room": row.get("roomName"), "model": row.get("deviceModel"),
           "did": row.get("deviceId"), unit: _num(row.get("value"))}
    if "growth" in row:
        out["change"] = _num(row.get("growth"))
    if row.get("isDeleted"):
        out["deleted"] = True
    return out


async def price(home: Home, name: str = "") -> list[dict[str, Any]]:
    """The electricity price of each home, as the app stores it."""
    out = []
    for h in await home.pick_homes(name):
        raw = await home.get(PRICE, positionId=h["id"])
        row: dict[str, Any] = {"home": h["name"], "id": h["id"]}
        if isinstance(raw, dict) and raw:
            row.update(raw)
        else:
            row["price"] = "not set"
        out.append(row)
    return out


async def set_price(home: Home, new_price: dict[str, Any], name: str = "", send: bool = False) -> dict[str, Any]:
    """Replace parts of the electricity price: read it, replace the given keys, write it whole.

    The page sends ``{positionId, type, currency, config}`` where ``config`` is what the read
    calls ``detail``.
    """
    if not isinstance(new_price, dict) or not new_price:
        raise LookupError(f"Give the price as an object with any of: {', '.join(PRICE_KEYS)}.")
    unknown = [k for k in new_price if k not in PRICE_KEYS]
    if unknown:
        raise LookupError(f"Unknown key(s) {unknown}. Known: {', '.join(PRICE_KEYS)}.")
    h = await home.one_home(name)
    raw = await home.get(PRICE, positionId=h["id"])
    current = raw if isinstance(raw, dict) else {}
    new = copy.deepcopy(current)
    new.update(copy.deepcopy(new_price))
    changes = [{"setting": k, "from": current.get(k), "to": new[k]} for k in new_price if current.get(k) != new[k]]
    out = {"home": h["name"], "changes": changes, "sent": False}
    if not changes or not send:
        return out
    missing = [k for k in PRICE_KEYS if new.get(k) in (None, "", {})]
    if missing:
        raise HomeError(f"the price needs {', '.join(missing)} too: no price is stored yet, so give all three")
    home._check_account_write()  # noqa: SLF001
    await home.post(PRICE + "/set", {"positionId": h["id"], "type": new["type"], "currency": new["currency"],
                                     "config": new["detail"]})
    home.svc._audit({"action": "energy_price", "home": h["name"], "changes": changes})  # noqa: SLF001
    out["sent"] = True
    after = await home.get(PRICE, positionId=h["id"])
    out["now"] = after if isinstance(after, dict) else None
    return out


async def _overview(home: Home, hid: str) -> dict[str, Any]:
    preview = await home.get("/app/energy/consumption/preview", positionId=hid) or {}
    saving = await home.get("/app/energy/conservation/overview", positionId=hid) or {}
    limits = await home.get("/app/energy/notification-config", positionId=hid) or {}
    days = preview.get("lastECs") if isinstance(preview, dict) else None
    return {
        "month_kwh": _num(preview.get("energyConsumption")), "month_bill": _num(preview.get("electricCharge"), 2),
        "currency": preview.get("currencySymbol") or None,
        "last_days": {str(d.get("date")): _num(d.get("value")) for d in days if isinstance(d, dict)}
        if isinstance(days, list) else None,
        "saved": {k: _num(v) for k, v in saving.items()} if isinstance(saving, dict) else None,
        "reminder_limits_kwh": {"daily": limits.get("dailyLimit"), "monthly": limits.get("monthlyLimit")},
    }


async def _trend(home: Home, hid: str, first: _date, last: _date, period: str) -> list[dict[str, Any]]:
    result = await home.post("/app/energy/consumption/chart/trend", {
        "positionId": hid, "startTime": _ms(first), "endTime": _ms(last, end=True), "timeDimension": period})
    out = []
    for row in sorted(_rows(result), key=lambda r: str(r.get("doDate"))):
        points = [p for p in row.get("points") or [] if isinstance(p, dict)]
        entry: dict[str, Any] = {"date": row.get("doDate"),
                                 "kwh": _num(sum(p.get("aggrEnergy") or 0 for p in points)),
                                 "cost": _num(sum(p.get("energyFee") or 0 for p in points), 2)}
        if len(points) > 1:
            entry["by_rate"] = {str(p.get("stage")): _num(p.get("aggrEnergy")) for p in points}
        out.append(entry)
    return out


async def _savings(home: Home, hid: str, first: _date, last: _date, period: str) -> dict[str, Any]:
    span = {"positionId": hid, "startTime": _ms(first), "endTime": _ms(last, end=True)}
    dates = {"positionId": hid, "startDate": first.isoformat(), "endDate": last.isoformat(),
             "pageSize": _ROWS, "pageNum": 1}
    trend = await home.post("/app/energy/conservation/chart/trend", {**span, "timeDimension": period})
    rooms = await home.post("/app/energy/conservation/position/distribution", {**span, "groupBy": "POSITION"})
    devices = await home.post("/app/energy/conservation/deviceEC", dates)
    automations = await home.post("/app/energy/conservation/linkageEC", dates)
    return {
        "overview": await home.get("/app/energy/conservation/overview", positionId=hid),
        "trend": [{"date": r.get("doDate"), "kwh": _num(r.get("aggrEnergy"), 4)}
                  for r in sorted(_rows(trend), key=lambda r: str(r.get("doDate")))],
        "rooms": [{"room": r.get("positionName"), "kwh": _num(r.get("aggrEnergy"), 4)} for r in _rows(rooms)],
        "devices": [_device(r, "kwh") for r in _rows(devices)],
        "automations": [{"name": r.get("linkageName"), "id": r.get("linkageId"), "kwh": _num(r.get("value"), 4)}
                        for r in _rows(automations)],
    }


async def _settings(home: Home, hid: str) -> dict[str, Any]:
    limits = await home.get("/app/energy/notification-config", positionId=hid) or {}
    out: dict[str, Any] = {
        "daily_limit_kwh": limits.get("dailyLimit"), "monthly_limit_kwh": limits.get("monthlyLimit"),
        "statistics_flags": await home.get("/app/energy/user-stat-config", positionId=hid),
        "dynamic_price": await home.get("/app/energy/dynamic-price/switch", positionId=hid),
        "circuit_breakers": await home.get("/app/energy/circuit/isExist", positionId=hid),
    }
    for key, path in (("saving_preferences", "/di/v1.0/esg/solution/preference/get"),
                      ("saving_state", "/di/v1.0/esg/solution/state/get")):
        try:
            out[key] = await home.post(path, {"positionId": hid})
        except HomeError as exc:
            out[key] = f"not available ({exc.code})"
    return out


async def report(home: Home, view: str = "overview", name: str = "", start: str = "", end: str = "",
                 period: str = "day", cost: bool = False, device: str = "") -> dict[str, Any]:
    """One view of the Energy page for one home."""
    view = (view or "overview").strip().lower()
    if view not in VIEWS:
        raise LookupError(f"Unknown view {view!r}. Known: {', '.join(VIEWS)}.")
    period = (period or "day").strip().upper()
    if period not in ("DAY", "MONTH"):
        raise LookupError("period is day or month.")
    h = await home.one_home(name)
    hid = h["id"]
    out: dict[str, Any] = {"home": h["name"], "view": view}
    if view == "overview":
        out.update(await _overview(home, hid))
    elif view == "settings":
        out.update(await _settings(home, hid))
    elif view == "load_power":
        rows = _rows(await home.post("/app/energy/load-power/devices", {"positionId": hid, "pageNum": 1,
                                                                        "pageSize": _ROWS}))
        out["devices"] = [{"name": r.get("deviceName"), "room": r.get("roomName"), "model": r.get("deviceModel"),
                           "did": r.get("deviceId"), "max_watts": r.get("maxLoadSize"),
                           "loads": r.get("loadSlots")} for r in rows]
    elif view == "bound_devices":
        if device:
            rows = _rows(await home.post("/app/energy/devices-relation/slaveDevices", {
                "positionId": hid, "masterDeviceId": device, "pageNum": 1, "pageSize": _ROWS}))
            out["main_device"] = device
            out["candidates"] = [{"name": r.get("deviceName"), "room": r.get("roomName"),
                                  "model": r.get("deviceModel"), "did": r.get("deviceId"),
                                  "bound": bool(r.get("isOwned"))} for r in rows]
        else:
            rows = _rows(await home.post("/app/energy/devices-relation", {"positionId": hid}))
            out["main_devices"] = [{"name": r.get("deviceName"), "room": r.get("roomName"),
                                    "model": r.get("deviceModel"), "did": r.get("deviceId"),
                                    "bound": [{"name": s.get("deviceName"), "did": s.get("deviceId")}
                                              for s in r.get("slaveDevices") or [] if isinstance(s, dict)]}
                                   for r in rows]
    elif view == "hours":
        day = _day(end or start, _date.today() - timedelta(days=1))
        result = await home.post("/app/energy/consumption/temporal-distribution",
                                 {"positionId": hid, "date": day.isoformat()})
        points = result.get("points") if isinstance(result, dict) else None
        out["date"] = day.isoformat()
        out["hours"] = [{"from": f"{int(p.get('startStatTime') or 0) // 3600:02d}:00",
                         "kwh": _num(p.get("aggrEnergy")), "cost": _num(p.get("energyFee"))}
                        for p in points or [] if isinstance(p, dict)]
        if not points:
            out["note"] = "No hourly figures for that day yet (the cloud fills a day once it is over)."
    else:
        first, last = _span(start, end)
        out["from"], out["to"] = first.isoformat(), last.isoformat()
        unit = "cost" if cost else "kwh"
        kind = COST if cost else ENERGY
        if view == "trend":
            out["trend"] = await _trend(home, hid, first, last, period)
        elif view == "savings":
            out.update(await _savings(home, hid, first, last, period))
        elif view == "types":
            result = await home.post("/app/energy/consumption/distribution", {
                "positionId": hid, "startTime": _ms(first), "endTime": _ms(last, end=True),
                "groupBy": "DEVICE_CLASSIFICATION"}) or {}
            out["types"] = sorted(({"type": r.get("statClassification"), "kwh": _num(r.get("aggrEnergy"))}
                                   for r in result.get("statClassificationECDistribution") or []),
                                  key=lambda r: -(r["kwh"] or 0))
        elif view == "rooms":
            result = await home.post("/app/energy/consumption/positionEC", {
                "positionId": hid, "type": kind, "timeDimension": "DAY", "startDate": first.isoformat(),
                "endDate": last.isoformat(), "pageSize": _ROWS, "pageNum": 1})
            out["rooms"] = [{"room": r.get("roomName"), unit: _num(r.get("value"))} for r in _rows(result)]
        else:  # devices: one day or one month, compared with another one
            day = _day(end, _date.today())
            before = _day(start, day.replace(day=1) - timedelta(days=1) if period == "MONTH"
                          else day - timedelta(days=1))
            result = await home.post("/app/energy/consumption/deviceEC", {
                "homeId": hid, "type": kind, "timeDimension": period, "date": day.isoformat(),
                "previousDate": before.isoformat(), "pageSize": _ROWS, "pageNum": 1})
            out["from"], out["to"] = before.isoformat(), day.isoformat()
            out["period"] = period.lower()
            out["devices"] = [d for d in (_device(r, unit) for r in _rows(result)) if d[unit] or d.get("change")]
    return out


def _list_of(value: Any, key: str, *fields: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value or not all(
            isinstance(r, dict) and all(f in r for f in fields) for r in value):
        raise LookupError(f"{key} is a list of objects with {', '.join(fields)}.")
    return copy.deepcopy(value)


async def set_settings(home: Home, changes: dict[str, Any], name: str = "", send: bool = False) -> dict[str, Any]:
    """Change settings of the Energy page; each key is one request of the page."""
    if not isinstance(changes, dict) or not changes:
        raise LookupError(f"Give the settings as an object with any of: {', '.join(SETTING_KEYS)}.")
    unknown = [k for k in changes if k not in SETTING_KEYS]
    if unknown:
        raise LookupError(f"Unknown setting(s) {unknown}. Known: {', '.join(SETTING_KEYS)}.")
    h = await home.one_home(name)
    hid = h["id"]
    diff: list[dict[str, Any]] = []
    calls: list[tuple[str, dict[str, Any]]] = []

    if "daily_limit_kwh" in changes or "monthly_limit_kwh" in changes:
        now = await home.get("/app/energy/notification-config", positionId=hid) or {}
        body = {"positionId": hid, "dailyLimit": now.get("dailyLimit", 0), "monthlyLimit": now.get("monthlyLimit", 0)}
        for key, field in (("daily_limit_kwh", "dailyLimit"), ("monthly_limit_kwh", "monthlyLimit")):
            if key not in changes:
                continue
            value = changes[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
                raise LookupError(f"{key} is a number of kWh (0 turns the reminder off).")
            if value != body[field]:
                diff.append({"setting": key, "from": body[field], "to": value})
                body[field] = value
        if any(d["setting"].endswith("limit_kwh") for d in diff):
            calls.append(("/app/energy/notification-config/set", body))
    if "statistics_flags" in changes:
        value = changes["statistics_flags"]
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 3:
            raise LookupError("statistics_flags is 0 to 3 (the two switches of Energy Consumption Management, "
                              "one bit each).")
        now = await home.get("/app/energy/user-stat-config", positionId=hid)
        if value != now:
            diff.append({"setting": "statistics_flags", "from": now, "to": value})
            calls.append(("/app/energy/user-stat-config/set", {"positionId": hid, "statEnabled": value}))
    if "dynamic_price" in changes:
        value = changes["dynamic_price"]
        if not isinstance(value, bool):
            raise LookupError("dynamic_price is true or false.")
        now = await home.get("/app/energy/dynamic-price/switch", positionId=hid)
        if value != bool(now):
            diff.append({"setting": "dynamic_price", "from": bool(now), "to": value})
            calls.append(("/app/energy/dynamic-price/switch/set", {"positionId": hid, "enable": value}))
    if "load_power" in changes:
        rows = _list_of(changes["load_power"], "load_power", "deviceId", "loadSlots")
        diff.append({"setting": "load_power", "to": rows})
        calls.append(("/app/energy/load-power/device/set", {"positionId": hid, "powers": rows}))
    if "bound_devices" in changes:
        rows = _list_of(changes["bound_devices"], "bound_devices", "deviceId", "slaveDeviceIds")
        if any(not isinstance(r["slaveDeviceIds"], list) or len(r["slaveDeviceIds"]) > 20 for r in rows):
            raise LookupError("slaveDeviceIds is a list of at most 20 device ids.")
        diff.append({"setting": "bound_devices", "to": rows})
        calls.append(("/app/energy/devices-relation/set", {"positionId": hid, "relations": rows}))
    if "device_statistics" in changes:
        rows = _list_of(changes["device_statistics"], "device_statistics", "deviceId", "deviceClassification",
                        "statEnabled")
        for row in rows:
            row["statEnabled"] = 1 if row["statEnabled"] else 0
        diff.append({"setting": "device_statistics", "to": rows})
        calls.append(("/app/energy/device-stat-config/set", {"positionId": hid, "statConfigs": rows}))

    out = {"home": h["name"], "changes": diff, "sent": False}
    if not diff or not send:
        return out
    home._check_account_write()  # noqa: SLF001
    for path, body in calls:
        await home.post(path, body)
    home.svc._audit({"action": "energy_settings", "home": h["name"], "changes": diff})  # noqa: SLF001
    out["sent"] = True
    return out
