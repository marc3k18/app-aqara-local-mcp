"""Offline tests: automations, scenes, history, diagnostics and the other account-level tools."""

import json
import pathlib
import types

import pytest

from aqara_local_mcp import server
from aqara_local_mcp.config import Settings, _parse_hubs
from aqara_local_mcp.home import HomeError, _query, describe_item
from aqara_local_mcp.service import AqaraLocal, DeviceInfo, TraitState, WriteRefused

HOME = "real1.1"
PREFIX = "/app/v1.0/lumi"


def _settings(**over):
    base = dict(
        email="a@b.c", password="secret-pass", region="US", hubs=_parse_hubs(["lumi1.aa=10.0.0.2"]),
        state_dir=pathlib.Path("/tmp/aqara-test"), phone_id="X",
        allow_write=True, allow_sensitive=False, write_allowlist=[], port_scan=False,
        http_host="127.0.0.1", http_port=8790, http_token="t" * 43, audit_log=None,
    )
    base.update(over)
    return Settings(**base)


def _device(did, name, model="lumi.plug.maus01", parent="lumi1.aa", online=True):
    return DeviceInfo(did=did, name=name, model=model, room="Office", categories=[], parent=parent,
                      online=online, firmware="1.0")


class FakeCloud:
    """Stands in for AqaraCloudClient: records each signed request and answers from a table."""

    def __init__(self):
        self._area = types.SimpleNamespace(server="https://cloud.test")
        self.calls = []
        self.answers = {}
        self.automation = {
            "linkageId": "LP.1", "name": "Night", "enable": 0, "positionId": HOME, "groupName": "Bedroom",
            "iconInfo": "x", "executeOnce": False, "isPush2Local": 1, "downGateways": [{"deviceName": "Hub"}],
            "whenConfig": {"content": [{"conditionId": "C1", "subjectId": "lumi.sw", "triggerName": "Single press",
                                        "subjectName": "Button"}], "duration": 0, "relation": 0},
            "ifConfig": {"content": [], "duration": 0, "relation": 0},
            "thenConfig": {"content": [{"actionId": "A1", "subjectId": "lumi.plug", "actionName": "Turn on",
                                        "subjectName": "Plug"}], "duration": 0, "relation": 0},
        }

    def posts(self, path):
        return [json.loads(body) for method, p, _sign, body in self.calls if method == "POST" and p == path]

    async def _signed_request(self, method, url, *, sign_source, token, body=None):
        path, _, query = url.removeprefix(self._area.server + PREFIX).partition("?")
        self.calls.append((method, path, sign_source, body))
        if method == "GET":
            assert sign_source == query
        else:
            assert sign_source == body
        if path in self.answers:
            answer = self.answers[path]
            return answer(json.loads(body) if body else query) if callable(answer) else answer
        result = {
            "/app/position/query/home/list": {"homes": [{"homeId": HOME, "homeName": "House", "owner": True,
                                                         "rooms": [{"roomId": "real2.1", "roomName": "Office"}]}]},
            "/app/position/linkage/query": {"ifttts": [
                {"linkageId": "LP.1", "name": "Night", "enable": 0, "groupName": "Bedroom"},
                {"linkageId": "LP.2", "name": "Night light", "enable": 1}]},
            "/ifttt/linkage/pro/wit/detail": self.automation,
            "/ifttt/linkage/pro/wit/set": {"linkageId": "LP.1"},
            "/app/position/scene/query": {"scenes": [{"sceneId": "AL.1", "name": "Movie"}]},
            "/ifttt/scene/query/detail": {"sceneId": "AL.1", "name": "Movie", "positionId": HOME,
                                          "iconId": "ctrl_scene_default",
                                          "content": [{"actionId": "A9", "subjectId": "lumi.plug", "actionName": "Turn off"}]},
            "/ifttt/scene/create": {"sceneId": "AL.2"},
        }.get(path, {})
        return {"code": 0, "result": result}


@pytest.fixture
def svc(monkeypatch):
    service = AqaraLocal(_settings())
    service._cloud = FakeCloud()
    service._token = "tok"
    service.devices = {
        "lumi1.aa": _device("lumi1.aa", "Hub", "lumi.gateway.agl004", parent=""),
        "lumi.plug": _device("lumi.plug", "Plug"),
        "lumi.sw": _device("lumi.sw", "Button", "lumi.remote.b1acn01"),
        "lumi.lock": _device("lumi.lock", "Front door", "aqara.lock.acn10"),
    }

    async def ready():
        return None
    monkeypatch.setattr(server, "service", service)
    monkeypatch.setattr(server, "_ready", ready)
    return service


def test_query_is_sorted_and_not_encoded():
    assert _query({"size": 3, "positionId": "real1.1", "aiTagList": "[]"}) == "aiTagList=[]&positionId=real1.1&size=3"


def test_describe_item():
    item = {"subjectName": "Lamp", "actionName": "Set brightness", "delayTime": "5", "delayTimeUnit": "1",
            "params": [{"paramName": "Brightness", "value": "40", "paramUnit": "%"}, {"paramId": "PD.x", "value": ""}]}
    assert describe_item(item) == "Lamp: Set brightness (Brightness=40%) after 5 s"


async def test_list_and_find_automation(svc):
    listed = json.loads(await server.aqara_list_automations(search="night"))
    assert listed["count"] == 2 and listed["automations"][0]["group"] == "Bedroom"
    assert (await svc.home.find_automation("Night"))["id"] == "LP.1"   # exact name wins over partial
    assert (await svc.home.find_automation("LP.2"))["name"] == "Night light"
    with pytest.raises(LookupError):
        await svc.home.find_automation("nigh")


