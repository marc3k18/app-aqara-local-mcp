# Changelog

## 0.7.0 (unreleased)

Camera pictures and clips, in the new `media.py`.

### Added

- `aqara_camera_event_image`: the picture of a recorded event, returned as an image. The file is fetched from the cloud storage with the temporary credentials of the event list (Alibaba OSS, signed request) and decrypted here: AES-128-CBC, the key is the event's `key`, the IV is a constant of the app, PKCS7 padding. Checked on a real account (US region, G5 Pro). Other regions keep the files in Tencent COS: that download follows nxm/aqara-doorbell and is not checked here. Events stored in segments are refused.
- `aqara_camera_event_clip`: the clip of an event (MP4, H.264 and AAC), decrypted and saved in `AQARA_MEDIA_DIR`, with a few pictures spread over the clip when the `video` extra is installed.
- `aqara_camera_snapshot`: a live picture over the LAN. By RTSP for a camera with an RTSP server (URL read from the `CameraRTSPURL` trait). Otherwise by the camera's own P2P live stream, on the session PTZ already uses (`ptz/video.py`): stream start, one key frame, ChaCha20 frame key from the X25519 exchange, written from the protocol notes and Swift client of nxm/aqara-doorbell. Seen working on an E1 (2304x1296) and a G4 doorbell (1920x1080); a G3 that is switched off gives the clear "camera is asleep" answer.
- `aqara_camera_recordings`: the index of the recordings on the camera's SD card, read over the P2P plane (answer `0x101D` to the stream start on channel 3: start time, length and kind of each recording). Not documented by any other project; read on a G3 (53,000 entries, 203 days).
- `aqara_camera_ai` (read-only): AI search and summary switches per camera, known faces (names only), AI search tags; for one camera, the AI detections the app offers with the resource that switches each, and the cruise paths of a camera that pans. Addresses taken from the app (`/devex/camera/video/position/devices`, `/app/face/info`, `/devex/camera/video/intelligent/tags`, `/devex/camera/video/cloud/type`, `/devex/camera/ptz/cruise/list`). Cruises are only read for a camera that pans, because the cloud creates default entries on a first read.
- Live picture over P2P: an empty session answer (E1) is accepted, and when the stream opens on the small picture the full-size one is asked for (`0x100E`), with the small one kept as a fallback.
- The P2P session answers the camera's `f1 42` with `f1 43`: a G3 never completed the handshake otherwise (this also concerns PTZ).
- `aqara_camera_events` also gives the length of each clip and the AI summary of the event.
- `AQARA_MEDIA_DIR` setting, and the optional `video` extra (PyAV, which bundles its ffmpeg libraries).

### Added: names from Aqara's data model specification

- Trait paths that the LANLink catalogue does not know are now named from Aqara's public data model specification (aqara/aqara-developer-docs, `aqara-data-model-tags.mdx`, 1,264 traits, 267 with their enum labels). The last number of a path is the trait ID, so this works for any model, including models LANLink does not list. On a real home (two M3 hubs, 181 devices), 106 of the 115 paths that had no name before now have one: a G5 Pro family camera (`lumi.models.4447_12321`, about 70 values such as night vision, HDR, lens obstruction, timelapse, stay detection), Zigbee diagnostics on most end devices (chip temperature, LQI, reboot count, firmware revision, messages per hour) and the dynamic colour sequence state of T1 and T2 lights. These entries are marked `official: true` and are read-only until a write is tried on a real device.
- The table includes the 14 traits Aqara added on 28 and 30 December 2026: radar wakeup, motion alarm (enable and event), stay detection (enable and event), smart wake, wake distance auto adjust, Do Not Disturb minimum interval, screen shape and resolution, detection distance range, device base type, automatic motor strength and UWB approach direction (locks), automatic travel calibration (curtains). Of these, only the stay detection event was reported over the LAN by the devices of the home above.
- `scripts/build_official_traits.py` rebuilds `data/official_traits.json` from a checkout of aqara-developer-docs.

### Security

