# Unified kiosk logging structure

Dec 16, 2026 · @Bryce

Every kiosk should send one versioned log envelope through rrkiosk-client, with a shared event catalog (BOOT, SETTINGS\_CHANGED, STATUS\_OK and so on) owned by the client and device-specific events added under fixed categories. Today’s 11-field line already gives a common transport, but the event names, levels and `details` text are left to each firmware.

## Coverage

| Repository | Role | Logging today |
| --- | --- | --- |
| [rrkiosk-client](https://github.com/BryceL95/rrkiosk-client) (v1.1.0) | Shared REST client, owns `log_event()` and the upload queue | Defines the 11-field line; logs nothing itself |
| [pi-kiosk-presenter](https://github.com/BryceL95/pi-kiosk-presenter) | Presenter firmware, reference adopter | On rrkiosk-client: 11 codes, change-only status |
| [pi-kiosk-checkin](https://github.com/BryceL95/pi-kiosk-checkin) (v2.0.1) | Chip return, sponsor and chip-check kiosk | On rrkiosk-client: 30 codes, change-only status (copy of Presenter’s), mixed `details` |
| [pi-kiosk-transponder](https://github.com/BryceL95/pi-kiosk-transponder) | Transponder dispensing kiosk | On rrkiosk-client: 18 codes plus 5 rejection reasons, JSON `details` |
| [pi-kiosk-dualslalom](https://github.com/BryceL95/pi-kiosk-dualslalom) | Dual slalom gate controller | Not on rrkiosk-client: Python `logging` to the console only, about 180 lines, no server records |
| [pi-kiosk-relay](https://github.com/BryceL95/pi-kiosk-relay) | Serial-to-server passing relay (no screen) | Not on rrkiosk-client: `print()` only, no server records |

Presenter, Check-in and Transponder send log records today. DualSlalom and Relay have nothing for the server to collect until they adopt rrkiosk-client, so their catalog entries below are proposals built from what they already print.

## Current format and pipeline

All firmwares that adopt rrkiosk-client call `log_event(log_type, log_code, details, transponder_id, qr_id, uid)` from `rrkiosk/log.py`. It builds one `;`-separated line with 11 fixed fields:

```
{utc_now};{device_id};{user_id};{session_id};{device_type};{log_type};{log_code};{transponder_id};{qr_id};{uid};{details}
```

| # | Field | Source today | Notes |
| --- | --- | --- | --- |
| 1 | `utc_now` | `datetime.now(timezone.utc).isoformat()` | Microseconds and `+00:00`, e.g. `2026-12-16T17:49:21.123456+00:00` |
| 2 | `device_id` | `api.DEVICE_ID` | Letters, digits, `-`, max 32 |
| 3 | `user_id` | Hard-coded `"0"` | Legacy customer ID; the server now gets the account from the token |
| 4 | `session_id` | `uuid4()` per process start | Links every line to its BOOT |
| 5 | `device_type` | `api.DEVICE_TYPE` | One of `transponder`, `presenter`, `checkin`, `relay`, `dualslalom` |
| 6 | `log_type` | Caller | Used as a level: only `INFO` and `WARN` appear |
| 7 | `log_code` | Caller | Free text, upper snake case by convention |
| 8 | `transponder_id` | Caller | Empty for Presenter |
| 9 | `qr_id` | Caller | Empty in every call found so far |
| 10 | `uid` | Caller | Empty for Presenter |
| 11 | `details` | Caller | Free text; `;` and line breaks replaced |

Each line is written to `{log_dir}/{log_type}.txt` and to `{log_dir}/queue.txt`. The `LogSender` thread sends the queue with `POST /kiosk/api/v1/logs` as `text/plain`, up to 100 lines per request with an `Idempotency-Key`, only while the device holds a token. The queue keeps the newest 50,000 lines and drops the oldest silently.

## Inventory of log records

53 distinct codes are in use across Presenter, Check-in and Transponder. Only six appear on more than one device, and Transponder names its start-up record SESSION\_START where the others use BOOT.

### Presenter (pi-kiosk-presenter, presenter.py)

| Level | Code | Trigger | `details` today |
| --- | --- | --- | --- |
| INFO | `BOOT` | Process start, after `api.configure()` | `fw=… hw=… ip=… paired=True rrkiosk-client=1.1.0` |
| INFO | `STATUS_OK` | First status check, and when every problem has cleared | `operational, no errors (cleared: CODE,CODE)` |
| INFO | `STATUS_CLEARED` | One problem cleared while others remain | The cleared code |
| WARN | `DISPLAY_MISSING` | Fewer screens than the settings expect | `expected=2 connected=HDMI-1` |
| WARN | `DISPLAY_CONFIG_FAILED` | xrandr error or invalid DisplayMode | `invalid DisplayMode=…` or `xrandr failed: …` |
| WARN | `URL_FAILED` | A screen’s page failed to load | `screen=1 url=… error=TimeoutException` |
| WARN | `BROWSER_FAILED` | Screen 2 browser could not open | `screen=2 error=…` |
| INFO | `URL_LOADED` | A screen’s page loaded | `screen=1 url=…` |
| INFO | `SETTINGS_CHANGED` | New settings differ from the current ones | `source=heartbeat` |
| INFO | `PAIRED` | Device paired on screen or by `rrkiosk pair` | `account=…` or `account=(rrkiosk pair)` |
| WARN | `TOKEN_REVOKED` | 401 or 403 `device_mismatch` on heartbeat | `device_mismatch` or the error code |

The four WARN codes plus `STATUS_OK` and `STATUS_CLEARED` come from Presenter’s `DeviceStatus` class, which logs a problem once when it starts and once when it clears.

### Check-in (pi-kiosk-checkin)

The codes match the list in `docs/api-requirements-checkin.md`, plus `SERVER_UNREACHABLE`. Problems go through `kiosk/status.py`, a copy of Presenter’s `DeviceStatus`, so they are logged once at start and once on clear.

| Level | Code | Where | `details` today |
| --- | --- | --- | --- |
| INFO | `BOOT` | checkin.py `BootReporter`, written when the USB box answers or after 30 s | key=value: `fw`, `hw`, `ip`, `paired`, `rrkiosk-client`, `branch`, `usb_box`, `usb_type`, `usb_port`, `power_loss_shutdown`, `loop_power`, `mode`, `background`, `logo` |
| INFO / WARN | `USB_BOX_CONNECTED`, `USB_BOX_CHANGED` | `BootReporter`, later box reconnects | Same keys as BOOT, plus `old` |
| INFO | `USB_BOX_CONFIG` | Box settings applied | Per-setting results |
| WARN (status) | `USB_BOX_MISSING`, `USB_BOX_CONFIG_FAILED`, `USB_BOX_POWERLOSS_FAILED` | Serial box callbacks | Reason, failed settings, box reply |
| INFO | `PAIRED` | kiosk/pairing.py | `account=…` |
| WARN | `TOKEN_REVOKED` | kiosk/heartbeat.py | `device_mismatch` or the error code |
| INFO | `SETTINGS_CHANGED` | kiosk/heartbeat.py | `source=… keys=A,B,C` (already lists changed keys) |
| WARN (status) | `SETTINGS_INVALID`, `SERVER_UNREACHABLE` | kiosk/heartbeat.py | Invalid settings; HTTP status and code |
| INFO / WARN | `CHECKIN_RETURNED`, `CHECKIN_NOT_ASSIGNED`, `CHECKIN_FILE_FULL`, `CHECKIN_UPDATE_FAILED` | kiosk/modes.py, mode 0 | JSON, PascalCase: `CompDayKey`, `Bib`, `Name`, `Location`, `EventID`, `File`, `Signature`, `Count`, `Reason` |
| INFO | `SPONSOR_VISIT`, `SPONSOR_NOT_ASSIGNED` | kiosk/modes.py, mode 1 | Same JSON plus `Sponsor` |
| INFO | `BULK_LOGGED` | kiosk/modes.py, mode 3 | Same JSON |
| INFO | `CHIP_CHECK_OK`, `CHIP_CHECK_NOT_ASSIGNED` | kiosk/modes.py, mode 4 | Same JSON |
| INFO | `CHIPFILE_CLOSED`, `SIGNATURE_SAVED` | checkin.py | `file=… count=…`; `key=…` |
| WARN (status) | `CHIPFILE_MISMATCH`, `UPLOAD_FAILED`, `PASSINGS_DENIED`, `IMAGE_FAILED`, `RR_API_FAILED` | checkin.py, kiosk/modes.py | key=value or free text |

Check-in is the closest to the proposed design: change-only status, changed-key lists, and a rich BOOT. Its gaps are the same as the others: two `details` styles in one firmware, PascalCase JSON keys, and the participant `Name` written into log records.

### rrkiosk-client

The client writes no log records of its own. Queue problems only go to stdout with `print()`: `LogSender` dropping a batch on 400/403, `PassingSender` rejecting a batch, `UploadSender` moving a file to `failed/`. The README suggests firmwares log `WARN UPLOAD_FAILED` through the `on_failed` callback.

### Transponder (pi-kiosk-transponder)

All records go through `utils/logger.py`, a thin wrapper on `rrkiosk.log.log_event`. `details` is JSON with PascalCase keys, and most records carry `ElapsedSecs` (time since the participant’s QR scan).

| Type | Code | Where | Columns / `details` |
| --- | --- | --- | --- |
| INFO | `SESSION_START` | main.py, start-up | `DeviceFW`, `DeviceHW`, `LocalIP`, `Debug`, `Paired`, `RRKioskClient` |
| INFO | `PAIRED` | core/pairing.py | `account=…` (key=value, not JSON) |
| WARN | `TOKEN_REVOKED` | core/settings\_poller.py | `device_mismatch` or the error code |
| INFO | `SETTINGS_CHANGED` | core/settings\_poller.py | `source=heartbeat` or `source=legacy` |
| INFO | `UID_FOUND`, `ASSIGNED`, `UID_NOT_FOUND`, `DUPLICATE_UID`, `LOAD_ERROR`, `UNKNOWN` | core/participant.py, participant lookup result | `transponder_id`, `uid`, `ElapsedSecs` |
| INFO | `INFO_CONFIRMED`, `INFO_DECLINED` | core/participant.py, participant presses a button | `uid`, `ElapsedSecs` |
| TRANSPONDER | `SUCCESS` or a comma list of `NO_SCAN`, `QR_NOT_DETECTED`, `MISMATCH`, `CURRENTLY_ASSIGNED`, `LOW_BATTERY` | core/cycle.py, each dispense attempt | `transponder_id`, `qr_id`, `uid`, `AssignedUID`, `Battery`, `FileName`, `CountGood`, `CountBad`, `ElapsedSecs` |
| INFO | `ASSIGNMENT_SUCCESS`, `ASSIGNMENT_ERROR` | core/cycle.py, RACE RESULT check-in write | `transponder_id`, `qr_id`, `uid`, `ElapsedSecs` |
| INFO | `MAX_ATTEMPTS` | core/cycle.py, all 3 attempts rejected | `ElapsedSecs` |

Hardware and API failures (camera, S3 upload, management box serial, Arduino servo, RACE RESULT lookup errors, pairing errors) go only to Python `logging` on the console. None of them reach the server.

### DualSlalom (pi-kiosk-dualslalom)

No log records. `PushStatus` (`app/status_sync.py`) sends a GET with type, fw, hw, device ID, user ID and IP every 15 s, and passings are POSTed directly to `passing_url`. The console log covers the events worth keeping: reader discovery and connect (`app/reader_service.py`), tag reads, RR14 lookup and `submit_time` results (`app/rr14_client.py`), countdown, FIRE and gate drop/lift (`app/ui.py`), gate reset started/complete/fault (`app/gate_reset.py`), GPIO pins not claimed (`app/gpio_pulse.py`), gamepad connected/lost, audio unavailable, fullscreen not honoured, settings saved from the Settings window.

### Relay (pi-kiosk-relay)

No log records. `relay.py` prints the device banner at start, `PushStatus` results every 30 s, serial connect and errors, and each passing `POST` result. Passings go to the old `/kiosk/{user}/{device}/{file}/passing` URL with no queue, so a failed POST is only kept in the local file.

## Gaps in the current records

| # | Gap | Effect on the server | Fix in v2 |
| --- | --- | --- | --- |
| 1 | No format version in the line | The server can’t change the format without guessing | `v` field |
| 2 | `user_id` is always `0` | A dead column on every line | Dropped; the account comes from the token |
| 3 | `log_type` is the only level, and only INFO and WARN are used | No way to filter real failures from degraded states | `level` with DEBUG, INFO, WARN, ERROR |
| 4 | No category | Dashboards must know every code to group them | `cat` field from a shared code registry |
| 5 | `details` is free text, sometimes `key=value`, sometimes prose, sometimes JSON | Values can’t be filtered or charted | `data` as a JSON object with shared key names |
| 6 | `transponder_id`, `qr_id`, `uid` are columns on every line | Empty on most lines; there’s no slot for bib or file ID | Moved into `data` with standard keys |
| 7 | Firmware version only appears in BOOT details | Each line must be joined to its BOOT to know the version | `fw` on every line |
| 8 | No sequence number | Lines lost to the 50,000 cap or a crash can’t be detected | `seq` per session |
| 9 | Queue trimming and failed batches aren’t logged | Silent data loss | Client logs `LOG_QUEUE_TRIMMED`, `LOG_BATCH_REJECTED` |
| 10 | `TOKEN_REVOKED` covers both 401 and device mismatch | Two different causes look the same | Split `reason` in `data` |
| 11 | `DeviceStatus` is copied between Presenter and Check-in | Each firmware reimplements change-only status logging | Move to `rrkiosk.status` |
| 12 | Timestamps use microseconds and `+00:00`; passings use milliseconds and `Z` | Two formats on the same server | ISO 8601, milliseconds, `Z` |
| 13 | BOOT details differ per firmware | No common device inventory | Required BOOT keys (below) |

Transponder adds four more:

- `log_type` is `TRANSPONDER` for dispense attempts, so the level column holds a category on some lines.
- A rejected attempt’s code is a comma list such as `NO_SCAN,MISMATCH`, so the server can’t count rejections by reason.
- `ASSIGNMENT_ERROR`, `LOAD_ERROR` and `MAX_ATTEMPTS` are logged as INFO although the participant leaves without a chip.
- Hardware and API failures never reach the server; DualSlalom and Relay send no records at all.

## Proposed envelope (v2)

Each record becomes one JSON object per line (NDJSON), sent with `POST /logs` and `Content-Type: application/x-ndjson`. The client fills every field except `level`, `code` and `data`, so firmware code stays one call.

```json
{"v":2,"ts":"2026-12-16T17:49:21.123Z","seq":42,"session":"5c0e…","device":"K-1234","type":"presenter","fw":"3.2.0","client":"1.2.0","level":"WARN","cat":"hardware","code":"DISPLAY_MISSING","msg":"Expected 2 screens, 1 connected","data":{"expected":2,"connected":["HDMI-1"]}}
```

| Field | Type | Set by | Required | Meaning |
| --- | --- | --- | --- | --- |
| `v` | int | Client | Yes | Envelope version, `2` |
| `ts` | string | Client | Yes | UTC, ISO 8601, milliseconds, `Z` |
| `seq` | int | Client | Yes | 1, 2, 3 … per session; gaps show lost lines |
| `session` | string | Client | Yes | UUID per process start; BOOT is always `seq` 1 |
| `device` | string | Client | Yes | Device ID |
| `type` | string | Client | Yes | Device type |
| `fw` | string | Client | Yes | Firmware version |
| `client` | string | Client | Yes | rrkiosk-client version |
| `level` | string | Registry default, caller may override | Yes | `DEBUG` (local only), `INFO`, `WARN`, `ERROR` |
| `cat` | string | Registry | Yes | Category, see the catalog |
| `code` | string | Caller | Yes | Event code from the registry |
| `msg` | string | Caller, optional | No | One human-readable line for the dashboard |
| `data` | object | Caller | No | Event fields, flat, using the standard keys below |

### Levels

| Level | Use | Sent to server |
| --- | --- | --- |
| `DEBUG` | Developer detail (heartbeat unchanged, raw reader lines) | No, local file only |
| `INFO` | Normal events: boot, settings, scans, status OK | Yes |
| `WARN` | Degraded but still working: a screen missing, a retry, a rejected scan | Yes |
| `ERROR` | A core function is not working: no browser, no timing box, uploads failing | Yes |

### Standard `data` keys

The same idea gets the same key on every device, so the server can index them.

| Key | Meaning | Replaces |
| --- | --- | --- |
| `transponder` | Chip code | `transponder_id` column |
| `bib` | Bib number | (new) |
| `uid` | Participant UID from RACE RESULT | `uid` column |
| `qr` | Scanned QR value | `qr_id` column |
| `file_id` | Passings or chip file ID | (new) |
| `screen` | Screen number | `screen=` in Presenter details |
| `url` | URL loaded or fetched | `url=` in details |
| `error` | Exception class or API error code | `error=` in details |
| `status` | HTTP status | (new) |
| `reason` | Short machine reason, snake case | Free text |
| `count` | Any count | (new) |

The server stores `transponder`, `bib`, `uid` and `file_id` as indexed columns and the rest of `data` as JSON. Secrets (token, `ListApiKey`, `UpdateApiKey`) are never written; the client strips any `data` key in a deny-list before writing.

No personal information goes in any record: a participant is identified only by `uid` and `bib`. The client deny-list also strips `name`, `first_name`, `last_name`, `email`, `phone` and `location`, so a firmware can’t send them by mistake.

## Common event catalog

These codes mean the same thing on every kiosk and are emitted by rrkiosk-client or by one shared helper, so firmwares don't write them by hand. Device-specific codes go in the same categories.

| Category (`cat`) | Holds |
| --- | --- |
| `lifecycle` | Process start and stop, updates |
| `pairing` | Pairing and token state |
| `config` | Settings received and validated |
| `status` | Change-only health summary |
| `sync` | Queues and server communication |
| `hardware` | Screens, readers, timing boxes, buttons |
| `integration` | RACE RESULT API, image URLs, other outside services |
| `activity` | What the kiosk is for: scans, check-ins, passings, page loads |

### Shared codes

| Code | Cat | Level | Emitted by | Required `data` |
| --- | --- | --- | --- | --- |
| `BOOT` | lifecycle | INFO | Client, in `log.configure()` | See BOOT below |
| `SHUTDOWN` | lifecycle | INFO | Client, on SIGTERM / `atexit` | `reason`, `uptime_s` |
| `UPDATE_APPLIED` | lifecycle | INFO | Launcher, after a pull that changed HEAD | `from`, `to`, `client_from`, `client_to` |
| `UPDATE_FAILED` | lifecycle | WARN | Launcher | `reason`, `rolled_back` |
| `PAIRED` | pairing | INFO | Client, when a token is saved | `account`, `method` (`screen` or `cli`) |
| `TOKEN_REVOKED` | pairing | WARN | Client, on 401 / 403 `device_mismatch` | `reason` (`unauthorized`, `device_mismatch`) |
| `SETTINGS_CHANGED` | config | INFO | Client, when the heartbeat brings new settings | `source`, `changed` (list of keys), `etag` |
| `SETTINGS_INVALID` | config | WARN | Firmware validator | `key`, `value` (unless secret), `default_used` |
| `STATUS_OK` | status | INFO | `rrkiosk.status` | `cleared` (list of codes) |
| `STATUS_CLEARED` | status | INFO | `rrkiosk.status` | `code`, `duration_s` |
| `LOG_QUEUE_TRIMMED` | sync | WARN | Client log queue | `dropped`, `cap` |
| `LOG_BATCH_REJECTED` | sync | ERROR | `LogSender` on 400/403 | `status`, `error`, `count` |
| `PASSINGS_REJECTED` | sync | ERROR | `PassingSender` on 400 | `file_id`, `count`, `error` |
| `PASSINGS_DENIED` | sync | WARN | `PassingSender` on 403 `capability_denied` | `file_id` |
| `UPLOAD_FAILED` | sync | ERROR | `UploadSender`, built in rather than a callback | `kind`, `id`, `reason` |
| `SERVER_UNREACHABLE` | sync | WARN | Client, after heartbeats fail for 5 min (Check-in already logs it on the first failure) | `since`, `error` |
| `SERVER_RESTORED` | sync | INFO | Client, first heartbeat after the above | `down_s` |

Any WARN or ERROR problem that lasts (a screen missing, a box unplugged) is logged through `rrkiosk.status` so it appears once when it starts and once in `STATUS_CLEARED` or `STATUS_OK` when it ends.

### BOOT

BOOT is always `seq` 1 of a session. The client fills the common keys; the firmware passes its own under `data.device`.

| Key | Example | Source |
| --- | --- | --- |
| `device`, `type`, `fw`, `client` | (envelope) | `api.configure()` |
| `hw` | `Raspberry Pi 4 Model B Rev 1.5` | `/proc/device-tree/model` |
| `serial` | `10000000a1b2c3d4` | `/proc/cpuinfo` Serial |
| `os` | `Raspbian GNU/Linux 12 (bookworm)` | `/etc/os-release` |
| `kernel` | `6.6.51+rpt-rpi-v8` | `uname -r` |
| `python` | `3.11.2` | `sys.version` |
| `ip`, `mac` | `192.168.1.40`, `dc:a6:32:…` | Default route interface |
| `paired` | `true` | `api.has_token()` |
| `boot_reason` | `power_on`, `service_restart`, `update` | Uptime and launcher marker |
| `queue` | `{"logs":0,"passings":12,"uploads":0}` | Queue lengths at start |
| `device` | Presenter: `{"screens":["HDMI-1","HDMI-2"]}` | Firmware, optional |

**Branch and commit.** Only Check-in logs the branch today (`branch=` in its BOOT details). Presenter and Check-in show it on screen, and every launcher already reads it, but Presenter and Transponder never log it, and DualSlalom and Relay don’t know it. In v2 the client adds three required BOOT keys, read once at start with `git -C <project>` and left empty when git isn’t available:

| Key | Example | Source |
| --- | --- | --- |
| `branch` | `stable` | `git rev-parse --abbrev-ref HEAD`; `detached` when not on a branch |
| `commit` | `a490300` | `git rev-parse --short HEAD` |
| `dirty` | `false` | `git status --porcelain` has output (local edits on the device) |

`UPDATE_APPLIED` also carries `branch`, so a device moved from `stable` to `main` shows up in the log.

Example:

```json
{"v":2,"seq":1,"level":"INFO","cat":"lifecycle","code":"BOOT","data":{"hw":"Raspberry Pi 4 Model B Rev 1.5","serial":"10000000a1b2c3d4","os":"Raspbian GNU/Linux 12 (bookworm)","ip":"192.168.1.40","paired":true,"boot_reason":"power_on","queue":{"logs":0,"passings":0,"uploads":0},"branch":"stable","commit":"a490300","dirty":false,"device":{"screens":["HDMI-1"]}}, "…":"envelope fields"}
```

### SETTINGS\_CHANGED

Log the names of the keys that changed, not the whole settings object. Values are included only for keys not on the secret list, so the dashboard can show "URL1 changed to …" without ever storing API keys.

```json
{"code":"SETTINGS_CHANGED","data":{"source":"heartbeat","etag":"\"a91f\"","changed":["URL1","Resolution2","UpdateApiKey"],"values":{"URL1":"https://…","Resolution2":"Not Connected"}}}
```

## Device events mapped to the catalog

Every current code maps to one v2 code. Where several codes describe one action with different outcomes, they become one code with an `outcome` or `reason` in `data`, which keeps the catalog short and lets the server count outcomes.

### Transponder

| Today | v2 code | Cat | Level | `data` |
| --- | --- | --- | --- | --- |
| `SESSION_START` | `BOOT` | lifecycle | INFO | Standard BOOT keys; `debug` under `data.device` |
| `UID_FOUND`, `ASSIGNED`, `UID_NOT_FOUND`, `DUPLICATE_UID`, `LOAD_ERROR`, `UNKNOWN` | `PARTICIPANT_LOOKUP` | activity | INFO (WARN for `error`) | `outcome`: `found`, `already_assigned`, `not_found`, `duplicate`, `error`; `uid`, `transponder`, `elapsed_s` |
| `INFO_CONFIRMED`, `INFO_DECLINED` | `PARTICIPANT_CONFIRM` | activity | INFO | `outcome`: `confirmed`, `declined`; `uid`, `elapsed_s` |
| `TRANSPONDER;SUCCESS` and rejection lists | `DISPENSE_ATTEMPT` | activity | INFO, WARN when rejected | `outcome`: `ok`, `rejected`; `reasons` (list); `attempt`; `transponder`, `qr`, `uid`, `battery`, `scan_file`, `count_good`, `count_bad` |
| `ASSIGNMENT_SUCCESS`, `ASSIGNMENT_ERROR` | `CHECKIN_WRITE` | integration | INFO / ERROR | `outcome`, `status` (HTTP), `transponder`, `uid`, `elapsed_s` |
| `MAX_ATTEMPTS` | `DISPENSE_FAILED` | activity | WARN | `attempts`, `uid`, `elapsed_s` |
| Console only: camera, mgmt box, Arduino | `CAMERA_FAILED`, `MGMT_BOX_MISSING`, `SERVO_FAILED` | hardware | ERROR, via `rrkiosk.status` | `error`, `port` |
| Console only: S3 upload | `UPLOAD_FAILED` (shared) | sync | ERROR | `kind`=`scan`, `error` |
| Console only: RACE RESULT lookup error | `RR_API_FAILED` (shared with Check-in) | integration | WARN | `call`, `status`, `error` |

### Presenter

| Today | v2 code | Cat | Level |
| --- | --- | --- | --- |
| `BOOT`, `PAIRED`, `TOKEN_REVOKED`, `SETTINGS_CHANGED`, `STATUS_OK`, `STATUS_CLEARED` | Same codes, emitted by the client | shared | as catalog |
| `URL_LOADED` | `PAGE_LOADED` | activity | INFO |
| `URL_FAILED` | `PAGE_FAILED` | activity | WARN |
| `DISPLAY_MISSING` | `DISPLAY_MISSING` | hardware | WARN |
| `DISPLAY_CONFIG_FAILED` | `DISPLAY_CONFIG_FAILED` | hardware | ERROR |
| `BROWSER_FAILED` | `BROWSER_FAILED` | hardware | ERROR |

### Check-in

| Today | v2 code | Notes |
| --- | --- | --- |
| `CHECKIN_RETURNED`, `CHECKIN_NOT_ASSIGNED`, `CHECKIN_FILE_FULL`, `CHECKIN_UPDATE_FAILED` | `CHIP_RETURN` | `outcome`: `returned`, `not_assigned`, `file_full`, `update_failed` |
| `CHIP_CHECK_OK`, `CHIP_CHECK_NOT_ASSIGNED` | `CHIP_CHECK` | `outcome`: `ok`, `not_assigned` |
| `SPONSOR_VISIT`, `SPONSOR_NOT_ASSIGNED` | `SPONSOR_VISIT` | `outcome`: `ok`, `not_assigned` |
| `BULK_LOGGED` | `CHIP_BULK` | `file_id`, `transponder` |
| `USB_BOX_*` (6 codes) | `TIMING_BOX_CONNECTED`, `TIMING_BOX_MISSING`, `TIMING_BOX_CONFIG` | Same names as DualSlalom’s reader and Relay’s serial box; `outcome` on CONFIG |
| `CHIPFILE_CLOSED`, `CHIPFILE_MISMATCH` | Unchanged | sync |
| `SIGNATURE_SAVED` | Unchanged | activity |
| `IMAGE_FAILED`, `RR_API_FAILED`, `UPLOAD_FAILED`, `PASSINGS_DENIED`, `SETTINGS_INVALID` | Shared codes |  |

Two Check-in changes beyond renaming:

- **BOOT timing.** Check-in holds BOOT for up to 30 s until the USB box answers, so the box ID lands in BOOT. In v2 the client writes BOOT at once as `seq` 1, and the box details go in `TIMING_BOX_CONNECTED` right after. A box that never answers then shows as `TIMING_BOX_MISSING` instead of `usb_box=none` inside BOOT.
- **Participant names.** Check-in writes `Name`, `Location` and `EventID` into every scan record. `uid` and `bib` are enough to find the participant in RACE RESULT, so v2 drops `name` from `data` as decided: no personal information on the server.

### DualSlalom (new)

| v2 code | Cat | Level | From today’s console line | `data` |
| --- | --- | --- | --- | --- |
| `TIMING_BOX_CONNECTED` / `TIMING_BOX_MISSING` | hardware | INFO / ERROR | reader connected / no reader found / connect FAILED | `lane`, `serial`, `power_pct` |
| `TAG_READ` | activity | INFO | TAG read | `lane`, `transponder`, `epc` |
| `PARTICIPANT_LOOKUP` | activity | INFO / WARN | RR14 lookup result | `outcome`, `transponder`, `bib`, `lane` |
| `RACE_START` | activity | INFO | FIRE | `lanes` (`[{lane, bib, transponder}]`), `mode` (countdown, random) |
| `GATE_FAULT` | hardware | ERROR, via status | gate did not drop / gate reset FAULT | `reason` |
| `GATE_RESET` | activity | INFO | gate reset COMPLETE / ABORTED | `outcome`, `duration_ms` |
| `PASSING_RECORDED` | activity | INFO | passing recorded | `file_id`, `transponder`, `bib`, `timing_point` |
| `TIME_SUBMITTED` | integration | INFO / WARN | submit\_time / timing POST failed | `outcome`, `status`, `transponder`, `timing_point` |
| `GPIO_UNAVAILABLE` | hardware | WARN, via status | pin could not be claimed | `pin`, `role` |
| `GAMEPAD_CONNECTED` / `GAMEPAD_LOST` | hardware | INFO / WARN | gamepad connected / lost | `name` (the pad’s device name) |
| `AUDIO_UNAVAILABLE` | hardware | WARN, via status | audio unavailable | `error` |
| `SETTINGS_CHANGED` | config | INFO | settings saved from the Settings window, or settings.json changed | `source`=`local_ui` or `file`, `changed` |

DualSlalom settings stay local to the device; it adopts rrkiosk-client for logging only (no heartbeat settings). `source` tells the server the change was made on the device.

### Relay (new)

| v2 code | Cat | Level | From today’s print | `data` |
| --- | --- | --- | --- | --- |
| `BOOT` | lifecycle | INFO | Start-up banner | Standard keys; `device.port`, `device.baud` |
| `TIMING_BOX_CONNECTED` / `TIMING_BOX_MISSING` | hardware | INFO / ERROR, via status | Connected / Serial Error | `port`, `error` |
| `PASSING_RECORDED` | activity | INFO | Saved & Sent | `file_id`, `counter`, `channel` |
| `PASSING_PARSE_FAILED` | activity | WARN | Line shorter than 47 chars or unparsable (silently dropped today) | `raw` (first 80 chars) |
| `FILE_STARTED` | activity | INFO | Starting new Passing File ID | `file_id` |

## Changes and rollout

The v2 format lands in rrkiosk-client as a minor release, keeps `log_event()` working, and the server accepts both formats until every kiosk has moved.

### rrkiosk-client (v1.2.0)

- `codes.json`: the registry of every code with `cat`, default `level`, description and required `data` keys. The server reads the same file to build dashboard filters.
- `log.event(code, level=None, msg=None, **data)`: builds the v2 envelope, fills `seq`, `fw`, `client`, strips deny-listed keys, and fails tests on a code not in the registry.
- `log_event()` stays as a shim: it maps `log_type`/`log_code`/columns onto `level`, `code` and `data` so current firmwares keep working unchanged.
- `rrkiosk.status`: Presenter’s `DeviceStatus`, moved into the client with `set()`, `clear()`, `report()`, and `duration_s` on clear.
- The client emits `BOOT`, `SHUTDOWN`, `PAIRED`, `TOKEN_REVOKED`, `SETTINGS_CHANGED` (with the changed keys) and the `sync` codes itself.
- `LogSender` sends `application/x-ndjson`, and v1 lines still in `queue.txt` after an update are sent as `text/plain` in their own batches.

### Server (`POST /kiosk/api/v1/logs`)

- Accept `application/x-ndjson` (v2) and `text/plain` (v1). Convert v1 lines on arrival with the same mapping as the client shim, so one table holds both.
- Store `received_at`, `account_id` (from the token), and every envelope field as a column, with `transponder`, `bib`, `uid` and `file_id` pulled out of `data` and indexed; the rest of `data` as JSON.
- Flag gaps in `seq` per session, and treat a new `session` without a `BOOT` as a lost start-up record.
- Dashboard: last BOOT per device (device inventory), current open status problems (last WARN/ERROR per code without a later clear), and filters by `cat`, `level`, `code`.
- Keep records for 60 days, then delete them. Tag reads and passings make this the largest table, so partition or index by `ts`.

### Rollout order

1. rrkiosk-client v1.2.0 with the registry, `log.event()`, the shim and `rrkiosk.status`.
2. Server accepts both formats.
3. Presenter and Transponder bump the pin; the shim covers them with no code change.
4. Presenter and Transponder switch to `log.event()` and the v2 codes in the mapping tables.
5. Relay adopts rrkiosk-client (heartbeat, pairing, passings queue) and DualSlalom adopts it for pairing and logging only; both log from the start in v2.
6. After 30 days without v1 lines, remove the shim in v2.0.0.

### Decisions (2026-12-16)

| Question | Decision |
| --- | --- |
| Wire format | JSON lines (`application/x-ndjson`). The server will be updated to accept it |
| `qr` key | Used only by Transponder; stays a standard `data` key, absent elsewhere |
| DualSlalom settings | Stay local to the device. DualSlalom uses rrkiosk-client for logging only |
| High-volume activity | Every tag read and every passing is logged and sent to the server at INFO |
| Retention | Server keeps log records for 60 days |
| Personal information | Only `uid` and `bib` identify a participant. No names, locations or other personal data in any record |