async def test_get_automation_summary_and_raw(svc):
    out = json.loads(await server.aqara_get_automation("LP.1", raw=True))
    assert out["when"] == {"all_of": ["Button: Single press"]} and out["then"] == ["Plug: Turn on"]
    assert out["enabled"] is False and set(out["definition"]) >= {"whenConfig", "ifConfig", "thenConfig"}


async def test_create_automation_drops_copied_ids_and_can_start_disabled(svc):
    cloud = svc._cloud
    definition = {"name": "New", "whenConfig": cloud.automation["whenConfig"]["content"],
                  "thenConfig": cloud.automation["thenConfig"]}
    cloud.answers["/ifttt/linkage/pro/wit/set"] = {"code": 0, "result": {"linkageId": "LP.9"}}
    out = await svc.home.save_automation(definition, enabled=False)
    body = cloud.posts("/ifttt/linkage/pro/wit/set")[0]
    assert body["linkageId"] is None and body["positionId"] == HOME and body["name"] == "New"
    assert "conditionId" not in body["whenConfig"]["content"][0]
    assert "actionId" not in body["thenConfig"]["content"][0]
    assert body["ifConfig"] == {"content": [], "duration": 0, "relation": 0}
    assert cloud.posts("/ifttt/enable") == [{"enable": 0, "linkageId": "LP.9"}]
    assert out["created"] is True and out["id"] == "LP.9"


async def test_update_automation_keeps_the_rest_and_the_disabled_state(svc):
    cloud = svc._cloud
    out = await svc.home.save_automation({"name": "Night 2"}, automation="LP.1")
    body = cloud.posts("/ifttt/linkage/pro/wit/set")[0]
    assert body["linkageId"] == "LP.1" and body["name"] == "Night 2"
    assert body["whenConfig"]["content"][0]["conditionId"] == "C1"   # stored items keep their ids
    assert body["thenConfig"]["content"][0]["actionId"] == "A1"
    # The cloud turns an automation on when it is saved: it was off, so it is turned off again.
    assert cloud.posts("/ifttt/enable") == [{"enable": 0, "linkageId": "LP.1"}]
    assert out["created"] is False and "warning" not in out


async def test_update_warns_when_the_group_is_lost(svc):
    cloud = svc._cloud
    first = dict(cloud.automation)
    answers = iter([first, {**first, "groupName": ""}])
    cloud.answers["/ifttt/linkage/pro/wit/detail"] = lambda _q: {"code": 0, "result": next(answers)}
    out = await svc.home.save_automation({"name": "Night"}, automation="LP.1")
    assert "Bedroom" in out["warning"]


async def test_account_writes_follow_the_write_switches(svc):
    svc.s = _settings(allow_write=False)
    assert (await server.aqara_enable_automation("LP.1", True)).startswith("Refused")
    assert (await server.aqara_run_scene("Movie")).startswith("Refused")
    assert (await server.aqara_delete_scene("Movie", confirm=True)).startswith("Refused")
    assert not [c for c in svc._cloud.calls if c[0] == "POST"]


async def test_actions_on_protected_devices_are_refused(svc):
    lock_action = [{"subjectId": "lumi.lock", "actionName": "Unlock"}]
    with pytest.raises(WriteRefused, match="sensitive"):
        await svc.home.save_scene({"name": "Open", "content": lock_action})
    with pytest.raises(WriteRefused):
        await svc.home.save_automation({"thenConfig": lock_action}, automation="LP.1")
    svc.s = _settings(write_denylist=["lumi.plug"])
    assert (await server.aqara_run_scene("Movie")).startswith("Refused")   # the scene turns the plug off
    assert not [c for c in svc._cloud.calls if c[0] == "POST"]


async def test_delete_needs_confirm(svc):
    cloud = svc._cloud
    assert "Not deleted" in await server.aqara_delete_automation("LP.1")
    assert "Not deleted" in await server.aqara_delete_scene("Movie")
    assert not [c for c in cloud.calls if c[0] == "POST"]
    assert (await server.aqara_delete_automation("LP.1", confirm=True)).startswith("OK")
    assert (await server.aqara_delete_scene("AL.1", confirm=True)).startswith("OK")
    assert cloud.posts("/ifttt/batch/delete") == [{"linkageIds": ["LP.1"]}]
    assert cloud.posts("/ifttt/scene/delete") == [{"sceneId": "AL.1"}]


async def test_scene_create_update_and_run(svc):
    cloud = svc._cloud
    created = json.loads(await server.aqara_save_scene(json.dumps(
        {"name": "Off", "content": [{"actionId": "A9", "subjectId": "lumi.plug", "actionName": "Turn off"}]})))
    assert created == {"id": "AL.2", "name": "Off", "created": True, "actions": 1}
    assert "actionId" not in cloud.posts("/ifttt/scene/create")[0]["content"][0]
    await svc.home.save_scene({"name": "Cinema"}, scene="Movie")
    update = cloud.posts("/ifttt/scene/update")[0]
    assert update["sceneId"] == "AL.1" and update["name"] == "Cinema" and update["content"][0]["actionId"] == "A9"
    assert (await server.aqara_run_scene("Movie")).startswith("OK")
    assert cloud.posts("/ifttt/scene/run") == [{"sceneId": "AL.1"}]


