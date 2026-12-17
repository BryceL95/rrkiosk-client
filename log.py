"""
rrkiosk.log - kiosk logger with a disk-backed send queue (log format v2).

Each record is one JSON object (NDJSON), built by the client:

  {"v":2,"ts":"2026-12-16T17:49:21.123Z","seq":42,"session":"5c0e...",
   "device":"K-1234","type":"presenter","fw":"3.2.0","client":"1.2.0",
   "level":"WARN","cat":"hardware","code":"DISPLAY_MISSING",
   "msg":"Expected 2 screens, 1 connected",
   "data":{"expected":2,"connected":["HDMI-1"]}}

Firmware code is one call:

  log.event("DISPLAY_MISSING", msg="Expected 2 screens, 1 connected",
            expected=2, connected=["HDMI-1"])

Every code, its category, default level and required data keys are in
codes.json (the server reads the same file). In strict mode (tests, or
RRKIOSK_LOG_STRICT=1) an unknown code or a missing required key raises.
Deny-listed keys (secrets and personal data) are stripped before writing.

Records are written to {log_dir}/{level}.txt (local copy) and, except DEBUG,
to {log_dir}/queue.txt. One LogSender thread sends the queue in batches of up
to 100 with POST /logs and removes lines only after a 200. v1 lines left in
the queue by an older client are sent as text/plain in their own batches.

log.configure() writes BOOT (seq 1). log_event() is kept as a shim that maps
v1 calls onto v2 records, using the "legacy" table in codes.json.
"""

import atexit
import json
import os
import re
import signal
import threading
import time
import uuid
from datetime import datetime, timezone

from . import __version__, api, sysinfo, tokendir

ENVELOPE_VERSION = 2

LOG_DIR = os.path.abspath("logs")
# The kiosk repo: rrkiosk is its submodule at <project>/rrkiosk. BOOT reads
# branch, commit and dirty from it with git.
PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUEUE_NAME = "queue.txt"
QUEUE_CAP = 50000
BATCH_SIZE = 100
SEND_INTERVAL = 5
SHIM_DEDUP_SECONDS = 60     # v1 copy of a code the client just sent: local only
POWER_ON_UPTIME = 300       # OS up less than this at BOOT -> boot_reason power_on
UPDATE_MARKER = "update.json"

STRICT = os.environ.get("RRKIOSK_LOG_STRICT", "") in ("1", "true", "yes")

SESSION_ID = str(uuid.uuid4())

_queue_lock = threading.Lock()
_seq_lock = threading.Lock()
_wake = threading.Event()
_appends_since_trim = 0
_seq = 0
_active = False             # configure() called in this process
_booted = False
_shut_down = False
_started = time.monotonic()
_client_sent = {}           # code -> monotonic time the client last sent it
_exit_hooks_installed = False


class LogError(ValueError):
    """Raised in strict mode for an unknown code, level or missing data key."""


# ---------------------------------------------------------------------------
# Registry (codes.json)
# ---------------------------------------------------------------------------

def _load_registry():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codes.json")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


REGISTRY = _load_registry()
CODES = REGISTRY["codes"]
LEVELS = tuple(REGISTRY["levels"])
CATEGORIES = tuple(REGISTRY["categories"])
_LEGACY = REGISTRY["legacy"]


def _norm_key(key):
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


_DENY = {_norm_key(k) for k in REGISTRY["deny_keys"]}
_SECRET_PATTERNS = tuple(REGISTRY["secret_setting_patterns"])


def is_denied_key(key):
    """True for keys never written to a record (secrets, personal data)."""
    return _norm_key(key) in _DENY


def is_secret_setting(key):
    n = _norm_key(key)
    return n in _DENY or any(p in n for p in _SECRET_PATTERNS)


