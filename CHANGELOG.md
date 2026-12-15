# Changelog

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
