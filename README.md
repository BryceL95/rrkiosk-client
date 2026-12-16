# rrkiosk-client

Shared client for the RRdev Kiosk REST API (`https://rrdev.brycelongacre.com/kiosk/api/v1`), used by every kiosk firmware: Transponder, Presenter, CheckIn, Relay and DualSlalom.

It covers pairing, the device token, the heartbeat and settings, logs, passings and file uploads. Each kiosk repo includes it as a **git submodule at `rrkiosk/`**, pinned to a release tag.

```python
from rrkiosk import api, log, passings, uploads, tokendir
from rrkiosk.log import log_event
print(rrkiosk.__version__)
```

| Module | What it does |
|---|---|
| `api` | `configure()`, `pair()`, `heartbeat()`, `get_settings()`, `send_logs()`, `send_passings()`, `upload()`, `device_capabilities()`, `safe_id()`, the token file and settings cache, error classes |
| `log` | `log_event()` (the 11-field line, a local `{log_type}.txt` copy, the queue) and the `LogSender` thread |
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

Run the tests on their own with `python tests/test_rrkiosk.py`. They use a local mock server, so no network or Pi is needed.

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
log.configure(log_dir=EXISTING_LOG_FOLDER)
log.LogSender().start()
```
- **Device ID:** keep the ID the device already sends on the old URLs. Pairing then attaches it to its existing record and its settings carry over. IDs may only contain letters, digits and `-`, up to 32 characters.
- **Type:** exactly one of `transponder`, `presenter`, `checkin`, `relay`, `dualslalom`.
- **Log folder:** point `log_dir` at the folder the firmware's current `log_event()` writes `{log_type}.txt` to. If the firmware keeps its own local write, call `log_event(..., local=False)`.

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
  uploads.UploadSender(on_failed=lambda item, err: log_event("WARN", "UPLOAD_FAILED", f"id={item['id']} error={err}")).start()
  uploads.record_upload("signatures", [api.safe_id(comp_day_key), api.safe_id(uid or f"bib-{bib}")],
                        png_path, {"X-Captured-At": captured_at_utc, "X-Transponder": chip,
                                   "X-Bib": bib, "X-Comp-Day-Key": comp_day_key})
  ```
  Metadata values may be any text; anything outside printable ASCII, and `%`, is percent-encoded. A `404` (endpoint not live yet) keeps the queue and retries every 10 minutes (`sender.not_deployed`). `400`, `413` or a reply whose `sha256` differs from the file move the item to `{queue_dir}/failed/` and call `on_failed`. Like `PassingSender`, the sender stops on `403 capability_denied` (`sender.denied`).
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

  Copy `update_repo()` from pi-kiosk-presenter.
- **`install.sh`:** run `git submodule update --init --recursive`, then `source "$PROJECT_DIR/rrkiosk/install/setup.sh"`.
- **`push_release.sh`:** copy the rrkiosk guard. It refuses to release unless `rrkiosk/` is clean and its pin is exactly on a published `v*` tag. After merging main into stable it runs `git submodule update --init`.
- **`.gitignore`:** add `/token`, `/device.json`, `/settings_cache.json`, `/logs/`, `/passings/` and `/uploads/`.

## Files on the device
| File | Purpose |
|---|---|
| `/etc/rrkiosk/token` | The device token (mode 600). Falls back to `<project>/token` |
| `/etc/rrkiosk/device.json` | Device ID, type, paths and client version for the CLI. Never contains the token |
| `<project>/settings_cache.json` | Last settings and their ETag |
| `<log_dir>/queue.txt` | Log lines waiting to be sent (capped at 50,000) |
| `<queue_dir>/passings_queue.txt` | Passings waiting to be sent (never capped) |
| `<queue_dir>/passings_pending.json` | The batch being sent and its Idempotency-Key |
| `<queue_dir>/passings_failed.txt` | Batches the server rejected with 400 |
| `<uploads_dir>/{id}.data` + `{id}.json` | A queued upload and its sidecar (path, metadata, SHA-256, Idempotency-Key) |
| `<uploads_dir>/failed/` | Uploads rejected with 400/413 or a SHA-256 mismatch, with the reason in the sidecar |