async def test_bad_definitions(svc):
    assert "not valid JSON" in await server.aqara_save_scene("{nope")
    assert "needs 'whenConfig'" in await server.aqara_save_automation(json.dumps({"name": "x"}))
    assert "enabled must be" in await server.aqara_save_automation("{}", enabled="maybe")
    with pytest.raises(HomeError):
        await svc.home.save_scene({"name": "Empty", "content": []})


async def test_cloud_error_is_reported(svc):
    svc._cloud.answers["/app/position/scene/query"] = {"code": 708, "message": "nope"}
    assert "code 708" in await server.aqara_list_scenes()


async def test_history_pages_and_labels(svc):
    cloud = svc._cloud
    pages = iter([{"data": [{"resourceId": "4.1.85", "value": "1", "timeStamp": 1797560501760, "sourceType": 10,
                             "triggerSource": "10,,1,lumi.x.trg=0,,"}] * 300, "scanId": "next"},
                  {"data": [{"resourceId": "4.1.85", "value": "0", "timeStamp": 1797560501000}], "scanId": ""}])
    cloud.answers["/res/history/log"] = lambda _b: {"code": 0, "result": next(pages)}
    out = json.loads(await server.aqara_device_history("Plug", "4.1.85, ", hours=2, limit=400))
    assert out["count"] == 301 and out["entries"][0]["trigger"] == "10,,1,lumi.x.trg=0,,"
    first, second = cloud.posts("/res/history/log")
    assert first["scanId"] == "" and first["size"] == "300" and first["resourceIds"] == ["4.1.85"]
    assert second["scanId"] == "next" and second["size"] == "100"
    assert "give at least one" in await server.aqara_device_history("Plug", " ")


async def test_statistics_keys(svc):
    cloud = svc._cloud
    cloud.answers["/app/view/data/query/new"] = {"code": 0, "result": {"data": [
        {"dataKey": "1d_0_0.13.85", "value": "5016.25"}]}}
    out = json.loads(await server.aqara_device_statistics("Plug", "0.13.85,0.12.85", period="day"))
    assert out["values"] == {"0.13.85": {"value": "5016.25"}, "0.12.85": "no value from the cloud"}
    bean = cloud.posts("/app/view/data/query/new")[0]["dataInfoBeans"][0]
    assert bean == {"processMethod": "statisticsMethod", "readKeys": ["1d_0_0.13.85", "1d_0_0.12.85"]}
    assert "period must be" in await server.aqara_device_statistics("Plug", "0.13.85", period="year")


async def test_camera_events_never_return_storage_credentials(svc):
    svc.devices["lumi1.cam"] = _device("lumi1.cam", "Cam", "lumi.camera.acn010", parent="")
    svc._cloud.answers["/devex/camera/video/intelligent/query"] = {"code": 0, "result": {
        "awsSecretKey": "SECRET-1", "sessionToken": "SECRET-2",
        "cameraFileList": [{"triggerTime": 1797560869068, "deviceId": "lumi1.cam", "deviceName": "Cam",
                            "videoName": "camera_1.mp4", "awsStsFile": {"awsSecretKey": "SECRET-3"},
                            "typeListInfo": [{"videoType": 6}]}]}}
    text = await server.aqara_camera_events("Cam", hours=1)
    assert "SECRET" not in text
    event = json.loads(text)["events"][0]
    assert event["camera"] == "Cam" and event["video_types"] == [6]
    query = svc._cloud.calls[-1][2]
    assert query.startswith('aiDataType=0&aiSortType=0&aiTagList=[]&deviceIds=["lumi1.cam"]&endTime=')


async def test_firmware_updates(svc):
    svc._cloud.answers["/ota/query/firmware"] = lambda q: {"code": 0, "result": [
        {"firmwareType": "main", "firmwareVersion": "4.5.90",
         "upgradeFirmware": {"firmwareVersion": "4.6.0", "releaseDate": 1797560869068, "updateLog": "Fixes\n bugs"}},
        {"firmwareType": "mcu", "firmwareVersion": "1", "upgradeFirmware": {}}] if q == "did=lumi1.aa" else []}
    out = json.loads(await server.aqara_firmware_updates())
    assert out["checked"] == 1   # only the hub: children are asked by name
    assert out["devices"][0]["updates"][0]["available"] == "4.6.0"
    assert json.loads(await server.aqara_firmware_updates("Plug"))["devices"][0]["updates"] == "up to date"


async def test_zigbee_map(svc):
    now = 0.0
    svc.devices["lumi.sw"].traits = {"1.205.20100": TraitState("lumi.plug", now, "lan"),
                                     "1.205.33107": TraitState("82", now, "lan")}
    svc.devices["lumi.plug"].traits = {"1.205.20100": TraitState("lumi1.aa", now, "lan"),
                                       "1.205.33107": TraitState(201, now, "lan")}
    svc.devices["lumi.lock"].online = False
    hub_map = json.loads(await server.aqara_zigbee_map())[0]
    rows = {r["name"]: r for r in hub_map["devices"]}
    assert rows["Button"]["via"] == "Plug" and rows["Button"]["lqi"] == 82
    assert rows["Plug"]["via"] == "Hub" and rows["Plug"]["routes_for"] == 1
    assert rows["Front door"]["via"] == "unknown" and rows["Front door"]["lqi"] is None
    assert hub_map["summary"] == {"devices": 3, "direct": 1, "through_a_router": 1, "route_unknown": 1,
                                  "weak_under_100": 1, "offline": 1, "routers": [["Plug", 1]]}
    weak = json.loads(await server.aqara_zigbee_map("Hub", weak_below=100))[0]["devices"]
    assert [r["name"] for r in weak] == ["Button"]