- Values that are secrets are never shown, whatever the catalogue says: Zigbee coordinator network key, image encryption key, MagicPair key chain, camera RTSP URL (it carries the stream credentials), passwords and the Wi-Fi hotspot password setting. `aqara_get_device` (also with `show_unknown`), `aqara_recent_events` and `aqara_device_history` show `(hidden)`. Before this change, `show_unknown=true` printed the raw value of those paths on cameras and hubs.

### Added: Energy page, account, firmware, messages (`energy.py`, `account.py`)

The addresses are the ones the Aqara app itself uses: the list was read from the app package (715 addresses) and from the script of its Energy page, then each read was checked on a real account (US region). Guessing addresses does not work: the cloud answers the same error to every unknown path.

- `aqara_energy`: the Energy page (Entire-Home Energy Consumption), by view: month overview, trend per day or month with the cost, per room, per kind of device, per device with the change since another day or month, hour by hour, energy saved (trend, rooms, devices, automations), Power Settings, Main & Bound Devices, settings.
- `aqara_energy_price`, `aqara_set_energy_price`: Electricity Price Management. The write sends what the page sends (`type`, `currency`, `config`).
- `aqara_set_energy_settings`: reminder limits, management switches, dynamic price, power per switch channel, main and bound devices, devices counted or not.
- `aqara_firmware_auto_update`: every update waiting on the account, and the automatic update switch and window (read and change).
- `aqara_upgrade_firmware`: starts the update offered for one device (address and body from niceboygithub/python-aiot).
- `aqara_home_overview`, `aqara_account`, `aqara_messages`, `aqara_notification_settings`, `aqara_device_network`, `aqara_offline_reason`, `aqara_thread_network`, `aqara_weather`, `aqara_model_info`.

Writes: each request was sent once to a real account with the value just read (price, reminder limits, management switches, bound devices of one main device, automatic update, one notification switch); the cloud accepted them and the value read back was unchanged. A real change of value was not tried. The dynamic price switch was refused (302) on an account whose location has no dynamic price. Not sent at all: power per switch channel, devices counted, starting a firmware update (none was on offer). All writes need `confirm=true` and writes enabled, are logged in the audit log, and read the value back when they can.

Members' accounts are masked, the account tool returns nothing that identifies the owner (no e-mail, no sign-in ids, no push tokens), and the Thread credentials (operational dataset) are never returned.

Not found: the list behind "which devices are counted" (`/app/energy/device-stat-configs` wants a parameter the page does not show), the body of `/ota/upgrade/cancel`, and the write of the energy saving preferences.

### Security

- The storage credentials, the event key and the RTSP credentials never leave `media.py`: not returned, not logged, not written to disk. Downloads only go to `<bucket>.oss-<region>.aliyuncs.com` or `<bucket>.cos.<region>.myqcloud.com` over HTTPS, and storage errors are reduced to their HTTP status.

The account entries LANLink cannot reach (light, switch and curtain groups, Matter devices of other
brands, IR remotes, speakers), running things on demand, and the settings of the app's device pages.
Found by reading aqara/aqara-developer-docs, niceboygithub/python-aiot, niceboygithub/AqaraGateway and
bernard3378/AqaraBridge, then checked on a real account (US region, two Hub M3).

### Added: groups, Matter devices, IR remotes, run on demand

- `aqara_cloud_device`: current values, actions (with parameters and ranges) and triggers of an entry
  that is not on the LAN; for an IR remote, its keys.
- `aqara_run_action`: runs one action of the app catalogue now, on any entry of the account, without
  storing a scene (`POST /ifttt/scene/try`). Checked on a light group. It is the way to drive a Matter
  device of another brand, whose actions have no resource id (not tried on one yet).
- `aqara_run_automation`: runs the actions of an automation now. Its triggers and conditions are not
  evaluated. Same call as above; not tried on a real automation yet.
- `aqara_set_cloud_value`: writes one resource of a group through the cloud (`POST /res/write`).
  Checked on a light group: `4.1.85` on/off, `1.1.85` brightness, `1.4.85` color temperature.
- `aqara_ir_remote`, `aqara_ir_press`: lists the IR remotes and their keys, and sends a key
  (`/irdevice/controller/*`). Checked on a TV remote. Air conditioner remotes take a state such as
  `P1_M0_T26_S0`; that form is not tried.
