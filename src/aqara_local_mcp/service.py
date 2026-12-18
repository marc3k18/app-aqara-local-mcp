"""Runtime: Aqara cloud login, LANLink sessions with the hubs, live state.

Flow
----
1. Log in to the Aqara account once (token cached in the state dir, chmod 600).
2. Fetch the device inventory (names, rooms, models, parent hub).
3. Open a LANLink session with each configured hub (encrypted, local).
4. Arm push subscriptions and seed the current values (cloud trait read,
   the same call the Aqara app makes). Re-armed on every reconnect, because
   the hub keeps subscriptions per connection.
5. From then on, every change arrives locally as a LANLink push report and
   updates the in-memory state and the event log.
6. Writes go through the hub over LANLink (local), guarded by the safety switches.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from . import catalogue
from .camera import Cameras
from .config import HubTarget, Settings
from .home import Home
from .media import Media
from .lanlink._compat import Effect
from .lanlink.cloud_client import AqaraAuthError, AqaraCloudAuthError, AqaraCloudClient, _parse_effects
from .lanlink.coordinator import HubCoordinator
from .lanlink.mdns import discover_hub_by_did
from .lanlink.protocol import LANReport
from .lanlink.session import LANLinkClient
from .lanlink.tunnel import EncryptedTunnel

_LOGGER = logging.getLogger(__name__)

# Silence re-arm backoff, same values as Aqara LANLink 0.5.4.
SILENCE_REARM_BASE_S = 300.0
SILENCE_REARM_MAX_S = 3600.0

_SEED_BATCH = 16
_SETTINGS_BATCH = 200  # the resource-ID query accepts large lists (900 tested)
_HUB_DIAGNOSTIC_PATH = "1.176.20009"
_SENSITIVE_MODEL_WORDS = (".lock.", ".valve.", "garage", "curtain", "airer", ".gateway.", ".camera.", "lumi.models.")
_SENSITIVE_CATEGORIES = ("lock", "valve", "garage", "security", "alarm")
_SKIPPED_PORTS = {53, 5540}


class WriteRefused(Exception):
    """A write blocked by a safety switch."""


@dataclass
class TraitState:
    value: Any
    updated: float
    source: str  # "cloud" (seed / refresh), "lan" (push report) or "write" (setting, after a write)


# "Restart device" in the Aqara app: one resource, value 0 = whole device, 1 = Zigbee
# coordinator only. Seen on the G2H Pro, G4 and G410 (Darkdragon14/ha-aqara-devices).
RESTART_RID = "8.0.2108"
RESTART_VALUES = {"device": "0", "zigbee": "1"}
RESTART_MODEL_PREFIXES = ("lumi.camera.",)


@dataclass
class DeviceInfo:
    did: str
    name: str
    model: str
    room: str
    categories: list[str]
    parent: str
    online: bool
    firmware: str
    traits: dict[str, TraitState] = field(default_factory=dict)
    paths: list[str] = field(default_factory=list)

    @property
    def sensitive(self) -> bool:
        model = self.model.lower()
        cats = " ".join(self.categories).lower()
        return any(w in model for w in _SENSITIVE_MODEL_WORDS) or any(w in cats for w in _SENSITIVE_CATEGORIES)


class _Coordinator(HubCoordinator):
    """HubCoordinator that can find a rotated port without mDNS (other VLAN)."""

    def __init__(self, *args, finder, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._finder = finder
        self.on_port_change = lambda did, port: None

    async def _refresh_endpoint_via_mdns(self) -> bool:  # noqa: D401 - same contract as parent
        port = await self._finder(self._device_id, self._host, self._port)
        if port and port != self._port:
            _LOGGER.info("hub %s: LANLink port %s -> %s", self._device_id, self._port, port)
            self._port = port
            self.on_port_change(self._device_id, port)
            return True
        return False


class AqaraLocal:
    """The whole runtime. One instance per process."""

    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self._started = False
        self._start_lock = asyncio.Lock()
        self._cloud: AqaraCloudClient | None = None
        self._user_id = ""
        self._token = ""
        self.devices: dict[str, DeviceInfo] = {}
        # Account entries that LANLink cannot reach (groups, Matter, IR, virtual).
        # Listed for reference only: never read or written through the hubs.
        self.cloud_only: dict[str, DeviceInfo] = {}
        self.hubs: dict[str, _Coordinator] = {}
        self.hub_ports: dict[str, int] = {}
        self.events: collections.deque[dict[str, Any]] = collections.deque(maxlen=1000)
        self._seen: dict[tuple[str, str], tuple[str, float]] = {}
        self.inventory_time = 0.0
        self.seed_status = "not started"
        self._tasks: set[asyncio.Task] = set()
        self._token_listeners: list = []
        self._seed_errors = 0
        # Silence re-arm (Aqara LANLink 0.5.4): per hub, when the last pass ran
        # and how long to wait before the next one while the hub stays quiet.
        self._last_rearm: dict[str, float] = {}
        self._silence_interval: dict[str, float] = {}
        # Camera PTZ and speaker (local, see camera.py).
        self.cameras = Cameras(self)
        # Automations, scenes, history and the other account-level calls (see home.py).
        self.home = Home(self)
        # Camera pictures and clips (cloud events, live frame; see media.py).
        self.media = Media(self)

    # ------------------------------------------------------------------ start

    async def ensure_started(self) -> None:
        if self._started:
            return
        async with self._start_lock:
            if self._started:
                return
            await self._start()
            self._started = True

    async def _start(self) -> None:
        self.s.state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.s.state_dir, 0o700)
        await asyncio.to_thread(catalogue.apply_local_overrides, self.s.overrides_dir)
        phone_id = self.s.phone_id or self._stored_phone_id()
        self._cloud = AqaraCloudClient(self.s.region, phone_id=phone_id)
        await self._login(use_cache=True)
        await self.refresh_inventory()
        for target in self.s.hubs:
            await self._open_hub(target)
        self._spawn(self._seed_all(), "seed")

    def _spawn(self, coro, name: str) -> None:
        task = asyncio.create_task(coro, name=f"aqara-{name}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await self.cameras.shutdown()
        for hub in self.hubs.values():
            await hub.stop()

    # ------------------------------------------------------------------ auth

    def _state_file(self, name: str):
        return self.s.state_dir / name

    def _write_private(self, name: str, data: dict) -> None:
        path = self._state_file(name)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh)
        os.chmod(path, 0o600)

    def _stored_phone_id(self) -> str:
        path = self._state_file("phone_id.json")
        try:
            return json.loads(path.read_text())["phone_id"]
        except Exception:  # noqa: BLE001
            value = str(uuid.uuid4()).upper()
            self._write_private("phone_id.json", {"phone_id": value})
            return value

    def on_new_token(self, callback) -> None:
        """Register a callback(token) so the log filter can mask it."""
        self._token_listeners.append(callback)

    async def _login(self, *, use_cache: bool) -> None:
        cache = self._state_file("session.json")
        if use_cache and cache.exists():
            try:
                data = json.loads(cache.read_text())
                if data.get("email") == self.s.email and data.get("region") == self.s.region:
                    self._user_id, self._token = data["user_id"], data["token"]
                    for cb in self._token_listeners:
                        cb(self._token)
                    return
            except Exception:  # noqa: BLE001
                pass
        assert self._cloud is not None
        tokens = await self._cloud.login(self.s.email, self.s.password)
        self._user_id, self._token = tokens.user_id, tokens.token
        for cb in self._token_listeners:
            cb(self._token)
        self._write_private("session.json", {
            "email": self.s.email, "region": self.s.region,
            "user_id": self._user_id, "token": self._token, "time": int(time.time()),
        })
        _LOGGER.info("Aqara cloud login OK (token cached)")

    async def _cloud_call(self, fn, *args):
        """Call a cloud method; on an auth error, log in again once and retry."""
        try:
            return await fn(self._token, *args)
        except AqaraCloudAuthError:
            _LOGGER.info("Aqara token rejected, logging in again")
            await self._login(use_cache=False)
            for hub in self.hubs.values():
                hub._token = self._token  # noqa: SLF001 - next reconnect uses the new token
                hub.token = self._token
            return await fn(self._token, *args)

    # ------------------------------------------------------------------ inventory

    async def refresh_inventory(self) -> int:
        assert self._cloud is not None
        raw = await self._cloud_call(self._cloud.query_device_list)
        seen = set()
        cloud_only: dict[str, DeviceInfo] = {}
        for d in raw:
            did = d.get("did", "")
            fields = dict(
                name=d.get("deviceName") or d.get("originalName") or did,
                model=d.get("model", ""),
                room=d.get("positionName", ""),
                categories=list(d.get("categoryNames") or []),
                parent=d.get("parentDeviceId") or "",
                online=d.get("state") == 1,
                firmware=d.get("firmwareVersion", ""),
            )
            if not did.startswith("lumi"):
                # Matter, groups, IR remotes, virtual and third-party entries:
                # not reachable through LANLink, kept apart for listing only.
                cloud_only[did] = DeviceInfo(did=did, **fields)
                continue
            seen.add(did)
            info = self.devices.get(did)
            if info is None:
                self.devices[did] = DeviceInfo(did=did, **fields)
            else:
                for k, v in fields.items():
                    setattr(info, k, v)
        for did in list(self.devices):
            if did not in seen:
                del self.devices[did]
        self.cloud_only = cloud_only
        self.inventory_time = time.time()
        return len(self.devices)

    # ------------------------------------------------------------------ hubs

    async def _probe(self, did: str, host: str, port: int) -> bool:
        """True if host:port accepts a LANLink tunnel + checkin for this hub."""
        tunnel = EncryptedTunnel(device_id=did)
        listen = None
        try:
            await asyncio.wait_for(tunnel.connect(host, port), 5)
            client = LANLinkClient(tunnel, did, self._user_id, "", token=self._token)
            listen = asyncio.create_task(client.listen())
            return await asyncio.wait_for(client.checkin(), 5)
        except Exception:  # noqa: BLE001
            return False
        finally:
            if listen:
                listen.cancel()
            try:
                await tunnel.close()
            except Exception:  # noqa: BLE001
                pass

    async def _scan_ports(self, host: str) -> list[int]:
        sem = asyncio.Semaphore(500)
        found: list[int] = []

        async def one(port: int) -> None:
            async with sem:
                try:
                    _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 0.8)
                    found.append(port)
                    writer.close()
                except Exception:  # noqa: BLE001
                    pass

        await asyncio.gather(*(one(p) for p in range(1024, 65536)))
        return sorted(p for p in found if p not in _SKIPPED_PORTS)

    async def find_port(self, did: str, host: str, current: int | None) -> int | None:
        """Find the hub's current LANLink port: mDNS first, then a port scan."""
        try:
            record = await discover_hub_by_did(None, did, timeout=3.0)
            if record and record.host == host:
                return record.port
        except Exception:  # noqa: BLE001
            pass
        if not self.s.port_scan:
            return None
        _LOGGER.info("hub %s: mDNS gave nothing, scanning %s", did, host)
        candidates = await self._scan_ports(host)
        # Highest ports first: LANLink uses an ephemeral high port.
        for port in sorted(candidates, reverse=True):
            if port == current:
                continue
            if await self._probe(did, host, port):
                return port
        return None

    def _known_ports(self) -> dict[str, int]:
        try:
            return json.loads(self._state_file("ports.json").read_text())
        except Exception:  # noqa: BLE001
            return {}

    def _remember_port(self, did: str, port: int) -> None:
        ports = self._known_ports()
        if ports.get(did) != port:
            ports[did] = port
            self._write_private("ports.json", ports)

    async def _open_hub(self, target: HubTarget) -> None:
        port = target.port or self._known_ports().get(target.did)
        if port is None or not await self._probe(target.did, target.host, port):
            port = await self.find_port(target.did, target.host, port)
        if port is None:
            _LOGGER.error("hub %s (%s): LANLink port not found", target.did, target.host)
            return
        model = self.devices.get(target.did).model if target.did in self.devices else "lumi.gateway.agl004"

        async def finder(did, host, current):
            return await self.find_port(did, host, current)

        hub = _Coordinator(target.host, port, target.did, self._user_id, self._token, model=model, finder=finder)
        hub._dispatch_report_inner = hub._dispatch_report  # noqa: SLF001
        hub._dispatch_report = self._make_report_handler(hub)  # noqa: SLF001
        hub.on_port_change = self._remember_port
        hub.on_session_up = lambda d=target.did: self._spawn(self._rearm(d), f"rearm-{d}")
        self._last_rearm[target.did] = time.monotonic()
        hub.on_keepalive = lambda d=target.did: self._silence_tick(d)
        hub.start()
        self.hubs[target.did] = hub
        self.hub_ports[target.did] = port
        self._remember_port(target.did, port)
        try:
            await hub.wait_connected(15)
        except asyncio.TimeoutError:
            _LOGGER.warning("hub %s: not connected yet, will keep retrying", target.did)

    def _make_report_handler(self, hub: _Coordinator):
        def handler(report: LANReport) -> None:
            self.hub_ports[hub.did] = hub._port  # noqa: SLF001
            self._on_report(report)
            try:
                hub._dispatch_report_inner(report)  # noqa: SLF001
            except Exception:  # noqa: BLE001
                pass
        return handler

    def _on_report(self, report: LANReport) -> None:
        did = report.sdid or report.did
        now = time.time()
        device = self.devices.get(did)
        changes = {}
        for raw_path, value in report.values.items():
            path = catalogue.canonical(raw_path)
            key = (did, path)
            prev = self._seen.get(key)
            if prev and prev[0] == str(value) and now - prev[1] < 2:
                continue  # same report relayed by two hubs
            self._seen[key] = (str(value), now)
            if device is not None:
                device.traits[path] = TraitState(value, now, "lan")
            changes[path] = value
        if changes:
            self.events.append({"time": now, "did": did, "values": changes})

    # ------------------------------------------------------------------ seeding

    def _paths_for(self, device: DeviceInfo) -> list[str]:
        return device.paths or catalogue.model_paths(device.model)

    async def _discover_paths(self, device: DeviceInfo) -> None:
        """For a model missing from the catalogue, ask the cloud which paths exist."""
        if catalogue.model_paths(device.model) or device.paths:
            return
        assert self._cloud is not None
        try:
            panels = await self._cloud_call(self._cloud.query_collection_panels, device.did)
            device.paths = sorted({p for ep in panels.values() for p in ep.paths if p.count(".") == 2})
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("panels failed for %s: %s", device.did, exc)

    async def read_cloud(self, device: DeviceInfo, settings: bool = True) -> int:
        """Read current values (and arm push) for one device, and its settings. Returns values read."""
        assert self._cloud is not None
        await self._discover_paths(device)
        paths = self._paths_for(device)
        count = 0
        for i in range(0, len(paths), _SEED_BATCH):
            batch = paths[i:i + _SEED_BATCH]
            try:
                traits = await self._cloud_call(self._cloud.query_device_traits, device.did, batch)
            except (AqaraAuthError, Exception) as exc:  # noqa: BLE001
                self._seed_errors += 1
                _LOGGER.debug("trait read failed for %s: %s", device.did, exc)
                continue
            for t in traits:
                value = t.get("value")
                if t.get("path") and value not in (None, ""):
                    stamp = (t.get("traitTime") or 0) / 1000 or time.time()
                    device.traits[t["path"]] = TraitState(value, stamp, "cloud")
                    count += 1
        if settings:
            count += await self.read_settings(device)
        return count

    async def read_settings(self, device: DeviceInfo) -> int:
        """Read the rid-keyed settings (LED, modes, sensitivity...) of one device from the cloud.

        Settings get no push report, so this value stays as read until the next refresh.
        """
        assert self._cloud is not None
        rids = catalogue.model_settings(device.model)
        count = 0
        now = time.time()
        for i in range(0, len(rids), _SETTINGS_BATCH):
            batch = rids[i:i + _SETTINGS_BATCH]
            try:
                values = await self._cloud_call(self._cloud.query_resources_by_rid, device.did, batch)
            except (AqaraAuthError, Exception) as exc:  # noqa: BLE001
                self._seed_errors += 1
                _LOGGER.debug("setting read failed for %s: %s", device.did, exc)
                continue
            for rid, value in values.items():
                if value not in (None, ""):
                    device.traits[rid] = TraitState(value, now, "cloud")
                    count += 1
        return count

    @staticmethod
    def cloud_only_kind(did: str, model: str) -> str:
        """Short label for an account entry that LANLink cannot reach."""
        model = model.lower()
        if did.startswith("group") or model.startswith("app.group"):
            return "group"
        if did.startswith("matt") or ".matter." in model:
            return "matter"
        if did.startswith("ir.") or "virtual.ir" in model:
            return "ir remote"
        if did.startswith("virtu"):
            return "virtual"
        if "speaker" in model:
            return "speaker"
        return "other"

    def _lan_devices(self) -> list[DeviceInfo]:
        hubs = set(self.hubs)
        return [d for d in self.devices.values() if d.parent in hubs or d.did in hubs or d.parent == ""]

    async def _seed_all(self, settings: bool = True) -> None:
        self.seed_status = "running"
        self._seed_errors = 0
        sem = asyncio.Semaphore(4)
        total = 0

        async def one(device: DeviceInfo) -> None:
            nonlocal total
            async with sem:
                n = await self.read_cloud(device, settings=settings)
                total += n

        devices = self._lan_devices()
        await asyncio.gather(*(one(d) for d in devices), return_exceptions=True)
        self.seed_status = (
            f"done: {total} values on {len(devices)} devices, {self._seed_errors} failed cloud reads "
            f"({time.strftime('%H:%M:%S')})"
        )

    async def _rearm(self, hub_did: str, reason: str = "reconnected") -> None:
        """The hub forgets subscriptions on reconnect: arm them again."""
        await asyncio.sleep(3)
        if self.seed_status == "running" or not self._started:
            return
        self._last_rearm[hub_did] = time.monotonic()
        _LOGGER.info("hub %s %s: arming push subscriptions again", hub_did, reason)
        await self._seed_all(settings=False)

    def _silence_tick(self, hub_did: str) -> None:
        """Re-arm a connected but quiet hub, with backoff (runs on each keepalive, ~10 s).

        Ported from Aqara LANLink 0.5.4. Reports are event-driven, so silence is
        not treated as a fault: the wait doubles from 5 min up to 1 h while the
        hub stays quiet, and goes back to 5 min as soon as a report arrives.
        """
        hub = self.hubs.get(hub_did)
        if hub is None or not hub.connected or not hub.lanlink_topology_dids:
            return
        if hub.seconds_since_last_report() < SILENCE_REARM_BASE_S:
            self._silence_interval[hub_did] = SILENCE_REARM_BASE_S
            return
        if self.seed_status == "running":
            return
        interval = self._silence_interval.get(hub_did, SILENCE_REARM_BASE_S)
        if time.monotonic() - self._last_rearm.get(hub_did, 0.0) < interval:
            return
        self._silence_interval[hub_did] = min(interval * 2, SILENCE_REARM_MAX_S)
        self._last_rearm[hub_did] = time.monotonic()
        self._spawn(self._rearm(hub_did, f"quiet for {round(hub.seconds_since_last_report())} s"),
                    f"silence-rearm-{hub_did}")

    # ------------------------------------------------------------------ lookups

    def find_device(self, query: str, cloud_only: bool = False) -> DeviceInfo:
        """A device by DID or name. ``cloud_only`` also searches the account entries LANLink
        cannot reach (groups, IR remotes, Matter devices...); a LAN device wins on equal names."""
        q = query.strip()
        if q in self.devices:
            return self.devices[q]
        if cloud_only and q in self.cloud_only:
            return self.cloud_only[q]
        low = q.lower()
        pools = [list(self.devices.values())] + ([list(self.cloud_only.values())] if cloud_only else [])
        for pool in pools:
            exact = [d for d in pool if d.name.lower() == low]
            if len(exact) == 1:
                return exact[0]
        partial = [d for pool in pools for d in pool if low in d.name.lower()]
        if len(partial) == 1:
            return partial[0]
        if not partial:
            raise LookupError(f"no device matches {query!r}")
        names = ", ".join(sorted(d.name for d in partial)[:15])
        raise LookupError(f"{len(partial)} devices match {query!r}: {names}. Be more precise or use the DID.")

    def find_trait(self, device: DeviceInfo, trait: str) -> tuple[str, dict[str, Any]]:
        t = trait.strip()
        entry = catalogue.model_entry(device.model) or {"traits": {}}
        candidates = set(entry["traits"]) | set(device.traits)
        if catalogue.canonical(t) in candidates:
            path = catalogue.canonical(t)
            return path, catalogue.describe(device.model, path)
        low = t.lower()
        matches = [
            p for p in candidates
            if low in (catalogue.describe(device.model, p).get("trait_code", "").lower(),
                       catalogue.describe(device.model, p).get("name", "").lower(),
                       catalogue.describe(device.model, p).get("resource_code", "").lower())
        ]
        if len(matches) == 1:
            return matches[0], catalogue.describe(device.model, matches[0])
        if not matches:
            raise LookupError(f"{device.name}: no trait {trait!r}. Use aqara_get_device to see the list.")
        raise LookupError(f"{device.name}: {trait!r} is ambiguous ({', '.join(sorted(matches))}). Use the path.")

    # ------------------------------------------------------------------ write

    def check_write(self, device: DeviceInfo, meta: dict[str, Any]) -> None:
        if not self.s.allow_write:
            raise WriteRefused("writes are disabled (set AQARA_ALLOW_WRITE=true to enable them)")
        if device.did in self.s.write_denylist:
            raise WriteRefused(f"{device.name} is in AQARA_WRITE_DENYLIST: never written")
        if self.s.write_allowlist and device.did not in self.s.write_allowlist:
            raise WriteRefused(f"{device.name} is not in AQARA_WRITE_ALLOWLIST")
        if device.sensitive and not self.s.allow_sensitive and device.did not in self.s.sensitive_allowlist:
            raise WriteRefused(
                f"{device.name} ({device.model}) is a sensitive device (lock, valve, hub, camera, garage...). "
                "Set AQARA_ALLOW_SENSITIVE=true to allow it."
            )
        if meta.get("known") and not meta.get("writable"):
            raise WriteRefused(f"{meta.get('name')} is read-only on this model")

    def _hub_for(self, device: DeviceInfo) -> _Coordinator:
        if device.parent in self.hubs and self.hubs[device.parent].connected:
            return self.hubs[device.parent]
        for hub in self.hubs.values():
            if hub.connected:
                return hub
        raise ConnectionError("no hub session is connected")

    async def write(self, device: DeviceInfo, path: str, meta: dict[str, Any], value: str) -> None:
        self.check_write(device, meta)
        hub = self._hub_for(device)

        class _Spec:
            def __init__(self, name: str, resource_id: str | None) -> None:
                self.name = name
                self.resource_id = resource_id

            def __hash__(self) -> int:
                return hash(self.name)

        spec = _Spec(path, path if meta.get("kind") == "setting" else None)
        parent = device.parent if device.parent else ""
        if device.did in self.hubs:
            parent = device.did
        await hub.async_write(device.did, device.model, {spec: value}, parent_did=parent)
        if meta.get("kind") == "setting" and meta.get("platform") != "button":
            # No report comes back for a setting: keep what was written.
            device.traits[path] = TraitState(value, time.time(), "write")
        self._audit({"action": "write", "did": device.did, "name": device.name, "path": path,
                     "trait": meta.get("name"), "value": value, "via_hub": hub.did})

    async def restart(self, device: DeviceInfo, target: str = "device") -> str:
        """Restart a camera (or only its Zigbee radio) through the hub, over the LAN.

        Same command as "Restart device" in the Aqara app: resource ``8.0.2108``, value 0
        restarts the whole device, 1 restarts only the hub part (Zigbee coordinator).
        Goes through every write safeguard (writes enabled, deny/allow lists, sensitive
        devices). Returns the path written.
        """
        value = RESTART_VALUES.get(target)
        if value is None:
            raise LookupError(f"target must be one of {sorted(RESTART_VALUES)}")
        if not device.model.lower().startswith(RESTART_MODEL_PREFIXES):
            raise WriteRefused(f"{device.name} ({device.model}): restart is only offered for Aqara cameras")
        name = "Restart device" if target == "device" else "Restart Zigbee coordinator"
        await self.write(device, RESTART_RID, {"kind": "setting", "platform": "button", "name": name}, value)
        return RESTART_RID

    # ------------------------------------------------------------------ light effects

    def _light_paths(self, device: DeviceInfo) -> dict[str, tuple[str, dict[str, Any]]]:
        entry = catalogue.model_entry(device.model) or {"traits": {}}
        out: dict[str, tuple[str, dict[str, Any]]] = {}
        for path, meta in entry["traits"].items():
            code = meta.get("trait_code")
            if meta.get("kind") == "trait" and code in ("OnOff", "CurrentLevel", "ColorTemperature") and code not in out:
                out[code] = (path, catalogue.describe(device.model, path))
        return out

    async def light_effects(self, device: DeviceInfo) -> tuple[Effect, ...]:
        """Scenes and effects the Aqara app offers for one light (from the cloud).

        Same two queries as Aqara LANLink: ``new_dynamic_scene_mode`` returns the STATIC
        scenes (colour temperature + brightness) and ``scene_mode`` the DYNAMIC ones
        (a ``seq_id`` the cloud runs). The names are reversed upstream, on purpose.
        """
        assert self._cloud is not None
        if "OnOff" not in self._light_paths(device):
            raise LookupError(f"{device.name} ({device.model}) is not a light")
        static = await self._custom_actions(device, "new_dynamic_scene_mode")
        dynamic = await self._custom_actions(device, "scene_mode")
        return _parse_effects(static, dynamic)

    async def _custom_actions(self, device: DeviceInfo, action_id: str) -> dict[str, Any]:
        assert self._cloud is not None

        async def call(token: str) -> dict[str, Any]:
            return await self._cloud.query_custom_actions(
                token, action_id, device_model=device.model, user_device_id=device.did)
        return await self._cloud_call(call)

    async def run_light_effect(self, device: DeviceInfo, effect: Effect) -> str:
        """Turn the light on and apply one effect. Returns how it was sent.

        A static scene is written over the LAN (colour temperature and brightness). A
        dynamic scene has no LAN form: the light is turned on over the LAN, then the Aqara
        cloud runs the sequence, as the app does. Every write safeguard applies first.
        """
        assert self._cloud is not None
        paths = self._light_paths(device)
        on_path, on_meta = paths["OnOff"]
        self.check_write(device, on_meta)
        await self.write(device, on_path, on_meta, "1")
        if effect.seq_id is not None:
            async def call(token: str) -> None:
                await self._cloud.run_sequence(token, did=device.did, seq_id=effect.seq_id)
            await self._cloud_call(call)
            self._audit({"action": "light_effect", "did": device.did, "name": device.name,
                         "effect": effect.name, "seq_id": effect.seq_id, "via": "cloud"})
            return "cloud"
        if effect.color_temp_kelvin and "ColorTemperature" in paths:
            ct_path, ct_meta = paths["ColorTemperature"]
            await self.write(device, ct_path, ct_meta, str(round(1_000_000 / effect.color_temp_kelvin)))
        if effect.brightness_pct is not None and "CurrentLevel" in paths:
            lvl_path, lvl_meta = paths["CurrentLevel"]
            await self.write(device, lvl_path, lvl_meta, str(effect.brightness_pct))
        return "lan"

    def _audit(self, entry: dict[str, Any]) -> None:
        if not self.s.audit_log:
            return
        entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **entry}
        try:
            self.s.audit_log.parent.mkdir(parents=True, exist_ok=True)
            with open(self.s.audit_log, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            os.chmod(self.s.audit_log, 0o600)
        except OSError as exc:
            _LOGGER.warning("audit log not written: %s", exc)

    # ------------------------------------------------------------------ status

    def status(self) -> dict[str, Any]:
        return {
            "hubs": [
                {
                    "did": did,
                    "name": self.devices[did].name if did in self.devices else did,
                    "host": hub._host,  # noqa: SLF001
                    "port": hub._port,  # noqa: SLF001
                    "connected": hub.connected,
                    "seconds_since_last_report": round(hub.seconds_since_last_report()),
                    # True once this session has delivered at least one push report.
                    # Keepalives only prove the session, not that reports are forwarded.
                    "push_confirmed": hub.has_received_report,
                    "lan_topology": len(hub.lanlink_topology_dids),
                }
                for did, hub in self.hubs.items()
            ],
            "devices": len(self.devices),
            "lan_devices": len(self._lan_devices()),
            "cloud_only_devices": len(self.cloud_only),
            "account_devices": len(self.devices) + len(self.cloud_only),
            "seed": self.seed_status,
            "events_buffered": len(self.events),
            "writes": "enabled" if self.s.allow_write else "disabled (read-only)",
            "sensitive_writes": "enabled" if self.s.allow_sensitive else "disabled",
            "write_allowlist": len(self.s.write_allowlist) or "all devices",
            "write_denylist": len(self.s.write_denylist),
            "sensitive_allowlist": len(self.s.sensitive_allowlist),
            "inventory_age_s": round(time.time() - self.inventory_time) if self.inventory_time else None,
            "local_overrides": catalogue.overrides_report(),
        }
