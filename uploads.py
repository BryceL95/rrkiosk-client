"""
rrkiosk.uploads - durable file upload queue (e.g. check-in signatures).

Files go to S3 through the server (PUT /uploads/{kind}/{...}); devices hold
no AWS credentials. Uploads must never block the kiosk or be lost:
  1. record_upload() copies the file into {queue_dir} with a JSON sidecar
     holding its path, metadata, SHA-256 and Idempotency-Key (both fsync'd,
     the sidecar written last, so a half-written item is never sent).
  2. One UploadSender thread sends items oldest first, one at a time. The key
     is fixed in the sidecar, so a retry after a reboot never makes a second
     copy on the server.
  3. An item is removed only after a 200/201 whose sha256 matches the file.
  4. 400, 413 and a sha256 mismatch move it to {queue_dir}/failed/ and log
     UPLOAD_FAILED (kind, id, reason).
     404 means the endpoint isn't deployed yet: retry every 10 minutes.

Usage:
    from rrkiosk import api, uploads
    uploads.configure(queue_dir="/home/pi/checkin/uploads")
    uploads.UploadSender().start()
    uploads.record_upload(
        "signatures", [api.safe_id(comp_day_key), api.safe_id(uid)],
        "/home/pi/checkin/signatures/a3f1c2.png",
        {"X-Captured-At": "2026-12-15T14:03:24.900Z", "X-Transponder": "ZHDCE55",
         "X-Bib": "1043", "X-Comp-Day-Key": comp_day_key})
"""

import glob
import hashlib
import json
import mimetypes
import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote

from . import api, log

QUEUE_DIR = os.path.abspath("uploads")
SEND_INTERVAL = 2
NOT_DEPLOYED_RETRY = 600        # 404: endpoint not live yet, retry every 10 min

META_NAME_RE = re.compile(r"^X-[A-Za-z0-9-]{1,64}$")
RESERVED_HEADERS = {"x-device-id", "x-device-type", "x-content-sha256"}
# Header values are percent-encoded outside printable ASCII; '%' itself too,
# so the server can always percent-decode them.
HEADER_SAFE = "".join(chr(c) for c in range(0x20, 0x7F) if chr(c) != "%")

_queue_lock = threading.Lock()
_wake = threading.Event()
_counter = 0


def configure(queue_dir=None):
    """Set the queue folder and clear half-written items left by a crash."""
    global QUEUE_DIR
    if queue_dir:
        QUEUE_DIR = os.path.abspath(queue_dir)
    os.makedirs(failed_dir(), exist_ok=True)
    with _queue_lock:
        for path in glob.glob(os.path.join(QUEUE_DIR, "*.tmp")):
            _remove(path)
        for data in glob.glob(os.path.join(QUEUE_DIR, "*.data")):
            if not os.path.exists(data[:-len(".data")] + ".json"):
                _remove(data)
    api.update_device_file(uploads_dir=QUEUE_DIR)


def failed_dir():
    return os.path.join(QUEUE_DIR, "failed")


class InvalidUpload(ValueError):
    pass


def encode_header_value(value):
    """'HYX/SAT ü' -> 'HYX/SAT %C3%BC' (printable ASCII except '%' kept)."""
    return quote(str(value if value is not None else ""), safe=HEADER_SAFE)


def record_upload(kind, path_parts, file_path, meta=None, content_type=None):
    """
    Queue a copy of file_path for PUT /uploads/{kind}/{path_parts...}.

    path_parts: already safe (api.safe_id()), each ^[A-Za-z0-9_-]{1,64}$.
    meta: {"X-Captured-At": ..., ...} sent as headers; values may be any text.
    content_type: defaults from the file extension (.png -> image/png).
    Returns the queued item's id. Raises InvalidUpload or OSError.
    """
    global _counter
    parts = [str(p) for p in path_parts]
    for part in [kind, *parts]:
        if not api.PATH_PART_RE.match(str(part)):
            raise InvalidUpload(f"Invalid upload path part: {part!r}")
    if not parts:
        raise InvalidUpload("No upload path parts")
    headers = {}
    for name, value in (meta or {}).items():
        if not META_NAME_RE.match(name) or name.lower() in RESERVED_HEADERS:
            raise InvalidUpload(f"Invalid metadata header: {name!r}")
        headers[name] = encode_header_value(value)
    content_type = (content_type or mimetypes.guess_type(file_path)[0]
                    or "application/octet-stream")

    with open(file_path, "rb") as f:
        body = f.read()

    with _queue_lock:
        os.makedirs(QUEUE_DIR, exist_ok=True)
        _counter += 1
        item_id = f"{time.time_ns():020d}-{_counter:06d}"
        sidecar = {
            "id": item_id,
            "kind": str(kind),
            "path_parts": parts,
            "content_type": content_type,
            "headers": headers,
            "size": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "key": api.new_idempotency_key(),
            "source": os.path.abspath(file_path),
            "queued_at": datetime.now(timezone.utc).isoformat(),
        }
        _write_atomic(_data_path(item_id), body)
        _write_atomic(_sidecar_path(item_id),
                      json.dumps(sidecar, indent=2).encode("utf-8"))
    _wake.set()
    return item_id


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------