- `aqara_device_page`: the rows of the app's control and settings pages of a device (title, resource
  id, options, range, current value), from `GET /app/view/config/query`. Some models have no such
  layout because the app shows them with a separate module (locks, Panel Hub W200, Hub M3, T2 bulbs,
  FP300, W100, dimmer H2, P100): they are reported in `pages_without_layout`.
- 255 catalogue entries for 47 models (`data/overrides.json`, 1023 in all). 132 come from the app's
  device pages (`views.py`, `scripts/build_view_options.py`): feeder child lock, indicator, portion
  size and feeding plan, camera notifications, cloud recording and do not disturb, hub do not disturb
  and offline notification, curtain driver E1 manual pull and locking, remote H1 mode, cube mode,
  module T1 switch type, speaker shuffle and crossfade, detection interval of motion and light
  sensors. 123 come from niceboygithub/AqaraGateway and bernard3378/AqaraBridge (`source` field); the
  ones on hubs and cameras are read-only. Pairing and reset resources are left out on purpose.
- Feeder schedule (`8.0.2248`) is a composite setting: `{"plan": [{"days": "everyday", "time":
  "09:00", "portions": 1}, ...]}` replaces the schedule. Layout from zigbee2mqtt; decoding checked on a
  real feeder, writing not tried.
- `aqara_run_action` finds the home of a device from the cloud or from its room when the account has
  several homes.
- Safeguards are the same as for scenes: writes must be enabled, and an action or a key aimed at a
  protected device (deny list, allow list, sensitive devices such as curtain groups) is refused.

### Added after a check against the official Aqara API

The functions of the official Open API (aqara/aiot-open-api), of the developer documentation and of
the official MCP server were listed and compared. The app addresses come from the Aqara Home 6.4.8
Android app (`data/app_api_paths.txt`, about 600 addresses, sign-in and account ones left out).

- `aqara_run_log`, `aqara_run_detail`: execution log of automations and scenes (time, success, what
  triggered it, hub or cloud), and the result of each action of one run. Read on a real account.
- `aqara_rooms`, `aqara_save_room`, `aqara_delete_room`: list, create, rename and delete rooms.
  Checked on a real account with a test room (created, renamed, deleted).
- `aqara_ir_catalog`: kinds of IR remotes and their brands. `aqara_ir_manage`: rename (checked on a
  real remote) or delete (not tried) an IR remote. `aqara_ir_learn`: make a hub learn a key (not tried).
- `aqara_pairing`: open or close the Zigbee pairing window of a hub (not tried).
- `aqara_timers`: countdown timers of a device or a group (read).
- `aqara_app_read`: 60 pages of the app that answer on a real account, read by name (alarm log,
  alert rules, geofence, dashboards, home counts and services, shared devices, endpoint labels,
  groups, child devices, Matter details, camera presets and cruises, face and car limits...). They
  come from a read sweep of the 271 read addresses of the app's list.
- `aqara_app_api_paths`, `aqara_app_api`: the list of the app's addresses, and a call to any of them
  for what no named tool covers (hub ringtones, PTZ cruises, lock users, automation groups, copies...).
  GET is a read; POST needs writes enabled and `confirm=true`, is refused for a protected device named
  in the body, and goes to the audit log. Sign-in, account, credential, removal and transfer addresses
  are always refused; credentials in answers are masked. The parameters of most addresses are not
  documented: the tool explains how to read the error codes.

### Not found

- Renaming a device that is not an IR remote: no address found (`/res/write` refuses it).
- Sonos speakers linked to the account offer no action and no trigger. Group members, renaming, rooms
  and the automation run log have no working address.

## 0.6.0 (unreleased)

Account-level features of the Aqara app API, found by reading the other open source Aqara projects (home-assistant-plugins/aquara-local, noodlemctwoodle/Aqara-CloudLink, absent42/Aqara-Firmware-Query, kkrankall/aqara-fp2-sleep, nxm/aqara-doorbell, charles-d-burton/lumicore) and checked on a real account (US region, two Hub M3). All of it is in the new `home.py`.

### Added