async def test_hub_diagnostics(svc):
    cloud = svc._cloud
    cloud.answers["/app/dev/query/detail"] = {"code": 0, "result": [
        {"state": 1, "firmwareVersion": "4.5.90", "mac": "AA", "timeZoneId": "America/Toronto", "subDeviceCount": 3}]}
    cloud.answers["/res/query/by/resourceId"] = {"code": 0, "result": [
        {"resourceId": "13.202.85", "value": "0"},
        {"resourceId": "13.201.700", "value": json.dumps({"list": [{"manufacturer": "HA", "vendor_id": 4939,
                                                                    "fabric_index": 5, "node_id": "35"}]})}]}
    svc.devices["lumi.lock"].online = False
    diag = json.loads(await server.aqara_hub_diagnostics("Hub"))[0]
    assert diag["firmware"] == "4.5.90" and diag["children"] == 3 and diag["children_offline"] == ["Front door"]
    assert diag["matter"] == {"pairing_window_open": False,
                              "controllers": [{"manufacturer": "HA", "vendor_id": 4939, "fabric_index": 5}]}
    assert diag["lan"] == "not a configured LANLink hub" and diag["firmware_updates"] == []


async def test_lock_info_and_presence_zones(svc):
    cloud = svc._cloud
    cloud.answers["/dev/lock/user/group/info"] = {"code": 0, "result": [{"typeGroupId": "g1", "typeGroupName": "Marc"}]}
    cloud.answers["/dev/lock/query"] = {"code": 0, "result": [
        {"typeGroupId": "g1", "type": 1, "typeName": "Right thumb", "typeValue": 2147549186}]}
    cloud.answers["/app/lock/res/history/query"] = {"code": 0, "result": {"resultList": [
        {"timeStamp": 1797558441654, "value": "0b0009a1"}]}}
    info = json.loads(await server.aqara_lock_info("Front door", history_hours=1))
    assert info["users"] == [{"user": "Marc", "credentials": [
        {"type": "fingerprint", "name": "Right thumb", "id": 2147549186}]}]
    assert info["log"][0]["raw"] == "0b0009a1"
    cloud.answers["/devex/radar/range/list"] = {"code": 0, "result": [
        {"rangeId": 1, "regionType": 0, "name": "Shower", "sensitivity": 2, "blockList": [88, 89]}]}
    zones = json.loads(await server.aqara_presence_zones("Plug"))["zones"]
    assert zones == [{"id": 1, "name": "Shower", "type": "detection zone", "sensitivity": 2, "cells": [88, 89]}]


async def test_catalogue_and_matter_exports(svc):
    cloud = svc._cloud
    cloud.answers["/ifttt/subject/trigger/query"] = {"code": 0, "result": {"": [], "lumi.plug": [
        {"triggerDefinitionId": "TD.on", "triggerName": "Turn on", "rids": ["4.1.85"], "eventType": 0},
        {"triggerDefinitionId": "TD.is_on", "triggerName": "Is on", "rids": ["4.1.85"], "eventType": 2}]}}
    cloud.answers["/ifttt/subject/action/query"] = {"code": 0, "result": {"lumi.plug.maus01": [
        {"actionDefinitionId": "AD.open", "actionName": "Turn on", "rids": ["4.1.85"]}]}}
    out = json.loads(await server.aqara_automation_catalog("Plug"))
    assert out["triggers"][1] == {"id": "TD.is_on", "name": "Is on", "rids": ["4.1.85"], "state_condition": True}
    assert out["actions"] == [{"id": "AD.open", "name": "Turn on", "rids": ["4.1.85"]}]
    cloud.answers["/dev/signals/detail/list/query"] = {"code": 0, "result": {
        "scenes": [{"id": "AL.1", "name": "Movie", "icon": "x"}], "sceneLimit": 15, "eventLimit": 15}}
    cloud.answers["/ifttt/event/list"] = {"code": 0, "result": [{"id": "CL.1", "name": "test"}]}
    exports = json.loads(await server.aqara_matter_exports())
    assert exports["home"] == "House" and exports["exported_scenes"] == [{"id": "AL.1", "name": "Movie"}]
    assert exports["custom_events"] == [{"id": "CL.1", "name": "test"}]


