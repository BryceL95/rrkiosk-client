"""
rrkiosk.api - calls to the RRdev Kiosk REST API (/kiosk/api/v1).

Rules (from "Kiosk firmware: REST API and pairing migration"):
  * HTTPS only, certificate checking always on (never verify=False).
  * Every call has timeout=(5, 15).
  * The token never goes into a URL, log line, screen or error report.
    Only token_prefix() (first 12 characters) may be logged.
  * The token file is written atomically with mode 0600.

Call configure() once at start-up, before any other function.

Events for the log (PAIRED, TOKEN_REVOKED, SETTINGS_CHANGED, SERVER_UNREACHABLE,
SERVER_RESTORED) are reported to listeners added with add_listener(); rrkiosk.log
registers one, so this module never imports it.
"""

import hashlib
import json
import os
import random
import re
import threading
import time
import uuid
from datetime import datetime, timezone

import requests

from . import __version__

API_BASE = "https://rrdev.brycelongacre.com/kiosk/api/v1"
TIMEOUT = (5, 15)

DEVICE_ID = None
DEVICE_TYPE = None
DEVICE_FW = None
DEVICE_HW = None

TOKEN_FILE = "/etc/rrkiosk/token"
SETTINGS_CACHE = os.path.abspath("settings_cache.json")

VALID_TYPES = ("transponder", "presenter", "checkin", "relay", "dualslalom")

PATH_PART_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SAFE_ID_BAD = re.compile(r"[^A-Za-z0-9_-]")

_token = None
_token_mtime = None
_token_lock = threading.Lock()
_cache_lock = threading.Lock()
_device_file_lock = threading.Lock()
_local = threading.local()          # one requests.Session per thread
_base_headers = {}

UNREACHABLE_AFTER = 300             # s of failed heartbeats before SERVER_UNREACHABLE

_listeners = []
_revoked_token = None               # token already reported as TOKEN_REVOKED
_down_lock = threading.Lock()
_down_since = None                  # (wall time, monotonic) of the first failure
_down_reported = False


# ---------------------------------------------------------------------------
# Listeners
# ---------------------------------------------------------------------------

def add_listener(fn):
    """fn(event, **values) is called for: paired, token_revoked,
    settings_changed, server_unreachable, server_restored."""
    if fn not in _listeners:
        _listeners.append(fn)


def remove_listener(fn):
    if fn in _listeners:
        _listeners.remove(fn)


def _notify(event, **values):
    for fn in list(_listeners):
        try:
            fn(event, **values)
        except Exception as e:
            print(f"rrkiosk: listener error on {event}: {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def configure(device_id, device_type, fw, hw, token_file=None,
              settings_cache=None, api_base=None, write_device_file=True):
    """
    Set up the device identity and file locations. Also writes device.json
    next to the token file (never the token itself) so `python -m rrkiosk
    pair` pairs as exactly this device.
    """
    global DEVICE_ID, DEVICE_TYPE, DEVICE_FW, DEVICE_HW
    global TOKEN_FILE, SETTINGS_CACHE, API_BASE, _base_headers
    global _revoked_token, _down_since, _down_reported

    if device_type not in VALID_TYPES:
        raise ValueError(f"Unknown device type: {device_type}")

    DEVICE_ID = device_id
    DEVICE_TYPE = device_type
    DEVICE_FW = fw
    DEVICE_HW = (hw or "unknown").strip().rstrip("\x00")
    if token_file:
        TOKEN_FILE = os.path.abspath(token_file)
    if settings_cache:
        SETTINGS_CACHE = os.path.abspath(settings_cache)
    if api_base:
        API_BASE = api_base.rstrip("/")

    _base_headers = {
        "X-Device-ID": DEVICE_ID,
        "X-Device-Type": DEVICE_TYPE,
        "User-Agent": f"rrkiosk-{DEVICE_TYPE}/{DEVICE_FW} rrkiosk-client/{__version__}",
    }
    _revoked_token = None
    with _down_lock:
        _down_since, _down_reported = None, False
    load_token()
    if write_device_file:
        update_device_file(
            device_id=DEVICE_ID, type=DEVICE_TYPE, fw=DEVICE_FW, hw=DEVICE_HW,
            api_base=API_BASE, token_file=TOKEN_FILE,
            settings_cache=SETTINGS_CACHE, client_version=__version__)


