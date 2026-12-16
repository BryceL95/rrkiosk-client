"""
rrkiosk.passings - durable passings queue for Relay, DualSlalom and CheckIn.

Passings must never be lost:
  1. record_passing() writes the line to the firmware's local file first
     (through the local_writer callback, so today's file format is kept),
     then appends it to {queue_dir}/passings_queue.txt.
  2. One PassingSender thread sends batches (same fileId, in order, up to
     500 lines) with POST /passings/{fileId}. Each batch has one
     Idempotency-Key, saved to passings_pending.json so a retry after a
     reboot reuses it and never creates a duplicate.
  3. Lines are removed from the queue only after a 201 or 202 (202 means the
     server stored it and retries the RaceResult forward itself).
  4. A 400 moves the batch to passings_failed.txt and logs PASSINGS_REJECTED.
     Nothing is ever dropped. 403 capability_denied logs PASSINGS_DENIED.

Usage:
    from rrkiosk import passings
    passings.configure(queue_dir="/home/pi/relay/passings",
                       local_writer=write_to_txt)   # (file_id, line) -> None
    passings.PassingSender().start()
    passings.record_passing("000123", "000001,11:39:55.4495,27-05-2026,100,001")
"""

import json
import os
import re
import threading
from datetime import datetime, timezone

from . import api, log

QUEUE_DIR = os.path.abspath("passings")
BATCH_SIZE = 500
SEND_INTERVAL = 2
FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_local_writer = None
_queue_lock = threading.Lock()
_wake = threading.Event()


def configure(queue_dir=None, local_writer=None, batch_size=None):
    global QUEUE_DIR, _local_writer, BATCH_SIZE
    if queue_dir:
        QUEUE_DIR = os.path.abspath(queue_dir)
    if local_writer is not None:
        _local_writer = local_writer
    if batch_size:
        BATCH_SIZE = max(1, min(int(batch_size), 500))
    os.makedirs(QUEUE_DIR, exist_ok=True)
    api.update_device_file(passings_dir=QUEUE_DIR)


def _path(name):
    return os.path.join(QUEUE_DIR, name)


def queue_file():
    return _path("passings_queue.txt")


def pending_file():
    return _path("passings_pending.json")


def failed_file():
    return _path("passings_failed.txt")


class InvalidPassing(ValueError):
    pass


def record_passing(file_id, line):
    """Store one passing locally, then queue it for sending."""
    file_id = str(file_id)
    if not FILE_ID_RE.match(file_id):
        raise InvalidPassing(f"Invalid fileId: {file_id!r}")
    line = str(line).replace("\r", "").replace("\n", "").strip()
    if not line:
        raise InvalidPassing("Empty passing line")
    if "\t" in line:
        raise InvalidPassing("Passing line contains a tab")

    if _local_writer:
        _local_writer(file_id, line)        # local file first, as today

    with _queue_lock:
        os.makedirs(QUEUE_DIR, exist_ok=True)
        with open(queue_file(), "a") as f:
            f.write(f"{file_id}\t{line}\n")
            f.flush()
            os.fsync(f.fileno())
    _wake.set()


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------

def _read_queue():
    try:
        with open(queue_file(), "r") as f:
            entries = []
            for raw in f:
                raw = raw.rstrip("\n")
                if "\t" in raw:
                    fid, line = raw.split("\t", 1)
                    entries.append((fid, line))
            return entries
    except FileNotFoundError:
        return []


def _write_queue(entries):
    tmp = queue_file() + ".tmp"
    with open(tmp, "w") as f:
        f.writelines(f"{fid}\t{line}\n" for fid, line in entries)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, queue_file())


def queue_length():
    with _queue_lock:
        return len(_read_queue())


def _next_batch(limit):
    """First run of queued entries sharing one fileId, up to limit lines."""
    with _queue_lock:
        entries = _read_queue()
    if not entries:
        return None
    fid = entries[0][0]
    lines = []
    for e_fid, line in entries:
        if e_fid != fid or len(lines) >= limit:
            break
        lines.append(line)
    return {"file_id": fid, "lines": lines, "key": api.new_idempotency_key()}