async def test_presence_zone_save_and_delete(svc):
    cloud = svc._cloud
    stored = [{"rangeId": 1, "regionType": 0, "name": "Shower", "sensitivity": 2, "blockList": [88, 89],
               "colorId": 3, "tagId": "t1", "tagName": "Bath", "deviceId": "lumi.plug"},
              {"rangeId": 2, "regionType": 1, "name": "Edge", "sensitivity": 2, "blockList": [1], "colorId": 0,
               "deviceId": "lumi.plug"}]
    cloud.answers["/devex/radar/range/list"] = {"code": 0, "result": stored}
    out = json.loads(await server.aqara_save_presence_zone("Plug", '{"id": 1, "sensitivity": 3}'))
    sent = json.loads(cloud.calls[-2][3])
    assert cloud.calls[-2][1] == "/devex/radar/range/set"
    assert sent == {"deviceId": "lumi.plug", "blockList": [88, 89], "colorId": 3, "name": "Shower", "rangeId": 1,
                    "regionType": 0, "sensitivity": 3, "tagId": "t1", "tagName": "Bath"}
    assert "deviceId" not in out["sent"]
    # An edge zone is sent without sensitivity or tag, and takes no sensitivity.
    await server.aqara_save_presence_zone("Plug", '{"id": 2, "cells": [1, 2]}')
    sent = json.loads(cloud.calls[-2][3])
    assert sorted(sent) == ["blockList", "colorId", "deviceId", "name", "rangeId", "regionType"]
    assert sent["blockList"] == [1, 2]
    assert "only a detection zone" in await server.aqara_save_presence_zone("Plug", '{"id": 2, "sensitivity": 1}')
    # A new zone has no rangeId.
    await server.aqara_save_presence_zone("Plug", '{"name": "Desk", "cells": [5, 6]}')
    sent = json.loads(cloud.calls[-2][3])
    assert "rangeId" not in sent and sent["regionType"] == 0 and sent["sensitivity"] == 2
    before = len(cloud.calls)
    assert "needs a name and cells" in await server.aqara_save_presence_zone("Plug", '{"name": "Desk"}')
    assert "cells must be" in await server.aqara_save_presence_zone("Plug", '{"id": 1, "cells": [1, 1]}')
    assert "no zone with id 9" in await server.aqara_save_presence_zone("Plug", '{"id": 9, "name": "x"}')
    assert not [c for c in cloud.calls[before:] if c[0] == "POST"]
    # Delete asks first.
    assert (await server.aqara_delete_presence_zone("Plug", 1)).startswith("Not deleted")
    assert not [c for c in cloud.calls[before:] if c[0] == "POST"]
    assert (await server.aqara_delete_presence_zone("Plug", 1, confirm=True)).startswith("OK")
    assert json.loads(cloud.calls[-1][3]) == {"deviceId": "lumi.plug", "rangeIdList": [1]}
    assert (await server.aqara_delete_presence_zone("Plug", 7, confirm=True)).startswith("No zone 7")


async def test_presence_zone_writes_respect_the_write_switch(svc):
    svc.s = _settings(allow_write=False)
    assert (await server.aqara_save_presence_zone("Plug", '{"name": "Desk", "cells": [5]}')).startswith("Refused")
    svc._cloud.answers["/devex/radar/range/list"] = {"code": 0, "result": [
        {"rangeId": 1, "regionType": 0, "name": "Shower", "sensitivity": 2, "blockList": [8]}]}
    assert (await server.aqara_delete_presence_zone("Plug", 1, confirm=True)).startswith("Refused")
    assert not [c for c in svc._cloud.calls if c[0] == "POST"]


def test_app_catalogue_entries_are_shipped():
    from aqara_local_mcp import catalogue
    models = catalogue._shipped()["models"]
    feeder = models["aqara.feeder.acn001"]["traits"]
    assert feeder["14.55.85"]["writable"] is True and feeder["4.21.700"]["writable"] is False
    lock = models["aqara.lock.acn10"]["traits"]
    assert lock["4.9.85"]["name"] == "Away mode" and lock["4.9.85"]["on_value"] == "1"
    assert lock["13.18.85"]["writable"] is False
    g5 = models["lumi.camera.acn010"]["traits"]
    assert g5["1.25.85"]["name"].startswith("Spotlight brightness")
    fan = models["lumi.airrtc.aus002"]["traits"]["14.164.85"]
    assert fan["enum_values"]["0"] == "Auto"
    # Personal option lists (playlists) are never shipped.
    assert "enum_values" not in models["lumi.wifispeaker.sgl02"]["traits"]["14.3.85"]


def test_build_app_options_script():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "build_app_options", pathlib.Path(__file__).parent.parent / "scripts" / "build_app_options.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    dump = {"lumi.lock.x": [
        ["t", "TD.a", "Lock", ["13.31.85"], []],
        ["a", "AD.on", "Enable Away Mode", ["4.9.85"], []],
        ["a", "AD.off", "Disable Away Mode", ["4.9.85"], []],
        ["a", "AD.fan", "Set fan", ["14.164.85"], [{"n": "Mode", "e": '{"Auto":0,"On":1}', "id": "PD.enum"}]],
        ["a", "AD.list", "Play", ["14.3.85"], [{"n": "List", "e": '{"Mine":"f.1"}', "id": "PD.playlistIndex"}]],
        ["t", "TD.zone", "Zone", ["3.x.85"], []],
        ["t", "TD.known", "Known", ["1.1.85"], []]]}
    out = mod.build(dump, {"lumi.lock.x": ["1.1.85"]})["lumi.lock.x"]
    assert sorted(out) == ["13.31.85", "14.164.85", "14.3.85", "4.9.85"]
    assert out["13.31.85"] == {"name": "Lock event", "kind": "setting", "writable": False,
                               "source": "Aqara app automation catalogue (TD.a)"}
    assert out["4.9.85"]["on_value"] == "1" and "not tested" in out["4.9.85"]["source"]
    assert out["14.164.85"]["enum_values"] == {"0": "Auto", "1": "On"}
    assert "enum_values" not in out["14.3.85"]


def _guard_cloud(svc):
    cloud = svc._cloud
    cloud.automation = dict(cloud.automation, whenConfig={"content": [
        {"subjectId": "L.102", "subjectModel": "app.ifttt.position_user_alert", "subjectName": "Away Mode"}]})
    cloud.answers["/ifttt/subject/action/query"] = lambda q: (
        {"code": 0, "result": {"x": [{"actionDefinitionId": "AD.app.ifttt.open"}]}}
        if any(f"subjectId=L.{n}" in q for n in (100, 101, 102, 103)) else {"code": 755, "message": "no permission"})
    cloud.answers["/res/query/by/resourceId"] = lambda body: {"code": 0, "result": [
        {"resourceId": "130.0.85", "value": "1" if body["data"][0]["subjectId"] == "L.100" else "0"},
        {"resourceId": "130.2.85", "value": "0"}]}
    return cloud


