"""Offline tests: the Energy page, firmware, messages, notifications and the account pages."""

import json

import pytest

from aqara_local_mcp import energy, server
from aqara_local_mcp.account import _clock, _mac, _plain, _seconds

from test_home import HOME, svc  # noqa: F401  (fixture)

PRICE = {"currency": {"isCustom": False, "content": "CAD"}, "type": "TIERED",
         "detail": {"mode": "YEARLY", "nonSummer": {"startDate": "01-01", "endDate": "12-31", "prices": [
             {"unitPrice": 0.07, "start": 0, "end": 40}, {"unitPrice": 0.11, "start": 40, "end": 999999999}]}}}


def _ok(result):
    return {"code": 0, "result": result}


def test_small_helpers():
    assert _clock(3600) == "01:00" and _clock(14400 + 1800) == "04:30" and _clock(None) is None
    assert _seconds("1:05") == 3900
    with pytest.raises(LookupError):
        _seconds("25:00")
    assert _mac("aabbccddeeff") == "AA:BB:CC:DD:EE:FF"
    assert _plain("<p><strong>Your device is&#xa0;offline!</strong></p>\n<p>Check power</p>") == \
        "Your device is offline! Check power"


async def test_energy_overview_and_unknown_view(svc):
    svc._cloud.answers.update({
        "/app/energy/consumption/preview": _ok({"energyConsumption": 209.5712, "electricCharge": 21.718,
                                                "currencySymbol": "C$",
                                                "lastECs": [{"date": "2026-12-17", "value": 11.6154167}]}),
        "/app/energy/conservation/overview": _ok({"rate": 0.01234, "value": 0.5}),
        "/app/energy/notification-config": _ok({"dailyLimit": 50, "monthlyLimit": 1500}),
    })
    out = json.loads(await server.aqara_energy())
    assert out["month_kwh"] == 209.571 and out["month_bill"] == 21.72 and out["currency"] == "C$"
    assert out["last_days"] == {"2026-12-17": 11.615}
    assert out["reminder_limits_kwh"] == {"daily": 50, "monthly": 1500} and out["saved"]["rate"] == 0.012
    assert "Unknown view" in await server.aqara_energy(view="nope")
    assert "not a date" in await server.aqara_energy(view="trend", start="yesterday")


async def test_energy_trend_rooms_devices_hours(svc):
    seen = {}

    def keep(name, result):
        def answer(body):
            seen[name] = body
            return _ok(result)
        return answer
    svc._cloud.answers.update({
        "/app/energy/consumption/chart/trend": keep("trend", [
            {"doDate": "2026-12-02", "points": [{"aggrEnergy": 2.0, "stage": "PEAK", "energyFee": 0.3},
                                                {"aggrEnergy": 1.0, "stage": "VALLEY", "energyFee": 0.1}]},
            {"doDate": "2026-12-01", "points": [{"aggrEnergy": 1.23456, "stage": "PLAIN", "energyFee": 0.129}]}]),
        "/app/energy/consumption/positionEC": keep("rooms", {"data": [{"roomName": "Office", "value": 0.4}]}),
        "/app/energy/consumption/deviceEC": keep("devices", {"data": [
            {"deviceName": "Rack", "roomName": "Office", "deviceModel": "lumi.plug", "deviceId": "lumi.1",
             "value": 5.7384, "growth": -0.9},
            {"deviceName": "Idle", "deviceId": "lumi.2", "value": 0.0, "growth": 0.0}]}),
        "/app/energy/consumption/temporal-distribution": keep("hours", {"points": [
            {"aggrEnergy": 0.46, "energyFee": 0.05, "startStatTime": 3600, "endStatTime": 7200}]}),
    })
    trend = json.loads(await server.aqara_energy(view="trend", start="2026-12-01", end="2026-12-02", period="month"))
    assert [r["date"] for r in trend["trend"]] == ["2026-12-01", "2026-12-02"]
    assert trend["trend"][0] == {"date": "2026-12-01", "kwh": 1.235, "cost": 0.13}
    assert trend["trend"][1]["by_rate"] == {"PEAK": 2.0, "VALLEY": 1.0} and trend["trend"][1]["kwh"] == 3.0
    assert seen["trend"]["timeDimension"] == "MONTH" and seen["trend"]["positionId"] == HOME
    assert seen["trend"]["endTime"] - seen["trend"]["startTime"] == 2 * 86400000 - 1

    rooms = json.loads(await server.aqara_energy(view="rooms", start="2026-12-01", end="2026-12-02", cost=True))
    assert rooms["rooms"] == [{"room": "Office", "cost": 0.4}] and seen["rooms"]["type"] == energy.COST

    devices = json.loads(await server.aqara_energy(view="devices", end="2026-12-17"))
    assert [d["name"] for d in devices["devices"]] == ["Rack"] and devices["devices"][0]["kwh"] == 5.738
    assert seen["devices"]["homeId"] == HOME and seen["devices"]["type"] == energy.ENERGY
    assert seen["devices"]["date"] == "2026-12-17" and seen["devices"]["previousDate"] == "2026-12-16"

    hours = json.loads(await server.aqara_energy(view="hours", end="2026-12-17"))
    assert hours["hours"] == [{"from": "01:00", "kwh": 0.46, "cost": 0.05}] and seen["hours"]["date"] == "2026-12-17"


