"""Offline tests: configuration, HTTP protection, write safeguards."""

import asyncio

import pytest

from aqara_local_mcp import catalogue
from aqara_local_mcp.config import Settings, _parse_hubs
from aqara_local_mcp.security import GuardMiddleware, RedactingFilter, generate_token
from aqara_local_mcp.service import AqaraLocal, DeviceInfo, WriteRefused


def _settings(**over):
    base = dict(
        email="a@b.c", password="secret-pass", region="US", hubs=_parse_hubs(["lumi1.aa=10.0.0.2"]),
        state_dir=__import__("pathlib").Path("/tmp/aqara-test"), phone_id="X",
        allow_write=False, allow_sensitive=False, write_allowlist=[], port_scan=False,
        http_host="127.0.0.1", http_port=8790, http_token="t" * 43,
    )
    base.update(over)
    return Settings(**base)


def _device(model="lumi.plug.maus01", cats=("Plug",)):
    return DeviceInfo(did="lumi.1", name="Plug", model=model, room="", categories=list(cats),
                      parent="lumi1.aa", online=True, firmware="")


def test_parse_hubs():
    hubs = _parse_hubs(["lumi1.aa=192.168.1.5:4000", "lumi1.bb=192.168.1.6"])
    assert hubs[0].port == 4000 and hubs[1].port is None
    with pytest.raises(ValueError):
        _parse_hubs(["lumi1.aa=not-an-ip"])


def test_writes_refused_by_default():
    svc = AqaraLocal(_settings())
    with pytest.raises(WriteRefused):
        svc.check_write(_device(), {"known": True, "writable": True})


def test_sensitive_device_needs_second_switch():
    svc = AqaraLocal(_settings(allow_write=True))
    lock = _device(model="lumi.lock.aus001", cats=("Door Lock",))
    valve = _device(model="lumi.valve.agl001", cats=("Other",))
    for dev in (lock, valve):
        assert dev.sensitive
        with pytest.raises(WriteRefused):
            svc.check_write(dev, {"known": True, "writable": True})
    AqaraLocal(_settings(allow_write=True, allow_sensitive=True)).check_write(lock, {"known": True, "writable": True})


def test_allowlist_and_read_only_values():
    svc = AqaraLocal(_settings(allow_write=True, write_allowlist=["lumi.other"]))
    with pytest.raises(WriteRefused):
        svc.check_write(_device(), {"known": True, "writable": True})
    svc = AqaraLocal(_settings(allow_write=True))
    with pytest.raises(WriteRefused):
        svc.check_write(_device(), {"known": True, "writable": False, "name": "Power"})
    svc.check_write(_device(), {"known": True, "writable": True})


def test_catalogue():
    assert catalogue.canonical("2.132.32920.1") == "2.132.32920"
    meta = catalogue.describe("lumi.plug.maus01", "2.132.32920.1")
    assert meta["trait_code"] == "OnOff" and meta["writable"]
    assert catalogue.label_value(meta, "1") == "on (1)"


def test_secrets_are_masked():
    import logging
    f = RedactingFilter("secret-pass")
    f.add("session-token-123")
    rec = logging.LogRecord("x", logging.INFO, "", 0, "pw=%s tok=%s", ("secret-pass", "session-token-123"), None)
    f.filter(rec)
    assert "secret-pass" not in rec.getMessage() and "session-token" not in rec.getMessage()


def _call(app, headers, client=("10.0.0.9", 1234)):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    scope = {"type": "http", "headers": headers, "client": client, "path": "/mcp", "method": "POST"}
    asyncio.run(app(scope, receive, send))
    return sent[0]["status"]


def test_http_guard():
    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    token = generate_token()
    guard = GuardMiddleware(inner, token=token, allowed_ips=["10.0.0.9/32"])
    good = [(b"authorization", f"Bearer {token}".encode())]
    assert _call(guard, []) == 401
    assert _call(guard, [(b"authorization", b"Bearer wrong")]) == 401
    assert _call(guard, good) == 200
    assert _call(guard, good, client=("10.0.0.10", 1)) == 403
    with pytest.raises(ValueError):
        GuardMiddleware(inner, token="", allowed_ips=[])


def test_denylist_and_sensitive_allowlist():
    cam = _device(model="lumi.camera.agl005", cats=("Camera",))
    meta = {"known": True, "writable": True}
    svc = AqaraLocal(_settings(allow_write=True, write_denylist=["lumi.1"]))
    with pytest.raises(WriteRefused):
        svc.check_write(_device(), meta)
    svc = AqaraLocal(_settings(allow_write=True))
    with pytest.raises(WriteRefused):
        svc.check_write(cam, meta)
    svc = AqaraLocal(_settings(allow_write=True, sensitive_allowlist=["lumi.1"]))
    svc.check_write(cam, meta)  # this one camera is allowed, without AQARA_ALLOW_SENSITIVE


def test_destructive_settings_are_read_only():
    meta = catalogue.describe("lumi.camera.agl005", "14.34.85")
    assert meta["known"] and "format" in (meta.get("resource_code") or meta["name"]).lower()
    assert meta["writable"] is False


def test_restart_camera():
    from aqara_local_mcp.service import RESTART_RID

    sent = []

    class _Hub:
        did = "lumi1.aa"
        connected = True

        async def async_write(self, did, model, values, parent_did=""):
            sent.extend((spec.name, spec.resource_id, v) for spec, v in values.items())

    cam = _device(model="lumi.camera.acn010", cats=("Hub", "Camera"))
    plug = _device()
    # Writes off, then camera not allowed as a sensitive device: nothing is sent.
    for svc in (AqaraLocal(_settings()), AqaraLocal(_settings(allow_write=True))):
        svc.hubs = {"lumi1.aa": _Hub()}
        with pytest.raises(WriteRefused):
            asyncio.run(svc.restart(cam))
    svc = AqaraLocal(_settings(allow_write=True, sensitive_allowlist=["lumi.1"], audit_log=None))
    svc.hubs = {"lumi1.aa": _Hub()}
    with pytest.raises(WriteRefused):
        asyncio.run(svc.restart(plug))
    with pytest.raises(LookupError):
        asyncio.run(svc.restart(cam, "everything"))
    assert sent == []
    asyncio.run(svc.restart(cam))
    asyncio.run(svc.restart(cam, "zigbee"))
    assert sent == [(RESTART_RID, RESTART_RID, "0"), (RESTART_RID, RESTART_RID, "1")]
    # A button: no value is kept as the device state.
    assert RESTART_RID not in cam.traits