async def test_security_modes_are_found_next_to_one_seen_in_an_automation(svc):
    cloud = _guard_cloud(svc)
    out = json.loads(await server.aqara_security())
    assert [(m["id"], m["name"], m["armed"]) for m in out["modes"]] == [
        ("L.100", "Basic Guard (24/7)", True), ("L.101", "Home Mode", False),
        ("L.102", "Away Mode", False), ("L.103", "Night Mode", False)]
    assert out["modes"][0]["alarm_sounding"] is False
    # The second call does not read the automations again.
    before = len(cloud.calls)
    await server.aqara_security()
    assert not [c for c in cloud.calls[before:] if c[1] == "/ifttt/linkage/pro/wit/detail"]


async def test_security_arm_needs_confirm_and_writes(svc):
    cloud = _guard_cloud(svc)
    msg = await server.aqara_security("night", arm=True)
    assert msg.startswith("Nothing sent") and not [c for c in cloud.calls if c[0] == "POST" and c[1] == "/res/write"]
    out = json.loads(await server.aqara_security("night", arm=True, confirm=True))
    write = next(c for c in cloud.calls if c[1] == "/res/write")
    assert json.loads(write[3]) == {"subjectId": "L.103", "data": {"130.0.85": "1"}}
    assert out["sent"] == "arm" and out["mode"] == "Night Mode"
    svc.s = _settings(allow_write=False)
    assert (await server.aqara_security("away", arm=False, confirm=True)).startswith("Refused")
    assert "Give the guard mode" in await server.aqara_security(arm=True, confirm=True)


def _security_cloud(svc):
    cloud = svc._cloud
    cloud.answers["/app/security/list/query"] = {"code": 0, "result": [
        {"serialNum": 1, "linkageId": "L.201", "name": "Home Alert", "enable": 0},
        {"serialNum": 0, "linkageId": "L.200", "name": "24x7 Alert", "enable": 1}]}
    cloud.answers["/res/query/by/resourceId"] = lambda body: {"code": 0, "result": [
        {"resourceId": "130.0.85", "value": "1" if body["data"][0]["subjectId"] == "L.200" else "0"},
        {"resourceId": "130.2.85", "value": "0"}]}
    cloud.answers["/app/security/detail/query"] = {"code": 0, "result": {
        "name": "Home Alert", "delayAlarmTime": 30, "delayArmingTime": 45, "timeZone": "GMT-05:00", "isPush2Local": 1,
        "gatewayEnable": [{"subjectName": "Hub", "subjectId": "lumi1.aa", "positionName": "Office", "enable": 1},
                          {"subjectName": "Camera", "subjectId": "lumi1.cc", "positionName": "Yard", "enable": 0}],
        "strongDevice": [{"subjectName": "Smoke", "isStrong": 1}, {"subjectName": "Door", "isStrong": 0}],
        "conditions": {"content": [{"subjectName": "Door", "triggerName": "Opens"}]},
        "actions": {"content": [{"subjectName": "Hub", "actionName": "Alarm"}]}}}
    cloud.answers["/app/security/alarm/config/query"] = {"code": 0, "result": {"config": {"alarmMode": 1, "alarmMap": {
        "L.201": {"alarmAudio": {"alarmVolume": 80, "alarmTime": -1, "alarmMusicIndex": 2},
                  "alarmDev": [{"deviceName": "Hub", "positionName": "Office", "enable": 1}]}}}}}
    cloud.answers["/app/security/camera/config/query"] = {"code": 0, "result": {"config": {
        "privacyConfig": {"homeEnable": 1, "leaveEnable": 0}, "videoRecording": {"alarmVideo": 1, "enableVideo": 1}}}}
    cloud.answers["/app/security/sos/config/query"] = {"code": 0, "result": {"enable": 1, "coerceConfig": {
        "fingerprintEnable": 1, "fingerprintDevice": [{"deviceName": "Front door", "params": [
            {"paramName": "Guest", "enable": 1, "paramId": "PD.lockUID", "value": "987654"}]}]}}}
    cloud.answers["/app/security/message/config/query"] = {"code": 0, "result": {
        "alarmMessage": {"smsEnable": 1, "sms": "5145550199", "smsDelay": 30, "emailEnable": 0, "email": "someone@example.org"},
        "deployRemoveMessage": {"enable": 1}}}
    cloud.answers["/app/security/enable/config/query"] = {"code": 0, "result": {"config": {
        "geofence": {"geofenceEnable": 0, "arrive": 1, "leave": 2},
        "delayEnable": [{"linkageId": "L.201", "linkageName": "Home Alert", "delayTime": 45}],
        "deviceTrigger": {"triggerList": [{"subjectName": "Button", "triggerName": "Long press", "action": 4, "status": 1}]}}}}
    cloud.answers["/app/security/disaster/config/query"] = {"code": 0, "result": {"config": {"disasterDevs": [
        {"deviceName": "Lamp", "positionName": "Office", "enable": 1}, {"deviceName": "Plug", "enable": 0}]}}}
    cloud.answers["/app/security/camera/enable/query"] = {"code": 0, "result": [{"deviceName": "Camera", "enable": 1}]}
    cloud.answers["/app/security/event/query"] = {"code": 0, "result": [
        {"subjectName": "Door", "subjectId": "lumi.d", "positionName": "Hall",
         "events": [{"triggerName": "Opens", "enable": 1}, {"triggerName": "Closes", "enable": 0}]}]}
    cloud.answers["/app/security/event/custom/query"] = {"code": 0, "result": {"condition": [
        {"subjectName": "Door", "triggerName": "Open for 1 min"}]}}
    cloud.answers["/app/security/light/config/query"] = {"code": 755, "message": "no permission"}
    for path in ("/app/security/message/config/query", "/app/security/camera/config/query"):
        cloud.answers[path] = (lambda text: lambda _q: json.loads(text))(json.dumps(cloud.answers[path]))
    return cloud


