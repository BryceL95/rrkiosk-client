# rrkiosk-client

Shared client for the RRdev Kiosk REST API (`https://rrdev.brycelongacre.com/kiosk/api/v1`), used by every kiosk firmware: Transponder, Presenter, CheckIn, Relay and DualSlalom.

It covers pairing, the device token, the heartbeat and settings, logs, passings and file uploads. Each kiosk repo includes it as a **git submodule at `rrkiosk/`**, pinned to a release tag.

```python
from rrkiosk import api, log, passings, status, uploads, tokendir
log.event("PAGE_LOADED", screen=1, url=url)
print(rrkiosk.__version__)
```

| Module | What it does |
|---|---|
| `api` | `configure()`, `pair()`, `heartbeat()`, `get_settings()`, `send_logs()`, `send_passings()`, `upload()`, `device_capabilities()`, `safe_id()`, the token file and settings cache, error classes |
| `log` | `event()` (v2 JSON records, a local `{level}.txt` copy, the queue), BOOT/SHUTDOWN, the `log_event()` v1 shim and the `LogSender` thread. See [Logging](#logging) |
| `status` | Change-only device health: `set()`, `clear()`, `report()` log a problem once when it starts and once when it ends |
| `codes.json` | The log code registry: category, default level and required `data` keys of every code, the deny-list, and the v1→v2 mapping. The server reads the same file |
| `sysinfo` | Device facts for BOOT (serial, OS, kernel, IP, MAC, uptime, and the kiosk repo's git branch, commit and dirty) |
| `passings` | `record_passing()` (local file first, then a durable queue) and the `PassingSender` thread (Relay, DualSlalom, CheckIn chip files) |
| `uploads` | `record_upload()` (copies the file into a durable queue) and the `UploadSender` thread: files go to S3 through `PUT /uploads/{kind}/…` (CheckIn signatures) |
| `tokendir` | `ensure_token_dir()` (for launchers) and `choose_token_file()` |
| `cli` | `rrkiosk pair`, `rrkiosk status [--check]`, `rrkiosk unpair` |
| `install/setup.sh` | Sourced by each kiosk's `install.sh`: creates `/etc/rrkiosk` and installs the `rrkiosk` command |
| `scripts/bump.sh` | Run from a kiosk repo to move its pin to a release tag |
| `scripts/release.sh` | Run in this repo to test, version, tag and push a release |

Requires Python 3.7+ and `requests` (already in every kiosk's `requirements.txt`).

## Releasing a new version
```
bash scripts/release.sh
```
The script:
1. Runs the tests.
2. Asks for the version and changelog notes.
3. Sets `__version__` in `__init__.py`.
4. Commits, tags `vX.Y.Z`, and pushes the commit and the tag.

Versions follow semantic versioning:
- **MAJOR:** a change that breaks kiosk code, such as a renamed function or a changed `configure()` signature
- **MINOR:** a new feature
- **PATCH:** a fix

Kiosks never pick up a release on their own. Each kiosk repo moves its pin when you're ready:
```
bash rrkiosk/scripts/bump.sh v1.1.0     # in the kiosk repo; commits the new pin
bash push_release.sh                     # release that kiosk as usual
```

Run the tests on their own with `python tests/test_rrkiosk.py` (they run the log in strict mode). They use a local mock server, so no network or Pi is needed.

## Adopting rrkiosk-client in a kiosk repo
Presenter (`pi-kiosk-presenter`) is the reference: copy its launcher, install and release changes.

### 1. Add the submodule
```
git submodule add https://github.com/BryceL95/rrkiosk-client.git rrkiosk
git -C rrkiosk checkout v1.0.0
git commit -m "Add rrkiosk-client v1.0.0"
```
Change the README's clone line to `git clone --recurse-submodules -b stable …`.

### 2. Configure at start-up
```python
from rrkiosk import api, log, tokendir
from rrkiosk.log import log_event

api.configure(DEVICE_ID, "relay", DEVICE_FW, DEVICE_HW,
              token_file=tokendir.choose_token_file(BASE_DIR),
              settings_cache=os.path.join(BASE_DIR, "settings_cache.json"))
log.configure(log_dir=EXISTING_LOG_FOLDER)   # writes BOOT; after api.configure()
log.LogSender().start()
```
- **Device ID:** keep the ID the device already sends on the old URLs. Pairing then attaches it to its existing record and its settings carry over. IDs may only contain letters, digits and `-`, up to 32 characters.
- **Type:** exactly one of `transponder`, `presenter`, `checkin`, `relay`, `dualslalom`.
- **Log folder:** point `log_dir` at the folder the firmware's current `log_event()` writes `{log_type}.txt` to. If the firmware keeps its own local write, call `log_event(..., local=False)`.
- **BOOT:** `log.configure()` writes BOOT as record 1 of the session, so call it right after `api.configure()` and before logging anything else. Pass firmware details with `log.configure(..., boot_device={"screens": ["HDMI-1"]})`. BOOT also logs `branch`, `commit` and `dirty` of the kiosk repo, read with git from the folder that holds `rrkiosk/` (pass `project_dir=` if that isn't the repo). They are `null` when git or the repo isn't there.

### 3. Replace the old calls
- **`PushStatus()`:** replace it with `settings, changed = api.heartbeat(LOCAL_IP)` every 60 s. Relay passes `file_id=current_file`.
  - `api.AuthError`: call `api.clear_token()` and start pairing, still running on `api.load_cached_settings()`.
  - `api.DeviceMismatch`: show "Token belongs to another device", clear the token and start pairing.
  - `api.ApiError`: keep the cached settings and try again at the next heartbeat. If the error has a `retry_after`, wait that long instead.
- **Remote log push:** delete it. `log_event()` queues every record, and `LogSender` sends the queue.
- **`POST /kiosk/{rrid}/{dev}/{file}/passing`** (Relay, DualSlalom): replace it with
  ```python
  passings.configure(queue_dir=os.path.join(BASE_DIR, "passings"),
                     local_writer=write_line_to_txt)   # today's local file write
  passings.PassingSender().start()
  passings.record_passing(file_id, line)               # instead of the HTTP call
  ```
- **CheckIn chip files** (`/rrPiKiosk/api/tlog/`): replace the Save File upload with one `passings.record_passing(file_id, line)` per accepted chip, `file_id = f"{api.safe_id(CompDayKey, 54)}_{n}"`. Line format and server rules: `docs/api-requirements-checkin.md` §1. After `403 capability_denied` the sender stops (`sender.denied`); start a new `PassingSender` after the next successful heartbeat.
- **Direct S3 uploads (boto3)** (CheckIn signatures): delete the AWS keys and replace the upload with
  ```python
  uploads.configure(queue_dir=os.path.join(BASE_DIR, "uploads"))
  uploads.UploadSender().start()          # logs UPLOAD_FAILED itself
  uploads.record_upload("signatures", [api.safe_id(comp_day_key), api.safe_id(uid or f"bib-{bib}")],
                        png_path, {"X-Captured-At": captured_at_utc, "X-Transponder": chip,
                                   "X-Bib": bib, "X-Comp-Day-Key": comp_day_key})
  ```
  Metadata values may be any text; anything outside printable ASCII, and `%`, is percent-encoded. A `404` (endpoint not live yet) keeps the queue and retries every 10 minutes (`sender.not_deployed`). `400`, `413` or a reply whose `sha256` differs from the file move the item to `{queue_dir}/failed/`, log `UPLOAD_FAILED` and call `on_failed`. Like `PassingSender`, the sender stops on `403 capability_denied` (`sender.denied`).
- **Capabilities:** `api.device_capabilities()` returns the `capabilities` list from `GET /device`, or `None` when the server doesn't send one (then start every sender and go by their replies).
- **While there is no token:** keep calling the old URLs, as today, so an event in progress isn't interrupted. Stop calling them as soon as `api.has_token()` is true. A 410 from an old URL means the device must be paired.

### 4. Pairing
- **Devices with a screen:** run `api.pair()` in a background thread, never in the UI loop. Show each `("code", code, expires_at)` large, with the URL and a countdown. On `("paired", account, label)`, show "Paired to {account}".
- **Relay (no screen):** `rrkiosk pair` over SSH. When the service starts without a token, print the code to its log as well. The running service picks up a token saved by `rrkiosk pair` without a restart.

### 5. Launcher, install and release
- **`launcher.py`:**
  - After `git pull`, run `git submodule sync --recursive` and `git submodule update --init --recursive`.
  - If that fails, roll back with `git reset --keep <old HEAD>`.
  - Re-exec itself if `launcher.py` changed.
  - Then call `tokendir.ensure_token_dir()`.
  - After a pull that changed HEAD, call `log.record_update(BASE_DIR, old_head, new_head, client_from, client_to)` (it adds the branch `BASE_DIR` is on, so a move from `stable` to `main` shows in the log; pass `branch=` to override); after a failed or rolled-back update, `log.record_update_failed(BASE_DIR, reason, rolled_back)`. The service logs `UPDATE_APPLIED` / `UPDATE_FAILED` right after its next BOOT, and BOOT gets `boot_reason: "update"`.

  Copy `update_repo()` from pi-kiosk-presenter.
- **`install.sh`:** run `git submodule update --init --recursive`, then `source "$PROJECT_DIR/rrkiosk/install/setup.sh"`.
- **`push_release.sh`:** copy the rrkiosk guard. It refuses to release unless `rrkiosk/` is clean and its pin is exactly on a published `v*` tag. After merging main into stable it runs `git submodule update --init`.
- **`.gitignore`:** add `/token`, `/device.json`, `/settings_cache.json`, `/logs/`, `/passings/` and `/uploads/`.

## Logging
Log format v2: one JSON object per record, sent as `application/x-ndjson`. The full design is in `docs/logging-v2-design.md`.

```python
from rrkiosk import log, status

log.event("PAGE_LOADED", screen=1, url=url)
log.event("PAGE_FAILED", msg="Screen 1 timed out", screen=1, url=url, error="TimeoutException")
log.event("PARTICIPANT_LOOKUP", "WARN", outcome="error", transponder=chip, elapsed_s=3.2)
log.event("STATUS_CLEARED", data={"code": "X", "duration_s": 4})   # a key named like a parameter

status.set("DISPLAY_MISSING", expected=2, connected=["HDMI-1"])   # logged once
status.clear("DISPLAY_MISSING")                                   # STATUS_OK / STATUS_CLEARED
status.report({"TIMING_BOX_MISSING": {"port": "/dev/ttyUSB0"}})   # periodic check
```

- **The client fills the envelope:** `v`, `ts` (UTC, milliseconds, `Z`), `seq` (1, 2, 3 … per session; BOOT is 1), `session`, `device`, `type`, `fw`, `client`, and `cat` and the default `level` from `codes.json`. The firmware gives the code, an optional level and `msg`, and `data`.
- **Codes:** every code must be in `codes.json`. Add device-specific codes there under one of the fixed categories (`lifecycle`, `pairing`, `config`, `status`, `sync`, `hardware`, `integration`, `activity`) and release the client. Use the standard `data` keys (`transponder`, `bib`, `uid`, `qr`, `file_id`, `screen`, `url`, `error`, `status`, `reason`, `count`, `outcome`).
- **Strict mode:** with `RRKIOSK_LOG_STRICT=1` (or `log.configure(strict=True)`), an unknown code, an unknown level or a missing required `data` key raises `log.LogError`. Turn it on in each firmware's tests. Outside strict mode the record is still written, and a warning is printed.
- **Levels:** `DEBUG` goes to the local `DEBUG.txt` only, never to the server, and takes no `seq`. `INFO`, `WARN` and `ERROR` are sent.
- **Never logged:** keys on the deny-list (`token`, `ListApiKey`, `UpdateApiKey`, `password`, `name`, `first_name`, `last_name`, `email`, `phone`, `location` …, any case, any depth) are stripped before writing. A participant is identified only by `uid` and `bib`.
- **Written by the client itself:** `BOOT`, `SHUTDOWN` (exit or SIGTERM), `UPDATE_APPLIED`/`UPDATE_FAILED` (from the launcher's marker), `PAIRED`, `TOKEN_REVOKED` (once per token, `reason` `unauthorized` or `device_mismatch`), `SETTINGS_CHANGED` (changed keys, plus values of keys that aren't secret), `SERVER_UNREACHABLE` (heartbeats failing for 5 min) and `SERVER_RESTORED`, `LOG_QUEUE_TRIMMED`, `LOG_BATCH_REJECTED`, `PASSINGS_REJECTED`, `PASSINGS_DENIED`, `UPLOAD_FAILED`. Firmwares don't write these.

### Moving a firmware from `log_event()` to v2
`log_event()` still works. It maps v1 calls onto v2 records with the `legacy` table in `codes.json` (the server converts v1 lines with the same table), so bumping the pin needs no code change:
- `TRANSPONDER` / `NO_SCAN,MISMATCH` becomes `DISPENSE_ATTEMPT` with `outcome` and `reasons`; `CHECKIN_RETURNED` becomes `CHIP_RETURN` with `outcome: "returned"`, and so on. The original code stays in `data.v1_code`.
- `details` is parsed: a JSON object or `key=value` pairs become `data` with snake_case keys; anything else goes in `data.details`.
- A firmware's own `BOOT` / `SESSION_START` is written as `BOOT_DETAILS`, because the client has already written BOOT.
- A shared code that the client wrote in the last 60 s (`PAIRED`, `TOKEN_REVOKED`, `SETTINGS_CHANGED`, `UPLOAD_FAILED` …) is kept in the local file only, so the server doesn't get it twice.

Then move each call to `log.event()` with the v2 codes in the design's mapping tables, replace the firmware's own `DeviceStatus` with `rrkiosk.status`, and delete the firmware's own `PAIRED`, `TOKEN_REVOKED` and `SETTINGS_CHANGED` calls.

## Files on the device
| File | Purpose |
|---|---|
| `/etc/rrkiosk/token` | The device token (mode 600). Falls back to `<project>/token` |
| `/etc/rrkiosk/device.json` | Device ID, type, paths and client version for the CLI. Never contains the token |
| `/etc/rrkiosk/update.json` | The launcher's update marker, read and deleted at the next BOOT |
| `<project>/settings_cache.json` | Last settings and their ETag |
| `<log_dir>/queue.txt` | Log records waiting to be sent (capped at 50,000; trimming is logged as `LOG_QUEUE_TRIMMED`) |
| `<log_dir>/{level}.txt` | Local copy of each record (`{log_type}.txt` for `log_event()` calls) |
| `<queue_dir>/passings_queue.txt` | Passings waiting to be sent (never capped) |
| `<queue_dir>/passings_pending.json` | The batch being sent and its Idempotency-Key |
| `<queue_dir>/passings_failed.txt` | Batches the server rejected with 400 |
| `<uploads_dir>/{id}.data` + `{id}.json` | A queued upload and its sidecar (path, metadata, SHA-256, Idempotency-Key) |
| `<uploads_dir>/failed/` | Uploads rejected with 400/413 or a SHA-256 mismatch, with the reason in the sidecar |
