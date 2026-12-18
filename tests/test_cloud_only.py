"""Offline tests: account entries outside the LAN, run on demand, IR remotes and app device pages."""

import json
import pathlib

import pytest

from aqara_local_mcp import catalogue, composites, server, views
from aqara_local_mcp.service import DeviceInfo
from test_home import HOME, FakeCloud, _settings, svc  # noqa: F401 - svc is the shared fixture

GROUP_ACTIONS = [
    {"actionDefinitionId": "AD.app.group.trun_on", "actionName": "Turn on", "rids": ["4.1.85"]},
    {"actionDefinitionId": "AD.app.group.adjust_brightness", "actionName": "Set brightness", "rids": ["1.1.85"],
     "params": [{"paramId": "PD.brightness", "paramName": "Brightness", "minValue": 1, "maxValue": 100, "value": ""}]},
]


def _entry(did, name, model, room="Office", categories=()):
    return DeviceInfo(did=did, name=name, model=model, room=room, categories=list(categories), parent="",
                      online=True, firmware="")


@pytest.fixture
def cloud(svc):  # noqa: F811
    svc.cloud_only = {
        "group.1": _entry("group.1", "Ceiling", "app.group.color"),
        "group.2": _entry("group.2", "Blinds", "app.group.curtain_driver", categories=["curtain"]),
        "ir.1": _entry("ir.1", "TV", "virtual.ir.tv"),
        "ir.2": _entry("ir.2", "Heat pump", "virtual.ir.default"),
    }
    fake = svc._cloud
    fake.answers["/ifttt/subject/action/query"] = {"code": 0, "result": {"group.1": GROUP_ACTIONS}}
    fake.answers["/ifttt/subject/trigger/query"] = {"code": 0, "result": {}}
    fake.answers["/ifttt/scene/try"] = {"code": 0, "result": {"excCode": "E1"}}
    fake.answers["/res/query/by/resourceId"] = {"code": 0, "result": [
        {"resourceId": "4.1.85", "value": "0"}, {"resourceId": "1.1.85", "value": "48"}]}
    fake.answers["/irdevice/controller/info"] = lambda q: {"code": 0, "result": {
        "type": 2 if "ir.2" in q else 1, "brandName": "Acme"}}
    fake.answers["/irdevice/controller/keys"] = lambda q: {"code": 0, "result": {
        "keys": [] if "ir.2" in q else [{"keyId": "7", "keyName": "Power"}, {"keyId": "8", "keyName": "Volume up"},
                                        {"keyId": "9", "keyName": "Volume down"}]}}
    return fake


async def test_cloud_device_lists_values_actions_and_params(cloud):
    out = json.loads(await server.aqara_cloud_device("Ceiling"))
    text = json.dumps(out)
    assert '"4.1.85"' in text and "AD.app.group.adjust_brightness" in text and "PD.brightness" in text
    assert "48" in text


async def test_run_action_fills_params_and_tries_without_a_scene(cloud):
    out = await server.aqara_run_action("Ceiling", "Set brightness", '{"brightness": 40}')
    assert out.startswith("OK") and "E1" in out
    body = cloud.posts("/ifttt/scene/try")[0]
    assert body["positionId"] == HOME
    item = body["content"][0]
    assert item["subjectId"] == "group.1" and item["params"][0]["value"] == "40"
    assert not cloud.posts("/ifttt/scene/create")


async def test_run_action_refusals(cloud, svc):  # noqa: F811
    assert "outside" in await server.aqara_run_action("Ceiling", "Set brightness", '{"PD.brightness": 500}')
    assert "needs a value" in await server.aqara_run_action("Ceiling", "Set brightness")
    assert "unknown parameters" in await server.aqara_run_action("Ceiling", "Turn on", '{"x": 1}')
    assert "no action matches" in await server.aqara_run_action("Ceiling", "Explode")
    svc.s = _settings(allow_write=False)
    assert (await server.aqara_run_action("Ceiling", "Turn on")).startswith("Refused")
    assert not cloud.posts("/ifttt/scene/try")


async def test_home_of_uses_the_room_when_there_are_several_homes(cloud, svc):  # noqa: F811
    cloud.answers["/app/position/query/home/list"] = {"code": 0, "result": {"homes": [
        {"homeId": "real1.1", "homeName": "House", "rooms": [{"roomId": "r1", "roomName": "Kitchen"}]},
        {"homeId": "real1.2", "homeName": "Cabin", "rooms": [{"roomId": "r2", "roomName": "Office"}]}]}}
    svc.hubs = {}
    home = await svc.home.home_of(svc.cloud_only["group.1"])
    assert home["id"] == "real1.2"
    assert (await svc.home.home_of(svc.cloud_only["group.1"], "House"))["id"] == "real1.1"


async def test_run_automation_runs_its_actions_only(cloud):
    out = await server.aqara_run_automation("LP.1")
    assert "Turn on" in out
    body = cloud.posts("/ifttt/scene/try")[0]
    assert body["positionId"] == HOME
    assert body["content"] == [{"subjectId": "lumi.plug", "actionName": "Turn on", "subjectName": "Plug"}]
    assert not cloud.posts("/ifttt/linkage/pro/wit/set") and not cloud.posts("/ifttt/enable")


async def test_run_automation_is_refused_for_a_protected_device(cloud, svc):  # noqa: F811
    cloud.automation["thenConfig"]["content"] = [{"actionId": "A1", "subjectId": "lumi.lock", "actionName": "Unlock"}]
    assert (await server.aqara_run_automation("LP.1")).startswith("Refused")
    cloud.automation["thenConfig"]["content"] = [{"actionId": "A1", "subjectId": "group.2", "actionName": "Open"}]
    assert (await server.aqara_run_automation("LP.1")).startswith("Refused")   # curtain group: sensitive
    assert not cloud.posts("/ifttt/scene/try")