async def test_security_modes_come_from_the_security_list(svc):
    cloud = _security_cloud(svc)
    out = json.loads(await server.aqara_security())
    assert [(m["id"], m["name"], m["armed"]) for m in out["modes"]] == [
        ("L.200", "Basic Guard (24/7)", True), ("L.201", "Home Mode", False)]
    assert not [c for c in cloud.calls if c[1] == "/ifttt/linkage/pro/wit/detail"]


async def test_security_settings_overview(svc):
    cloud = _security_cloud(svc)
    text = await server.aqara_security_settings()
    home = json.loads(text)[0]
    mode = home["modes"][1]
    assert (mode["entry_delay_s"], mode["exit_delay_s"], mode["trigger_count"]) == (30, 45, 1)
    assert mode["sounding_devices"] == ["Hub"] and "triggers" not in mode
    assert home["siren"]["by_guard_mode"]["Home Mode"]["volume"] == 80
    assert home["cameras"]["privacy"]["cameras_off_in_home_mode"] is True
    assert home["cameras"]["recording"] == {"enabled": True, "on_alarm": True}
    assert home["sos"]["duress"]["fingerprint_locks"][0]["users"] == [{"name": "Guest", "enabled": True}]
    assert "987654" not in text and "5145550199" not in text and "someone@" not in text
    assert home["notifications"]["alarm"] == {"sms": True, "sms_to": "***99", "sms_delay_s": 30, "email": False,
                                              "email_to": "s***@example.org", "wechat": None}
    assert home["notifications"]["armed_or_disarmed"] is True
    assert home["arming"]["geofence"]["enabled"] is False and home["arming"]["exit_delays_s"] == {"Home Mode": 45}
    assert home["arming"]["device_triggers"][0]["trigger"] == "Button: Long press"
    assert home["hazard_response"] == {"available": 2, "enabled": [{"name": "Lamp", "room": "Office"}]}
    assert home["security_cameras"] == [{"name": "Camera", "room": None, "enabled": True}]
    assert "error" in home["alarm_lighting"]
    assert all(c[0] == "GET" or c[1] == "/res/query/by/resourceId" for c in cloud.calls)


async def test_security_settings_of_one_mode(svc):
    _security_cloud(svc)
    home = json.loads(await server.aqara_security_settings(mode="home"))[0]
    assert [m["id"] for m in home["modes"]] == ["L.201"] and "siren" not in home
    mode = home["modes"][0]
    assert mode["triggers"] == ["Door: Opens"] and mode["instant_devices"] == ["Smoke"]
    assert mode["sounding_devices"][1] == {"name": "Camera", "id": "lumi1.cc", "room": "Yard", "enabled": False}
    assert mode["actions"] == ["Hub: Alarm"]
    assert mode["sensors"][0]["events"] == [{"name": "Opens", "enabled": True}, {"name": "Closes", "enabled": False}]
    assert mode["custom_triggers"] == ["Door: Open for 1 min"]


async def test_set_security_settings_reads_changes_and_writes_back(svc):
    cloud = _security_cloud(svc)
    msg = json.loads(await server.aqara_set_security_settings("notifications", {"alarmMessage": {"smsDelay": "60", "sms": "5145550100"}}))
    assert msg["sent"] is False and not cloud.posts("/app/security/message/config/set")
    assert msg["changes"] == [{"setting": "alarmMessage.smsDelay", "from": 30, "to": 60},
                              {"setting": "alarmMessage.sms", "from": "***99", "to": "***00"}]
    await server.aqara_set_security_settings("notifications", {"alarmMessage": {"smsDelay": 60}}, confirm=True)
    body = cloud.posts("/app/security/message/config/set")[0]
    assert body["alarmMessage"] == {"smsEnable": 1, "sms": "5145550199", "smsDelay": 60, "emailEnable": 0,
                                    "email": "someone@example.org"}
    assert body["deployRemoveMessage"] == {"enable": 1}
    out = json.loads(await server.aqara_set_security_settings("cameras", {"privacyConfig": {"leaveEnable": 1}}, confirm=True))
    assert out["sent"] is True
    assert cloud.posts("/app/security/camera/config/set")[0] == {"positionId": HOME, "config": {
        "privacyConfig": {"homeEnable": 1, "leaveEnable": 1}, "videoRecording": {"alarmVideo": 1, "enableVideo": 1}}}


async def test_set_security_settings_refusals(svc):
    cloud = _security_cloud(svc)
    assert "already has" in await server.aqara_set_security_settings("cameras", {"privacyConfig": {"homeEnable": 1}}, confirm=True)
    assert "does not exist" in await server.aqara_set_security_settings("cameras", {"privacyConfig": {"nope": 1}}, confirm=True)
    assert "not a section" in await server.aqara_set_security_settings("cameras", {"zzz": {"a": 1}}, confirm=True)
    assert "Unknown security page" in await server.aqara_set_security_settings("siren", {"a": {"b": 1}}, confirm=True)
    assert "whole number" in await server.aqara_set_security_settings("notifications", {"alarmMessage": {"smsDelay": "x"}})
    svc.s = _settings(allow_write=False)
    assert (await server.aqara_set_security_settings("cameras", {"privacyConfig": {"leaveEnable": 1}}, confirm=True)).startswith("Refused")
    assert not [c for c in cloud.calls if c[0] == "POST" and c[1].endswith("/set")]


