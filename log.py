"""
rrkiosk.log - kiosk logger with a disk-backed send queue.

Line format (11 fields, ';'-separated, unchanged from the firmwares'
log_event()):
  {utc_now};{device_id};{user_id};{session_id};{device_type};{log_type};
  {log_code};{transponder_id};{qr_id};{uid};{details}

Each record is written to {log_dir}/{log_type}.txt (local copy, as today) and
to {log_dir}/queue.txt. One LogSender thread sends the queue in batches of up
to 100 with POST /logs and removes lines only after a 200.

Call configure(log_dir=...) to point at the folder the firmware already uses.
"""

import os
import threading
import uuid
from datetime import datetime, timezone

from . import api

LOG_DIR = os.path.abspath("logs")
QUEUE_NAME = "queue.txt"
QUEUE_CAP = 50000
BATCH_SIZE = 100
SEND_INTERVAL = 5

SESSION_ID = str(uuid.uuid4())

_queue_lock = threading.Lock()
_wake = threading.Event()
_appends_since_trim = 0


def configure(log_dir=None, queue_cap=None):
    global LOG_DIR, QUEUE_CAP
    if log_dir:
        LOG_DIR = os.path.abspath(log_dir)
    if queue_cap:
        QUEUE_CAP = int(queue_cap)
    os.makedirs(LOG_DIR, exist_ok=True)
    api.update_device_file(log_dir=LOG_DIR)


def queue_file():
    return os.path.join(LOG_DIR, QUEUE_NAME)


def _clean(value):
    """Fields must not contain ';' or line breaks."""
    return (str(value if value is not None else "")
            .replace(";", ",").replace("\r", " ").replace("\n", " "))


def build_line(log_type, log_code, details="", transponder_id="", qr_id="",
               uid="", user_id="0"):
    utc_now = datetime.now(timezone.utc).isoformat()
    fields = [utc_now, api.DEVICE_ID, user_id, SESSION_ID, api.DEVICE_TYPE,
              log_type, log_code, transponder_id, qr_id, uid, details]
    return ";".join(_clean(f) for f in fields)


def log_event(log_type, log_code, details="", transponder_id="", qr_id="",
              uid="", local=True):
    """
    Build, store locally, and queue one log record. Returns the line.
    local=False skips the {log_type}.txt write (for firmwares that already
    write their own local copy).
    """
    line = build_line(log_type, log_code, details, transponder_id, qr_id, uid)
    print("LOG", line)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        if local:
            with open(os.path.join(LOG_DIR, f"{_clean(log_type)}.txt"), "a") as f:
                f.write(line + "\n")
        enqueue(line)
    except OSError as e:
        print(f"log_event: could not write log: {e}")
    return line


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------

def _read_queue():
    try:
        with open(queue_file(), "r") as f:
            return [l.rstrip("\n") for l in f if l.strip()]
    except FileNotFoundError:
        return []


def _write_queue(lines):
    tmp = queue_file() + ".tmp"
    with open(tmp, "w") as f:
        f.writelines(l + "\n" for l in lines)
    os.replace(tmp, queue_file())


def enqueue(line):
    """Queue an already-built line for sending."""
    global _appends_since_trim
    with _queue_lock:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(queue_file(), "a") as f:
            f.write(line + "\n")
        _appends_since_trim += 1
        if _appends_since_trim >= 500:
            _appends_since_trim = 0
            lines = _read_queue()
            if len(lines) > QUEUE_CAP:
                _write_queue(lines[-QUEUE_CAP:])   # drop the oldest first
    _wake.set()


def _peek(n):
    with _queue_lock:
        return _read_queue()[:n]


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


# ---------------------------------------------------------------------------
# Sender
# ---------------------------------------------------------------------------

class LogSender(threading.Thread):
    """
    Sends queued log lines with POST /logs.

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
                api.send_logs(lines, key)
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
                elif e.retry_after:
                    self.stop_event.wait(e.retry_after)
                else:
                    self.stop_event.wait(next(delays))


def wake_sender():
    _wake.set()
