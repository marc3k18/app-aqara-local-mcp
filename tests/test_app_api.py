"""Offline tests: run log, rooms, IR catalogue and management, pairing, timers and the raw app API tool."""

import json

import pytest

from aqara_local_mcp import server
from aqara_local_mcp.home import _mask
from test_cloud_only import _entry
from test_home import HOME, _settings, svc  # noqa: F401 - svc is the shared fixture

RUN = {"configId": "LP.1", "configName": "Night", "executeCode": "LP.1:10", "executeResult": 0, "timeStamp": "10000",
       "executeTypeDesc": "Local", "triggerSubjectName": "Button", "triggerPositionName": "Office", "actionSize": 2}


@pytest.fixture
def cloud(svc):  # noqa: F811
    svc.cloud_only = {"ir.1": _entry("ir.1", "TV", "virtual.ir.tv")}
    fake = svc._cloud
    fake.answers["/ifttt/linkage/query/log"] = {"code": 0, "result": {"resultList": [
        RUN, {**RUN, "configId": "LP.2", "configName": "Morning", "executeCode": "LP.2:9", "executeResult": 3}]}}
    fake.answers["/ifttt/execute/query/detail"] = {"code": 0, "result": {
        "configName": "Night", "configId": "LP.1", "executeCode": "LP.1:10", "triggerTime": 10,
        "actionExecuteHistoryList": [{"serialNum": 0, "actionDefinitionId": "AD.x", "userId": "u", "executeResult": 0}]}}
    fake.answers["/position/query/list"] = {"code": 0, "result": {"positions": [
        {"positionId": "real2.1", "positionName": "Office", "gmtTimeZone": "GMT-05:00", "sortNo": 0},
        {"positionId": "real2.2", "positionName": "Attic", "gmtTimeZone": "GMT-05:00", "sortNo": 1}]}}
    fake.answers["/app/position/create"] = {"code": 0, "result": {"roomId": "real2.3"}}
    fake.answers["/irdevice/categories"] = {"code": 0, "result": [
        {"categoryId": 2, "enName": "TV", "subjectModel": "virtual.ir.tv"},
        {"categoryId": 5, "enName": "AC", "subjectModel": "virtual.ir.ac"}]}
    fake.answers["/irdevice/categories/brands"] = {"code": 0, "result": [{"brandId": 12, "enName": "Samsung"}]}
    fake.answers["/devex/countdown/task/query"] = {"code": 0, "result": [{"taskId": 1}]}
    return fake


async def test_run_log_filters_by_name_and_reports_failures(cloud):
    out = json.loads(await server.aqara_run_log())
    assert out["home"] == "House" and out["count"] == 2
    assert out["runs"][0]["run"] == "LP.1:10" and out["runs"][0]["ok"] is True and out["runs"][1]["ok"] is False
    body = cloud.posts("/ifttt/linkage/query/log")[0]
    assert body["positionId"] == HOME and body["startTime"] < body["endTime"]
    assert json.loads(await server.aqara_run_log(search="morn"))["count"] == 1
    cloud.answers["/ifttt/scene/query/log"] = {"code": 0, "result": {"resultList": []}}
    assert json.loads(await server.aqara_run_log(kind="scene"))["count"] == 0
    assert "kind is" in await server.aqara_run_log(kind="other")


async def test_run_detail_drops_the_user_id(cloud):
    out = json.loads(await server.aqara_run_detail("LP.1:10"))
    assert out["name"] == "Night" and out["actions"] == [{"serialNum": 0, "actionDefinitionId": "AD.x", "executeResult": 0}]
    assert cloud.posts("/ifttt/execute/query/detail") == [{"executeCode": "LP.1:10"}]


async def test_rooms_create_rename_delete(cloud, svc):  # noqa: F811
    assert [r["name"] for r in json.loads(await server.aqara_rooms())["rooms"]] == ["Office", "Attic"]
    assert "real2.3" in await server.aqara_save_room("Garage")
    assert cloud.posts("/app/position/create") == [{"positionName": "Garage", "parentPositionId": HOME}]
    assert "already has" in await server.aqara_save_room("attic")
    assert (await server.aqara_save_room("Loft", room="Attic")).startswith("OK")
    assert cloud.posts("/app/position/update/info") == [{"positionId": "real2.2", "positionName": "Loft"}]
    assert "Not deleted" in await server.aqara_delete_room("Attic")
    assert "still holds" in await server.aqara_delete_room("Office", confirm=True)   # the fixture devices are there
    assert (await server.aqara_delete_room("Attic", confirm=True)).startswith("OK")
    assert cloud.posts("/app/position/delete") == [{"positionId": "real2.2"}]
    svc.s = _settings(allow_write=False)
    assert (await server.aqara_save_room("Cellar")).startswith("Refused")
    assert len(cloud.posts("/app/position/create")) == 1


async def test_ir_catalog_and_manage(cloud):
    assert [c["name"] for c in json.loads(await server.aqara_ir_catalog())["categories"]] == ["TV", "AC"]
    assert json.loads(await server.aqara_ir_catalog("tv"))["brands"] == [{"id": 12, "name": "Samsung"}]
    assert "is not an IR remote" in await server.aqara_ir_manage("Plug", "rename", "X")
    assert "Not deleted" in await server.aqara_ir_manage("TV", "delete")
    assert not [c for c in cloud.calls if c[1] == "/irdevice/controller/del"]