async def test_set_cloud_value(cloud, svc):  # noqa: F811
    assert (await server.aqara_set_cloud_value("Ceiling", "4.1.85", "1")).startswith("OK")
    assert cloud.posts("/res/write") == [{"subjectId": "group.1", "data": {"4.1.85": "1"}}]
    assert "OK" not in await server.aqara_set_cloud_value("Plug", "4.1.85", "1")      # a LAN device
    assert (await server.aqara_set_cloud_value("Blinds", "14.1.85", "1")).startswith("Refused")
    svc.s = _settings(allow_write=False)
    assert (await server.aqara_set_cloud_value("Ceiling", "4.1.85", "0")).startswith("Refused")
    assert len(cloud.posts("/res/write")) == 1


async def test_ir_remote_and_press(cloud, svc):  # noqa: F811
    listed = await server.aqara_ir_remote()
    assert "TV" in listed and "Heat pump" in listed
    assert "Volume up" in await server.aqara_ir_remote("TV")
    assert (await server.aqara_ir_press("TV", "power")).startswith("OK")
    assert cloud.posts("/irdevice/controller/key/click") == [{"did": "ir.1", "keyId": "7"}]
    assert "2 key" in await server.aqara_ir_press("TV", "volume")
    assert "no key" in await server.aqara_ir_press("TV", "Netflix")
    assert (await server.aqara_ir_press("Heat pump", "P1_M0_T26_S0")).startswith("OK")
    assert cloud.posts("/irdevice/controller/key/click")[1] == {"did": "ir.2", "isProtocol": 0, "acKey": "P1_M0_T26_S0"}
    assert "state such as" in await server.aqara_ir_press("Heat pump", "warm please")
    svc.s = _settings(allow_write=False)
    assert (await server.aqara_ir_press("TV", "Power")).startswith("Refused")
    assert len(cloud.posts("/irdevice/controller/key/click")) == 2


LAYOUT = {"sections": [{"rows": [
    {"dataKey": "4.21.85", "title": "#{feed\\:Feed now}", "type": "button"},
    {"dataKey": "13.17.85", "title": "#{led\\:Indicator light}", "type": "switch",
     "valueList": [{"value": "0", "title": "#{off\\:Off}"}, {"value": "1", "title": "#{on\\:On}"}]},
]}]}


async def test_device_page_rows_and_pages_without_layout(cloud):
    def layout(query):
        if "viewId=detail" in query:
            return {"code": 3301, "message": "no view"}
        return {"code": 0, "result": LAYOUT}
    cloud.answers["/app/view/config/query"] = layout
    cloud.answers["/res/query/by/resourceId"] = {"code": 0, "result": [{"resourceId": "13.17.85", "value": "1"}]}
    out = json.loads(await server.aqara_device_page("Plug"))
    assert out["pages_without_layout"] == ["detail"]
    by_rid = {r["resource"]: r for r in out["rows"]}
    assert set(by_rid) == {"4.21.85", "13.17.85"}
    assert by_rid["13.17.85"]["value"] == "1" and "Indicator light" in json.dumps(by_rid["13.17.85"])


def test_views_clean_and_build():
    assert views.clean("#{led\\:Indicator light}") == "Indicator light"
    built = views.build({"lumi.test.x": {"control": LAYOUT}}, known={"lumi.test.x": ["4.21.85"]})
    assert list(built["lumi.test.x"]) == ["13.17.85"]
    assert built["lumi.test.x"]["13.17.85"]["source"] == views.SOURCE


def test_feeder_plan_codec():
    codec = composites.CODECS["feeder_plan"]
    wire = "7F09000100,7F0D000100,7F13000100"
    fields = codec.decode(wire)
    assert fields["plan"][1] == {"days": "everyday", "time": "13:00", "portions": 1}
    assert codec.encode(fields) == wire
    assert codec.encode({"plan": [{"days": ["mon", "Friday"], "time": "7:30", "portions": 2}]}) == "11071E0200"
    assert codec.decode("11071E0200") == {"plan": [{"days": ["mon", "fri"], "time": "07:30", "portions": 2}]}
    assert codec.encode({"plan": []}) == "" and codec.decode("") == {"plan": []}
    meta = {"composite": "feeder_plan"}
    assert composites.merge(meta, wire, {"plan": [{"time": "08:00", "portions": 3}]}) == "7F08000300"
    for bad in ([{"time": "25:00", "portions": 1}], [{"time": "08:00", "portions": 0}],
                [{"days": ["someday"], "time": "08:00", "portions": 1}], [{"days": [], "time": "08:00", "portions": 1}]):
        with pytest.raises(ValueError):
            codec.encode({"plan": bad})


def test_new_catalogue_entries_are_shipped():
    data = json.loads((pathlib.Path(catalogue.__file__).parent / "data" / "overrides.json").read_text())
    models = data["models"]
    feeder = models["aqara.feeder.acn001"]
    assert feeder["8.0.2248"]["composite"] == "feeder_plan" and feeder["8.0.2248"]["writable"] is True
    page = sum(1 for m in models.values() for e in m.values() if str(e.get("source", "")).startswith(views.SOURCE))
    assert page >= 130
    for model in models.values():
        for rid, e in model.items():
            assert e.get("composite", "packed_period") in composites.CODECS, rid
