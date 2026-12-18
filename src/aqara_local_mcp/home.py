"""Account-level features of the Aqara app API: homes, automations, scenes, history,
statistics, firmware, camera events, presence zones, locks and Matter exports.

These calls go to the Aqara cloud with the same signed requests as the mobile app
(``lanlink/cloud_client.py``); automations and scenes are then pushed to the hub by the
cloud and run locally. Endpoints and payloads were documented by other open source
projects (see NOTICE.md) and checked read-only against a real account.

Every write is checked first: writes must be enabled, a deletion needs an explicit
confirmation in the tool, and a scene or automation that acts on a protected device
(deny list, allow list, sensitive devices) is refused like a direct write would be.
"""

from __future__ import annotations

import copy
import json
import pathlib
import re
import time
from typing import TYPE_CHECKING, Any

from . import views
from .lanlink.cloud_client import _AUTH_FAILURE_CODES, AqaraCloudAuthError

if TYPE_CHECKING:
    from .service import AqaraLocal, DeviceInfo

APP = "/app/v1.0/lumi"

# Zigbee diagnostics reported by each child device over the LAN.
ZIGBEE_NEXT_HOP = "1.205.20100"   # DID of the router the device talks through
ZIGBEE_LQI = "1.205.33107"        # link quality, 0 to 255

# Hub resources about its Matter bridge (read through res/query/by/resourceId).
MATTER_FABRICS_RID = "13.201.700"
MATTER_WINDOW_RID = "13.202.85"

STAT_PERIODS = {"day": "1d", "week": "7d", "month": "month"}
LOCK_CREDENTIAL_TYPES = {1: "fingerprint", 2: "password", 3: "NFC card", 4: "Bluetooth key",
                         5: "temporary password", 6: "face", 7: "NFC tag"}
PRESENCE_REGION_TYPES = {0: "detection zone", 1: "interference source", 2: "entrance or exit", 3: "edge"}

_CONFIGS = ("whenConfig", "ifConfig", "thenConfig")


GUARD_MODEL = "app.ifttt.position_user_alert"
GUARD_ARMED = "130.0.85"
GUARD_ALARM = "130.2.85"
# Order of the four modes of a home, by subject number (checked on one account: the third is Away, the fourth Night).
GUARD_NAMES = ("Basic Guard (24/7)", "Home Mode", "Away Mode", "Night Mode")


# Security pages that can be written back: name -> (read address, write address, wrapped in "config").
SECURITY_PAGES = {"notifications": ("/app/security/message/config/query", "/app/security/message/config/set", False),
                  "cameras": ("/app/security/camera/config/query", "/app/security/camera/config/set", True),
                  "sos": ("/app/security/sos/config/query", "/app/security/sos/config/set", False)}
_PRIVATE_KEYS = ("sms", "email")