def code_info(code):
    """Registry entry for a code, or None."""
    return CODES.get(code)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def configure(log_dir=None, queue_cap=None, boot=True, boot_device=None,
              handle_exit=True, strict=None, project_dir=None):
    """
    Set the log folder and write BOOT (seq 1 of this session).

    Call after api.configure(). boot_device: the firmware's own BOOT keys,
    written under data.device (e.g. {"screens": ["HDMI-1"]}). boot=False
    leaves BOOT to a later log.boot() call. handle_exit: write SHUTDOWN on
    exit and on SIGTERM (only if the firmware has no SIGTERM handler).
    strict: raise on unknown codes / missing data keys (default from
    RRKIOSK_LOG_STRICT). project_dir: the kiosk repo whose branch, commit
    and dirty BOOT logs (default: the folder that holds rrkiosk/).
    """
    global LOG_DIR, QUEUE_CAP, STRICT, PROJECT_DIR, _active
    if log_dir:
        LOG_DIR = os.path.abspath(log_dir)
    if project_dir:
        PROJECT_DIR = os.path.abspath(project_dir)
    if queue_cap:
        QUEUE_CAP = int(queue_cap)
    if strict is not None:
        STRICT = bool(strict)
    os.makedirs(LOG_DIR, exist_ok=True)
    api.update_device_file(log_dir=LOG_DIR)
    _active = True
    if boot and not _booted:
        _boot(device=boot_device, handle_exit=handle_exit)


def queue_file():
    return os.path.join(LOG_DIR, QUEUE_NAME)


def _new_session():
    """Start a new session (tests): new ID, seq back to 0, BOOT due again."""
    global SESSION_ID, _seq, _booted, _shut_down, _started
    with _seq_lock:
        SESSION_ID = str(uuid.uuid4())
        _seq = 0
        _booted = False
        _shut_down = False
        _started = time.monotonic()
        _client_sent.clear()


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

def _utc_ms():
    return (datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"))


def _scrub(value):
    """Drop deny-listed keys at every depth."""
    if isinstance(value, dict):
        return {str(k): _scrub(v) for k, v in value.items()
                if not is_denied_key(k)}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    return value


def _check(code, level, data, validate):
    """
    Returns (cat, level). With validate (log.event), problems raise LogError
    in strict mode; the v1 shim only prints them.
    """
    info = CODES.get(code)
    problems = []
    if info is None:
        problems.append(f"unknown log code {code!r} (add it to codes.json)")
    if level is not None and level not in LEVELS:
        problems.append(f"unknown level {level!r} for {code}")
        level = None
    if info and validate:
        missing = [k for k in info.get("data", []) if k not in data]
        if missing:
            problems.append(f"{code} is missing data keys: {', '.join(missing)}")
    if problems:
        if STRICT and validate:
            raise LogError("; ".join(problems))
        for p in problems:
            print(f"rrkiosk.log: {p}")
    cat = info["cat"] if info else "unknown"
    return cat, level or (info["level"] if info else "INFO")


def _dumps(record):
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"),
                      default=str)
    token = api._token
    if token and token in line:             # defence in depth: never the token
        line = line.replace(token, api.token_prefix() + "...")
    return line


def _next_seq():
    global _seq
    with _seq_lock:
        _seq += 1
        return _seq


def event(code, level=None, msg=None, data=None, **kw):
    """
    Write one v2 record. Returns the record (dict).

    data / **kw: event fields, flat, with the standard keys (transponder,
    bib, uid, qr, file_id, screen, url, error, status, reason, count,
    outcome). Use data={...} for a key that clashes with a parameter name,
    e.g. data={"code": "DISPLAY_MISSING"}.
    level: DEBUG, INFO, WARN or ERROR; defaults to the code's registry level.
    DEBUG records go to the local file only and take no seq.
    """
    return _write(code, level, msg, dict(data or {}, **kw), validate=True)


