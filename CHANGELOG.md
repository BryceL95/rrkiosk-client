# Changelog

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