class HomeError(Exception):
    """The Aqara cloud refused a request, or the request made no sense."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


def _query(params: dict[str, Any]) -> str:
    """Query string as the app signs it: keys in alphabetical order, values not encoded."""
    return "&".join(f"{k}={params[k]}" for k in sorted(params))


def _wrap(config: Any) -> dict[str, Any]:
    """Accept a full config object or just its list of items."""
    if config is None:
        return {"content": [], "duration": 0, "relation": 0}
    if isinstance(config, list):
        return {"content": config, "duration": 0, "relation": 0}
    if isinstance(config, dict) and isinstance(config.get("content"), list):
        return {"duration": 0, "relation": 0, **config}
    raise HomeError("a config must be a list of items or an object with a 'content' list")


def _strip_ids(items: list[dict[str, Any]], *keys: str) -> list[dict[str, Any]]:
    """Copy items without the ids the cloud gives to stored conditions and actions."""
    out = []
    for item in items:
        if not isinstance(item, dict):
            raise HomeError("each condition or action must be an object")
        out.append({k: v for k, v in copy.deepcopy(item).items() if k not in keys})
    return out


def describe_item(item: dict[str, Any]) -> str:
    """One line for a trigger, condition or action, as the app words it."""
    what = item.get("triggerName") or item.get("actionName") or item.get("triggerDefinitionId") \
        or item.get("actionDefinitionId") or "?"
    who = item.get("subjectName") or item.get("subjectModel") or item.get("subjectId") or ""
    params = ", ".join(
        f"{p.get('paramName') or p.get('paramId')}={p.get('value')}{p.get('paramUnit') or ''}"
        for p in item.get("params") or [] if p.get("value") not in (None, ""))
    line = f"{who}: {what}" if who else str(what)
    if params:
        line += f" ({params})"
    if str(item.get("delayTime") or "0") != "0":
        unit = {"0": "ms", "1": "s", "2": "min", "3": "h"}.get(str(item.get("delayTimeUnit")), "")
        line += f" after {item['delayTime']} {unit}".rstrip()
    return line


# Read addresses of the app answered on a real account (US, 2026-12): topic -> (method, path, parameter,
# what the parameter is: "home", "device" or "", what it returns).
APP_TOPICS: dict[str, tuple[str, str, str, str, str]] = {
    "alert_log": ("GET", "/alert/log/query", "positionId", "home", "alarm and alert log of the home"),
    "alert_rules": ("GET", "/alert/query", "positionId", "home", "alert rules of the home, with their delay"),
    "alert_device": ("GET", "/alert/device/linkage/state", "deviceId", "device", "whether a device takes part in alerts"),
    "geofence": ("GET", "/app/service/geofence/query", "positionId", "home", "geofence of the home"),
    "dashboards": ("GET", "/app/layout/dashboard/shortcut/list", "", "", "dashboards of the app home page"),
    "dashboard_suggestions": ("GET", "/app/layout/dashboard/suggestions", "positionId", "home", "dashboards the app suggests"),
    "dashboard_members": ("GET", "/app/layout/share/members", "positionId", "home", "members and the dashboards they see"),
    "backgrounds": ("GET", "/app/background/list", "", "", "background pictures offered for rooms"),
    "home_background": ("GET", "/app/background/query", "positionId", "home", "background picture of a home or room id"),
    "home_tags": ("GET", "/family/position/tags", "positionId", "home", "tags of the home"),
    "home_counts": ("GET", "/position/statisticData/query", "positionId", "home", "number of devices, scenes, automations"),
    "home_services": ("GET", "/app/discover/service/common/list", "positionId", "home", "services pinned on the home page"),
    "home_gateways": ("GET", "/position/gateway/query", "positionId", "home", "hubs of the home, with firmware state"),
    "shared_devices": ("POST", "/position/share/device/list", "positionId", "home", "devices that can be shared, with permission"),
    "share_members": ("GET", "/position/share/query", "positionId", "home", "people the home is shared with"),
    "endpoint_labels": ("POST", "/app/qlink/endpoint/labels", "positionId", "home", "endpoints (channels, buttons) of every device, with labels"),
    "device_groups": ("GET", "/app/group/exist/list", "deviceId", "device", "groups a device belongs to"),
    "groupable": ("GET", "/app/qlink/group/support/list", "", "", "devices that can be put in a group"),
    "device_kit": ("GET", "/dev/suite/details", "did", "device", "devices sold as a kit with this one"),
    "related_items": ("GET", "/dev/related/items/id", "deviceId", "device", "sub-items of a device"),
    "children": ("GET", "/dev/children/query", "did", "device", "child devices of a hub, with time zone and room"),
    "offline_guess": ("GET", "/app/dev/query/offline/infer", "did", "device", "why the cloud thinks a device is offline"),
    "cloud_storage": ("GET", "/app/cloud-storage/service/status", "deviceId", "device", "cloud video plan of a camera"),
    "free_rights": ("GET", "/app/free/rights/check", "positionId", "home", "free service rights of the home"),
    "service_rules": ("GET", "/service/rule/action/query", "positionId", "home", "devices with service rules"),
    "automation_subjects": ("GET", "/ifttt/trigger/query", "positionId", "home", "everything that can trigger an automation"),
    "action_subjects": ("GET", "/ifttt/action/query", "positionId", "home", "everything an automation can act on"),
    "automation_functions": ("GET", "/ifttt/func/query", "positionId", "home", "function blocks for automations"),
    "scene_name_ideas": ("GET", "/ifttt/scene/name/predictions", "", "", "scene names and icons the app suggests"),
    "matter_device": ("GET", "/matter/dev/detail", "did", "device", "endpoints and traits of a Matter device"),
    "matter_leader": ("GET", "/matter/leader/get", "did", "device", "hub that leads the Matter network"),
    "ir_iptv_brands": ("GET", "/irdevice/iptv/brands", "", "", "set-top box brands for IR remotes"),
    "voice_languages": ("GET", "/app/dev/voice/list", "did", "device", "voice packs of a hub"),
    "ptz_presets": ("GET", "/devex/camera/ptz/position/list", "did", "device", "saved positions of a pan and tilt camera"),
    "ptz_cruises": ("GET", "/devex/camera/ptz/cruise/list", "did", "device", "cruises of a pan and tilt camera"),
    "video_search_devices": ("GET", "/devex/camera/video/position/devices", "positionId", "home", "cameras with video search and summary switches"),
    "video_tags": ("GET", "/devex/camera/video/intelligent/tags", "", "", "tags used to filter camera events"),
    "face_limit": ("GET", "/devex/face/limit", "deviceId", "device", "how many faces a camera can hold"),
    "car_limit": ("GET", "/devex/car/limit", "deviceId", "device", "how many vehicles a camera can hold"),
    "statistics_support": ("GET", "/res/statistics/support/query", "", "", "resources that have statistics, by model"),
    "device_categories": ("GET", "/app/dev/categories", "", "", "catalogue of device categories the app can add"),
    "category_types": ("GET", "/app/qlink/device/category/types", "", "", "device types by category"),
    "linked_apps": ("GET", "/app/app2app/config", "", "", "third-party apps the account can be linked with"),
    "firmware_dot": ("GET", "/ota/query/firmware/red/dot", "", "", "whether any firmware update is waiting"),
    "unread": ("GET", "/app/message/unread/query", "", "", "unread message counts"),
    "previous_thread": ("GET", "/app/dev/thread/previous", "did", "device", "Thread network a device was on before"),
    "supported_hubs": ("GET", "/app/dev/query/support/gateway", "subjectId", "device", "hubs a device can be attached to"),
    "group_config": ("GET", "/app/group/config/get", "subjectId", "device", "settings of a group"),
    "value_names": ("GET", "/app/res/attr/alias/query", "subjectId", "device", "custom names given to the values of a device"),
    "security_default_triggers": ("GET", "/app/security/device/trigger/default/query", "deviceId", "device", "what a device triggers by default in the alarm"),
    "device_checks": ("GET", "/dev/check/config", "did", "device", "checks the app runs on a device"),
    "consumables": ("GET", "/dev/consumable/material/info", "subjectId", "device", "consumables of a device (filters, food...)"),
    "hub_detail": ("GET", "/dev/query/gateway/detail", "deviceId", "device", "hub details"),
    "pairing_info": ("GET", "/dev/subdevice/connect/info", "did", "device", "state of the pairing window of a hub"),
    "ir_ac_state": ("GET", "/irdevice/ac/state", "did", "device", "last state sent by an air conditioner remote"),
    "ir_functions": ("GET", "/irdevice/remote/functions", "did", "device", "functions of an IR remote"),
    "firmware_modules": ("GET", "/ota/query/firmware/multi/module", "did", "device", "firmware of each module of a device"),
    "device_automations": ("GET", "/ifttt/linkage/query/list", "subjectId", "device", "automations that use a device"),
    "device_scenes": ("GET", "/ifttt/scene/query/list", "subjectId", "device", "scenes that use a device"),
    "service_rule_log": ("GET", "/service/rule/log/query", "subjectId", "device", "log of the service rules of a device"),
}


_RAW_BLOCKED_ROOTS = ("/user/", "/account/", "/pay/", "/vas/", "/oss/", "/manager/", "/term/")
_RAW_BLOCKED_WORDS = ("unbind", "/replace", "break/binding", "transfer", "matter/remove", "passw", "pwd", "cert",
                      "authcode", "bindkey", "installcode", "dev/key/", "p2p", "/close", "magicpair", "bluetooth",
                      "all/delete", "bind/user", "/share/", "logout", "login", "register")
_SECRET_KEY = re.compile(r"secret|token|passw|pwd|private|accesskey|encrykey|^key$|^sts|awssts", re.I)


def _mask(node: Any) -> Any:
    """Copy of an app API answer with credentials replaced by ``***``."""
    if isinstance(node, dict):
        return {k: ("***" if _SECRET_KEY.search(str(k)) and v not in (None, "", 0) else _mask(v)) for k, v in node.items()}
    if isinstance(node, list):
        return [_mask(v) for v in node]
    return node


def _walk_values(node: Any):
    if isinstance(node, dict):
        for v in node.values():
            yield from _walk_values(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_values(v)
    elif isinstance(node, str):
        yield node


def _param(param: dict[str, Any]) -> dict[str, Any]:
    """A catalogue parameter, shortened: id, name, range or options."""
    out: dict[str, Any] = {"id": param.get("paramId"), "name": param.get("paramName")}
    low, high = param.get("minValue"), param.get("maxValue")
    if isinstance(low, (int, float)) and isinstance(high, (int, float)) and low < high:
        out["range"] = [low, high]
    if param.get("paramUnit"):
        out["unit"] = param["paramUnit"]
    enum = param.get("paramEnum")
    if isinstance(enum, str) and enum.strip().startswith("{"):
        try:
            enum = json.loads(enum)
        except json.JSONDecodeError:
            enum = None
    if isinstance(enum, dict) and enum:
        out["options"] = enum
    return out


def _flag(value: Any) -> bool | None:
    return None if value is None else str(value) == "1"


def _guard_name(row: dict[str, Any], index: int) -> str:
    serial = row.get("serialNum")
    if isinstance(serial, int) and 0 <= serial < len(GUARD_NAMES):
        return GUARD_NAMES[serial]
    return str(row.get("name") or f"Guard mode {index + 1}")


def _named(devices: Any, name_key: str = "deviceName") -> list[dict[str, Any]]:
    return [{"name": d.get(name_key) or d.get("subjectName"), "room": d.get("positionName"),
             "enabled": _flag(d.get("enable"))} for d in devices or [] if isinstance(d, dict)]


def _siren_config(raw: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    config = raw.get("config") or {}
    out: dict[str, Any] = {"mode": config.get("alarmMode"), "by_guard_mode": {}}
    for key, value in (config.get("alarmMap") or {}).items():
        audio = value.get("alarmAudio") or {}
        out["by_guard_mode"][names.get(key, key)] = {
            "volume": audio.get("alarmVolume"), "duration_s": audio.get("alarmTime"),
            "sound_index": audio.get("alarmMusicIndex"), "devices": _named(value.get("alarmDev"))}
    return out


def _light_config(raw: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    config = raw.get("config") or {}
    return {"mode": config.get("lightMode"),
            "by_guard_mode": {names.get(key, key): {"lights": _named(value.get("lightDevs")),
                                                    "enabled": _flag(value.get("securityState"))}
                              for key, value in (config.get("lightMap") or {}).items()}}


def _camera_config(raw: dict[str, Any], _names: dict[str, str]) -> dict[str, Any]:
    config = raw.get("config") or {}
    privacy, video = config.get("privacyConfig") or {}, config.get("videoRecording") or {}
    return {"privacy": {"automatic": _flag(privacy.get("autoModel")),
                        "cameras_off_in_home_mode": _flag(privacy.get("homeEnable")),
                        "cameras_off_in_away_mode": _flag(privacy.get("leaveEnable")),
                        "cameras_off_in_night_mode": _flag(privacy.get("nightEnable")),
                        "cameras_off_when_disarmed": _flag(privacy.get("alertDisable")),
                        "cameras_off_during_alarm": _flag(privacy.get("alarm"))},
            "recording": {"enabled": _flag(video.get("enableVideo")), "on_alarm": _flag(video.get("alarmVideo"))},
            "raw": {"privacyConfig": privacy, "videoRecording": video}}


def _sos_config(raw: dict[str, Any], _names: dict[str, str]) -> dict[str, Any]:
    """SOS, duress and fall settings. Lock user ids and codes are left out."""
    duress, fall, sos = raw.get("coerceConfig") or {}, raw.get("tumbleConfig") or {}, raw.get("sosConfig") or {}
    timeout = raw.get("alarmTimeoutConfig") or {}

    def lock_users(devices: Any) -> list[dict[str, Any]]:
        return [{"name": d.get("deviceName"), "room": d.get("positionName"),
                 "users": [{"name": p.get("paramName"), "enabled": _flag(p.get("enable"))} for p in d.get("params") or []]}
                for d in devices or []]

    return {"enabled": _flag(raw.get("enable")),
            "sos_buttons": {"sounds_alarm": _flag(sos.get("mappingAlarm")),
                            "devices": [{"name": d.get("subjectName"), "room": d.get("positionName"),
                                         "events": [{"name": e.get("triggerName"), "enabled": _flag(e.get("enable"))}
                                                    for e in d.get("events") or []]} for d in sos.get("sosDevice") or []]},
            "duress": {"sounds_alarm": _flag(duress.get("mappingAlarm")),
                       "fingerprint": _flag(duress.get("fingerprintEnable")),
                       "password": _flag(duress.get("passwordEnable")),
                       "gesture": _flag(duress.get("gestureEnable")),
                       "fingerprint_locks": lock_users(duress.get("fingerprintDevice")),
                       "password_locks": lock_users(duress.get("passwordDevice")),
                       "gesture_devices": _named(duress.get("gestureDevice")),
                       "gestures": duress.get("gestureMap")},
            "fall_detection": {"enabled": _flag(fall.get("enable")), "sounds_alarm": _flag(fall.get("mappingAlarm")),
                               "after_s": fall.get("time"), "devices": _named(fall.get("tumbleDevice"))},
            "alarm_timeout": {"enabled": _flag(timeout.get("enable")), "after": timeout.get("time")}}


def _mode_sensors(raw: Any) -> list[dict[str, Any]]:
    """Sensors a guard mode can watch, with which of their events are switched on."""
    return [{"name": d.get("subjectName"), "id": d.get("subjectId"), "room": d.get("positionName"),
             "events": [{"name": e.get("triggerName"), "enabled": _flag(e.get("enable"))} for e in d.get("events") or []]}
            for d in raw or [] if isinstance(d, dict)]


def _custom_triggers(raw: Any) -> list[str]:
    return [describe_item(c) for c in (raw or {}).get("condition") or []]


def _hazard_config(raw: Any, _names: dict[str, str]) -> dict[str, Any]:
    """Hazard response: the devices that react to smoke, gas or a leak. Only those switched on are named."""
    devices = ((raw or {}).get("config") or {}).get("disasterDevs") or []
    return {"available": len(devices),
            "enabled": [{"name": d.get("deviceName"), "room": d.get("positionName")} for d in devices if _flag(d.get("enable"))]}


def _security_cameras(raw: Any, _names: dict[str, str]) -> list[dict[str, Any]]:
    return _named(raw if isinstance(raw, list) else [])


def _masked(value: Any) -> str | None:
    """A phone number or an e-mail address, with only its ends left readable."""
    text = str(value or "")
    if not text:
        return None
    if "@" in text:
        name, _, domain = text.partition("@")
        return f"{name[:1]}***@{domain}"
    return "***" + text[-2:]


def _message_config(raw: dict[str, Any], _names: dict[str, str]) -> dict[str, Any]:
    alarm = raw.get("alarmMessage") or {}
    return {"alarm": {"sms": _flag(alarm.get("smsEnable")), "sms_to": _masked(alarm.get("sms")),
                      "sms_delay_s": alarm.get("smsDelay"), "email": _flag(alarm.get("emailEnable")),
                      "email_to": _masked(alarm.get("email")), "wechat": _flag(alarm.get("wechatEnable"))},
            "entry_delay_started": _flag((raw.get("delayAlarmMessage") or {}).get("enable")),
            "armed_or_disarmed": _flag((raw.get("deployRemoveMessage") or {}).get("enable")),
            "anomaly": _flag((raw.get("anomalyMessage") or {}).get("enable"))}


def _arming_config(raw: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    """How the guard modes get armed without the app: geofence, schedule, gestures, buttons."""
    config = raw.get("config") or {}
    fence, gesture = config.get("geofence") or {}, config.get("gestureEnable") or {}
    return {"geofence": {"enabled": _flag(fence.get("geofenceEnable")), "on_arrival": fence.get("arrive"),
                         "on_leaving": fence.get("leave")},
            "schedules": (config.get("cronSchedule") or {}).get("cronList") or [],
            "exit_delays_s": {names.get(str(d.get("linkageId")), d.get("linkageName")): d.get("delayTime")
                              for d in config.get("delayEnable") or []},
            "gestures": {"enabled": _flag(gesture.get("enable")), "cameras": _named(gesture.get("cameraDev")),
                         "mapping": config.get("gestureMapping")},
            "device_triggers": [{"trigger": describe_item(t), "room": t.get("positionName"), "does": t.get("action"),
                                 "enabled": _flag(t.get("status"))}
                                for t in (config.get("deviceTrigger") or {}).get("triggerList") or []]}


class Home:
    """App API calls that are not tied to one LANLink trait."""

    def __init__(self, service: AqaraLocal) -> None:
        self.svc = service
        self._homes: list[dict[str, Any]] = []
        self._homes_time = 0.0
        self._guard_ids: dict[str, list[tuple[str, str]]] = {}

    # ------------------------------------------------------------------ transport

    async def _call(self, method: str, path: str, *, params: dict[str, Any] | None = None,
                    body: dict[str, Any] | None = None) -> Any:
        cloud = self.svc._cloud  # noqa: SLF001
        if cloud is None:
            raise HomeError("the Aqara cloud session is not started")
        query = _query(params or {})
        text = json.dumps(body) if body is not None else None

        async def call(token: str) -> Any:
            url = f"{cloud._area.server}{APP}{path}" + (f"?{query}" if query else "")  # noqa: SLF001
            payload = await cloud._signed_request(  # noqa: SLF001
                method, url, sign_source=text if text is not None else query, token=token, body=text)
            code = payload.get("code")
            if str(code) == "0":
                return payload.get("result")
            try:
                number = int(code)
            except (TypeError, ValueError):
                number = None
            message = f"Aqara cloud answered code {code}: {payload.get('message')}"
            if number in _AUTH_FAILURE_CODES:
                raise AqaraCloudAuthError(message)
            raise HomeError(message, number)
        return await self.svc._cloud_call(call)  # noqa: SLF001

    async def get(self, path: str, **params: Any) -> Any:
        return await self._call("GET", path, params=params)

    async def post(self, path: str, body: dict[str, Any]) -> Any:
        return await self._call("POST", path, body=body)

    # ------------------------------------------------------------------ guards

    def _check_account_write(self) -> None:
        from .service import WriteRefused
        if not self.svc.s.allow_write:
            raise WriteRefused("writes are disabled (set AQARA_ALLOW_WRITE=true to enable them)")

    def check_actions(self, actions: list[dict[str, Any]]) -> None:
        """Refuse actions aimed at a device a direct write would refuse."""
        self._check_account_write()
        for action in actions:
            subject = str(action.get("subjectId") or "")
            device = self.svc.devices.get(subject) or self.svc.cloud_only.get(subject)
            if device is not None:
                self.svc.check_write(device, {})

    # ------------------------------------------------------------------ homes

    async def homes(self, refresh: bool = False) -> list[dict[str, Any]]:
        if self._homes and not refresh and time.time() - self._homes_time < 300:
            return self._homes
        result = await self.get("/app/position/query/home/list",
                                needDefaultRoom="false", size=300, startIndex=0) or {}
        self._homes = [
            {"id": h.get("homeId") or h.get("positionId"), "name": h.get("homeName") or h.get("positionName") or "",
             "owner": bool(h.get("owner")),
             "rooms": [{"id": r.get("roomId"), "name": r.get("roomName")} for r in h.get("rooms") or []]}
            for h in result.get("homes") or []
        ]
        self._homes_time = time.time()
        return self._homes

    async def pick_homes(self, home: str = "") -> list[dict[str, Any]]:
        """Homes matching a name or id; all of them when nothing is given."""
        homes = await self.homes()
        q = home.strip().lower()
        if not q:
            return homes
        exact = [h for h in homes if q in (str(h["id"]).lower(), h["name"].lower())]
        found = exact or [h for h in homes if q in h["name"].lower()]
        if not found:
            raise LookupError(f"no home matches {home!r}. Homes: {sorted(h['name'] for h in homes)}")
        return found

    async def one_home(self, home: str = "") -> dict[str, Any]:
        found = await self.pick_homes(home)
        if len(found) == 1:
            return found[0]
        if not home.strip():
            # Several homes and none named: take the one of the first connected hub.
            for did in self.svc.hubs:
                try:
                    detail = await self.device_detail(did)
                except Exception:  # noqa: BLE001
                    continue
                match = [h for h in found if h["id"] == detail.get("homeId")]
                if match:
                    return match[0]
        raise LookupError(f"several homes ({sorted(h['name'] for h in found)}): say which one")

    async def device_detail(self, did: str) -> dict[str, Any]:
        result = await self.get("/app/dev/query/detail", area=self.svc.s.region, dids=json.dumps([did]))
        return result[0] if isinstance(result, list) and result else {}

    # ------------------------------------------------------------------ automations

    async def automations(self, home: str = "") -> list[dict[str, Any]]:
        rows = []
        for h in await self.pick_homes(home):
            start = 0
            while True:
                result = await self.get("/app/position/linkage/query", positionId=h["id"], size=200,
                                        startIndex=start) or {}
                page = result.get("ifttts") or []
                rows += [{"id": a.get("linkageId"), "name": a.get("name") or "", "enabled": a.get("enable") == 1,
                          "group": a.get("groupName") or "", "home": h["name"], "home_id": h["id"],
                          "abnormal": bool(a.get("abnormal")), "updated": a.get("updateTime")} for a in page]
                start += len(page)
                if len(page) < 200:
                    break
        return rows

    @staticmethod
    def _pick(rows: list[dict[str, Any]], query: str, what: str) -> dict[str, Any]:
        q = query.strip()
        low = q.lower()
        by_id = [r for r in rows if r["id"] == q]
        exact = by_id or [r for r in rows if r["name"].lower() == low]
        found = exact or [r for r in rows if low and low in r["name"].lower()]
        if len(found) == 1:
            return found[0]
        if not found:
            raise LookupError(f"no {what} matches {query!r}")
        names = ", ".join(sorted(f"{r['name']} ({r['id']})" for r in found)[:12])
        raise LookupError(f"{len(found)} {what}s match {query!r}: {names}. Use the id.")

    async def find_automation(self, query: str) -> dict[str, Any]:
        return self._pick(await self.automations(), query, "automation")

    async def automation_detail(self, linkage_id: str) -> dict[str, Any]:
        result = await self.get("/ifttt/linkage/pro/wit/detail", linkageId=linkage_id)
        if not isinstance(result, dict):
            raise HomeError(f"no detail for automation {linkage_id}")
        return result

    async def save_automation(self, definition: dict[str, Any], automation: str = "",
                              enabled: bool | None = None) -> dict[str, Any]:
        """Create (no ``automation``) or update an automation; returns what was saved."""
        if not isinstance(definition, dict):
            raise HomeError("the definition must be a JSON object")
        base: dict[str, Any] = {}
        if automation.strip():
            row = await self.find_automation(automation)
            base = await self.automation_detail(row["id"])
        creating = not base
        for key in ("name", "whenConfig", "thenConfig"):
            if creating and not definition.get(key):
                raise HomeError(f"a new automation needs '{key}'")
        configs = {key: _wrap(definition[key]) if key in definition else _wrap(base.get(key)) for key in _CONFIGS}
        if creating:
            # Items copied from another automation carry its ids: the cloud gives new ones.
            configs["whenConfig"]["content"] = _strip_ids(configs["whenConfig"]["content"], "conditionId")
            configs["ifConfig"]["content"] = _strip_ids(configs["ifConfig"]["content"], "conditionId")
            configs["thenConfig"]["content"] = _strip_ids(configs["thenConfig"]["content"], "actionId")
        if not configs["thenConfig"]["content"]:
            raise HomeError("an automation needs at least one action in thenConfig")
        self.check_actions(configs["thenConfig"]["content"])
        if creating:
            position = definition.get("positionId") or (await self.one_home(str(definition.get("home") or "")))["id"]
        else:
            position = base.get("positionId")
        body = {
            "executeOnce": bool(definition.get("executeOnce", base.get("executeOnce", False))),
            "fenceDataList": None,
            "iconInfo": definition.get("iconInfo", base.get("iconInfo", "")),
            "ifConfig": configs["ifConfig"],
            "linkageId": base.get("linkageId"),
            "name": definition.get("name") or base.get("name"),
            "oldLinkageId": None,
            "positionId": position,
            "tags": None,
            "thenConfig": configs["thenConfig"],
            "whenConfig": configs["whenConfig"],
        }
        result = await self.post("/ifttt/linkage/pro/wit/set", body)
        linkage_id = (result.get("linkageId") if isinstance(result, dict) else None) or base.get("linkageId")
        if not linkage_id:
            raise HomeError("the cloud accepted the automation but returned no id")
        # The cloud switches an automation on every time it is saved: put the wanted state back.
        wanted = enabled if enabled is not None else (base.get("enable") == 1 if base else True)
        if not wanted:
            await self.post("/ifttt/enable", {"enable": 0, "linkageId": linkage_id})
        saved = await self.automation_detail(linkage_id)
        out = {"id": linkage_id, "name": saved.get("name"), "enabled": saved.get("enable") == 1,
               "created": creating, "runs_on": [g.get("deviceName") for g in saved.get("downGateways") or []],
               "local": saved.get("isPush2Local") == 1}
        if base.get("groupName") and saved.get("groupName") != base.get("groupName"):
            out["warning"] = f"the automation left its group {base['groupName']!r}; put it back in the Aqara app"
        self.svc._audit({"action": "automation_save", "id": linkage_id, "name": out["name"],  # noqa: SLF001
                         "created": creating, "enabled": out["enabled"]})
        return out

    async def enable_automation(self, automation: str, enabled: bool) -> dict[str, Any]:
        self._check_account_write()
        row = await self.find_automation(automation)
        await self.post("/ifttt/enable", {"enable": 1 if enabled else 0, "linkageId": row["id"]})
        self.svc._audit({"action": "automation_enable", "id": row["id"], "name": row["name"],  # noqa: SLF001
                         "enabled": enabled})
        return row

    async def delete_automation(self, row: dict[str, Any]) -> None:
        self._check_account_write()
        await self.post("/ifttt/batch/delete", {"linkageIds": [row["id"]]})
        self.svc._audit({"action": "automation_delete", "id": row["id"], "name": row["name"]})  # noqa: SLF001

    # ------------------------------------------------------------------ scenes

    async def scenes(self, home: str = "") -> list[dict[str, Any]]:
        rows = []
        for h in await self.pick_homes(home):
            start = 0
            while True:
                result = await self.get("/app/position/scene/query", positionId=h["id"], size=200,
                                        startIndex=start) or {}
                page = result.get("scenes") or []
                rows += [{"id": s.get("sceneId"), "name": s.get("name") or "", "group": s.get("groupName") or "",
                          "home": h["name"], "home_id": h["id"], "abnormal": bool(s.get("abnormal")),
                          "updated": s.get("updateTime")} for s in page]
                start += len(page)
                if len(page) < 200:
                    break
        return rows

    async def find_scene(self, query: str) -> dict[str, Any]:
        return self._pick(await self.scenes(), query, "scene")

    async def scene_detail(self, scene_id: str) -> dict[str, Any]:
        result = await self.get("/ifttt/scene/query/detail", sceneId=scene_id)
        if not isinstance(result, dict):
            raise HomeError(f"no detail for scene {scene_id}")
        return result

    async def save_scene(self, definition: dict[str, Any], scene: str = "") -> dict[str, Any]:
        if not isinstance(definition, dict):
            raise HomeError("the definition must be a JSON object")
        base: dict[str, Any] = {}
        if scene.strip():
            base = await self.scene_detail((await self.find_scene(scene))["id"])
        creating = not base
        content = definition.get("content", base.get("content"))
        if isinstance(content, dict):
            content = content.get("content")
        if not isinstance(content, list) or not content:
            raise HomeError("a scene needs a 'content' list with at least one action")
        if creating:
            content = _strip_ids(content, "actionId")
        name = definition.get("name") or base.get("name")
        if not name:
            raise HomeError("a new scene needs a 'name'")
        self.check_actions(content)
        body: dict[str, Any] = {
            "name": name,
            "positionId": base.get("positionId") or definition.get("positionId")
            or (await self.one_home(str(definition.get("home") or "")))["id"],
            "iconId": definition.get("iconId") or base.get("iconId") or "ctrl_scene_default",
            "content": content,
        }
        if creating:
            result = await self.post("/ifttt/scene/create", body)
            scene_id = result.get("sceneId") if isinstance(result, dict) else result
        else:
            scene_id = base["sceneId"]
            await self.post("/ifttt/scene/update", {"sceneId": scene_id, **body})
        if not scene_id:
            raise HomeError("the cloud accepted the scene but returned no id")
        out = {"id": scene_id, "name": name, "created": creating, "actions": len(content)}
        self.svc._audit({"action": "scene_save", **out})  # noqa: SLF001
        return out

    async def run_scene(self, scene: str) -> dict[str, Any]:
        row = await self.find_scene(scene)
        detail = await self.scene_detail(row["id"])
        self.check_actions(detail.get("content") or [])
        await self.post("/ifttt/scene/run", {"sceneId": row["id"]})
        self.svc._audit({"action": "scene_run", "id": row["id"], "name": row["name"]})  # noqa: SLF001
        return row

    async def delete_scene(self, row: dict[str, Any]) -> None:
        self._check_account_write()
        await self.post("/ifttt/scene/delete", {"sceneId": row["id"]})
        self.svc._audit({"action": "scene_delete", "id": row["id"], "name": row["name"]})  # noqa: SLF001

    # ------------------------------------------------------------------ security (guard modes)

    async def security_modes(self, home: str = "", refresh: bool = False) -> list[dict[str, Any]]:
        """Guard modes of the alarm system, with their state.

        Each mode is a subject ``L.<number>`` of model ``app.ifttt.position_user_alert``.
        ``/app/security/list/query`` lists the four modes of a home; when it answers nothing,
        one mode is looked for in the automations and the others next to it (consecutive
        numbers). Resource ``130.0.85`` is 1 while the mode is armed, ``130.2.85`` 1 while
        the alarm sounds.
        """
        out = []
        for h in await self.pick_homes(home):
            ids = None if refresh else self._guard_ids.get(h["id"])
            if ids is None:
                ids = await self._find_guard_ids(h)
                self._guard_ids[h["id"]] = ids
            for sid, name in ids:
                try:
                    values = await self.resources(sid, [GUARD_ARMED, GUARD_ALARM])
                except HomeError:
                    values = {}
                out.append({"id": sid, "name": name, "home": h["name"], "home_id": h["id"],
                            "armed": str(values.get(GUARD_ARMED)) == "1" if GUARD_ARMED in values else None,
                            "alarm_sounding": str(values.get(GUARD_ALARM)) == "1" if GUARD_ALARM in values else None})
        return out

    async def _find_guard_ids(self, home: dict[str, Any]) -> list[tuple[str, str]]:
        try:
            listed = await self.get("/app/security/list/query", positionId=home["id"]) or []
        except HomeError:
            listed = []
        rows = sorted((r for r in listed if isinstance(r, dict) and r.get("linkageId")),
                      key=lambda r: r.get("serialNum") or 0) if isinstance(listed, list) else []
        if rows:
            return [(str(r["linkageId"]), _guard_name(r, i)) for i, r in enumerate(rows)]
        names: dict[str, str] = {}
        for row in await self.automations(home["id"]):
            detail = await self.get("/ifttt/linkage/pro/wit/detail", linkageId=row["id"]) or {}
            for part in ("whenConfig", "ifConfig", "thenConfig"):
                for item in (detail.get(part) or {}).get("content") or []:
                    if item.get("subjectModel") == GUARD_MODEL and item.get("subjectId"):
                        names.setdefault(str(item["subjectId"]), str(item.get("subjectName") or ""))
            if names:
                break
        if not names:
            return []
        seed = next(iter(names))
        try:
            number = int(seed.removeprefix("L."))
        except ValueError:
            return [(seed, names[seed])]
        found = {number}
        for step in (-1, 1):
            n = number + step
            while abs(n - number) < 4:
                try:
                    if not await self.catalogue(f"L.{n}", "action"):
                        break
                except HomeError:
                    break
                found.add(n)
                n += step
        ordered = sorted(found)
        defaults = GUARD_NAMES if len(ordered) == len(GUARD_NAMES) else ()
        return [(f"L.{n}", names.get(f"L.{n}") or (defaults[i] if defaults else f"Guard mode {i + 1}"))
                for i, n in enumerate(ordered)]

    async def security_settings(self, home: str = "", mode: str = "") -> list[dict[str, Any]]:
        """What the Security pages of the app show, read from ``/app/security/*`` (read-only).

        Per home: each guard mode with its entry and exit delays, the sensors that trigger it
        and the devices that sound; the siren sound, the alarm lighting, the camera privacy and
        recording rules, the SOS and duress settings, the notifications and the automatic arming. ``mode`` keeps one guard mode and gives
        its sensors and sounding devices in full.
        """
        wanted = await self.find_guard_mode(mode, home) if mode.strip() else None
        out = []
        for h in await self.pick_homes(wanted["home_id"] if wanted else home):
            rows = [m for m in await self.security_modes(h["id"]) if not wanted or m["id"] == wanted["id"]]
            modes = []
            for m in rows:
                entry = {"id": m["id"], "name": m["name"], "armed": m["armed"], "alarm_sounding": m["alarm_sounding"]}
                try:
                    detail = await self.get("/app/security/detail/query", linkageId=m["id"]) or {}
                except HomeError as exc:
                    entry["error"] = str(exc)
                    modes.append(entry)
                    continue
                triggers = [describe_item(c) for c in (detail.get("conditions") or {}).get("content") or []]
                sounding = [{"name": g.get("subjectName"), "id": g.get("subjectId"), "room": g.get("positionName"),
                             "enabled": _flag(g.get("enable"))} for g in detail.get("gatewayEnable") or []]
                entry.update({"app_name": detail.get("name"),
                              "entry_delay_s": detail.get("delayAlarmTime"),
                              "exit_delay_s": detail.get("delayArmingTime"),
                              "time_zone": detail.get("timeZone"),
                              "runs_on_hub": _flag(detail.get("isPush2Local")),
                              "trigger_count": len(triggers)})
                if wanted:
                    entry["triggers"] = triggers
                    entry["sounding_devices"] = sounding
                    entry["instant_devices"] = [d.get("subjectName") for d in detail.get("strongDevice") or []
                                                if _flag(d.get("isStrong"))]
                    entry["actions"] = [describe_item(a) for a in (detail.get("actions") or {}).get("content") or []]
                    for key, path, shape in (("sensors", "/app/security/event/query", _mode_sensors),
                                             ("custom_triggers", "/app/security/event/custom/query", _custom_triggers)):
                        try:
                            entry[key] = shape(await self.get(path, positionId=h["id"], linkageId=m["id"]))
                        except HomeError as exc:
                            entry[key] = {"error": str(exc)}
                else:
                    entry["sounding_devices"] = [g["name"] for g in sounding if g["enabled"]]
                modes.append(entry)
            item: dict[str, Any] = {"home": h["name"], "home_id": h["id"], "modes": modes}
            if not wanted:
                names = {m["id"]: m["name"] for m in rows}
                for key, path, shape in (("siren", "/app/security/alarm/config/query", _siren_config),
                                         ("alarm_lighting", "/app/security/light/config/query", _light_config),
                                         ("cameras", "/app/security/camera/config/query", _camera_config),
                                         ("sos", "/app/security/sos/config/query", _sos_config),
                                         ("notifications", "/app/security/message/config/query", _message_config),
                                         ("arming", "/app/security/enable/config/query", _arming_config),
                                         ("hazard_response", "/app/security/disaster/config/query", _hazard_config),
                                         ("security_cameras", "/app/security/camera/enable/query", _security_cameras)):
                    try:
                        item[key] = shape(await self.get(path, positionId=h["id"]) or {}, names)
                    except HomeError as exc:
                        item[key] = {"error": str(exc)}
            out.append(item)
        return out

    async def set_security_page(self, page: str, changes: dict[str, Any], home: str = "",
                                send: bool = False) -> dict[str, Any]:
        """Change values of one Security page: read it, replace the given values, write it all back.

        ``changes`` is ``{section: {key: value}}`` with the app's own names; a section or a key
        the page does not have is refused, so nothing new can be added by mistake. The notifications
        page is written back as read; the camera page as ``{"positionId", "config"}``.
        """
        if page not in SECURITY_PAGES:
            raise LookupError(f"Unknown security page {page!r}. Known: {', '.join(SECURITY_PAGES)}.")
        read, write, wrapped = SECURITY_PAGES[page]
        h = await self.one_home(home)
        raw = await self.get(read, positionId=h["id"]) or {}
        target = raw.get("config") if wrapped else raw
        if not isinstance(target, dict) or not target:
            raise HomeError(f"The {page} page of {h['name']} came back empty; nothing to change.")
        if not isinstance(changes, dict) or not changes:
            raise LookupError("Give the changes as {section: {key: value}}. Sections: "
                              + ", ".join(k for k, v in target.items() if isinstance(v, dict)) + ".")
        diff = []
        sections = ", ".join(k for k, v in target.items() if isinstance(v, dict))

        def replace(holder: dict[str, Any], key: str, value: Any, label: str) -> None:
            old_value = holder[key]
            if isinstance(old_value, int) and not isinstance(old_value, bool):
                try:
                    value = int(value)
                except (TypeError, ValueError):
                    raise LookupError(f"{label} takes a whole number.") from None
            elif isinstance(old_value, (dict, list)) and type(value) is not type(old_value):
                raise LookupError(f"{label} takes a {'list' if isinstance(old_value, list) else 'JSON object'}.")
            if old_value == value:
                return
            private = key in _PRIVATE_KEYS
            plain = not isinstance(old_value, (dict, list))
            diff.append({"setting": label,
                         "from": _masked(old_value) if private else old_value if plain else "(current list)",
                         "to": _masked(value) if private else value if plain else "(new list)"})
            holder[key] = value

        for section, values in changes.items():
            current = target.get(section)
            if section in target and section != "positionId" and not isinstance(current, dict):
                replace(target, section, values, section)
                continue
            if not isinstance(current, dict) or not isinstance(values, dict):
                raise LookupError(f"{section!r} is not a section of the {page} page. Sections: {sections}.")
            for key, value in values.items():
                if key not in current:
                    raise LookupError(f"{section}.{key} does not exist. Keys: {', '.join(current)}.")
                replace(current, key, value, f"{section}.{key}")
        out = {"page": page, "home": h["name"], "changes": diff, "sent": False}
        if not diff or not send:
            return out
        self._check_account_write()
        await self.post(write, {"positionId": h["id"], "config": target} if wrapped else raw)
        self.svc._audit({"action": "security_page", "page": page, "home": h["name"], "changes": diff})  # noqa: SLF001
        out["sent"] = True
        return out

    async def set_hazard_device(self, device: str, enabled: bool, home: str = "", send: bool = False) -> dict[str, Any]:
        """Switch one device of the hazard response (what reacts to smoke, gas or a leak) on or off."""
        h = await self.one_home(home)
        raw = await self.get("/app/security/disaster/config/query", positionId=h["id"]) or {}
        rows = [{"id": d.get("deviceId"), "name": d.get("deviceName") or "", "enabled": _flag(d.get("enable"))}
                for d in (raw.get("config") or {}).get("disasterDevs") or []]
        row = self._pick(rows, device, "hazard response device")
        out = {"device": row["name"], "id": row["id"], "home": h["name"], "from": row["enabled"], "to": enabled, "sent": False}
        if row["enabled"] == enabled or not send:
            return out
        self._check_account_write()
        await self.post("/app/security/disaster/enable", {"positionId": h["id"], "subjectId": row["id"], "enable": int(enabled)})
        self.svc._audit({"action": "hazard_device", "id": row["id"], "name": row["name"], "enabled": enabled})  # noqa: SLF001
        out["sent"] = True
        return out

    async def find_guard_mode(self, mode: str, home: str = "") -> dict[str, Any]:
        return self._pick(await self.security_modes(home), mode, "guard mode")

    async def arm_guard_mode(self, row: dict[str, Any], armed: bool) -> None:
        """Arm or disarm one guard mode by writing its ``130.0.85`` resource."""
        self._check_account_write()
        await self.post("/res/write", {"subjectId": row["id"], "data": {GUARD_ARMED: "1" if armed else "0"}})
        self.svc._audit({"action": "guard_mode", "id": row["id"], "name": row["name"], "armed": armed})  # noqa: SLF001

    # ------------------------------------------------------------------ catalogue

    async def catalogue(self, subject_id: str, kind: str) -> list[dict[str, Any]]:
        """Triggers ("trigger") or actions ("action") a subject offers to automations."""
        result = await self.get(f"/ifttt/subject/{kind}/query", applicationSide=1, subjectId=subject_id) or {}
        items = result.get(subject_id) if isinstance(result, dict) else None
        if items is None and isinstance(result, dict):
            items = next((v for v in result.values() if isinstance(v, list) and v), [])
        return [i for i in items or [] if isinstance(i, dict)]

    # ------------------------------------------------------------------ run actions on demand

    async def home_of(self, device: DeviceInfo, home: str = "") -> dict[str, Any]:
        """The home a device belongs to: the one named, else the one the cloud files it under,
        else the only home that has a room of the device's room name, else ``one_home``."""
        if home.strip():
            return await self.one_home(home)
        homes = await self.homes()
        if len(homes) == 1:
            return homes[0]
        try:
            detail = await self.device_detail(device.did)
        except Exception:  # noqa: BLE001
            detail = {}
        match = [h for h in homes if h["id"] == detail.get("homeId")]
        if not match and device.room:
            match = [h for h in homes if any(r["name"] == device.room for r in h["rooms"])]
        if len(match) == 1:
            return match[0]
        return await self.one_home("")

    async def run_actions(self, actions: list[dict[str, Any]], home_id: str, what: dict[str, Any]) -> str:
        """Run a list of actions now, as the app does when testing a scene, without storing a scene.

        ``POST /ifttt/scene/try`` takes the same action items as a scene. Returns the run id.
        """
        if not actions:
            raise HomeError("nothing to run: no action")
        self.check_actions(actions)
        result = await self.post("/ifttt/scene/try", {"positionId": home_id, "content": actions})
        code = result.get("excCode") if isinstance(result, dict) else None
        self.svc._audit({"action": "run_actions", **what, "count": len(actions), "run": code})  # noqa: SLF001
        return str(code or "")

    async def build_action(self, device: DeviceInfo, action: str, params: dict[str, Any]) -> dict[str, Any]:
        """One action item of the app catalogue for a device, with its parameter values filled in."""
        items = await self.catalogue(device.did, "action")
        q = action.strip().lower()
        found = [i for i in items if q in (str(i.get("actionDefinitionId") or "").lower(),
                                           str(i.get("actionName") or "").lower())]
        found = found or [i for i in items if q and q in str(i.get("actionName") or "").lower()]
        if len(found) != 1:
            names = ", ".join(f"{i.get('actionName')} ({i.get('actionDefinitionId')})" for i in (found or items)[:30])
            raise LookupError(f"{device.name}: {'no' if not found else len(found)} action matches {action!r}. "
                              f"Actions: {names or 'none'}")
        item = copy.deepcopy(found[0])
        item["subjectId"] = device.did
        left = {str(k).lower(): v for k, v in params.items()}
        for param in item.get("params") or []:
            keys = [str(param.get("paramId") or "").lower(), str(param.get("paramName") or "").lower()]
            keys.append(keys[0].removeprefix("pd."))
            key = next((k for k in keys if k and k in left), None)
            if key is None:
                if param.get("value") in (None, "") and param.get("defaultValue") in (None, ""):
                    raise HomeError(f"{item.get('actionName')}: parameter {param.get('paramId')} "
                                    f"({param.get('paramName')}) needs a value")
                if param.get("value") in (None, ""):
                    param["value"] = param.get("defaultValue")
                continue
            value = left.pop(key)
            try:
                number = float(value)
                low, high = param.get("minValue"), param.get("maxValue")
                if isinstance(low, (int, float)) and isinstance(high, (int, float)) and low < high \
                        and not low <= number <= high:
                    raise HomeError(f"{param.get('paramName')}: {value} is outside {low:g} to {high:g}")
            except (TypeError, ValueError):
                pass
            param["value"] = str(value)
        if left:
            raise HomeError(f"{item.get('actionName')}: unknown parameters {sorted(left)}; "
                            f"it takes {[p.get('paramId') for p in item.get('params') or []]}")
        return item

    async def run_automation(self, automation: str) -> dict[str, Any]:
        """Run the actions of an automation now. Its triggers and conditions are not looked at."""
        row = await self.find_automation(automation)
        detail = await self.automation_detail(row["id"])
        actions = _strip_ids((detail.get("thenConfig") or {}).get("content") or [], "actionId")
        run = await self.run_actions(actions, detail.get("positionId") or row["home_id"],
                                     {"automation": row["id"], "name": row["name"]})
        return {**row, "run": run, "actions": [describe_item(a) for a in actions]}

    # ------------------------------------------------------------------ account entries outside the LAN

    async def cloud_device(self, device: DeviceInfo) -> dict[str, Any]:
        """What the cloud knows of a group, IR remote, Matter device or other account entry."""
        actions = await self.catalogue(device.did, "action")
        triggers = await self.catalogue(device.did, "trigger")
        names: dict[str, str] = {}
        for item in actions + triggers:
            rids = item.get("rids") or []
            for rid in rids:
                label = str(item.get("actionName") or item.get("triggerName") or "")
                names[rid] = label if len(rids) == 1 and rid not in names else names.get(rid, "")
        values = await self.resources(device.did, sorted(names)) if names else {}
        out: dict[str, Any] = {
            "values": [{"resource": rid, "value": values.get(rid), **({"used_by": names[rid]} if names[rid] else {})}
                       for rid in sorted(names)],
            "actions": [{"id": a.get("actionDefinitionId"), "name": a.get("actionName"), "rids": a.get("rids") or [],
                         **({"endpoint": a["endpointName"]} if a.get("endpointName") else {}),
                         **({"params": [_param(p) for p in a["params"]]} if a.get("params") else {})}
                        for a in actions],
            "triggers": [{"id": t.get("triggerDefinitionId"), "name": t.get("triggerName")} for t in triggers],
        }
        if device.did.startswith("ir."):
            out["remote"] = await self.ir_remote(device.did)
        return out

    async def write_cloud(self, device: DeviceInfo, data: dict[str, str]) -> None:
        """Write resources of an account entry through the cloud (checked on a light group)."""
        self._check_account_write()
        self.svc.check_write(device, {})
        await self.post("/res/write", {"subjectId": device.did, "data": {k: str(v) for k, v in data.items()}})
        self.svc._audit({"action": "cloud_write", "did": device.did, "name": device.name, "data": data})  # noqa: SLF001

    async def ir_remote(self, did: str) -> dict[str, Any]:
        info = await self.get("/irdevice/controller/info", did=did) or {}
        listed = await self.get("/irdevice/controller/keys", did=did) or {}
        kind = info.get("type") or listed.get("type")
        return {"type": {1: "keys", 2: "air conditioner (stateful)"}.get(kind, kind),
                "brand": info.get("brandName") or "",
                "keys": [{"id": k.get("keyId"), "name": k.get("keyName")} for k in listed.get("keys") or []
                         if isinstance(k, dict)]}

    async def ir_press(self, device: DeviceInfo, key: str) -> dict[str, Any]:
        """Send one key of an IR remote through the hub that holds it."""
        self._check_account_write()
        self.svc.check_write(device, {})
        remote = await self.ir_remote(device.did)
        q = key.strip()
        if str(remote["type"]).startswith("air"):
            # Stateful remotes take a state such as P1_M0_T26_S0 (power, mode, temperature, fan speed).
            if not re.fullmatch(r"[PMTSD]\d{1,2}(_[PMTSD]\d{1,2}){0,4}", q):
                raise HomeError("an air conditioner remote takes a state such as P0 (off), P1 (on), T24 or P1_M0_T26_S0")
            body: dict[str, Any] = {"did": device.did, "isProtocol": 0, "acKey": q}
            found = {"id": q, "name": q}
        else:
            keys = remote["keys"]
            match = [k for k in keys if q == str(k["id"])] or [k for k in keys if q.lower() == str(k["name"]).lower()] \
                or [k for k in keys if q and q.lower() in str(k["name"]).lower()]
            if len(match) != 1:
                raise LookupError(f"{device.name}: {'no' if not match else len(match)} key matches {key!r}. "
                                  f"Keys: {', '.join(str(k['name']) for k in keys) or 'none'}")
            found = match[0]
            body = {"did": device.did, "keyId": str(found["id"])}
        await self.post("/irdevice/controller/key/click", body)
        self.svc._audit({"action": "ir_press", "did": device.did, "name": device.name, "key": found["name"]})  # noqa: SLF001
        return found

    async def device_page(self, did: str, view: str = "both") -> dict[str, Any]:
        """The rows of the app's control and settings pages of a device, with current values."""
        layouts: dict[str, Any] = {}
        missing = []
        for name in ("control", "detail") if view == "both" else (view,):
            try:
                layouts[name] = await self.get("/app/view/config/query", subjectId=did, viewId=name)
            except HomeError as exc:
                if exc.code != 3301:
                    raise
                missing.append(name)
        entries = views.describe(layouts)
        if entries:
            values = await self.resources(did, [e["resource"] for e in entries])
            for e in entries:
                if values.get(e["resource"]) not in (None, ""):
                    e["value"] = values[e["resource"]]
                e.pop("source", None)
        return {"rows": entries, "pages_without_layout": missing}

    # ------------------------------------------------------------------ run log

    async def run_log(self, kind: str, home_id: str, start_ms: int | None, end_ms: int | None,
                      size: int = 50, match: str = "") -> list[dict[str, Any]]:
        """Runs of automations ("automation") or scenes ("scene") of a home, newest first.

        The cloud filters by home and by time only; ``match`` (a name part or an id) is applied here.
        """
        path = "/ifttt/scene/query/log" if kind == "scene" else "/ifttt/linkage/query/log"
        q = match.strip().lower()
        out: list[dict[str, Any]] = []
        index = 0
        size = max(1, min(size, 500))
        while len(out) < size and index < 2000:
            body: dict[str, Any] = {"positionId": home_id, "size": 100, "startIndex": index}
            if start_ms is not None:
                body["startTime"] = int(start_ms)
                body["endTime"] = int(end_ms if end_ms is not None else time.time() * 1000)
            page = [e for e in ((await self.post(path, body)) or {}).get("resultList") or [] if isinstance(e, dict)]
            for e in page:
                name = str(e.get("configName") or e.get("linkageName") or e.get("sceneName") or "")
                if q and q not in name.lower() and q != str(e.get("configId") or "").lower():
                    continue
                out.append({
                    "time_ms": int(e.get("timeStamp") or 0) or (e.get("triggerTime") or 0) * 1000,
                    "name": name, "id": e.get("configId"), "run": e.get("executeCode"),
                    "ok": e.get("executeResult") == 0, "result_code": e.get("executeResult"),
                    "ran": e.get("executeTypeDesc") or e.get("executeType"),
                    "triggered_by": e.get("triggerSubjectName") or e.get("triggerSubjectId") or "",
                    "trigger": e.get("triggerDefinitionIdDesc") or e.get("triggerDefinitionName") or "",
                    "room": e.get("triggerPositionName") or "", "actions": e.get("actionSize")})
            if len(page) < 100:
                break
            index += 100
        return out[:size]

    async def run_detail(self, run: str) -> dict[str, Any]:
        """One run of an automation or a scene, with the result of each action."""
        d = await self.post("/ifttt/execute/query/detail", {"executeCode": run}) or {}
        return {"name": d.get("configName"), "id": d.get("configId"), "run": d.get("executeCode"),
                "time_ms": (d.get("triggerTime") or 0) * 1000,
                "triggered_by": d.get("triggerSubjectName") or d.get("triggerSubjectId") or "",
                "actions": [{k: v for k, v in a.items() if v not in (None, "") and k != "userId"}
                            for a in d.get("actionExecuteHistoryList") or [] if isinstance(a, dict)]}

    # ------------------------------------------------------------------ rooms

    async def rooms(self, home_id: str) -> list[dict[str, Any]]:
        result = await self.get("/position/query/list", positionId=home_id) or {}
        return [{"id": p.get("positionId"), "name": p.get("positionName"), "time_zone": p.get("gmtTimeZone"),
                 "order": p.get("sortNo")} for p in result.get("positions") or [] if isinstance(p, dict)]

    async def find_room(self, home_id: str, room: str) -> dict[str, Any]:
        rooms = await self.rooms(home_id)
        q = room.strip().lower()
        found = [r for r in rooms if q in (str(r["id"]).lower(), str(r["name"]).lower())]
        if len(found) != 1:
            raise LookupError(f"{'no' if not found else len(found)} room matches {room!r}. "
                              f"Rooms: {sorted(str(r['name']) for r in rooms)}")
        return found[0]

    async def save_room(self, home: dict[str, Any], name: str, room: str = "") -> dict[str, Any]:
        """Create a room in a home, or rename one (``room`` given). Checked on a real account."""
        self._check_account_write()
        name = name.strip()
        if not name:
            raise HomeError("a room needs a name")
        if room.strip():
            found = await self.find_room(home["id"], room)
            await self.post("/app/position/update/info", {"positionId": found["id"], "positionName": name})
            out = {"id": found["id"], "name": name, "was": found["name"], "created": False}
        else:
            if any(str(r["name"]).lower() == name.lower() for r in await self.rooms(home["id"])):
                raise HomeError(f"{home['name']} already has a room named {name!r}")
            result = await self.post("/app/position/create", {"positionName": name, "parentPositionId": home["id"]})
            out = {"id": (result or {}).get("roomId") if isinstance(result, dict) else result, "name": name, "created": True}
        self._homes = []
        self.svc._audit({"action": "room_save", "home": home["id"], **out})  # noqa: SLF001
        return out

    async def delete_room(self, home: dict[str, Any], room: dict[str, Any]) -> None:
        self._check_account_write()
        inside = sorted(d.name for d in [*self.svc.devices.values(), *self.svc.cloud_only.values()]
                        if d.room == room["name"])
        if inside:
            raise HomeError(f"{room['name']} still holds {len(inside)} device(s) ({', '.join(inside[:5])}...): "
                            "move them in the app first")
        await self.post("/app/position/delete", {"positionId": room["id"]})
        self._homes = []
        self.svc._audit({"action": "room_delete", "home": home["id"], "id": room["id"], "name": room["name"]})  # noqa: SLF001

    # ------------------------------------------------------------------ IR remotes: catalogue, rename, learn, delete

    async def ir_catalog(self, category: str = "") -> dict[str, Any]:
        """Kinds of IR remotes the app can add, or the brands of one kind."""
        cats = [{"id": c.get("categoryId"), "name": str(c.get("enName") or c.get("name") or "").strip(),
                 "model": c.get("subjectModel")} for c in await self.get("/irdevice/categories") or []]
        q = category.strip().lower()
        if not q:
            return {"categories": cats}
        found = [c for c in cats if q in (str(c["id"]), c["name"].lower(), str(c["model"]).lower())]
        if len(found) != 1:
            raise LookupError(f"no IR category matches {category!r}. Categories: {[c['name'] for c in cats]}")
        brands = await self.get("/irdevice/categories/brands", categoryId=found[0]["id"]) or []
        return {"category": found[0], "brands": [{"id": b.get("brandId"), "name": b.get("enName") or b.get("name")}
                                                 for b in brands if isinstance(b, dict)]}

    async def ir_rename(self, device: DeviceInfo, name: str) -> None:
        """Rename an IR remote (checked on a real account)."""
        self._check_account_write()
        self.svc.check_write(device, {})
        if not name.strip():
            raise HomeError("a remote needs a name")
        await self.post("/irdevice/controller/update", {"did": device.did, "name": name.strip()})
        self.svc._audit({"action": "ir_rename", "did": device.did, "was": device.name, "name": name.strip()})  # noqa: SLF001

    async def ir_delete(self, device: DeviceInfo) -> None:
        """Delete an IR remote. Address from the app; not tried on a real account."""
        self._check_account_write()
        self.svc.check_write(device, {})
        await self.get("/irdevice/controller/del", did=device.did)
        self.svc._audit({"action": "ir_delete", "did": device.did, "name": device.name})  # noqa: SLF001

    async def ir_learn(self, hub: DeviceInfo, step: str, seconds: int = 20, key_id: str = "") -> Any:
        """Learning of an IR key by a hub: "start", "read" (the code caught, if any) or "cancel".

        Addresses from the app, parameters from the official Open API (write.ir.startLearn); not tried.
        """
        if step == "read":
            return await self.get("/irdevice/irlearn/read", did=hub.did)
        self._check_account_write()
        self.svc.check_write(hub, {})
        if step == "start":
            result = await self.post("/dev/ircode/learn/start", {"did": hub.did, "timeLength": max(5, min(int(seconds), 30))})
        elif step == "cancel":
            result = await self.post("/dev/ircode/learn/cancel", {"did": hub.did, **({"keyId": key_id} if key_id else {})})
        else:
            raise HomeError('step is "start", "read" or "cancel"')
        self.svc._audit({"action": f"ir_learn_{step}", "did": hub.did, "name": hub.name})  # noqa: SLF001
        return result

    # ------------------------------------------------------------------ pairing, timers

    async def pairing(self, hub: DeviceInfo, open_window: bool) -> Any:
        """Open or close the window in which a hub accepts a new Zigbee device.

        Address from the app; ``did`` is the parameter of the official Open API (write.device.openConnect) and
        ``gatewayDid`` the one the app names (ZigbeeStartAccessRequest). Not tried.
        """
        self._check_account_write()
        self.svc.check_write(hub, {})
        result = await self.post(f"/dev/connect/subdevice/{'start' if open_window else 'stop'}",
                                 {"did": hub.did, "gatewayDid": hub.did})
        self.svc._audit({"action": "pairing_open" if open_window else "pairing_close", "did": hub.did, "name": hub.name})  # noqa: SLF001
        return result

    async def timers(self, did: str) -> list[dict[str, Any]]:
        """Countdown tasks the app has set on a device or a group."""
        return [t for t in await self.get("/devex/countdown/task/query", subjectId=did) or [] if isinstance(t, dict)]

    # ------------------------------------------------------------------ read pages of the app, by topic

    async def app_read(self, topic: str, target_id: str = "") -> Any:
        """One of the read addresses of ``APP_TOPICS`` (each answered on a real account)."""
        method, path, param, _kind, _text = APP_TOPICS[topic]
        data = {param: target_id} if param else {}
        result = await (self.post(path, data) if method == "POST" else self.get(path, **data))
        return _mask(result)

    # ------------------------------------------------------------------ any address of the app API

    def app_paths(self, search: str = "") -> list[str]:
        text = (pathlib.Path(__file__).parent / "data" / "app_api_paths.txt").read_text()
        words = search.lower().split()
        return [p for p in text.split() if all(w in p.lower() for w in words)]

    async def app_api(self, method: str, path: str, data: dict[str, Any], confirm: bool) -> Any:
        """Call one address of the app API. GET is a read; POST needs writes enabled and ``confirm``.

        Addresses that leak secrets or cannot be undone on the account are refused.
        """
        from .service import WriteRefused
        method = method.strip().upper()
        clean = "/" + path.strip().removeprefix(APP).strip("/")
        low = clean.lower()
        if method not in ("GET", "POST") or not re.fullmatch(r"/[A-Za-z0-9_\-./{}]+", clean) or ".." in clean:
            raise HomeError("method is GET or POST and path looks like /irdevice/categories")
        if low.startswith(_RAW_BLOCKED_ROOTS) or any(w in low for w in _RAW_BLOCKED_WORDS):
            raise WriteRefused(f"{clean} is not served by this tool (account, sign-in, secrets, removal or transfer)")
        if method == "POST":
            self._check_account_write()
            for value in _walk_values(data):
                device = self.svc.devices.get(value) or self.svc.cloud_only.get(value)
                if device is not None:
                    self.svc.check_write(device, {})
            if not confirm:
                raise HomeError(f"Not sent. POST {clean} may change the account or a device; body: "
                                f"{json.dumps(data, ensure_ascii=False)[:400]}. Call again with confirm=true "
                                "once the user agrees.")
            result = await self.post(clean, data)
            self.svc._audit({"action": "app_api", "path": clean, "body": json.dumps(data, ensure_ascii=False)[:500]})  # noqa: SLF001
        else:
            result = await self.get(clean, **{k: (json.dumps(v) if isinstance(v, (list, dict)) else v)
                                              for k, v in data.items()})
        return _mask(result)

    # ------------------------------------------------------------------ history and statistics

    async def history(self, did: str, resource_ids: list[str], start_ms: int, end_ms: int | None = None,
                      size: int = 50) -> list[dict[str, Any]]:
        """Reported values of legacy resource ids (``0.1.85``...) in a window, newest first."""
        out: list[dict[str, Any]] = []
        scan = ""
        size = max(1, min(size, 1000))
        while len(out) < size:
            body: dict[str, Any] = {"resourceIds": resource_ids, "scanId": scan, "size": str(min(300, size - len(out))),
                                    "startTime": int(start_ms), "subjectId": did}
            if end_ms is not None:
                body["endTime"] = int(end_ms)
            result = await self.post("/res/history/log", body) or {}
            page = [e for e in result.get("data") or [] if isinstance(e, dict)]
            out += page
            scan = result.get("scanId") or ""
            if not page or not scan:
                break
        return out[:size]

    async def view_data(self, did: str, keys: list[str], statistics: bool = False) -> dict[str, dict[str, Any]]:
        """The values the app's device page shows; statistics keys look like ``1d_0_0.13.85``."""
        result = await self.post("/app/view/data/query/new", {
            "dataInfoBeans": [{"processMethod": "statisticsMethod" if statistics else "presentValueMethod",
                               "readKeys": keys}],
            "subjectId": did}) or {}
        return {i["dataKey"]: i for i in result.get("data") or [] if isinstance(i, dict) and "dataKey" in i}

    async def resources(self, did: str, rids: list[str]) -> dict[str, Any]:
        result = await self.post("/res/query/by/resourceId", {"data": [{"options": rids, "subjectId": did}]})
        return {i["resourceId"]: i.get("value") for i in result or [] if isinstance(i, dict) and "resourceId" in i}

    # ------------------------------------------------------------------ firmware

    async def firmware(self, did: str) -> list[dict[str, Any]]:
        result = await self.get("/ota/query/firmware", did=did)
        out = []
        for entry in result or []:
            new = entry.get("upgradeFirmware") or {}
            if not new.get("firmwareVersion"):
                continue
            out.append({"type": entry.get("firmwareType"), "installed": entry.get("firmwareVersion"),
                        "available": new.get("firmwareVersion"), "released_ms": new.get("releaseDate"),
                        "mandatory": bool(new.get("isForce") or new.get("isNecessary")),
                        "notes": " ".join(str(new.get("updateLog") or "").split())[:600]})
        return out

    # ------------------------------------------------------------------ diagnostics

    def zigbee_map(self, hub: DeviceInfo) -> dict[str, Any]:
        """Next hop and link quality of every child of a hub, from the LAN reports."""
        children = [d for d in self.svc.devices.values() if d.parent == hub.did]
        routes = {}
        for d in children:
            hop = d.traits.get(ZIGBEE_NEXT_HOP)
            lqi = d.traits.get(ZIGBEE_LQI)
            try:
                quality = int(float(lqi.value)) if lqi is not None else None
            except (TypeError, ValueError):
                quality = None
            via = str(hop.value) if hop is not None and str(hop.value) in self.svc.devices else ""
            routes[d.did] = (via if via != hub.did else "", quality, hop is not None)
        routers = {via for via, _, _ in routes.values() if via}
        rows = []
        for d in sorted(children, key=lambda x: (x.room, x.name)):
            via, quality, known = routes[d.did]
            rows.append({
                "name": d.name, "did": d.did, "room": d.room, "model": d.model, "online": d.online,
                "via": (self.svc.devices[via].name if via else hub.name) if known else "unknown",
                "via_did": via or (hub.did if known else ""), "lqi": quality,
                "routes_for": sum(1 for v, _, _ in routes.values() if v == d.did) if d.did in routers else 0,
            })
        return {"hub": hub.name, "hub_did": hub.did, "devices": rows}

    async def hub_diagnostics(self, hub: DeviceInfo) -> dict[str, Any]:
        detail = await self.device_detail(hub.did)
        children = [d for d in self.svc.devices.values() if d.parent == hub.did]
        lan = self.svc.hubs.get(hub.did)
        out: dict[str, Any] = {
            "name": hub.name, "did": hub.did, "model": hub.model, "room": hub.room,
            "online": detail.get("state") == 1 if "state" in detail else hub.online,
            "firmware": detail.get("firmwareVersion") or hub.firmware, "mac": detail.get("mac"),
            "time_zone": detail.get("timeZoneId") or detail.get("timeZone"),
            "state_changed_ms": detail.get("statusChangeTime"),
            "children": len(children), "children_cloud_count": detail.get("subDeviceCount"),
            "children_offline": sorted(d.name for d in children if not d.online),
            "lan": ({"connected": lan.connected, "push_confirmed": lan.has_received_report,
                     "seconds_since_last_report": round(lan.seconds_since_last_report())}
                    if lan is not None else "not a configured LANLink hub"),
        }
        weak = [r for r in self.zigbee_map(hub)["devices"] if r["lqi"] is not None and 0 < r["lqi"] < 100]
        out["zigbee_weak_links"] = [{"name": r["name"], "lqi": r["lqi"], "via": r["via"]} for r in weak]
        try:
            matter = await self.resources(hub.did, [MATTER_FABRICS_RID, MATTER_WINDOW_RID])
            fabrics = json.loads(matter.get(MATTER_FABRICS_RID) or "{}").get("list") or []
            out["matter"] = {
                "pairing_window_open": str(matter.get(MATTER_WINDOW_RID)) == "1",
                "controllers": [{"manufacturer": f.get("manufacturer"), "vendor_id": f.get("vendor_id"),
                                 "fabric_index": f.get("fabric_index")} for f in fabrics if isinstance(f, dict)],
            }
        except Exception as exc:  # noqa: BLE001 - not every hub has a Matter bridge
            out["matter"] = f"not read: {exc}"
        try:
            out["firmware_updates"] = await self.firmware(hub.did)
        except Exception as exc:  # noqa: BLE001
            out["firmware_updates"] = f"not read: {exc}"
        return out

    # ------------------------------------------------------------------ cameras, presence, locks, Matter

    async def camera_events(self, home_id: str, did: str, start_ms: int, end_ms: int, size: int) -> list[dict[str, Any]]:
        """Recorded video events. Only names and times: storage credentials are dropped."""
        result = await self.get(
            "/devex/camera/video/intelligent/query", aiDataType=0, aiSortType=0, aiTagList="[]",
            deviceIds=json.dumps([did]) if did else "[]", endTime=int(end_ms), positionId=home_id, reversed=1,
            size=max(1, min(size, 100)), startIndex=0, startTime=int(start_ms), videoTypeList="[]") or {}
        events = []
        for item in result.get("cameraFileList") or []:
            types = sorted({t.get("videoType") for t in item.get("typeListInfo") or [] if t.get("videoType") is not None})
            events.append({"time_ms": item.get("triggerTime"), "camera": item.get("deviceName"),
                           "did": item.get("deviceId"), "event": item.get("videoEventName") or "",
                           "video_types": types, "clip": item.get("videoName"), "seconds": item.get("videoLen"),
                           "summary": item.get("videoAITitle") or "", "has_sub_events": bool(item.get("hasSubEvent"))})
        return events

    async def camera_ai_overview(self, home_id: str) -> dict[str, Any]:
        """What the account knows for its cameras: AI switches per camera, known faces (names only), search tags."""
        cameras = await self.get("/devex/camera/video/position/devices", positionId=home_id) or []
        faces = await self.get("/app/face/info", positionId=home_id) or []
        limit = await self.get("/app/face/limit", positionId=home_id) or {}
        tags = (await self.get("/devex/camera/video/intelligent/tags", positionId=home_id) or {}).get("tagList") or []
        return {
            "cameras": [{"name": c.get("deviceName"), "did": c.get("deviceId"), "model": c.get("model"),
                         "room": c.get("roomName"), "online": bool(c.get("onlineState")),
                         "ai_search": bool(c.get("searchSwitchState")), "ai_summary": bool(c.get("summarySwitchState"))}
                        for c in cameras if isinstance(c, dict)],
            # Only the name and the id: the picture links and their keys stay in the cloud answer.
            "known_faces": [{"id": str(f.get("faceId")), "name": f.get("faceName")} for f in faces if isinstance(f, dict)],
            "known_faces_limit": limit.get("markLimitNumber"),
            "search_tags": [{"group": g.get("tagGroupName"),
                             "tags": [t.get("tagName") for t in g.get("subTags") or [] if isinstance(t, dict)]}
                            for g in tags if isinstance(g, dict)],
        }

    async def camera_detections(self, did: str) -> list[dict[str, Any]]:
        """The AI detections the app offers for one camera, each with the resource that switches it."""
        result = await self.get("/devex/camera/video/cloud/type", deviceId=did) or []
        return [{"name": t.get("name"), "resource": t.get("attr"), "on": bool(t.get("value")), "video_type": t.get("videoType")}
                for t in result if isinstance(t, dict)]

    async def camera_cruises(self, did: str) -> list[dict[str, Any]]:
        """Cruise paths of a pan/tilt camera.

        Only call it for a camera that pans: on a first read the cloud CREATES a "Default" cruise and the five
        factory positions for the camera (seen on a doorbell, 2026-12-18).
        """
        result = await self.get("/devex/camera/ptz/cruise/list", did=did) or []
        return [{"id": c.get("id"), "name": c.get("name"), "selected": bool(c.get("choose")),
                 "stops": [{"position": p.get("name"), "seconds": p.get("duration")}
                           for p in c.get("positionList") or [] if isinstance(p, dict)]}
                for c in result if isinstance(c, dict)]

    async def presence_zones(self, did: str) -> list[dict[str, Any]]:
        result = await self.get("/devex/radar/range/list", deviceId=did)
        return [{"id": z.get("rangeId"), "name": z.get("name"),
                 "type": PRESENCE_REGION_TYPES.get(z.get("regionType"), z.get("regionType")),
                 "sensitivity": z.get("sensitivity"), "cells": z.get("blockList") or []}
                for z in result or [] if isinstance(z, dict)]

    async def save_presence_zone(self, did: str, change: dict[str, Any]) -> dict[str, Any]:
        """Create a detection zone (no ``id``) or change one (``id`` given). Returns what was sent.

        The item sent to ``/devex/radar/range/set`` has the fields a read returns. Without a
        ``rangeId`` the cloud creates a zone and assigns the id. From sfortis/fp2-companion (MIT).
        """
        self._check_account_write()
        device = self.svc.devices.get(did)
        if device is not None:
            self.svc.check_write(device, {})
        cells = change.get("cells")
        if cells is not None and (not isinstance(cells, list) or not cells or len(set(cells)) != len(cells)
                                  or any(not isinstance(c, int) or isinstance(c, bool) or c < 0 for c in cells)):
            raise HomeError("cells must be a list of distinct grid cell numbers, at least one")
        sensitivity = change.get("sensitivity")
        if sensitivity is not None and sensitivity not in (1, 2, 3):
            raise HomeError("sensitivity must be 1 (low), 2 (medium) or 3 (high)")
        name = change.get("name")
        if name is not None and (not isinstance(name, str) or not name.strip()):
            raise HomeError("name must be a non-empty text")
        zone_id = change.get("id")
        if zone_id is None:
            if not cells or not name:
                raise HomeError("a new zone needs a name and cells")
            item = {"deviceId": did, "blockList": list(cells), "colorId": 0, "name": name.strip(), "regionType": 0,
                    "sensitivity": sensitivity or 2, "tagId": "", "tagName": "Other"}
        else:
            current = await self.get("/devex/radar/range/list", deviceId=did) or []
            found = next((z for z in current if isinstance(z, dict) and z.get("rangeId") == zone_id), None)
            if found is None:
                raise HomeError(f"no zone with id {zone_id!r} on this device")
            region = found.get("regionType")
            keys = ["deviceId", "blockList", "colorId", "name", "rangeId", "regionType"]
            if region == 0:
                keys += ["sensitivity", "tagId", "tagName"]
            elif sensitivity is not None:
                raise HomeError("only a detection zone has a sensitivity")
            item = {k: found.get(k) for k in keys}
            item["deviceId"] = did
            if cells is not None:
                item["blockList"] = list(cells)
            if name is not None:
                item["name"] = name.strip()
            if sensitivity is not None:
                item["sensitivity"] = sensitivity
        await self.post("/devex/radar/range/set", item)
        self.svc._audit({"action": "presence_zone_save", "did": did, "zone": item.get("rangeId"),  # noqa: SLF001
                         "name": item.get("name")})
        return item

    async def delete_presence_zones(self, did: str, zone_ids: list[int]) -> None:
        self._check_account_write()
        device = self.svc.devices.get(did)
        if device is not None:
            self.svc.check_write(device, {})
        await self.post("/devex/radar/range/del", {"deviceId": did, "rangeIdList": zone_ids})
        self.svc._audit({"action": "presence_zone_delete", "did": did, "zones": zone_ids})  # noqa: SLF001

    async def lock_info(self, did: str, history_start_ms: int | None, size: int = 30) -> dict[str, Any]:
        users = await self.get("/dev/lock/user/group/info", did=did) or []
        creds = await self.get("/dev/lock/query", deviceId=did, types="[1,2,3,4,5,6,7]") or []
        by_user: dict[str, dict[str, Any]] = {
            str(u.get("typeGroupId")): {"user": u.get("typeGroupName"), "credentials": []} for u in users}
        for c in creds:
            entry = by_user.setdefault(str(c.get("typeGroupId")), {"user": c.get("typeGroupName"), "credentials": []})
            entry["credentials"].append({"type": LOCK_CREDENTIAL_TYPES.get(c.get("type"), c.get("type")),
                                         "name": c.get("typeName"), "id": c.get("typeValue")})
        out: dict[str, Any] = {"users": list(by_user.values())}
        if history_start_ms is not None:
            result = await self.post("/app/lock/res/history/query", {
                "attrs": ["lock_local_log"], "startTime": int(history_start_ms), "endTime": int(time.time() * 1000),
                "startIndex": "0", "size": str(max(1, min(size, 100))), "subjectId": did}) or {}
            out["log"] = [{"time_ms": e.get("timeStamp"), "raw": e.get("value")} for e in result.get("resultList") or []]
        return out

    async def matter_exports(self, home_id: str) -> dict[str, Any]:
        """Scenes and events the hub exposes to other Matter controllers."""
        detail = await self.get("/dev/signals/detail/list/query", positionId=home_id) or {}
        try:
            bridge = await self.get("/dev/signals/bridge/query", positionId=home_id) or {}
        except HomeError:
            bridge = {}
        events = await self.get("/ifttt/event/list", positionId=home_id, size=300, startIndex=0) or []
        return {
            "bridge": {"name": bridge.get("deviceName"), "did": bridge.get("deviceId"), "model": bridge.get("deviceModel")},
            "exported_scenes": [{"id": s.get("id"), "name": s.get("name")} for s in detail.get("scenes") or []],
            "exported_events": [{"id": e.get("id"), "name": e.get("name")} for e in detail.get("events") or []],
            "limits": {"scenes": detail.get("sceneLimit"), "events": detail.get("eventLimit")},
            "custom_events": [{"id": e.get("id"), "name": e.get("name")} for e in events if isinstance(e, dict)],
        }
