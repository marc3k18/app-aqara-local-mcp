"""Offline tests: silence re-arm with backoff (ported from Aqara LANLink 0.5.4)."""

import pathlib

from aqara_local_mcp import service as svc_mod
from aqara_local_mcp.config import Settings, _parse_hubs
from aqara_local_mcp.service import AqaraLocal


class _FakeHub:
    def __init__(self):
        self.connected = True
        self.lanlink_topology_dids = frozenset({"lumi.1"})
        self.silence = 0.0

    def seconds_since_last_report(self):
        return self.silence


def _service():
    s = Settings(
        email="a@b.c", password="p", region="US", hubs=_parse_hubs(["lumi1.aa=10.0.0.2"]),
        state_dir=pathlib.Path("/tmp/aqara-test"), phone_id="X", allow_write=False,
        allow_sensitive=False, write_allowlist=[], port_scan=False,
        http_host="127.0.0.1", http_port=8790, http_token="t" * 43,
    )
    svc = AqaraLocal(s)
    spawned = []

    def fake_spawn(coro, name):
        spawned.append(name)
        coro.close()

    svc._spawn = fake_spawn  # noqa: SLF001
    hub = _FakeHub()
    svc.hubs["lumi1.aa"] = hub
    return svc, hub, spawned


def test_silence_rearm_backs_off_and_resets(monkeypatch):
    svc, hub, spawned = _service()
    now = [10_000.0]
    monkeypatch.setattr(svc_mod.time, "monotonic", lambda: now[0])
    svc._last_rearm["lumi1.aa"] = now[0]  # noqa: SLF001

    hub.silence = 100
    svc._silence_tick("lumi1.aa")  # noqa: SLF001
    assert spawned == []  # recent report: nothing to do

    hub.silence = 400
    now[0] += 299
    svc._silence_tick("lumi1.aa")  # noqa: SLF001
    assert spawned == []  # quiet, but the first wait (300 s) is not over

    now[0] += 2
    svc._silence_tick("lumi1.aa")  # noqa: SLF001
    assert len(spawned) == 1
    assert svc._silence_interval["lumi1.aa"] == 600  # noqa: SLF001

    now[0] += 599
    svc._silence_tick("lumi1.aa")  # noqa: SLF001
    assert len(spawned) == 1
    now[0] += 2
    svc._silence_tick("lumi1.aa")  # noqa: SLF001
    assert len(spawned) == 2

    for _ in range(10):
        svc._silence_interval["lumi1.aa"] = min(svc._silence_interval["lumi1.aa"] * 2, 3600)  # noqa: SLF001
    assert svc._silence_interval["lumi1.aa"] == svc_mod.SILENCE_REARM_MAX_S  # noqa: SLF001

    hub.silence = 5  # a report arrived
    svc._silence_tick("lumi1.aa")  # noqa: SLF001
    assert svc._silence_interval["lumi1.aa"] == svc_mod.SILENCE_REARM_BASE_S  # noqa: SLF001


def test_no_silence_rearm_when_disconnected_or_empty_topology():
    svc, hub, spawned = _service()
    hub.silence = 10_000
    hub.connected = False
    svc._silence_tick("lumi1.aa")  # noqa: SLF001
    hub.connected = True
    hub.lanlink_topology_dids = frozenset()
    svc._silence_tick("lumi1.aa")  # noqa: SLF001
    assert spawned == []