def _write(code, level, msg, data, validate=True, local_name=None, local=True,
           send=True):
    code = str(code)
    cat, level = _check(code, level, data, validate)
    record = {
        "v": ENVELOPE_VERSION,
        "ts": _utc_ms(),
        "seq": None,
        "session": SESSION_ID,
        "device": api.DEVICE_ID,
        "type": api.DEVICE_TYPE,
        "fw": api.DEVICE_FW,
        "client": __version__,
        "level": level,
        "cat": cat,
        "code": code,
    }
    if msg:
        record["msg"] = " ".join(str(msg).split())
    data = _scrub(data)
    if data:
        record["data"] = data

    queued = send and level != "DEBUG"
    if queued:
        record["seq"] = _next_seq()
    else:
        del record["seq"]
    line = _dumps(record)
    print("LOG", line)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        if local:
            name = re.sub(r"[^A-Za-z0-9_-]", "_", local_name or level)
            with open(os.path.join(LOG_DIR, f"{name}.txt"), "a",
                      encoding="utf-8") as f:
                f.write(line + "\n")
        if queued:
            enqueue(line)
    except OSError as e:
        print(f"rrkiosk.log: could not write log: {e}")
    return record


def _client_event(code, level=None, msg=None, **data):
    """A record the client writes itself. Skipped if log isn't configured in
    this process (e.g. the rrkiosk CLI)."""
    if not _active:
        return None
    _client_sent[code] = time.monotonic()
    try:
        return event(code, level, msg, **data)
    except LogError as e:          # a client bug must not crash a sender thread
        print(f"rrkiosk.log: {e}")
        return None


# ---------------------------------------------------------------------------
# BOOT, SHUTDOWN and updates
# ---------------------------------------------------------------------------

def _count_lines(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return sum(1 for l in f if l.strip())
    except OSError:
        return 0


def _queue_lengths():
    try:
        d = api.read_device_file()
    except (OSError, ValueError):
        d = {}
    q = {"logs": queue_length(), "passings": 0, "uploads": 0}
    if d.get("passings_dir"):
        q["passings"] = _count_lines(os.path.join(d["passings_dir"],
                                                  "passings_queue.txt"))
    if d.get("uploads_dir"):
        try:
            q["uploads"] = sum(1 for n in os.listdir(d["uploads_dir"])
                               if n.endswith(".json"))
        except OSError:
            pass
    return q


def update_marker_path(token_file=None):
    """The launcher's update marker sits next to the token (and device.json)."""
    return os.path.join(os.path.dirname(token_file or api.TOKEN_FILE) or ".",
                        UPDATE_MARKER)


def _take_update_marker():
    path = update_marker_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            marker = json.load(f)
    except (OSError, ValueError):
        return None
    try:
        os.remove(path)
    except OSError:
        pass
    return marker if isinstance(marker, dict) else None


def boot(device=None, handle_exit=True):
    """
    Write BOOT. configure() calls this; call it yourself only after
    configure(boot=False), before any other record. Also writes
    UPDATE_APPLIED / UPDATE_FAILED if the launcher left an update marker.
    """
    global _booted
    if _booted:
        return None
    _booted = True
    marker = _take_update_marker()
    uptime = sysinfo.system_uptime()
    if marker and not marker.get("failed"):
        boot_reason = "update"
    elif uptime is None:
        boot_reason = "unknown"
    elif uptime < POWER_ON_UPTIME:
        boot_reason = "power_on"
    else:
        boot_reason = "service_restart"

    git = sysinfo.git_info(PROJECT_DIR)
    data = {
        "hw": api.DEVICE_HW,
        "serial": sysinfo.serial(),
        "os": sysinfo.os_name(),
        "kernel": sysinfo.kernel(),
        "python": sysinfo.python(),
        "ip": sysinfo.ip(),
        "mac": sysinfo.mac(),
        "paired": api.has_token(),
        "boot_reason": boot_reason,
        "queue": _queue_lengths(),
        "branch": git["branch"],
        "commit": git["commit"],
        "dirty": git["dirty"],
    }
    if device:
        data["device"] = device
    record = _client_event("BOOT", **data)

    if marker:
        fields = {k: v for k, v in marker.items() if k not in ("failed", "at")}
        if marker.get("failed"):
            fields.setdefault("reason", "unknown")
            fields.setdefault("rolled_back", False)
            _client_event("UPDATE_FAILED", **fields)
        else:
            fields.setdefault("branch", git["branch"])    # marker from an older client
            _client_event("UPDATE_APPLIED", **{"from": None, "to": None, **fields})

    if handle_exit:
        _install_exit_hooks()
    return record


_boot = boot        # configure()'s `boot` parameter hides the function there


def shutdown(reason="exit"):
    """Write SHUTDOWN once per session (atexit and SIGTERM call this too)."""
    global _shut_down
    if _shut_down or not _active or not _booted:
        return None
    _shut_down = True
    return _client_event("SHUTDOWN", reason=reason,
                         uptime_s=round(time.monotonic() - _started, 1))


def _on_sigterm(signum, frame):
    shutdown("sigterm")
    # Then die exactly as before the handler existed.
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTERM)