def device_file_path():
    return os.path.join(os.path.dirname(TOKEN_FILE) or ".", "device.json")


def read_device_file(path=None):
    path = path or device_file_path()
    with open(path, "r") as f:
        return json.load(f)


def update_device_file(**values):
    """Merge values into device.json (next to the token file). Best effort."""
    path = device_file_path()
    with _device_file_lock:
        try:
            data = read_device_file(path)
        except (FileNotFoundError, ValueError):
            data = {}
        new = dict(data, **values)
        if new == data:
            return
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(new, f, indent=2)
            os.replace(tmp, path)
        except OSError as e:
            print(f"rrkiosk: could not write {path}: {e}")


def configure_from_device_file(path):
    """Used by the CLI: configure exactly as the running service did."""
    d = read_device_file(path)
    configure(d["device_id"], d["type"], d.get("fw", "0.0.0"),
              d.get("hw", "unknown"), token_file=d["token_file"],
              settings_cache=d.get("settings_cache"),
              api_base=d.get("api_base"), write_device_file=False)
    return d


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class ApiError(Exception):
    """An error reply from the server, or no reply at all (status None)."""

    def __init__(self, status, code, message="", retry_after=None):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after

    @property
    def retryable(self):
        """5xx, 429 and network failures are worth retrying."""
        return self.status is None or self.status >= 500 or self.status == 429


class AuthError(ApiError):
    """401: token missing, invalid or revoked. Delete the token and pair."""


class DeviceMismatch(ApiError):
    """403 device_mismatch: the token belongs to another device."""


class RateLimited(ApiError):
    """429: wait retry_after seconds."""


def _raise_for(resp):
    code, message = "http_error", resp.reason or ""
    try:
        err = resp.json().get("error", {})
        code = err.get("code", code)
        message = err.get("message", message)
    except (ValueError, AttributeError):
        pass

    retry_after = None
    if "Retry-After" in resp.headers:
        try:
            retry_after = float(resp.headers["Retry-After"])
        except ValueError:
            retry_after = None

    if resp.status_code == 401:
        raise AuthError(401, code, message)
    if resp.status_code == 403 and code == "device_mismatch":
        raise DeviceMismatch(403, code, message)
    if resp.status_code == 429:
        raise RateLimited(429, code, message, retry_after or 60)
    raise ApiError(resp.status_code, code, message, retry_after)


def backoff_delays(start=5, cap=300):
    """Yield growing waits: 5, 10, 20 ... capped at 5 min, with +-20% jitter."""
    delay = start
    while True:
        yield delay * random.uniform(0.8, 1.2)
        delay = min(delay * 2, cap)


# ---------------------------------------------------------------------------
# Token
# ---------------------------------------------------------------------------

def _file_mtime(path):
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return None


def load_token():
    global _token, _token_mtime
    with _token_lock:
        _token_mtime = _file_mtime(TOKEN_FILE)
        try:
            with open(TOKEN_FILE, "r") as f:
                _token = f.read().strip() or None
        except FileNotFoundError:
            _token = None
        except PermissionError:
            print(f"rrkiosk: cannot read {TOKEN_FILE}")
            _token = None
    return _token


def _refresh_token():
    """Reload the token if another process (rrkiosk pair) changed the file."""
    if _file_mtime(TOKEN_FILE) != _token_mtime:
        old = _token
        new = load_token()
        if new and new != old:
            # Saved by `rrkiosk pair`, which leaves the account in device.json.
            try:
                d = read_device_file()
            except (OSError, ValueError):
                d = {}
            _notify("paired", account=d.get("paired_account", ""),
                    label=d.get("paired_label", ""), method="cli")


