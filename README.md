# Aqara Local MCP

An [MCP](https://modelcontextprotocol.io) server that talks to Aqara hubs **over your local network** using the LANLink protocol, so an AI assistant (Claude Desktop, Claude Code, or any MCP client) can read your Aqara devices, follow live events and, if you allow it, send commands.

> **Based on [Aqara LANLink](https://github.com/absent42/Aqara-LANLink) by Dan Gibson ([absent42](https://github.com/absent42)).**
> The hard part, reverse engineering the LANLink protocol (encrypted tunnel, key exchange, message format, discovery) and building the device catalogue, is his work, published under the MIT license as a Home Assistant integration. This project takes that protocol code and catalogue out of Home Assistant and serves them as an MCP server. If you find this useful, go star the original project. [NOTICE.md](NOTICE.md) lists exactly what was copied and what was changed.

Not affiliated with or endorsed by Aqara. The protocol was reverse engineered: a hub firmware update may break it without warning.

## Contents

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Connecting an MCP client](#connecting-an-mcp-client)
- [Tools](#tools)
- [Security](#security)
- [Troubleshooting](#troubleshooting)
- [Limitations](#limitations)
- [Development](#development)
- [Credits and license](#credits-and-license)

## How it works

```
 MCP client (Claude...)
        |  stdio, or HTTP + bearer token
        v
 aqara-local-mcp  ----------------------------->  Aqara cloud
        |          login, device list,               (once at startup,
        |          initial values, push subscribe     then on demand)
        |
        |  LANLink: encrypted TCP session (ECDH + AES-128)
        v
 Aqara hub (M3...)  <---- Zigbee / Thread / Wi-Fi ---->  your devices
```

1. **Login.** The server logs in to your Aqara account once and caches the session token (file mode 600). LANLink needs this token for the hub to accept the session.
2. **Inventory.** It downloads your device list (names, rooms, models, parent hub) from the Aqara cloud.
3. **Local session.** It opens an encrypted LANLink session with each hub you configured. Hubs in a cluster (for example two M3) relay each other's devices.
4. **Initial values and push.** It reads the current values of every device through the same cloud call the Aqara app uses. That call also arms the hub's push subscription. The hub forgets subscriptions when a connection drops, so they are armed again on every reconnect.
5. **Live events.** From then on, every change (motion, door, power, temperature, a light turning on...) arrives **locally** as a push report from the hub and updates the in-memory state.
6. **Commands.** Writes are sent **locally** to the hub, which forwards them to the device. They are disabled unless you turn them on.

| Step | Where |
|---|---|
| Account login (then cached) | Aqara cloud |
| Device list (names, rooms, models) | Aqara cloud |
| Initial values and push subscription | Aqara cloud |
| Live events | **Local (LANLink)** |
| Commands | **Local (LANLink)** |

Why not read everything locally? On current M3 firmware, direct LANLink reads of Zigbee sub-devices time out. Push reports and writes work locally, so the cloud is only used to bootstrap.

**Finding the hub.** The LANLink port changes every time the hub reboots. The server finds it by mDNS (`_aqara-setup._tcp`). If the hub is on another VLAN and mDNS does not cross over, it scans the hub's TCP ports and keeps the one that accepts a LANLink handshake. The last known port is cached, so restarts are instant.

**Names.** Device values are addressed by numeric paths such as `2.132.32920`. The catalogue inherited from Aqara LANLink (about 380 models) turns them into readable names (`On off`, `Current power`), units, allowed values and whether they are writable.

## Requirements

- Python 3.11 or newer (Linux, macOS or Windows).
- An Aqara hub with **LAN control** enabled. Tested with two Hub M3 (firmware 4.5.90_0011). Other `lumi1.` hubs may work but are not tested.
- The Aqara account that owns the hub, and its region.
- Network access from the machine running the server to the hub (any TCP port; the hub uses a random high port).

### Enable LAN control on the hub

In the Aqara Home app: open the hub, then its settings, and turn on **LAN control** (on the M3 you may also see **Hub cluster** if you have several hubs). Give the hub a fixed IP address in your router.

## Installation

```bash
git clone https://github.com/marc3k18/app-aqara-local-mcp.git
cd app-aqara-local-mcp
python3 -m venv .venv
.venv/bin/pip install .
```

Create your configuration:

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env` (see [Configuration](#configuration)), then check that everything connects:

```bash
set -a; . ./.env; set +a
.venv/bin/aqara-local-mcp --check
```

`--check` logs in, connects to the hubs and prints a status like this:

```json
{
 "hubs": [
  {"name": "Hub M3", "host": "192.168.1.20", "port": 43280, "connected": true, "lan_topology": 11}
 ],
 "devices": 181,
 "cloud_only_devices": 44,
 "account_devices": 225,
 "seed": "running",
 "writes": "disabled (read-only)"
}
```

### Finding your hub's DID

The DID is `lumi1.` followed by the hub's MAC address in lowercase without separators, for example MAC `54:EF:44:12:34:56` gives `lumi1.54ef44123456`. The MAC is in your router or in the Aqara Home app (hub settings, network information). Once the server runs, `aqara_list_devices` with `only_lan=false` also shows every hub with its DID.

## Configuration

All settings are environment variables. [.env.example](.env.example) has every one with comments.

| Variable | Default | Purpose |
|---|---|---|
| `AQARA_EMAIL`, `AQARA_PASSWORD` | | Aqara account (required) |
| `AQARA_REGION` | `US` | `US`, `EU`, `CN`, `RU`, `KR`, `JP`, `AU`, `ME`, `HMT`, `AF`, `OTHER` |
| `AQARA_HUBS` | | Comma separated `did=ip[:port]` (required). The port is optional. |
| `AQARA_ALLOW_WRITE` | `false` | Allow commands |
| `AQARA_ALLOW_SENSITIVE` | `false` | Also allow locks, valves, hubs, cameras, garage doors, curtains |
| `AQARA_WRITE_ALLOWLIST` | | Only these DIDs can be written (empty: all) |
| `AQARA_WRITE_DENYLIST` | | These DIDs are never written, even if allowed elsewhere |
| `AQARA_SENSITIVE_ALLOWLIST` | | Sensitive devices (a camera, a lock...) allowed one by one, without `AQARA_ALLOW_SENSITIVE` |
| `AQARA_PORT_SCAN` | `true` | Scan the hub's ports when mDNS cannot find it |
| `AQARA_STATE_DIR` | `~/.local/state/aqara-local-mcp` | Session cache, known ports, audit log |
| `AQARA_AUDIT_LOG` | `<state dir>/audit.log` | One JSON line per write |
| `AQARA_OVERRIDES_DIR` | `<state dir>/overrides` | Local catalogue corrections, see [Local catalogue overrides](#local-catalogue-overrides) |
| `AQARA_CAMERA_IPS` | | Camera LAN IPs as `did=ip`, comma separated, for PTZ and the speaker. Without it the IP is taken from the camera RTSP URL trait (host only, never the credentials) |
| `AQARA_SOUNDS_DIR` | `<state dir>/sounds` | The only folder `aqara_camera_play_sound` reads from |
| `AQARA_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`... |
| `MCP_HTTP_HOST` / `MCP_HTTP_PORT` | `127.0.0.1` / `8790` | Listen address in HTTP mode |
| `MCP_HTTP_TOKEN` | | Bearer token, required in HTTP mode |
| `MCP_ALLOWED_IPS` | | Allowed client IPs or networks (empty: any) |
| `MCP_ALLOWED_HOSTS` / `MCP_ALLOWED_ORIGINS` | | Accepted `Host` and `Origin` headers |

Example:

```bash
AQARA_EMAIL=you@example.com
AQARA_PASSWORD=...
AQARA_REGION=US
AQARA_HUBS=lumi1.54ef44123456=192.168.1.20,lumi1.54ef44abcdef=192.168.1.21
```

### Local catalogue overrides

The device catalogue comes with the package and is replaced on every update. To rename, add or hide a trait or setting for one model, put a JSON file named after the model id in `AQARA_OVERRIDES_DIR`. It is applied over the shipped catalogue at startup. Example, `<state dir>/overrides/lumi.plug.maeu01.json`:

```json
{
  "traits": {
    "2.132.32920": {"name": "Relay"},
    "13.1.85": null
  },
  "settings": {
    "8.0.2096": {"name": "Locate", "platform": "button", "press_value": "1"}
  }
}
```

- A path set to `null` hides it. An object is merged over the shipped entry (or creates it). Allowed fields: `name`, `trait_code`, `function_code`, `data_type`, `unit`, `min_value`, `max_value`, `step`, `enum_values`, `writable`, `readable`, `on_value`, `off_value`, `resource_code`, `press_value`, `platform` (`"button"` only).
- A model that is not in the catalogue is added, so you can describe an unsupported device yourself.
- A file that is not valid is skipped as a whole and shown in `aqara_status` under `local_overrides.errors`. The server keeps running.
- Only JSON is read from this folder, never code. Restart the server after a change.

## Connecting an MCP client

### Claude Desktop (stdio)

Add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "aqara-local": {
      "command": "/path/to/app-aqara-local-mcp/.venv/bin/aqara-local-mcp",
      "env": {
        "AQARA_EMAIL": "you@example.com",
        "AQARA_PASSWORD": "...",
        "AQARA_REGION": "US",
        "AQARA_HUBS": "lumi1.54ef44123456=192.168.1.20"
      }
    }
  }
}
```

### Claude Code (stdio)

```bash
claude mcp add aqara-local \
  -e AQARA_EMAIL=you@example.com -e AQARA_PASSWORD=... \
  -e AQARA_REGION=US -e AQARA_HUBS=lumi1.54ef44123456=192.168.1.20 \
  -- /path/to/app-aqara-local-mcp/.venv/bin/aqara-local-mcp
```

### HTTP (server, gateway or several clients)

```bash
.venv/bin/aqara-local-mcp --generate-token     # put it in MCP_HTTP_TOKEN
.venv/bin/aqara-local-mcp --transport http
```

Clients connect to `http://<host>:<port>/mcp` with the header `Authorization: Bearer <token>`. To accept connections from other machines, set `MCP_HTTP_HOST` to the server's IP, restrict `MCP_ALLOWED_IPS`, and put a reverse proxy in front for TLS (Caddy, nginx, Cloudflare Access, an MCP gateway...). A hardened systemd unit is in [deploy/aqara-local-mcp.service](deploy/aqara-local-mcp.service).

In HTTP mode the server connects to the hubs at startup and keeps collecting events between requests. In stdio mode it does the same for as long as the client keeps it running.

## Tools

| Tool | What it does |
|---|---|
| `aqara_status` | Hubs (connected, LANLink port, seconds since last report, `push_confirmed`), startup progress, write mode, local overrides applied or rejected |
| `aqara_list_devices` | Devices with name, room, model, DID, online state, parent hub, `access` and `kind`. Filter by name or room. `only_lan=false` lists the whole account, including entries LANLink cannot reach (groups, Matter devices, IR remotes, virtual sensors): they show `access: "cloud only"` and are listed for reference only, never read or written. |
| `aqara_get_device` | One device's traits (live values) and settings (detection switches and sensitivity, intervals, LED, modes, volume, night vision...) with names, units, options, writable flag, source and age, plus its buttons. `search=` keeps matching entries only (e.g. `detection`). `refresh=true` reads fresh values. |
| `aqara_recent_events` | Latest changes pushed by the hubs, newest first, optionally for one device |
| `aqara_set_value` | Writes one value (by path, trait code such as `OnOff`, or name), or presses a button (no value needed). For a composite setting (camera schedule, indicator light window, detection region) give only the fields to change as JSON, e.g. `{"start": "22:00"}`. Refused unless writes are enabled. |
| `aqara_restart_device` | Restarts a camera, like "Restart device" in the Aqara app (`target="device"`), or only its Zigbee hub part (`target="zigbee"`). Nothing is sent without `confirm=true`. Needs writes enabled and the camera allowed as a sensitive device. |
| `aqara_light_effect` | Lists the scenes and effects the Aqara app offers for a light (T2 bulbs, LED strip...), or turns the light on with one. Static scenes go over the LAN; dynamic effects are run by the Aqara cloud, as in the app. Needs writes enabled to apply. |
| `aqara_camera_ptz` | Moves a pan/tilt camera (G3, E1...): nudges, timed moves, stop, zoom, saved presets. Commands go to the camera over the LAN (P2P); the Aqara cloud only hands out the session key and the presets list. Needs writes enabled and the camera allowed as a sensitive device. |
| `aqara_camera_play_sound` | Plays an AAC file (ADTS, AAC-LC, 16 kHz, mono) from `AQARA_SOUNDS_DIR` on a camera speaker, over the LAN. Nothing is converted, so no ffmpeg is needed. Needs writes enabled and the camera allowed as a sensitive device. |
| `aqara_refresh_inventory` | Reloads the device list from the account and reports LANLink and cloud-only counts |

Example prompts: *"Is anyone in the bathroom?"*, *"What changed in the last ten minutes?"*, *"How much power is the network rack plug drawing?"*, *"Turn off the kitchen ceiling light"* (needs writes enabled).

## Security

Secure by default. Details in [SECURITY.md](SECURITY.md).

- **stdio by default:** no network port at all.
- **HTTP is locked down:** a bearer token is mandatory (the server will not start without one), it listens on `127.0.0.1` by default, an IP allow list is available, and `Host` / `Origin` headers are checked against DNS rebinding.
- **Read-only by default:** `AQARA_ALLOW_WRITE=true` to allow commands.
- **Sensitive devices need a second switch:** locks, water valves, hubs, cameras, security stations, garage doors and curtains also require `AQARA_ALLOW_SENSITIVE=true`.
- **Optional allow and deny lists:** `AQARA_WRITE_ALLOWLIST` limits writes to specific DIDs, `AQARA_WRITE_DENYLIST` blocks some for good, `AQARA_SENSITIVE_ALLOWLIST` opens one sensitive device at a time.
- **Destructive commands stay read-only:** settings that format, reset, reboot, delete or upgrade are never writable, whatever the catalogue or a local override says.
- **Audit log:** every write is recorded (time, device, value, hub).
- **Secrets stay secret:** the password, the Aqara token and the HTTP token are masked in logs; state files are created with mode 600.

Tip: create a secondary Aqara account, share your home with it, and use that account here.

## Troubleshooting

| Symptom | What to check |
|---|---|
| `LANLink port not found` | LAN control enabled in the app? Right IP and DID? Can the server reach the hub (firewall between VLANs)? Leave `AQARA_PORT_SCAN=true` if the hub is on another VLAN. |
| `hub rejected checkin (bad user/token)` | Wrong account or region, or the hub belongs to another account. Delete `session.json` in the state dir to force a new login. |
| Login fails with `invalid sign` or region errors | Try another `AQARA_REGION` (the one shown in the Aqara app's account settings). |
| Values are old or `source: cloud` only | Push subscriptions are armed in the background at startup; check `aqara_status` (`seed`). Use `aqara_get_device` with `refresh=true`. |
| `push_confirmed: false` on a connected hub | No push report yet in this session. Reports are event driven, so a quiet house can be normal. The server arms the subscriptions again after 5 minutes of silence, then less and less often (at most hourly). |
| G350 camera stays asleep | `Scheduled sleep switch` (rid `14.125.85`) is the sleep schedule, not privacy: with the default all-day schedule, turning it off does not wake the camera. Use the `Toggle privacy mode` button instead (each press flips privacy). |
| A local override is ignored | Look at `local_overrides.errors` in `aqara_status`. |
| A device is missing | Matter devices, groups and third party devices are not LANLink devices and are not listed. Devices behind a hub you did not configure are listed but cannot be written. |
| Write refused | Read the message: writes disabled, sensitive device, not in the allow list, or read-only value. |

Run with `AQARA_LOG_LEVEL=DEBUG` to see every frame (secrets stay masked).

## Limitations

- Tested only with Hub M3. Other LANLink hubs are untested.
- Camera video and snapshots, live two-way audio, scenes and automations are not exposed. The speaker plays prepared AAC files only.
- PTZ on the E1 (`lumi.camera.acn006`) is not declared upstream: it is offered, not verified.
- Camera schedules, indicator light windows and detection regions known upstream are decoded (`fields` in `aqara_get_device`) and can be changed field by field. A detection region stays a bitmap: copy it from one camera to another, or back it up, rather than draw it by hand. Other JSON settings (privacy masks...) are shown raw.
- Some settings come from other open source integrations (`source_project` in `aqara_get_device`). Most are read-only here until tested on a real device.
- Values of devices missing from the catalogue are shown with their raw path (`show_unknown=true`), and are never writable by name.
- The cloud is still needed at startup (login, device list, initial values).

## Development

```bash
.venv/bin/pip install -e . pytest
.venv/bin/python -m pytest -q
```

The catalogue is generated from the Aqara LANLink models (`data.json`, plus the shipped `overrides.py`, read without running them):

```bash
python3 scripts/build_catalogue.py \
  <Aqara-LANLink>/custom_components/aqara_lanlink/device/models \
  src/aqara_local_mcp/data/catalogue.json <commit>
```

Project layout:

```
src/aqara_local_mcp/
  lanlink/        LANLink protocol, from Aqara LANLink (absent42)
  data/           catalogue.json, from Aqara LANLink device models
  catalogue.py    catalogue lookups and local overrides
  config.py       environment settings
  service.py      login, hub sessions, state, events, writes
  server.py       MCP tools and transports
  security.py     HTTP bearer token, IP allow list, log masking
tests/            offline tests
deploy/           systemd unit example
```

## Credits and license

- **Dan Gibson ([absent42](https://github.com/absent42))** for [Aqara LANLink](https://github.com/absent42/Aqara-LANLink): the LANLink protocol implementation and the device catalogue used here.
- MIT license, see [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md).