async def test_set_sos_settings_and_top_level_value(svc):
    cloud = _security_cloud(svc)
    cloud.answers["/app/security/sos/config/query"] = lambda _q: {"code": 0, "result": {
        "positionId": HOME, "enable": 0, "tumbleConfig": {"enable": 0, "time": 30, "tumbleDevice": []},
        "coerceConfig": {"fingerprintEnable": 1}}}
    out = json.loads(await server.aqara_set_security_settings(
        "sos", {"enable": 1, "tumbleConfig": {"time": "60"}}, confirm=True))
    assert out["changes"] == [{"setting": "enable", "from": 0, "to": 1}, {"setting": "tumbleConfig.time", "from": 30, "to": 60}]
    assert cloud.posts("/app/security/sos/config/set")[0] == {
        "positionId": HOME, "enable": 1, "tumbleConfig": {"enable": 0, "time": 60, "tumbleDevice": []},
        "coerceConfig": {"fingerprintEnable": 1}}
    assert "takes a list" in await server.aqara_set_security_settings("sos", {"tumbleConfig": {"tumbleDevice": 1}})
    assert "not a section" in await server.aqara_set_security_settings("sos", {"positionId": "x"})


async def test_set_hazard_response(svc):
    cloud = _security_cloud(svc)
    cloud.answers["/app/security/disaster/config/query"] = {"code": 0, "result": {"config": {"disasterDevs": [
        {"deviceName": "Lamp", "deviceId": "lumi.l", "enable": 1}, {"deviceName": "Plug", "deviceId": "lumi.p", "enable": 0}]}}}
    msg = json.loads(await server.aqara_set_hazard_response("plug", True))
    assert msg["sent"] is False and not cloud.posts("/app/security/disaster/enable")
    out = json.loads(await server.aqara_set_hazard_response("plug", True, confirm=True))
    assert out["sent"] is True
    assert cloud.posts("/app/security/disaster/enable") == [{"positionId": HOME, "subjectId": "lumi.p", "enable": 1}]
    assert "already on" in await server.aqara_set_hazard_response("lamp", True, confirm=True)
    svc.s = _settings(allow_write=False)
    assert (await server.aqara_set_hazard_response("lamp", False, confirm=True)).startswith("Refused")


async def test_camera_ai_overview_and_per_camera(svc):
    cloud = svc._cloud
    svc.devices["lumi1.pan"] = _device("lumi1.pan", "Pan", "lumi.camera.gwpgl1", parent="")
    svc.devices["lumi1.bell"] = _device("lumi1.bell", "Bell", "lumi.camera.agl002", parent="")
    cloud.answers["/devex/camera/video/position/devices"] = {"code": 0, "result": [
        {"deviceName": "Pan", "deviceId": "lumi1.pan", "model": "lumi.camera.gwpgl1", "roomName": "Salon",
         "onlineState": 1, "searchSwitchState": 1, "summarySwitchState": 0}]}
    cloud.answers["/app/face/info"] = {"code": 0, "result": [
        {"faceId": 933, "faceName": "Marc", "faceUrl": "https://SECRET-1", "originalUrl": "https://SECRET-2", "encryKey": "SECRET-3"}]}
    cloud.answers["/app/face/limit"] = {"code": 0, "result": {"markLimitNumber": 50}}
    cloud.answers["/devex/camera/video/intelligent/tags"] = {"code": 0, "result": {"tagList": [
        {"tagGroupName": "Animal", "subTags": [{"tagId": "58", "tagName": "Dog"}]}]}}
    text = await server.aqara_camera_ai()
    assert "SECRET" not in text
    out = json.loads(text)
    assert out["cameras"][0] == {"name": "Pan", "did": "lumi1.pan", "model": "lumi.camera.gwpgl1", "room": "Salon",
                                 "online": True, "ai_search": True, "ai_summary": False}
    assert out["known_faces"] == [{"id": "933", "name": "Marc"}] and out["known_faces_limit"] == 50
    assert out["search_tags"] == [{"group": "Animal", "tags": ["Dog"]}]

    cloud.answers["/devex/camera/video/cloud/type"] = {"code": 0, "result": [
        {"videoType": 30, "name": "Fire", "attr": "4.193.85", "value": 1}]}
    cloud.answers["/devex/camera/ptz/cruise/list"] = {"code": 0, "result": [
        {"id": 7, "name": "Default", "choose": 0, "positionList": [{"name": "Pan Left", "duration": 8, "secretKey": "SECRET-4"}]}]}
    text = await server.aqara_camera_ai("Pan")
    assert "SECRET" not in text
    out = json.loads(text)
    assert out["detections"] == [{"name": "Fire", "resource": "4.193.85", "on": True, "video_type": 30}]
    assert out["cruises"] == [{"id": 7, "name": "Default", "selected": False, "stops": [{"position": "Pan Left", "seconds": 8}]}]
    sent = [str(call) for call in cloud.calls]
    assert any("cloud/type" in c and "deviceId=lumi1.pan" in c for c in sent)
    assert any("cruise/list" in c and "did=lumi1.pan" in c for c in sent)
    # A camera that does not pan is never asked for its cruises: the cloud would create default ones.
    before = len(cloud.calls)
    out = json.loads(await server.aqara_camera_ai("Bell"))
    assert "cruises" not in out
    assert not any("cruise" in str(call) for call in cloud.calls[before:])