async def test_set_energy_price_sends_what_the_page_sends(svc):
    svc._cloud.answers["/app/energy/price"] = _ok(PRICE)
    dry = json.loads(await server.aqara_set_energy_price({"type": "FIXED", "detail": {"unitPrice": 0.1}}))
    assert dry["sent"] is False and [c["setting"] for c in dry["changes"]] == ["type", "detail"]
    assert not svc._cloud.posts("/app/energy/price/set")
    assert "Nothing to change" in await server.aqara_set_energy_price({"type": "TIERED"}, confirm=True)
    assert "Unknown key" in await server.aqara_set_energy_price({"config": {}}, confirm=True)
    sent = json.loads(await server.aqara_set_energy_price({"type": "FIXED", "detail": {"unitPrice": 0.1}}, confirm=True))
    assert sent["sent"] is True
    assert svc._cloud.posts("/app/energy/price/set") == [
        {"positionId": HOME, "type": "FIXED", "currency": PRICE["currency"], "config": {"unitPrice": 0.1}}]


async def test_set_energy_price_needs_everything_when_none_is_stored(svc):
    out = await server.aqara_set_energy_price({"type": "FIXED"}, confirm=True)
    assert "give all three" in out and not svc._cloud.posts("/app/energy/price/set")


async def test_set_energy_settings(svc):
    svc._cloud.answers.update({
        "/app/energy/notification-config": _ok({"dailyLimit": 50, "monthlyLimit": 1500}),
        "/app/energy/user-stat-config": _ok(3),
        "/app/energy/dynamic-price/switch": _ok(False),
    })
    changes = {"daily_limit_kwh": 40, "statistics_flags": 3, "dynamic_price": True,
               "load_power": [{"deviceId": "lumi.1", "loadSlots": [{"loadId": "1", "loadPower": 60}]}],
               "bound_devices": [{"deviceId": "lumi.1", "slaveDeviceIds": ["lumi.2"]}],
               "device_statistics": [{"deviceId": "lumi.2", "deviceClassification": "OTHER", "statEnabled": True}]}
    dry = json.loads(await server.aqara_set_energy_settings(changes))
    assert dry["sent"] is False and "statistics_flags" not in [c["setting"] for c in dry["changes"]]
    assert not [c for c in svc._cloud.calls if c[0] == "POST"]
    sent = json.loads(await server.aqara_set_energy_settings(changes, confirm=True))
    assert sent["sent"] is True
    assert svc._cloud.posts("/app/energy/notification-config/set") == [
        {"positionId": HOME, "dailyLimit": 40, "monthlyLimit": 1500}]
    assert svc._cloud.posts("/app/energy/dynamic-price/switch/set") == [{"positionId": HOME, "enable": True}]
    assert svc._cloud.posts("/app/energy/load-power/device/set")[0]["powers"] == changes["load_power"]
    assert svc._cloud.posts("/app/energy/devices-relation/set")[0]["relations"] == changes["bound_devices"]
    assert svc._cloud.posts("/app/energy/device-stat-config/set")[0]["statConfigs"] == [
        {"deviceId": "lumi.2", "deviceClassification": "OTHER", "statEnabled": 1}]
    assert not svc._cloud.posts("/app/energy/user-stat-config/set")   # unchanged value is not sent
    assert "0 to 3" in await server.aqara_set_energy_settings({"statistics_flags": 7}, confirm=True)
    assert "Unknown setting" in await server.aqara_set_energy_settings({"price": 1}, confirm=True)
    assert "at most 20" in await server.aqara_set_energy_settings(
        {"bound_devices": [{"deviceId": "a", "slaveDeviceIds": [str(i) for i in range(21)]}]}, confirm=True)