def save_token(token):
    global _token, _token_mtime
    directory = os.path.dirname(TOKEN_FILE) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = TOKEN_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, TOKEN_FILE)
    with _token_lock:
        _token = token
        _token_mtime = _file_mtime(TOKEN_FILE)


def clear_token():
    global _token, _token_mtime
    with _token_lock:
        _token = None
        try:
            os.remove(TOKEN_FILE)
        except FileNotFoundError:
            pass
        _token_mtime = None


def has_token():
    _refresh_token()
    return _token is not None


def token_prefix():
    """The only part of the token that may appear in logs."""
    return _token[:12] if _token else "(none)"


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _session():
    s = getattr(_local, "session", None)
    if s is None:
        s = requests.Session()
        _local.session = s
    return s


def _request(method, path, auth=True, **kwargs):
    headers = dict(_base_headers)
    headers.update(kwargs.pop("headers", {}))
    if auth:
        _refresh_token()
        with _token_lock:
            token = _token
        if not token:
            raise AuthError(401, "token_missing", "No token on this device")
        headers["Authorization"] = f"Bearer {token}"
    try:
        resp = _session().request(method, API_BASE + path, headers=headers,
                                  timeout=TIMEOUT, **kwargs)
    except requests.RequestException as e:
        # Never include the request (it carries the token) in the error.
        raise ApiError(None, "network_error", type(e).__name__) from None
    if resp.status_code >= 400:
        try:
            _raise_for(resp)
        except (AuthError, DeviceMismatch) as e:
            if auth:
                _token_refused(token, e)
            raise
    return resp


def _token_refused(token, e):
    """Report TOKEN_REVOKED once per token, however many calls are refused."""
    global _revoked_token
    with _token_lock:
        if token == _revoked_token:
            return
        _revoked_token = token
    reason = "device_mismatch" if isinstance(e, DeviceMismatch) else "unauthorized"
    _notify("token_revoked", reason=reason, error=e.code, status=e.status)


# ---------------------------------------------------------------------------
# Pairing
# ---------------------------------------------------------------------------

def pair_start():
    resp = _request("POST", "/pair/start", auth=False, json={
        "device_id": DEVICE_ID,
        "type": DEVICE_TYPE,
        "fw": DEVICE_FW,
        "hw": DEVICE_HW,
    })
    return resp.json()


def pair_poll(poll_secret):
    resp = _request("POST", "/pair/poll", auth=False,
                    json={"poll_secret": poll_secret})
    return resp.status_code, resp.json()


def format_code(code):
    """7K4Q9MXT -> 7K4Q-9MXT (leaves already formatted codes alone)."""
    code = (code or "").upper()
    if len(code) == 8 and "-" not in code:
        return f"{code[:4]}-{code[4:]}"
    return code


def pair(stop_event=None, method="screen"):
    """
    Generator that runs pairing until a token is saved.

    Yields UI states:
      ("code", "7K4Q-9MXT", expires_at_epoch)
      ("error", message, retry_in_seconds)
      ("paired", account_name, label)

    The poll secret stays in this generator's memory only. Stops early (and
    returns) if a token appears from elsewhere, e.g. `rrkiosk pair`.
    method ("screen" or "cli") goes into the PAIRED log record.
    """
    delays = backoff_delays()
    while not (stop_event and stop_event.is_set()):
        try:
            start = pair_start()
        except ApiError as e:
            wait = e.retry_after if e.retry_after else next(delays)
            yield ("error", e.message or e.code, wait)
            if _sleep(wait, stop_event):
                return
            continue

        delays = backoff_delays()
        poll_secret = start["poll_secret"]
        expires_at = time.time() + float(start.get("expires_in", 600))
        interval = float(start.get("poll_interval", 5))
        yield ("code", format_code(start["code"]), expires_at)

        while time.time() < expires_at:
            if _sleep(interval, stop_event):
                return
            if has_token():
                return              # paired by another process
            try:
                status, body = pair_poll(poll_secret)
            except ApiError as e:
                if e.status in (400, 404, 410):
                    break           # code expired or unknown: get a new one
                if e.retry_after:
                    if _sleep(e.retry_after, stop_event):
                        return
                continue            # network trouble: keep polling the same code
            if status == 200 and body.get("status") == "paired":
                if method == "cli":
                    # Before the token, so the running service finds the
                    # account when it picks the token up and logs PAIRED.
                    update_device_file(paired_account=body.get("account_name", ""),
                                       paired_label=body.get("label", ""))
                save_token(body["token"])
                _notify("paired", account=body.get("account_name", ""),
                        label=body.get("label", ""), method=method)
                yield ("paired", body.get("account_name", ""),
                       body.get("label", ""))
                return
        # Code expired: loop round and request a new one straight away.


