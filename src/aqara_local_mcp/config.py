"""Configuration read from environment variables.

Every setting comes from the environment (or a .env file loaded by the
service manager). Nothing secret is ever hard-coded or written to the repo.
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path


def _bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "oui", "vrai")


def _list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [p.strip() for p in raw.replace(";", ",").split(",") if p.strip()]


@dataclass(frozen=True)
class HubTarget:
    """One hub to connect to: its DID, IP address and (optional) LANLink port."""

    did: str
    host: str
    port: int | None = None


def _parse_hubs(raw: list[str]) -> list[HubTarget]:
    """Parse AQARA_HUBS entries of the form ``did=host[:port]``."""
    hubs: list[HubTarget] = []
    for item in raw:
        if "=" not in item:
            raise ValueError(
                f"AQARA_HUBS entry {item!r} must look like lumi1.xxxxxxxxxxxx=192.168.1.20[:port]"
            )
        did, endpoint = item.split("=", 1)
        host, _, port = endpoint.partition(":")
        ipaddress.ip_address(host)  # raises ValueError on a bad address
        hubs.append(HubTarget(did=did.strip(), host=host.strip(), port=int(port) if port else None))
    return hubs


@dataclass(frozen=True)
class Settings:
    # Aqara account (needed once to get the session token and the inventory).
    email: str
    password: str
    region: str
    # Hubs to keep a LANLink session with.
    hubs: list[HubTarget]
    # Where the session token cache lives (chmod 600).
    state_dir: Path
    phone_id: str
    # Safety switches.
    allow_write: bool
    allow_sensitive: bool
    write_allowlist: list[str]
    # Port discovery.
    port_scan: bool
    # HTTP transport.
    http_host: str
    http_port: int
    http_token: str
    allowed_ips: list[str] = field(default_factory=list)
    allowed_hosts: list[str] = field(default_factory=list)
    allowed_origins: list[str] = field(default_factory=list)
    audit_log: Path | None = None
    # Devices that can never be written, even when they are in the allowlist.
    write_denylist: list[str] = field(default_factory=list)
    # Sensitive devices (cameras...) allowed one by one, without opening every sensitive device.
    sensitive_allowlist: list[str] = field(default_factory=list)
    log_level: str = "INFO"
    # Local catalogue corrections (<model>.json files), applied over the shipped catalogue.
    overrides_dir: Path | None = None
    # Camera LAN IPs (did -> IP) for PTZ and the speaker, when the cloud does not give one.
    camera_ips: dict[str, str] = field(default_factory=dict)
    # Only AAC (ADTS) files under this folder can be played on a camera speaker.
    sounds_dir: Path | None = None
    # Where camera clips and pictures are saved when a tool is asked to keep them.
    media_dir: Path | None = None

    @classmethod
    def from_env(cls) -> "Settings":
        state_dir = Path(os.environ.get("AQARA_STATE_DIR") or Path.home() / ".local/state/aqara-local-mcp")
        audit = os.environ.get("AQARA_AUDIT_LOG", "").strip()
        return cls(
            email=os.environ.get("AQARA_EMAIL", "").strip(),
            password=os.environ.get("AQARA_PASSWORD", ""),
            region=os.environ.get("AQARA_REGION", "US").strip().upper(),
            hubs=_parse_hubs(_list("AQARA_HUBS")),
            state_dir=state_dir,
            phone_id=os.environ.get("AQARA_PHONE_ID", "").strip(),
            allow_write=_bool("AQARA_ALLOW_WRITE"),
            allow_sensitive=_bool("AQARA_ALLOW_SENSITIVE"),
            write_allowlist=_list("AQARA_WRITE_ALLOWLIST"),
            write_denylist=_list("AQARA_WRITE_DENYLIST"),
            sensitive_allowlist=_list("AQARA_SENSITIVE_ALLOWLIST"),
            port_scan=_bool("AQARA_PORT_SCAN", True),
            http_host=os.environ.get("MCP_HTTP_HOST", "127.0.0.1").strip(),
            http_port=int(os.environ.get("MCP_HTTP_PORT", "8790")),
            http_token=os.environ.get("MCP_HTTP_TOKEN", "").strip(),
            allowed_ips=_list("MCP_ALLOWED_IPS"),
            allowed_hosts=_list("MCP_ALLOWED_HOSTS"),
            allowed_origins=_list("MCP_ALLOWED_ORIGINS"),
            audit_log=Path(audit) if audit else state_dir / "audit.log",
            log_level=os.environ.get("AQARA_LOG_LEVEL", "INFO").upper(),
            overrides_dir=Path(os.environ.get("AQARA_OVERRIDES_DIR", "").strip() or state_dir / "overrides"),
            camera_ips=_parse_camera_ips(_list("AQARA_CAMERA_IPS")),
            sounds_dir=Path(os.environ.get("AQARA_SOUNDS_DIR", "").strip() or state_dir / "sounds"),
            media_dir=Path(os.environ.get("AQARA_MEDIA_DIR", "").strip() or state_dir / "media"),
        )

    def check(self) -> list[str]:
        """Return a list of configuration problems (empty when usable)."""
        problems = []
        if not self.email or not self.password:
            problems.append("AQARA_EMAIL and AQARA_PASSWORD are required.")
        if not self.hubs:
            problems.append("AQARA_HUBS is required (e.g. lumi1.54ef44xxxxxx=192.168.1.20).")
        return problems


def _parse_camera_ips(items: list[str]) -> dict[str, str]:
    """``did=ip`` pairs; a malformed or non private IP is ignored."""
    out: dict[str, str] = {}
    for item in items:
        did, sep, ip = item.partition("=")
        if not sep:
            continue
        try:
            addr = ipaddress.ip_address(ip.strip())
        except ValueError:
            continue
        if addr.is_private:
            out[did.strip()] = str(addr)
    return out