async def test_energy_writes_respect_the_write_switch(svc):
    svc.s = type(svc.s)(**{**svc.s.__dict__, "allow_write": False})
    svc._cloud.answers["/app/energy/notification-config"] = _ok({"dailyLimit": 50, "monthlyLimit": 1500})
    out = await server.aqara_set_energy_settings({"daily_limit_kwh": 1}, confirm=True)
    assert out.startswith("Refused") and not svc._cloud.posts("/app/energy/notification-config/set")


async def test_firmware_auto_update(svc):
    svc._cloud.answers.update({
        "/ota/query/firmware": _ok([{"did": "lumi1.aa", "firmwareType": 0, "firmwareVersion": "1.0",
                                     "upgradeFirmware": {"firmwareVersion": "1.1", "isForce": 1}}]),
        "/ota/auto-upgrade/query": _ok({"isEnabled": 0, "startTime": 3600, "endTime": 14400}),
        "/ota/query/firmware/red/dot": _ok({"redDot": "1"}),
    })
    out = json.loads(await server.aqara_firmware_auto_update())
    assert out["auto_update"] == {"enabled": False, "from": "01:00", "to": "04:00"} and out["badge"] is True
    assert out["pending"][0]["available"] == "1.1" and out["pending"][0]["mandatory"] is True
    dry = json.loads(await server.aqara_firmware_auto_update(enabled=True, start="02:30"))
    assert dry["sent"] is False and dry["changes"] == [
        {"setting": "enabled", "from": False, "to": True}, {"setting": "from", "from": "01:00", "to": "02:30"}]
    assert "Nothing to change" in await server.aqara_firmware_auto_update(enabled=False, confirm=True)
    await server.aqara_firmware_auto_update(enabled=True, start="02:30", confirm=True)
    assert svc._cloud.posts("/ota/auto-upgrade/update") == [{"isEnabled": 1, "startTime": 9000, "endTime": 14400}]


async def test_messages_and_notification_switches(svc):
    svc._cloud.answers.update({
        "/app/message/unread/query": _ok({"unread": 1, "tabs": [{"name": "Push", "unread": 1, "hasMessage": 1}],
                                          "familys": {"list": [{"positionId": HOME, "unread": 1}]}}),
        "/app/message/tab/list/query": _ok({"messageList": [{"msgType": "x", "text": "Hello", "unread": 0,
                                                             "icon": "https://example.test/i.png"}]}),
        "/app/push/message/config/query": _ok([{"configName": "\u7cfb\u7edf\u901a\u77e5", "configCode": 0, "status": True},
                                               {"configName": "other", "configCode": 5, "status": False}]),
        "/app/push/alarm/message/config/query": _ok([{"configName": "device", "configCode": 8, "status": True}]),
        "/app/position/usersetting/list": _ok({"position": [{"positionName": "House", "enablePush": 0}]}),
        "/app/dev/usersetting/list": _ok([{"deviceName": "Lamp", "deviceId": "lumi.9", "enablePush": 1},
                                           {"deviceName": "Fan", "deviceId": "lumi.8", "enablePush": 0}]),
    })
    out = json.loads(await server.aqara_messages())
    assert out["homes"] == [{"unread": 1, "home": "House"}] and "icon" not in out["latest"][0]
    settings = json.loads(await server.aqara_notification_settings())
    assert settings["general"][0] == {"code": 0, "name": "system notifications", "on": True}
    assert settings["homes"] == [{"home": "House", "push": False}] and settings["devices_with_a_push_switch"] == 2
    assert [d["name"] for d in settings["devices_off_or_paused"]] == ["Fan"]
    assert "No notification switch" in await server.aqara_notification_settings(code=99, on=True)
    assert "Nothing to change" in await server.aqara_notification_settings(code=0, on=True, confirm=True)
    assert json.loads(await server.aqara_notification_settings(code=5, on=True))["sent"] is False
    await server.aqara_notification_settings(code=5, on=True, confirm=True)
    assert svc._cloud.posts("/app/push/message/config/update") == [{"configCode": 5, "status": True}]