- Automations: `aqara_list_automations`, `aqara_get_automation`, `aqara_save_automation` (create or change), `aqara_enable_automation`, `aqara_delete_automation`. Saving keeps the on/off state, which the cloud otherwise resets to on.
- Scenes: `aqara_list_scenes`, `aqara_get_scene`, `aqara_save_scene`, `aqara_run_scene`, `aqara_delete_scene`.
- `aqara_automation_catalog`: triggers, conditions and actions each device offers, with ids, parameters and resource ids.
- `aqara_list_homes`: homes and rooms.
- `aqara_device_history`: the cloud log of a resource (value, time, trigger source), paged up to 1000 entries.
- `aqara_device_statistics`: current values and day, week or month totals of the app's device page.
- `aqara_firmware_updates`: updates offered by the cloud (read-only).
- `aqara_hub_diagnostics`: hub state, firmware, offline children, weak Zigbee links, LANLink session, Matter controllers.
- `aqara_zigbee_map`: next hop (`1.205.20100`) and link quality (`1.205.33107`) of every child, from the LAN reports.
- `aqara_camera_events`, `aqara_presence_zones` (FP2), `aqara_lock_info`, `aqara_matter_exports`: read-only.
- 232 catalogue entries taken from the Aqara app's own list of triggers and actions, for 46 models
  (`scripts/build_app_options.py`): feeder portions, lock Away and Do Not Disturb modes, alarm and
  ringtone playback on hubs and cameras, G5 Pro spotlight brightness, thermostat fan mode and presets,
  speaker controls, and the event resources of every sensor. Triggers are read-only; actions are
  writable under the usual safeguards, and the value to write is not tested for all of them.
- `aqara_save_presence_zone`, `aqara_delete_presence_zone`: edit the zones of a Presence Sensor FP2
  (addresses from sfortis/fp2-companion, MIT). Not tried on a real sensor yet.
- `aqara_security`: lists the guard modes of the alarm system and their state (checked on a real
  account), arms or disarms one with `confirm=true` (write not tried yet).