def _sleep(seconds, stop_event):
    """Sleep; returns True if stop_event was set."""
    if stop_event:
        return stop_event.wait(seconds)
    time.sleep(seconds)
    return False


# ---------------------------------------------------------------------------
# Settings cache
# ---------------------------------------------------------------------------

def load_cached_settings():
    """Returns (settings, etag). settings is {} when there is no cache."""
    with _cache_lock:
        try:
            with open(SETTINGS_CACHE, "r") as f:
                data = json.load(f)
            return data.get("settings") or {}, data.get("etag")
        except (FileNotFoundError, ValueError):
            return {}, None


def _save_cached_settings(settings, etag):
    with _cache_lock:
        tmp = SETTINGS_CACHE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"settings": settings, "etag": etag,
                       "saved": time.time()}, f)
        os.replace(tmp, SETTINGS_CACHE)


def _settings_reply(resp, source):
    """Handles 200 / 304 for /heartbeat and /settings. Returns (settings, changed)."""
    cached, _ = load_cached_settings()
    if resp.status_code == 304:
        return cached, False
    body = resp.json()
    settings = body.get("settings") or {}
    etag = resp.headers.get("ETag")
    _save_cached_settings(settings, etag)
    changed = settings != cached
    if changed:
        _notify("settings_changed", old=cached, new=settings, etag=etag,
                source=source)
    return settings, changed


def _etag_header():
    _, etag = load_cached_settings()
    return {"If-None-Match": etag} if etag else {}


# ---------------------------------------------------------------------------
# Heartbeat / settings / logs / passings
# ---------------------------------------------------------------------------

# Heartbeat fields the client sets itself; extra= can't replace them.
_HEARTBEAT_OWN = ("fw", "hw", "ip", "timestamp", "fileID")


def heartbeat(ip, file_id=None, extra=None):
    """
    POST /heartbeat. Returns (settings, changed).

    extra: a dict of firmware fields merged into the body (the Relay's
    ports, clock, settings_applied). The server ignores fields it does not
    know. Keys the client sets itself (fw, hw, ip, timestamp, fileID) are
    not overwritten.
    """
    body = {k: v for k, v in (extra or {}).items() if k not in _HEARTBEAT_OWN}
    body.update({
        "fw": DEVICE_FW,
        "hw": DEVICE_HW,
        "ip": ip,
        "timestamp": time.time(),
    })
    if file_id is not None:
        body["fileID"] = file_id
    try:
        resp = _request("POST", "/heartbeat", json=body, headers=_etag_header())
    except ApiError as e:
        if e.status is None or e.status >= 500:
            _heartbeat_failed(e)
        else:
            _heartbeat_ok()         # the server answered
        raise
    _heartbeat_ok()
    return _settings_reply(resp, "heartbeat")


def _heartbeat_failed(e):
    """SERVER_UNREACHABLE once heartbeats have failed for UNREACHABLE_AFTER s."""
    global _down_since, _down_reported
    with _down_lock:
        if _down_since is None:
            _down_since = (datetime.now(timezone.utc), time.monotonic())
        if _down_reported or time.monotonic() - _down_since[1] < UNREACHABLE_AFTER:
            return
        _down_reported = True
        since = _down_since[0]
    _notify("server_unreachable",
            since=since.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            error=e.code, status=e.status)