def _drop_head(batch):
    """Remove the batch's entries from the head of the queue."""
    sent = [(batch["file_id"], l) for l in batch["lines"]]
    with _queue_lock:
        entries = _read_queue()
        if entries[:len(sent)] == sent:
            _write_queue(entries[len(sent):])
        else:
            print("PassingSender: queue head changed; removing sent entries")
            remaining = list(entries)
            for item in sent:
                if item in remaining:
                    remaining.remove(item)
            _write_queue(remaining)


def _load_pending():
    try:
        with open(pending_file(), "r") as f:
            batch = json.load(f)
        if batch.get("file_id") and batch.get("lines") and batch.get("key"):
            return batch
    except (FileNotFoundError, ValueError):
        pass
    return None


def _save_pending(batch):
    tmp = pending_file() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(batch, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, pending_file())


def _clear_pending():
    try:
        os.remove(pending_file())
    except FileNotFoundError:
        pass


def _move_to_failed(batch, error):
    stamp = datetime.now(timezone.utc).isoformat()
    with open(failed_file(), "a") as f:
        for line in batch["lines"]:
            f.write(f"{stamp}\t{error}\t{batch['file_id']}\t{line}\n")


# ---------------------------------------------------------------------------
# Sender
# ---------------------------------------------------------------------------

class PassingSender(threading.Thread):
    """
    Sends queued passings with POST /passings/{fileId}.

    on_result(batch, reply) is called after each delivered batch, e.g. to show
    "forwarded" / "stored only" on screen. Sends only while paired.
    """

    def __init__(self, stop_event=None, on_result=None):
        super().__init__(daemon=True, name="rrkiosk-PassingSender")
        self.stop_event = stop_event or threading.Event()
        self.on_result = on_result
        self.denied = False

    def run(self):
        delays = api.backoff_delays()
        limit = BATCH_SIZE

        while not self.stop_event.is_set():
            if not api.has_token():
                self.stop_event.wait(SEND_INTERVAL)
                continue

            batch = _load_pending()
            if batch is None:
                batch = _next_batch(limit)
                if batch is None:
                    _wake.wait(SEND_INTERVAL)
                    _wake.clear()
                    continue
                _save_pending(batch)    # key survives a reboot

            try:
                reply = api.send_passings(batch["file_id"], batch["lines"],
                                          batch["key"])
                _drop_head(batch)
                _clear_pending()
                limit = BATCH_SIZE
                delays = api.backoff_delays()
                if self.on_result:
                    try:
                        self.on_result(batch, reply)
                    except Exception as e:
                        print(f"PassingSender on_result error: {e}")
                continue
            except (api.AuthError, api.DeviceMismatch):
                # The firmware's heartbeat handles re-pairing; keep the batch.
                self.stop_event.wait(SEND_INTERVAL)
            except api.ApiError as e:
                if e.status == 413 and len(batch["lines"]) > 1:
                    # Rejected whole, so nothing was stored: re-batch smaller.
                    limit = max(1, len(batch["lines"]) // 2)
                    _clear_pending()
                elif e.status == 400:
                    print(f"PassingSender: {len(batch['lines'])} lines rejected "
                          f"({e.code}); moved to {failed_file()}")
                    _move_to_failed(batch, e.code)
                    _drop_head(batch)
                    _clear_pending()
                    log._client_event("PASSINGS_REJECTED",
                                      file_id=batch["file_id"],
                                      count=len(batch["lines"]), error=e.code)
                elif e.status == 403:
                    # capability_denied: a firmware bug. Keep the queue, stop.
                    print(f"PassingSender: {e.code}: {e.message}. "
                          f"Passings stay queued; not retrying.")
                    self.denied = True
                    log._client_event("PASSINGS_DENIED",
                                      file_id=batch["file_id"], error=e.code)
                    return
                elif e.retry_after:
                    self.stop_event.wait(e.retry_after)
                else:
                    self.stop_event.wait(next(delays))


def wake_sender():
    _wake.set()