def _install_exit_hooks():
    global _exit_hooks_installed
    if _exit_hooks_installed:
        return
    _exit_hooks_installed = True
    atexit.register(shutdown, "exit")
    try:
        if (threading.current_thread() is threading.main_thread()
                and signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, None)):
            signal.signal(signal.SIGTERM, _on_sigterm)
    except (ValueError, OSError, AttributeError):
        pass


def _write_marker(project_dir, marker):
    path = update_marker_path(tokendir.choose_token_file(project_dir))
    marker["at"] = _utc_ms()
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(marker, f)
        os.replace(tmp, path)
        return path
    except OSError as e:
        print(f"rrkiosk.log: could not write {path}: {e}")
        return None


def record_update(project_dir, from_rev, to_rev, client_from=None,
                  client_to=None, branch=None):
    """
    For launchers, after a pull that changed HEAD: the service logs
    UPDATE_APPLIED right after its next BOOT (and BOOT has boot_reason
    "update"). Needs no configure(). branch defaults to the branch
    project_dir is on now, so a move from stable to main shows in the log.
    """
    if branch is None:
        branch = sysinfo.git_info(project_dir)["branch"]
    return _write_marker(project_dir, {
        "from": from_rev, "to": to_rev, "branch": branch,
        "client_from": client_from, "client_to": client_to})


def record_update_failed(project_dir, reason, rolled_back):
    """For launchers: the service logs UPDATE_FAILED after its next BOOT."""
    return _write_marker(project_dir, {
        "failed": True, "reason": reason, "rolled_back": bool(rolled_back)})


# ---------------------------------------------------------------------------
# Events reported by rrkiosk.api
# ---------------------------------------------------------------------------

def _settings_changed(old, new, etag, source):
    old, new = old or {}, new or {}
    changed = sorted(k for k in {**old, **new}
                     if (k in old) != (k in new) or old.get(k) != new.get(k))
    values = {k: new.get(k) for k in changed if not is_secret_setting(k)}
    _client_event("SETTINGS_CHANGED", source=source, etag=etag,
                  changed=changed, values=values)


def _on_api_event(name, **v):
    if name == "paired":
        _client_event("PAIRED", account=v.get("account", ""),
                      method=v.get("method", "screen"), label=v.get("label", ""))
    elif name == "token_revoked":
        _client_event("TOKEN_REVOKED", reason=v["reason"], error=v.get("error"),
                      status=v.get("status"))
    elif name == "settings_changed":
        _settings_changed(v.get("old"), v.get("new"), v.get("etag"),
                          v.get("source", "heartbeat"))
    elif name == "server_unreachable":
        _client_event("SERVER_UNREACHABLE", since=v["since"], error=v["error"],
                      status=v.get("status"))
    elif name == "server_restored":
        _client_event("SERVER_RESTORED", down_s=v["down_s"])


api.add_listener(_on_api_event)


# ---------------------------------------------------------------------------
# v1 shim
# ---------------------------------------------------------------------------

def _clean(value):
    """v1 fields must not contain ';' or line breaks."""
    return (str(value if value is not None else "")
            .replace(";", ",").replace("\r", " ").replace("\n", " "))


def build_line(log_type, log_code, details="", transponder_id="", qr_id="",
               uid="", user_id="0"):
    """The v1 11-field line (kept for firmwares and tests that build one)."""
    utc_now = datetime.now(timezone.utc).isoformat()
    fields = [utc_now, api.DEVICE_ID, user_id, SESSION_ID, api.DEVICE_TYPE,
              log_type, log_code, transponder_id, qr_id, uid, details]
    return ";".join(_clean(f) for f in fields)