def _heartbeat_ok():
    global _down_since, _down_reported
    with _down_lock:
        reported, since = _down_reported, _down_since
        _down_since, _down_reported = None, False
    if reported:
        _notify("server_restored", down_s=round(time.monotonic() - since[1], 1))


def get_settings():
    """GET /settings without recording a heartbeat. Returns (settings, changed)."""
    resp = _request("GET", "/settings", headers=_etag_header())
    return _settings_reply(resp, "settings")


def get_device():
    return _request("GET", "/device").json()


def new_idempotency_key():
    return str(uuid.uuid4())


def send_logs(lines, idempotency_key, ndjson=None):
    """
    POST /logs. lines: list of log lines (max 100), all of one format.
    v2 records (JSON objects) go as application/x-ndjson, v1 ';' lines as
    text/plain. ndjson=None detects the format from the lines.
    Returns the accepted count.
    """
    if ndjson is None:
        ndjson = all(l.startswith("{") for l in lines)
    ctype = "application/x-ndjson" if ndjson else "text/plain; charset=utf-8"
    resp = _request("POST", "/logs",
                    data="\n".join(lines).encode("utf-8"),
                    headers={"Content-Type": ctype,
                             "Idempotency-Key": idempotency_key})
    return resp.json().get("accepted", len(lines))


def device_capabilities(device=None):
    """
    The "capabilities" list from GET /device (e.g. ["heartbeat", "logs",
    "passings", "uploads:signatures"]), or None if the server doesn't send one.
    None means: start the senders anyway and go by their 403/404 replies.
    """
    device = get_device() if device is None else device
    caps = device.get("capabilities")
    return list(caps) if isinstance(caps, list) else None


def safe_id(value, max_len=64, default="default"):
    """
    Make a value safe for a fileId or an upload path part: every character
    outside A-Z a-z 0-9 _ - becomes '-', cut to max_len. Empty -> default.
    Check-in uses safe_id(CompDayKey, 54) so f"{cdk}_{n}" stays within 64.
    """
    value = SAFE_ID_BAD.sub("-", str(value if value is not None else ""))
    return value[:max_len] or default


def send_passings(file_id, lines, idempotency_key):
    """
    POST /passings/{fileId} (Relay, DualSlalom and CheckIn, max 500 lines).
    201 and 202 both count as delivered: the server retries forwarding itself.
    Returns the reply body. Use rrkiosk.passings for the durable queue.
    """
    resp = _request("POST", f"/passings/{file_id}",
                    data="\n".join(lines).encode("utf-8"),
                    headers={"Content-Type": "text/plain; charset=utf-8",
                             "Idempotency-Key": idempotency_key})
    return resp.json()


def upload(kind, path_parts, body, headers, idempotency_key):
    """
    PUT /uploads/{kind}/{part}/{part}... with the raw file as the body.

    headers: Content-Type and the metadata headers (X-Captured-At, ...).
    X-Content-SHA256 is computed here from the body. Every path part must match
    ^[A-Za-z0-9_-]{1,64}$ (use safe_id()). Returns (status, reply body):
    201 = new object, 200 = an existing one replaced. Use rrkiosk.uploads for
    the durable queue.
    """
    for part in [kind, *path_parts]:
        if not PATH_PART_RE.match(str(part)):
            raise ValueError(f"Invalid upload path part: {part!r}")
    h = dict(headers or {})
    h["X-Content-SHA256"] = hashlib.sha256(body).hexdigest()
    h["Idempotency-Key"] = idempotency_key
    resp = _request("PUT", "/uploads/" + "/".join(str(p) for p in [kind, *path_parts]),
                    data=body, headers=h)
    try:
        reply = resp.json()
    except ValueError:
        reply = {}
    return resp.status_code, reply
