# Notice: origin of the code

Aqara Local MCP is an **adapted copy** of [Aqara LANLink](https://github.com/absent42/Aqara-LANLink), the Home Assistant integration by **Dan Gibson (absent42)**, released under the MIT license.

Version used: commit `4f972bb1899e0bf0fd351e7ab3aceea7dc66b016` (integration 0.5.4).

## Copied from Aqara LANLink

| Here | Original | Changes |
|---|---|---|
| `src/aqara_local_mcp/lanlink/tunnel.py` | `custom_components/aqara_lanlink/hub/tunnel.py` | Origin header only |
| `src/aqara_local_mcp/lanlink/crypto.py` | `hub/crypto.py` | Origin header only |
| `src/aqara_local_mcp/lanlink/ecc.py` | `hub/ecc.py` | Origin header only |
| `src/aqara_local_mcp/lanlink/protocol.py` | `hub/protocol.py` | Origin header only |
| `src/aqara_local_mcp/lanlink/session.py` | `hub/session.py` | Origin header only |
| `src/aqara_local_mcp/lanlink/topology.py` | `hub/topology.py` | Origin header only |
| `src/aqara_local_mcp/lanlink/activation.py` | `hub/activation.py` | Origin header only |
| `src/aqara_local_mcp/lanlink/mdns.py` | `hub/mdns.py` | Origin header only (it already works without Home Assistant) |
| `src/aqara_local_mcp/lanlink/coordinator.py` | `hub/coordinator.py` | `HomeAssistantError` imported from `_compat.py` instead of Home Assistant |
| `src/aqara_local_mcp/lanlink/cloud_client.py` | `hub/cloud_client.py` | `Effect` and `LightDescriptor` imported from `_compat.py`; `Phone-Model` header renamed |
| `src/aqara_local_mcp/data/catalogue.json` | `device/models/*/data.json` and `device/models/*/overrides.py` | Merged into one file by `scripts/build_catalogue.py` (names, codes, units, values, writable flags, buttons). `overrides.py` is read with `ast`, never executed; `CAPABILITIES` (PTZ) is ignored; the `composites` block (schedules, regions, time windows) is kept as `"composite": "<codec>"` |
| `src/aqara_local_mcp/ptz/` | `ptz/` (cs2, framing, ioctl, session, commands, bootstrap, controller) | Origin header; `bootstrap.py` makes the X25519 key with `cryptography` instead of PyNaCl; `controller.py` raises `PtzError` instead of `HomeAssistantError` |
| `src/aqara_local_mcp/talk/` | `device/camera/const.py`, `protocol.py`, `talk.py` | Origin header only |
| `tests/upstream/` | `tests/ptz/`, `tests/device/camera/test_protocol*.py`, `test_talk*.py` | Imports renamed |
| `src/aqara_local_mcp/composites.py` | `device/composites/codecs.py` | No Home Assistant; times are `"HH:MM"` strings; merge and validation helpers added |

## New in this project

- `src/aqara_local_mcp/lanlink/_compat.py`: minimal stand-ins for the Home Assistant classes.
- `media.py`: camera event pictures and clips. No code is copied. The storage layout, the Alibaba OSS download and the file encryption were worked out on a real account; nxm/aqara-doorbell (MIT) documents the same encryption and the Tencent COS download used in other regions (`docs/PROTOCOL.md`, `COSEventMedia.swift`). The live picture reads the RTSP URL trait that Aqara LANLink documents (`device/camera/rtsp.py`).
- `ptz/video.py`: the live stream over the camera P2P plane (stream start, frame layout, frame key and partial ChaCha20 encryption). Written in Python from nxm/aqara-doorbell (MIT; `docs/PROTOCOL.md`, `P2PClient.swift`, `P2PCrypto.swift`, `Reassembler.swift`), itself ported from resonaura/aqara-g5pro-mqtt (MIT).
- `home.py`: automations, scenes, history, statistics, firmware, camera events, presence zones, locks and Matter exports through the Aqara app API. No code is copied; the endpoints and payloads were documented by home-assistant-plugins/aquara-local, noodlemctwoodle/Aqara-CloudLink, absent42/Aqara-Firmware-Query, kkrankall/aqara-fp2-sleep, sfortis/fp2-companion (FP2 zone writes), nxm/aqara-doorbell and charles-d-burton/lumicore.
- `energy.py`, `account.py`: the Energy page, account, messages, notification switches, network and firmware pages of the Aqara app. No code is copied. The addresses are strings of the Aqara Home app package and of the script of its Energy page (request names and field names only), each checked against a real account; `/app/dev/query/online` and `/ota/upgrade/firmware` are documented by [niceboygithub/python-aiot](https://github.com/niceboygithub/python-aiot).
- `views.py`, and the 0.7.0 tools in `home.py` (groups, Matter devices, IR remotes, run on demand, device pages): no code is copied. The addresses were read in niceboygithub/python-aiot (IR remotes, `app/view/config/query`) and checked on a real account; resource ids added with a `source` field come from niceboygithub/AqaraGateway (`core/utils.py`), bernard3378/AqaraBridge (`aiot_mapping.py`) and aqara/aqara-developer-docs; the feeder schedule layout in `composites.py` (`FeederPlan`) is the one documented by zigbee2mqtt (Koenkk/zigbee-herdsman-converters, `lumi.ts`).
- `data/app_api_paths.txt`: addresses of the Aqara app API, read as plain text in the Aqara Home 6.4.8 Android app. They are facts about a public service; no code of the app is included.
- `config.py`, `security.py`, `catalogue.py`, `service.py`, `server.py`: the MCP server, sessions with several hubs, port discovery by scanning when mDNS does not cross VLANs, in-memory state, write safeguards, HTTP protection, audit log.
- `scripts/build_catalogue.py`, `tests/`, documentation and deployment example.
- `data/overrides.json`: settings found by querying devices through the Aqara cloud, not taken from Aqara LANLink. Entries with a `source` field (added in 0.5.0) are resource ids published by other open source projects: [Darkdragon14/ha-aqara-devices](https://github.com/Darkdragon14/ha-aqara-devices), [AlexxIT/XiaomiGateway3](https://github.com/AlexxIT/XiaomiGateway3) and the Aqara app log strings collected in [sdavides/AqaraPOST-Homeassistant](https://github.com/sdavides/AqaraPOST-Homeassistant). Only the numbers and names are used, no code.
- `aqara_light_effect` (`service.py`, `server.py`): the effect list and the dynamic effects use the cloud calls already in `cloud_client.py`, as `light.py` does upstream.
- Ideas ported from Aqara LANLink 0.5.4 and written again for this server: the silence re-arm with backoff (`service.py`, from `__init__.py` and `push_health.py`) and the local override folder (`catalogue.py`, from `device/user_overrides.py`), here with JSON files instead of Python.

The rest of the original integration (Home Assistant entities, camera streams, two-way audio, PTZ, config flow, repairs) is not included.

## Original license

```
MIT License

Copyright (c) 2026 Dan Gibson

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

Aqara is a trademark of Lumi United Technology. This project is not affiliated with or endorsed by Aqara.
