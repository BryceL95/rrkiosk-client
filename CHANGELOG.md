# Changelog

## v1.4.0 (2026-12-18)
- api: `heartbeat(ip, file_id=None, extra=None)`: `extra` is merged into the body (the Relay's `ports`, `clock` and `settings_applied`). The client's own fields (fw, hw, ip, timestamp, fileID) are never overwritten.
- codes.json: `ACTION_DONE`, `TIMER_POWERED_ON`, `TIMER_SYNCED`, `TIMER_SYNC_SKIPPED`, `TIMER_OFFSET_HIGH`, `CLOCK_SYNCED`, `CLOCK_UNSYNCED` (pi-kiosk-relay `docs/remote-settings-plan.md`). The server reads the same file.

## v1.3.0 (2026-12-16)
- log: BOOT logs `branch`, `commit` and `dirty` of the kiosk repo (git in the folder that holds rrkiosk/, or `log.configure(project_dir=...)`); null when git or the repo isn't there. `branch` is `detached` when not on a branch.
- log: UPDATE_APPLIED carries `branch`; `log.record_update()` reads it from the project (or takes `branch=`).
- sysinfo: new `git_info(project_dir)`.

## v1.2.0 (2026-12-16)
- log: format v2. log.event(code, level, msg, **data) writes one JSON record per line (application/x-ndjson) with v, ts, seq, session, device, type, fw, client, level, cat, code, msg, data.
- codes.json: registry of every log code with category, default level and required data keys, plus the deny-list and the v1-to-v2 mapping (the server reads the same file). Strict mode (RRKIOSK_LOG_STRICT=1) raises on unknown codes or missing keys.
- log: log_event() kept as a shim that maps v1 calls onto v2 records; a firmware's own BOOT becomes BOOT_DETAILS, and shared codes the client just sent are kept local only.
- log: the client writes BOOT (seq 1), SHUTDOWN, UPDATE_APPLIED/UPDATE_FAILED (from log.record_update() in the launcher), PAIRED, TOKEN_REVOKED, SETTINGS_CHANGED, SERVER_UNREACHABLE/SERVER_RESTORED, LOG_QUEUE_TRIMMED, LOG_BATCH_REJECTED, PASSINGS_REJECTED, PASSINGS_DENIED and UPLOAD_FAILED.
- log: secrets and personal data (name, email, location ...) are stripped from every record.
- log: LogSender sends v2 as application/x-ndjson; v1 lines left in the queue are sent as text/plain in their own batches. The server must accept NDJSON before kiosks bump to this version.
- status: new rrkiosk.status (Presenter's DeviceStatus, shared) with set(), clear(), report().

## v1.1.0 (2026-12-15)
- uploads: new durable upload queue and `UploadSender` thread for files sent to S3 through `PUT /uploads/{kind}/...` (CheckIn signatures; no AWS keys on devices). 404 retries every 10 min; 400, 413 and a SHA-256 mismatch move the file to `failed/`; stops on 403 capability_denied.
- api: `upload()` (computes `X-Content-SHA256`), `safe_id()` for fileIds and upload path parts, `device_capabilities()` for the optional `capabilities` list in `GET /device`.
- passings: CheckIn chip files are sent through the same queue (`POST /passings/{fileId}` with device type `checkin`).
- passings: fix: `403 device_mismatch` no longer stops `PassingSender`; the batch is kept until the device is paired again.
- cli: `rrkiosk status` shows the upload queue and failed uploads.
- docs: `docs/api-requirements-checkin.md`, the server requirements from the check-in kiosk.

## v1.0.0 (2026-12-14)
- First release, moved out of pi-kiosk-presenter (rrkiosk_api.py and rrkiosk_log.py become rrkiosk.api and rrkiosk.log).
- api: pairing, heartbeat with ETag settings cache, settings, logs and passings calls, plus error classes.
- api: one HTTP session per thread; a token written by another process (`rrkiosk pair`) is picked up without a restart.
- api: writes device.json next to the token (never the token) for the CLI.
- log: log folder can be set per firmware with `log.configure(log_dir=...)`.
- passings: new durable queue and sender for Relay and DualSlalom.
- cli: `rrkiosk pair | status | unpair`.
- tokendir: `ensure_token_dir()` and `choose_token_file()` for the launchers.
- install/setup.sh: creates /etc/rrkiosk and the `rrkiosk` command.
- scripts: release.sh (this repo) and bump.sh (run from a kiosk repo).