def _data_path(item_id, folder=None):
    return os.path.join(folder or QUEUE_DIR, item_id + ".data")


def _sidecar_path(item_id, folder=None):
    return os.path.join(folder or QUEUE_DIR, item_id + ".json")


def _write_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _item_ids(folder=None):
    names = glob.glob(os.path.join(folder or QUEUE_DIR, "*.json"))
    return sorted(os.path.basename(n)[:-len(".json")] for n in names)


def queue_length():
    with _queue_lock:
        return len(_item_ids())


def failed_count():
    with _queue_lock:
        return len(_item_ids(failed_dir()))


def _oldest():
    """(item_id, sidecar or None if unreadable), or None when empty."""
    with _queue_lock:
        ids = _item_ids()
        if not ids:
            return None
        item_id = ids[0]
        try:
            with open(_sidecar_path(item_id), "r") as f:
                return item_id, json.load(f)
        except (OSError, ValueError):
            return item_id, None


def _delete(item_id):
    with _queue_lock:
        _remove(_sidecar_path(item_id))      # sidecar first: no half item left
        _remove(_data_path(item_id))


def _move_to_failed(item_id, item, error):
    """Keep the file and its sidecar in failed/, with the reason."""
    with _queue_lock:
        os.makedirs(failed_dir(), exist_ok=True)
        if os.path.exists(_data_path(item_id)):
            shutil.move(_data_path(item_id), _data_path(item_id, failed_dir()))
        record = dict(item or {"id": item_id})
        record["error"] = error
        record["failed_at"] = datetime.now(timezone.utc).isoformat()
        _write_atomic(_sidecar_path(item_id, failed_dir()),
                      json.dumps(record, indent=2).encode("utf-8"))
        _remove(_sidecar_path(item_id))
    return record


# ---------------------------------------------------------------------------
# Sender
# ---------------------------------------------------------------------------

class UploadSender(threading.Thread):
    """
    Sends queued uploads with PUT /uploads/{kind}/{...}, oldest first.

    on_result(item, status, reply) after each delivered upload (status 201 =
    new, 200 = replaced). on_failed(item, error_code) when an upload is moved
    to failed/; the client already logs UPLOAD_FAILED itself. Sends only
    while paired.

    denied: True after 403 capability_denied (the thread stops; the queue is
    kept; start a new sender later). not_deployed: True while the server
    answers 404.
    """

    def __init__(self, stop_event=None, on_result=None, on_failed=None):
        super().__init__(daemon=True, name="rrkiosk-UploadSender")
        self.stop_event = stop_event or threading.Event()
        self.on_result = on_result
        self.on_failed = on_failed
        self.denied = False
        self.not_deployed = False

    def _callback(self, fn, *args):
        if fn:
            try:
                fn(*args)
            except Exception as e:
                print(f"UploadSender callback error: {e}")

    def _fail(self, item_id, item, error):
        print(f"UploadSender: {item_id} failed ({error}); moved to {failed_dir()}")
        record = _move_to_failed(item_id, item, error)
        log._client_event("UPLOAD_FAILED", kind=(item or {}).get("kind"),
                          id=item_id, reason=error)
        self._callback(self.on_failed, record, error)

    def run(self):
        delays = api.backoff_delays()

        while not self.stop_event.is_set():
            if not api.has_token():
                self.stop_event.wait(SEND_INTERVAL)
                continue

            head = _oldest()
            if head is None:
                _wake.wait(SEND_INTERVAL)
                _wake.clear()
                continue
            item_id, item = head
            if item is None:
                self._fail(item_id, None, "bad_sidecar")
                continue

            try:
                with open(_data_path(item_id), "rb") as f:
                    body = f.read()
            except OSError:
                self._fail(item_id, item, "local_missing")
                continue

            headers = dict(item.get("headers") or {})
            headers["Content-Type"] = item.get("content_type",
                                               "application/octet-stream")
            try:
                status, reply = api.upload(item["kind"], item["path_parts"],
                                           body, headers, item["key"])
            except ValueError:
                self._fail(item_id, item, "invalid_path")
                continue
            except (api.AuthError, api.DeviceMismatch):
                # The firmware's heartbeat handles re-pairing; keep the item.
                self.stop_event.wait(SEND_INTERVAL)
                continue
            except api.ApiError as e:
                if e.status in (400, 413):
                    self._fail(item_id, item, e.code)
                elif e.status == 403:
                    print(f"UploadSender: {e.code}: {e.message}. "
                          f"Uploads stay queued; not retrying.")
                    self.denied = True
                    return
                elif e.status == 404:
                    self.not_deployed = True
                    self.stop_event.wait(NOT_DEPLOYED_RETRY)
                elif e.retry_after:
                    self.stop_event.wait(e.retry_after)
                else:
                    self.stop_event.wait(next(delays))
                continue

            self.not_deployed = False
            delays = api.backoff_delays()
            if str(reply.get("sha256", "")).lower() != item["sha256"]:
                self._fail(item_id, item, "sha256_mismatch")
                continue
            _delete(item_id)
            self._callback(self.on_result, item, status, reply)


def wake_sender():
    _wake.set()