async def test_ir_rename_learn_and_pairing_bodies(cloud, svc):  # noqa: F811
    await svc.home.ir_rename(svc.cloud_only["ir.1"], " Den TV ")
    assert cloud.posts("/irdevice/controller/update") == [{"did": "ir.1", "name": "Den TV"}]
    hub = svc.devices["lumi1.aa"]
    svc.s = _settings(allow_sensitive=True)
    await svc.home.ir_learn(hub, "start", seconds=99)
    assert cloud.posts("/dev/ircode/learn/start") == [{"did": "lumi1.aa", "timeLength": 30}]
    await svc.home.pairing(hub, True)
    await svc.home.pairing(hub, False)
    assert cloud.posts("/dev/connect/subdevice/start") == [{"did": "lumi1.aa", "gatewayDid": "lumi1.aa"}]
    assert len(cloud.posts("/dev/connect/subdevice/stop")) == 1
    assert "Not sent" in await server.aqara_pairing("Hub", open=True)
    svc.s = _settings()
    assert (await server.aqara_pairing("Hub", open=True, confirm=True)).startswith("Refused")   # a hub is sensitive


async def test_timers(cloud):
    assert json.loads(await server.aqara_timers("Plug"))["timers"] == [{"taskId": 1}]


async def test_app_api_paths_and_guards(cloud, svc):  # noqa: F811
    paths = json.loads(await server.aqara_app_api_paths("irdevice key"))
    assert "irdevice/key/add" in paths["paths"] and paths["count"] < 20
    assert not json.loads(await server.aqara_app_api_paths("user/login"))["paths"]
    cloud.answers["/irdevice/controller/list"] = lambda q: {"code": 0, "result": [{"did": "ir.1", "secretKey": "abc", "q": q}]}
    out = json.loads(await server.aqara_app_api("irdevice/controller/list", data='{"gatewayId": "lumi1.aa"}'))
    assert out == [{"did": "ir.1", "secretKey": "***", "q": "gatewayId=lumi1.aa"}]
    for bad in ("user/login", "dev/unbind", "devex/camera/pwd", "account/query", "dev/gateway/replace", "../x"):
        text = await server.aqara_app_api(bad)
        assert text.startswith("Refused") or "path looks like" in text, bad
    assert "Not sent" in await server.aqara_app_api("ifttt/scene/rename", "POST", '{"sceneId": "AL.1", "name": "x"}')
    assert (await server.aqara_app_api("res/write", "POST", '{"subjectId": "lumi.lock", "data": {}}', confirm=True)
            ).startswith("Refused")                                                    # a lock is sensitive
    assert not [c for c in cloud.calls if c[0] == "POST"]
    cloud.answers["/ifttt/scene/rename"] = {"code": 0, "result": ""}
    await server.aqara_app_api("/ifttt/scene/rename", "POST", '{"sceneId": "AL.1", "name": "x"}', confirm=True)
    assert cloud.posts("/ifttt/scene/rename") == [{"sceneId": "AL.1", "name": "x"}]
    svc.s = _settings(allow_write=False)
    assert (await server.aqara_app_api("ifttt/scene/rename", "POST", "{}", confirm=True)).startswith("Refused")
    assert "not valid JSON" in await server.aqara_app_api("app/time", data="{")


def test_mask():
    assert _mask({"a": [{"awsStsFile": {"x": 1}, "keyId": "1", "key": "aa", "token": ""}]}) == {
        "a": [{"awsStsFile": "***", "keyId": "1", "key": "***", "token": ""}]}


async def test_app_read_topics(cloud):
    listed = json.loads(await server.aqara_app_read())
    assert listed["alert_log"]["needs"] == "home" and listed["dashboards"]["needs"] == "nothing"
    assert "unknown topic" in await server.aqara_app_read("nope")
    cloud.answers["/alert/log/query"] = lambda q: {"code": 0, "result": [{"name": "Smoke", "q": q}, {"name": "Leak"}]}
    assert json.loads(await server.aqara_app_read("alert_log", search="smoke")) == [{"name": "Smoke", "q": f"positionId={HOME}"}]
    cloud.answers["/devex/camera/ptz/position/list"] = lambda q: {"code": 0, "result": [{"name": "Door", "secretKey": "x", "q": q}]}
    assert json.loads(await server.aqara_app_read("ptz_presets", "Plug")) == [{"name": "Door", "secretKey": "***", "q": "did=lumi.plug"}]
    cloud.answers["/app/qlink/endpoint/labels"] = {"code": 0, "result": []}
    await server.aqara_app_read("endpoint_labels")
    assert cloud.posts("/app/qlink/endpoint/labels") == [{"positionId": HOME}]
    assert "not a pan and tilt camera" in await server.aqara_app_read("ptz_cruises", "Plug")


def test_app_topics_are_known_addresses():
    from aqara_local_mcp.home import APP_TOPICS, Home
    known = set(Home.app_paths(None))
    for name, (method, path, _param, kind, _text) in APP_TOPICS.items():
        assert path.strip("/") in known and method in ("GET", "POST") and kind in ("home", "device", ""), name