async def test_account_hides_the_owner_and_thread_hides_the_credentials(svc):
    svc._cloud.answers.update({
        "/user/desensitize/info": _ok({"area": "CA", "userGroup": "NORMAL", "email": "owner@example.test",
                                       "googleId": "123", "registerHomeServer": "https://rpc.test", "state": 1}),
        "/user/show/mobileList": _ok([{"name": "Pixel##Mobile", "isMe": False, "clientId": "push-token"}]),
        "/app/additional/config/get": _ok([{"type": "beta_firmware", "value": "1", "key": "beta_firmware"},
                                           {"type": "aqara-APP", "value": "0", "key": "dual"}]),
        "/position/statisticData/query": _ok({"linkageCount": 2, "deviceCount": 4, "sceneCount": 1}),
        "/dev/thread/network": _ok([{"panId": "611", "networkName": "AqaraHome-1", "createTime": 1772510868743,
                                     "operationalDataset": "0e080000deadbeef"}]),
    })
    text = await server.aqara_account()
    out = json.loads(text)
    assert "owner@" not in text and "123" not in text and "push-token" not in text
    assert out["phones"] == [{"name": "Pixel", "this_session": False}]
    assert out["flags"] == {"beta_firmware": "1", "dual": "0"}
    assert out["homes"] == [{"home": "House", "devices": 4, "automations": 2, "scenes": 1}]
    thread = await server.aqara_thread_network()
    assert "deadbeef" not in thread and json.loads(thread)[0]["networks"][0]["name"] == "AqaraHome-1"


async def test_offline_reason_weather_network_and_upgrade(svc):
    svc._cloud.answers.update({
        "/app/dev/query/offline/infer": _ok({"offlineDevice": {"position": "Shed"}, "infer": "default",
                                             "details": "<p>Your device is offline!</p>"}),
        "/app/layout/subject/weather/city": _ok({"hourlyForecasts": [
            {"code": 9, "temperature": -3.0, "humidity": 95.0, "text": "Overcast", "time": 1797570000}]}),
        "/app/dev/query/online": _ok({"lanIp": "10.0.0.2", "hwMac": "aabbccddeeff", "ssid": "IoT"}),
    })
    reason = json.loads(await server.aqara_offline_reason("Plug"))
    assert reason["cause"] == "default" and reason["advice"] == "Your device is offline!" and reason["room"] == "Shed"
    weather = json.loads(await server.aqara_weather())
    assert weather["hours"][0]["text"] == "Overcast" and weather["hours"][0]["temperature"] == -3.0
    net = json.loads(await server.aqara_device_network("Hub"))
    assert net[0]["lan_ip"] == "10.0.0.2" and net[0]["mac"] == "AA:BB:CC:DD:EE:FF" and net[0]["wifi_name"] == "IoT"
    assert "up to date" in await server.aqara_upgrade_firmware("Plug", confirm=True)
    assert not svc._cloud.posts("/ota/upgrade/firmware")
    svc._cloud.answers["/ota/query/firmware"] = _ok([{"firmwareType": 0, "firmwareVersion": "1.0",
                                                      "upgradeFirmware": {"firmwareVersion": "1.1"}}])
    assert json.loads(await server.aqara_upgrade_firmware("Plug"))["sent"] is False
    assert json.loads(await server.aqara_upgrade_firmware("Plug", confirm=True))["started_types"] == ["0"]
    assert svc._cloud.posts("/ota/upgrade/firmware") == [{"dids": ["lumi.plug"], "type": "0"}]
    assert (await server.aqara_upgrade_firmware("Hub", confirm=True)).startswith("Refused")   # sensitive device


async def test_home_overview_masks_members(svc):
    svc._cloud.answers.update({
        "/app/position/query/detail": _ok({"positionInfo": {"gmtTimeZone": "GMT-05:00", "summerTimeZoneAutoSwitch": 1},
                                           "shareInfo": [{"remark": "Family", "accounts": {"email": "guest@example.test"},
                                                          "permission": 0, "state": 1}]}),
        "/app/position/device/query": _ok({"count": 2, "devices": [
            {"did": "lumi.1", "deviceName": "A", "state": 1, "model": "m", "firmwareVersion": "1"},
            {"did": "lumi.2", "deviceName": "B", "state": 0, "lowBatteryFlag": 1, "model": "m", "firmwareVersion": "2"}]}),
    })
    text = await server.aqara_home_overview()
    out = json.loads(text)[0]
    assert "guest@" not in text and out["members"][0]["account"] == "g***@example.test"
    assert out["devices"]["offline"] == ["B"] and out["devices"]["low_battery"] == ["B"]
    assert out["devices"]["mixed_firmware"] == {"m": ["1", "2"]} and out["time_zone"] == "GMT-05:00"