- `aqara_security_settings`: reads the Security pages of the app (`/app/security/*`, found by a
  read-only sweep and checked on a real account): entry and exit delays, trigger sensors and sounding
  devices of each guard mode, siren, alarm lighting, camera privacy and recording, SOS and duress
  settings, notifications (numbers and addresses masked) and automatic arming. The guard modes
  are now listed from `/app/security/list/query`.
  It also reads the hazard response devices, the cameras used by the alarm and, for one mode, every
  sensor it can watch with the events switched on and its custom triggers (addresses taken from the
  app's own list).
- `aqara_set_security_settings`: changes the alarm notifications or the camera privacy and recording
  rules (read, replace the given values, write the page back; `confirm=true`). The write format was
  checked on a real account by writing back the values already in place; a real change is not tried.
  It also changes the SOS, duress and fall settings (same check).
- `aqara_set_hazard_response`: switches a device of the hazard response on or off (format checked by
  sending the value already in place).
- Not writable yet: siren (`/app/security/alarm/config`), automatic arming
  (`/app/security/enable/config/set`) and alarm lighting; the bodies tried were refused.
- Camera privacy masks (`14.127.85` on Doorbell G4, G5 Pro and G100) are a composite setting:
  `{"masks": [[x, y, width, height], ...]}` replaces the rectangles.
- Safeguards: every account write needs `AQARA_ALLOW_WRITE=true`; deletions need `confirm=true`; an action on a device a direct write would refuse (deny list, allow list, sensitive devices) is refused when saving an automation or a scene and when running a scene. Every account write goes to the audit log.

### Not added

- Running an automation on demand: no call found in the app API. Put the actions in a scene and run it.
- Hub logs: the hub exposes none; the cloud log per resource is `aqara_device_history`.
- Writes for presence zones, lock users, Matter signals, device names and rooms, pairing mode, firmware installation, IR remotes: not exposed until each is tested on a real device.

## 0.5.0 (unreleased)

Options found by comparing this server with the other open source Aqara integrations (Aqara LANLink, Darkdragon14/ha-aqara-devices, XiaomiGateway3, zigbee2mqtt, AqaraPOST and more).

### Added

- Composite settings from Aqara LANLink (82 entries on 9 camera models): motion and person detection schedules, sleep and spotlight schedules, indicator light off window, detection regions, PTZ presets. On this house: G5 Pro PoE (`lumi.camera.acn010`, motion area and period) and G100 (`lumi.camera.agl005`, 8 entries). `aqara_get_device` shows `composite`, the decoded `fields` and `field_help`; `aqara_set_value` takes a JSON object with only the fields to change and keeps the others. When the current value is unknown, every field must be given. Codecs ported from upstream `device/composites/codecs.py`.
- `aqara_light_effect`: lists and applies the scenes and effects of a light, as upstream `light.py` does (static scenes over the LAN, dynamic effects through the cloud `sequence/run`). All write safeguards apply.
- Catalogue: 48 settings published by other projects, each with a `source` (shown as `source_project`):
  - G3 (`lumi.camera.gwpgl1`): alarm bell ringing `14.1.111` and cruise `14.121.85` (writable, camera safeguards apply), last gesture, human, pet and abnormal sound events (read-only).
  - G4 doorbell (`lumi.camera.agl002`): image flip `14.68.85` (writable), doorbell ring, face, stranger, tamper and temperature alarm events, battery (read-only).
  - M3 (`lumi.gateway.agl004`): alarm status `14.1.111` (read-only).
  - Smoke detector (`lumi.sensor_smoke.acn03`): smoke alarm, device fault, smoke density, low battery, link quality, battery voltage (read-only).
  - FP2 (`lumi.motion.agl001`): reverse coordinates, AI person detection, on bed. FP300: battery level.
  - Zigbee sensors and remotes (door and window, motion, water leak, vibration, mini switch, Opple): battery level, battery voltage, chip temperature (read-only).
- Local overrides accept `composite` (one of the codec names).
- `aqara_camera_ptz`: local PTZ for pan/tilt cameras (G3 and the other models LANLink declares, plus the E1, unverified), ported from upstream `ptz/` (CS2/PPPP P2P on the LAN; the cloud only gives the session key, the signature and the presets). Nudges, timed moves (10 s at most), stop, zoom, presets.
- `aqara_camera_play_sound`: plays an AAC (ADTS) file on a camera speaker with the upstream LAN talk protocol (`device/camera/talk.py`). Files must sit in `AQARA_SOUNDS_DIR`; nothing is transcoded, so ffmpeg is not needed.
- `AQARA_CAMERA_IPS` and `AQARA_SOUNDS_DIR` settings. The camera IP otherwise comes from its RTSP URL trait; only the host is kept.
- Upstream PTZ and talk tests (`tests/upstream/`); tests now use pytest-asyncio.

### Changed

- G100 `14.21.85` is the upstream **Turn off indicator light period** (packed time window), no longer the guessed "Night light configuration".

## 0.4.0 (2026-12-12)

### Added

- `aqara_restart_device`: restarts an Aqara camera, the same command as "Restart device" in the Aqara app. It writes resource `8.0.2108` over the LAN: `0` restarts the whole camera, `1` (`target="zigbee"`) only its Zigbee hub part. The resource and values come from Darkdragon14/ha-aqara-devices (G2H Pro, G4, G410). Cameras only (`lumi.camera.*`); nothing is sent without `confirm=true`; all write safeguards apply (writes enabled, deny and allow lists, sensitive devices). Restarting loses no data, so it is a dedicated tool rather than a catalogue setting: the guard that keeps reboot settings read-only stays as it is.

## 0.3.0 (2026-12-12)

Brings in Aqara LANLink 0.5.4 (absent42, commit `4f972bb`). Only the parts that apply to an MCP server are taken; see "Not taken" below.

### Added

- Catalogue: G350 (`lumi.camera.agl010`) **Toggle privacy mode** button (rid `14.62.85`). Each press switches privacy mode on or off; the camera reports no reliable state, so it is a button, not a switch. Cameras are sensitive devices: writes also need `AQARA_ALLOW_SENSITIVE=true`.
- Catalogue: provisional G510 camera (`lumi.camera.agl017`).
- Catalogue: the shipped `overrides.py` of each model are now applied when the catalogue is built (read with `ast`, never executed). This adds the other upstream buttons (bed stop, toilet flush, valve calibration, find device...) and drops the traits upstream hides.
- Buttons: `aqara_get_device` marks them with `"button": true` and lists them even when the device never reports them; `aqara_set_value` presses a button without a value.
- Local catalogue overrides: `<model>.json` files in `AQARA_OVERRIDES_DIR` (default `<state dir>/overrides`) rename, add or hide traits and settings, and survive updates. A bad file is skipped and reported in `aqara_status` (`local_overrides`); it never stops the server. JSON only: no code is loaded from the folder.
- `aqara_status`: `push_confirmed` per hub, true once the current session has delivered a push report (keepalives only prove the session).
- Silence re-arm: a connected hub that sends no report for 5 minutes gets its push subscriptions armed again, then after 10, 20, 40 minutes and at most every hour while it stays quiet; any report resets the wait. Silence is not treated as a fault.
- Settings: rid-keyed settings (detection switches and sensitivity, intervals, LED, modes, volume, night vision, recording and notifications...) are read from the cloud and listed by `aqara_get_device` with `kind: "setting"`, and written like traits. They get no push report: `refresh=true` reads them again, and a write keeps the written value. Enum options are shown, switches accept on/off, and `search=` filters the list.
- `data/overrides.json`: about 500 settings found by querying real devices, added to the catalogue (`name_guessed: true` when the name comes from another model with the same resource id), plus two new models.
- Destructive one-shot commands (format the SD card, factory reset, reboot, upgrade...) are never writable.
- `AQARA_WRITE_DENYLIST` (never write these DIDs) and `AQARA_SENSITIVE_ALLOWLIST` (allow one sensitive device without opening all of them).
- Tests for all of the above; CI also runs on Python 3.14.

### Changed

- Startup reads traits and settings; reconnect and silence re-arms read traits only.

- Catalogue: rid `14.125.85` is named **Scheduled sleep switch** on the G100, G350 and G400 (it was "Privacy mode" or "Timed sleep switch"). It turns the sleep schedule on or off; with the default all-day schedule, turning it on puts the camera to sleep and turning it off does not wake it.
- `lanlink/coordinator.py` updated to the 0.5.4 version (`has_received_report`). The other protocol files did not change upstream.

### Not taken (Home Assistant only)

Repairs and diagnostics (including the device id redaction in exported repair issues: this server exports no diagnostics), event entities and HA button event types, `via_device_id`, config flow, go2rtc, two-way audio and camera streams, manifest categories, the `overrides.py` manifest and rescue (this project never asks you to edit installed files), the `export_overlay` and `scan_device` services.

## 0.2.0 (2026-12-05)

- `aqara_list_devices` with `only_lan=false` now lists the whole Aqara account. Entries that LANLink cannot reach (groups, Matter devices, IR remotes, virtual sensors, speakers) were dropped before; they are now kept apart and shown with `access: "cloud only"` and a `kind`. They are listed only, never read or written.
- Every row has `access` (`lan` or `cloud only`) and `kind`.
- `aqara_status` adds `cloud_only_devices` and `account_devices`.
- `aqara_refresh_inventory` reports the LANLink and cloud-only counts.

## 0.1.0 (2026-12-05)

First release.

- LANLink protocol and device catalogue taken from Aqara LANLink (absent42, commit `7ddd531`) and decoupled from Home Assistant.
- MCP server with 6 tools: `aqara_status`, `aqara_list_devices`, `aqara_get_device`, `aqara_recent_events`, `aqara_set_value`, `aqara_refresh_inventory`.
- Sessions with several hubs, automatic reconnect, push subscriptions armed again on every reconnect.
- LANLink port discovery by mDNS or by port scan (hubs on another VLAN), with a port cache.
- Security: stdio by default; HTTP with mandatory bearer token, IP allow list, Host and Origin checks; read-only by default; second switch for sensitive devices; write allow list; audit log; secrets masked in logs.
- Tested with two Hub M3 (firmware 4.5.90_0011).