def _snake(key):
    key = _LEGACY["keys"].get(key, key)
    key = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    return re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_") or "value"


_KV_RE = re.compile(r"^[A-Za-z0-9_.-]+=\S*$")


def parse_details(details):
    """v1 details -> dict: a JSON object, key=value pairs, or {"details": text}."""
    text = str(details if details is not None else "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {_snake(k): v for k, v in obj.items()}
        except ValueError:
            pass
    parts = text.split()
    if all(_KV_RE.match(p) for p in parts):
        return {_snake(k): v for k, v in (p.split("=", 1) for p in parts)}
    return {"details": text}


def map_v1(log_type, log_code, details="", transponder_id="", qr_id="", uid=""):
    """
    Map a v1 call onto (code, level, data) with the "legacy" table in
    codes.json. The server converts v1 lines with the same table.
    """
    log_type = str(log_type or "INFO").strip().upper()
    code = str(log_code or "").strip().upper()
    data = parse_details(details)
    for col, value in (("transponder_id", transponder_id), ("qr_id", qr_id),
                       ("uid", uid)):
        if value not in (None, ""):
            data[_LEGACY["columns"][col]] = value

    level = {"WARNING": "WARN", "ERR": "ERROR"}.get(log_type, log_type)

    by_type = _LEGACY["types"].get(log_type)
    if by_type:
        reasons = [r.strip() for r in code.split(",") if r.strip()]
        ok = reasons == [by_type["ok_code"]]
        data["outcome"] = "ok" if ok else "rejected"
        if not ok:
            data["reasons"] = reasons
        data["v1_code"] = code
        return (by_type["code"],
                "INFO" if ok else by_type.get("level_rejected", "WARN"), data)

    if level not in LEVELS:
        data["v1_type"] = log_type
        level = "INFO"

    m = _LEGACY["codes"].get(code)
    if m:
        if m["code"] != code or "outcome" in m:
            data["v1_code"] = code
        if "outcome" in m:
            data["outcome"] = m["outcome"]
        level = m.get("level", level)
        code = m["code"]

    if code == "TOKEN_REVOKED" and "reason" not in data:
        text = str(data.pop("details", ""))
        data["reason"] = ("device_mismatch" if "device_mismatch" in text
                          else "unauthorized")
        if text and text != "device_mismatch":
            data["error"] = text
    if code == "SETTINGS_CHANGED" and isinstance(data.get("changed"), str):
        data["changed"] = [k for k in data["changed"].split(",") if k]
    return code, level, data


def log_event(log_type, log_code, details="", transponder_id="", qr_id="",
              uid="", local=True):
    """
    v1 call, kept so firmwares keep working unchanged: maps onto a v2 record
    (see map_v1) and returns its JSON line. The local copy still goes to
    {log_type}.txt; local=False skips it.

    BOOT / SESSION_START after the client's own BOOT is written as
    BOOT_DETAILS. A shared code the client already sent in the last 60 s
    (PAIRED, TOKEN_REVOKED, SETTINGS_CHANGED, ...) is kept local only, so the
    server doesn't get it twice.
    """
    code, level, data = map_v1(log_type, log_code, details, transponder_id,
                               qr_id, uid)
    if code == "BOOT" and _booted:
        code = "BOOT_DETAILS"
    sent_at = _client_sent.get(code)
    send = not (sent_at is not None
                and time.monotonic() - sent_at < SHIM_DEDUP_SECONDS)
    record = _write(code, level, None, data, validate=False,
                    local_name=_clean(log_type) or level, local=local, send=send)
    return _dumps(record)


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------

def _read_queue():
    try:
        with open(queue_file(), "r", encoding="utf-8", errors="replace") as f:
            return [l.rstrip("\n") for l in f if l.strip()]
    except FileNotFoundError:
        return []


def _write_queue(lines):
    tmp = queue_file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.writelines(l + "\n" for l in lines)
    os.replace(tmp, queue_file())


def enqueue(line):
    """Queue an already-built line for sending."""
    global _appends_since_trim
    dropped = 0
    with _queue_lock:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(queue_file(), "a", encoding="utf-8") as f:
            f.write(line + "\n")
        _appends_since_trim += 1
        if _appends_since_trim >= 500:
            _appends_since_trim = 0
            lines = _read_queue()
            if len(lines) > QUEUE_CAP:
                dropped = len(lines) - QUEUE_CAP
                _write_queue(lines[-QUEUE_CAP:])   # drop the oldest first
    _wake.set()
    if dropped:
        _client_event("LOG_QUEUE_TRIMMED", dropped=dropped, cap=QUEUE_CAP)


def _is_v2(line):
    return line.startswith("{")


def _peek(n):
    """The first run of up to n queued lines that share one format."""
    with _queue_lock:
        lines = _read_queue()[:n]
    if not lines:
        return lines
    fmt = _is_v2(lines[0])
    for i, l in enumerate(lines):
        if _is_v2(l) != fmt:
            return lines[:i]
    return lines


def _drop_head(sent_lines):
    """Remove sent lines from the head of the queue (if still there)."""
    with _queue_lock:
        lines = _read_queue()
        n = len(sent_lines)
        if lines[:n] == sent_lines:
            _write_queue(lines[n:])
        else:
            # Queue was trimmed while sending: remove whatever matches.
            sent = set(sent_lines)
            _write_queue([l for l in lines if l not in sent])


def queue_length():
    with _queue_lock:
        return len(_read_queue())


def queue_counts():
    """{"v1": n, "v2": n}: lines waiting in the queue, by format."""
    with _queue_lock:
        lines = _read_queue()
    v2 = sum(1 for l in lines if _is_v2(l))
    return {"v1": len(lines) - v2, "v2": v2}


# ---------------------------------------------------------------------------
# Sender
# ---------------------------------------------------------------------------

class LogSender(threading.Thread):
    """
    Sends queued log lines with POST /logs: v2 records as
    application/x-ndjson, v1 lines as text/plain, never mixed in one batch.

    Sends only while the device has a token; before pairing the queue just
    grows (capped), and is sent once the device is paired.
    """

    def __init__(self, stop_event=None):
        super().__init__(daemon=True, name="rrkiosk-LogSender")
        self.stop_event = stop_event or threading.Event()

    def run(self):
        delays = api.backoff_delays()
        batch_size = BATCH_SIZE
        pending = None      # (lines, idempotency_key) kept across retries

        while not self.stop_event.is_set():
            if not api.has_token():
                self.stop_event.wait(SEND_INTERVAL)
                continue

            if pending is None:
                lines = _peek(batch_size)
                if not lines:
                    _wake.wait(SEND_INTERVAL)
                    _wake.clear()
                    continue
                pending = (lines, api.new_idempotency_key())

            lines, key = pending
            try:
                api.send_logs(lines, key, ndjson=_is_v2(lines[0]))
                _drop_head(lines)
                pending = None
                batch_size = BATCH_SIZE
                delays = api.backoff_delays()
                continue    # more may be waiting: send straight away
            except api.AuthError:
                # The firmware's heartbeat handles re-pairing; keep the batch.
                self.stop_event.wait(SEND_INTERVAL)
            except api.ApiError as e:
                if e.status == 413 and len(lines) > 1:
                    batch_size = max(1, len(lines) // 2)
                    pending = None
                elif e.status in (400, 403):
                    # Malformed batch / not allowed: drop it, keep a note.
                    print(f"LogSender: dropped {len(lines)} lines: {e.code} {e.message}")
                    _drop_head(lines)
                    pending = None
                    # Not for a batch holding a rejection note, or a server
                    # that refuses everything would loop forever.
                    if not any('"code":"LOG_BATCH_REJECTED"' in l for l in lines):
                        _client_event("LOG_BATCH_REJECTED", status=e.status,
                                      error=e.code, count=len(lines))
                elif e.retry_after:
                    self.stop_event.wait(e.retry_after)
                else:
                    self.stop_event.wait(next(delays))


def wake_sender():
    _wake.set()
