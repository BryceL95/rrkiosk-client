"""
Tests for rrkiosk-client against a mock /kiosk/api/v1 server.

    python tests/test_rrkiosk.py

The repo root is the package, so it is loaded under the name "rrkiosk"
whatever the folder is called.
"""

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "rrkiosk", os.path.join(ROOT, "__init__.py"),
    submodule_search_locations=[ROOT])
rrkiosk = importlib.util.module_from_spec(_spec)
sys.modules["rrkiosk"] = rrkiosk
_spec.loader.exec_module(rrkiosk)

from rrkiosk import api, log, passings, status, uploads, cli, sysinfo  # noqa: E402

TOKEN = "rrk_q3Zk8Tb1SECRETSECRETSECRET"
DEVICE = "K-0147"


class Mock:
    """Server state, reset per test."""

    def reset(self):
        self.polls = 0
        self.paired_after = 3
        self.revoked = False
        self.etag = '"v1"'
        self.settings = {"PresenterUrl": "https://example.com/a"}
        self.headers = []
        self.idem = {}              # key -> stored lines (logs and passings)
        self.stored_logs = []
        self.stored_passings = []
        self.fail_after_store = 0   # store, then reply 503 (lost reply)
        self.rate_limit_once = False
        self.max_passings = 500
        self.reject_passings = False
        self.relay_unreachable = False
        self.capability_denied = False
        self.capabilities = None        # GET /device "capabilities"
        self.objects = {}               # S3 key -> list of versions (bytes)
        self.object_meta = {}           # S3 key -> headers of the last PUT
        self.upload_idem = {}           # key -> (status, reply)
        self.upload_puts = 0
        self.uploads_not_deployed = 0   # reply 404 this many times
        self.upload_fail_after_store = 0
        self.upload_rate_limit_once = False
        self.upload_bad_sha_reply = False
        self.mismatch_once = False      # 403 device_mismatch once
        self.log_ctypes = []            # Content-Type of each POST /logs
        self.reject_logs = 0            # reply 400 to this many log batches
        self.heartbeats = []            # bodies of POST /heartbeat


M = Mock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _err(self, code, ecode, headers=None):
        self._send(code, {"error": {"code": ecode, "message": ecode}}, headers)

    def _auth(self):
        M.headers.append(dict(self.headers))
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            self._err(401, "token_invalid")
            return False
        if M.revoked:
            self._err(401, "token_revoked")
            return False
        if self.headers.get("X-Device-ID") != DEVICE:
            self._err(403, "device_mismatch")
            return False
        if M.mismatch_once:
            M.mismatch_once = False
            self._err(403, "device_mismatch")
            return False
        return True

    def _body(self):
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def _batch(self, kind, lines, ok_code, ok_body):
        key = self.headers.get("Idempotency-Key")
        if not key:
            return self._err(400, "bad_request")
        if M.rate_limit_once:
            M.rate_limit_once = False
            return self._err(429, "rate_limited", {"Retry-After": "1"})
        if key not in M.idem:
            M.idem[key] = lines
            target = M.stored_logs if kind == "logs" else M.stored_passings
            target.extend(lines)
        if M.fail_after_store > 0:
            M.fail_after_store -= 1
            return self._err(503, "unavailable")
        return self._send(ok_code, ok_body)

    def do_GET(self):
        p = self.path.replace("/kiosk/api/v1", "")
        if not self._auth():
            return
        if p == "/device":
            d = {"device_id": DEVICE, "type": "relay",
                 "label": "Stage", "account_name": "Acme Timing"}
            if M.capabilities is not None:
                d["capabilities"] = M.capabilities
            return self._send(200, d)
        self._err(404, "not_found")

    def do_POST(self):
        p = self.path.replace("/kiosk/api/v1", "")
        body = self._body()
        if p == "/pair/start":
            if "Authorization" in self.headers:
                return self._err(400, "bad_request")
            j = json.loads(body)
            if j.get("device_id") != DEVICE:
                return self._err(400, "bad_request")
            return self._send(200, {"code": "7K4Q9MXT", "poll_secret": "ps",
                                    "expires_in": 600, "poll_interval": 0.1})
        if p == "/pair/poll":
            M.polls += 1
            if M.polls < M.paired_after:
                return self._send(202, {"status": "pending"})
            return self._send(200, {"status": "paired", "token": TOKEN,
                                    "account_name": "Acme Timing", "label": "Stage"})
        if not self._auth():
            return
        if p == "/heartbeat":
            j = json.loads(body)
            if not {"fw", "hw", "ip", "timestamp"} <= set(j) or "deviceID" in j:
                return self._err(400, "bad_request")
            M.heartbeats.append(j)
            if self.headers.get("If-None-Match") == M.etag:
                return self._send(304)
            return self._send(200, {"settings": M.settings,
                                    "server_time": time.time()},
                              {"ETag": M.etag})
        if p == "/logs":
            lines = body.decode().split("\n")
            if len(lines) > 100:
                return self._err(413, "too_large")
            ctype = self.headers.get("Content-Type", "")
            M.log_ctypes.append(ctype.split(";")[0])
            if M.reject_logs > 0:
                M.reject_logs -= 1
                return self._err(400, "bad_log")
            if ctype == "application/x-ndjson":
                for l in lines:
                    try:
                        if json.loads(l).get("v") != 2:
                            return self._err(400, "bad_log")
                    except ValueError:
                        return self._err(400, "bad_log")
            elif ctype.startswith("text/plain"):
                if any(len(l.split(";")) != 11 for l in lines):
                    return self._err(400, "bad_log")
            else:
                return self._err(415, "unsupported_media_type")
            return self._batch("logs", lines, 200, {"accepted": len(lines)})
        if p.startswith("/passings/"):
            if M.capability_denied:
                return self._err(403, "capability_denied")
            lines = body.decode().split("\n")
            if len(lines) > M.max_passings:
                return self._err(413, "too_large")
            if M.reject_passings:
                return self._err(400, "passing_invalid")
            file_id = p.split("/")[2]
            lines = [f"{file_id}|{l}" for l in lines]
            if M.relay_unreachable:
                return self._batch("passings", lines, 202,
                                   {"stored": len(lines), "forwarded": False,
                                    "forward_error": "raceresult_unreachable"})
            return self._batch("passings", lines, 201,
                               {"stored": len(lines), "forwarded": True})
        self._err(404, "not_found")

    def do_PUT(self):
        p = self.path.replace("/kiosk/api/v1", "")
        body = self._body()
        if not self._auth():
            return
        M.upload_puts += 1
        parts = p.split("/")             # ['', 'uploads', kind, cdk, uid]
        if M.uploads_not_deployed > 0 or len(parts) < 2 or parts[1] != "uploads":
            M.uploads_not_deployed = max(0, M.uploads_not_deployed - 1)
            return self._err(404, "not_found")
        if parts[2:3] != ["signatures"] or len(parts) != 5:
            return self._err(400, "invalid_path")
        if self.headers.get("X-Device-Type") != "checkin":
            return self._err(403, "capability_denied")
        key = self.headers.get("Idempotency-Key")
        if not key:
            return self._err(400, "bad_request")
        if key in M.upload_idem:
            status, reply = M.upload_idem[key]
            return self._send(status, reply)
        if M.upload_rate_limit_once:
            M.upload_rate_limit_once = False
            return self._err(429, "rate_limited", {"Retry-After": "1"})
        if (self.headers.get("Content-Type") != "image/png"
                or not body.startswith(b"\x89PNG\r\n\x1a\n")):
            return self._err(400, "invalid_image")
        if len(body) > 2 * 1024 * 1024:
            return self._err(413, "too_large")
        sha = hashlib.sha256(body).hexdigest()
        if self.headers.get("X-Content-SHA256") != sha:
            return self._err(400, "checksum_mismatch")
        obj = f"signatures/{parts[3]}/{parts[4]}.png"
        replaced = obj in M.objects
        M.objects.setdefault(obj, []).append(body)
        M.object_meta[obj] = dict(self.headers)
        status = 200 if replaced else 201
        reply = {"key": obj, "size": len(body),
                 "sha256": "0" * 64 if M.upload_bad_sha_reply else sha,
                 "replaced": replaced}
        M.upload_idem[key] = (status, reply)
        if M.upload_fail_after_store > 0:
            M.upload_fail_after_store -= 1
            return self._err(503, "unavailable")
        return self._send(status, reply)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}/kiosk/api/v1"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        M.reset()
        self.work = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.work, True)
        self.stop = threading.Event()
        self.addCleanup(self.stop.set)
        self._orig_backoff = api.backoff_delays
        api.backoff_delays = lambda start=5, cap=300: iter([0.1] * 100000)
        self.addCleanup(setattr, api, "backoff_delays", self._orig_backoff)
        self.configure()
        log.SEND_INTERVAL = 0.1
        passings.SEND_INTERVAL = 0.1
        log._new_session()
        log.configure(log_dir=os.path.join(self.work, "logs"), boot=False,
                      handle_exit=False, strict=True,
                      project_dir=self.work)     # not a git repo

        passings.configure(queue_dir=os.path.join(self.work, "passings"))
        passings.BATCH_SIZE = 500
        uploads.SEND_INTERVAL = 0.1
        self._orig_nd = uploads.NOT_DEPLOYED_RETRY
        self.addCleanup(setattr, uploads, "NOT_DEPLOYED_RETRY", self._orig_nd)
        uploads.configure(queue_dir=os.path.join(self.work, "uploads"))

    def tearDown(self):
        self.stop.set()
        log.wake_sender()
        passings.wake_sender()
        uploads.wake_sender()
        for t in threading.enumerate():
            if t.name.startswith("rrkiosk-"):
                t.join(3)

    def configure(self, device_id=DEVICE, device_type="relay"):
        api.configure(device_id, device_type, "3.0.0", "Raspberry Pi 4\x00",
                      token_file=os.path.join(self.work, "rrk", "token"),
                      settings_cache=os.path.join(self.work, "settings_cache.json"),
                      api_base=self.base)

    def give_token(self):
        api.save_token(TOKEN)

    def records(self, code=None):
        """v2 records waiting in the log queue (optionally one code)."""
        out = [json.loads(l) for l in log._read_queue() if l.startswith("{")]
        return [r for r in out if code is None or r["code"] == code]

    def make_repo(self, branch="stable", repo=None):
        """A git repo with one commit on `branch`, for the BOOT git keys."""
        repo = repo or os.path.join(self.work, "kiosk")
        os.makedirs(repo, exist_ok=True)

        def git(*args):
            return subprocess.run(
                ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t",
                 "-c", "commit.gpgsign=false", *args],
                check=True, capture_output=True, text=True).stdout.strip()

        git("init", "-q", "-b", branch)
        with open(os.path.join(repo, "a.txt"), "w") as f:
            f.write("a\n")
        git("add", "a.txt")
        git("commit", "-q", "-m", "first")
        return repo, git

    def wait_for(self, cond, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.05)
        return False


class TestApi(Base):
    def test_version_and_user_agent(self):
        self.give_token()
        api.heartbeat("1.2.3.4")
        self.assertEqual(M.headers[-1]["User-Agent"],
                         f"rrkiosk-relay/3.0.0 rrkiosk-client/{rrkiosk.__version__}")
        self.assertEqual(api.DEVICE_HW, "Raspberry Pi 4")

    def test_pairing(self):
        with redirect_stdout(io.StringIO()):
            states = list(api.pair())
        self.assertEqual(states[0][:2], ("code", "7K4Q-9MXT"))
        self.assertEqual(states[-1], ("paired", "Acme Timing", "Stage"))
        self.assertEqual(api.token_prefix(), "rrk_q3Zk8Tb1")
        with open(api.TOKEN_FILE) as f:
            self.assertEqual(f.read(), TOKEN)
        self.assertFalse(os.path.exists(api.TOKEN_FILE + ".tmp"))
        if os.name == "posix":
            self.assertEqual(os.stat(api.TOKEN_FILE).st_mode & 0o777, 0o600)

    def test_device_file_has_no_token(self):
        self.give_token()
        d = api.read_device_file()
        self.assertEqual(d["device_id"], DEVICE)
        self.assertEqual(d["client_version"], rrkiosk.__version__)
        self.assertIn("log_dir", d)
        self.assertNotIn(TOKEN, json.dumps(d))

    def test_heartbeat_etag(self):
        self.give_token()
        s, changed = api.heartbeat("192.168.1.42", file_id="000123")
        self.assertTrue(changed)
        s2, changed2 = api.heartbeat("192.168.1.42")
        self.assertFalse(changed2)
        self.assertEqual(s, s2)
        self.assertEqual(M.headers[-1]["If-None-Match"], '"v1"')
        self.assertEqual(api.load_cached_settings(), (s, '"v1"'))

    def test_heartbeat_extra_fields(self):
        self.give_token()
        api.heartbeat("1.2.3.4", file_id="7",
                      extra={"ports": [{"key": "usb1-1.2"}], "ip": "spoofed",
                             "fw": "0.0.0"})
        body = M.heartbeats[-1]
        self.assertEqual(body["ports"], [{"key": "usb1-1.2"}])
        self.assertEqual(body["ip"], "1.2.3.4")         # the client's own wins
        self.assertEqual(body["fileID"], "7")
        self.assertNotEqual(body["fw"], "0.0.0")

    def test_device_mismatch(self):
        self.give_token()
        self.configure(device_id="K-9999")
        with self.assertRaises(api.DeviceMismatch) as cm:
            api.heartbeat("x")
        self.assertNotIn(TOKEN, str(cm.exception))

    def test_revoked(self):
        self.give_token()
        M.revoked = True
        with self.assertRaises(api.AuthError) as cm:
            api.heartbeat("x")
        self.assertEqual(cm.exception.code, "token_revoked")
        api.clear_token()
        self.assertFalse(api.has_token())
        self.assertFalse(os.path.exists(api.TOKEN_FILE))

    def test_network_error_hides_token(self):
        self.give_token()
        saved = api.API_BASE
        api.API_BASE = "http://127.0.0.1:1/kiosk/api/v1"
        try:
            with self.assertRaises(api.ApiError) as cm:
                api.heartbeat("x")
        finally:
            api.API_BASE = saved
        self.assertIsNone(cm.exception.status)
        self.assertTrue(cm.exception.retryable)
        self.assertNotIn(TOKEN, str(cm.exception))

    def test_token_written_by_other_process_is_picked_up(self):
        self.assertFalse(api.has_token())
        os.makedirs(os.path.dirname(api.TOKEN_FILE), exist_ok=True)
        with open(api.TOKEN_FILE, "w") as f:     # as `rrkiosk pair` would
            f.write(TOKEN)
        self.assertTrue(api.has_token())
        api.heartbeat("x")                        # authenticated call works
        os.remove(api.TOKEN_FILE)                 # as `rrkiosk unpair` would
        self.assertFalse(api.has_token())

    def test_session_per_thread(self):
        sessions = []
        t = threading.Thread(target=lambda: sessions.append(api._session()))
        t.start()
        t.join()
        self.assertIsNot(sessions[0], api._session())


class TestLogs(Base):
    def test_v1_line_format(self):
        line = log.build_line("INFO", "BOOT", "fw=3.0.0; bad\nline")
        fields = line.split(";")
        self.assertEqual(len(fields), 11)
        self.assertEqual((fields[1], fields[2], fields[4], fields[5], fields[6]),
                         (DEVICE, "0", "relay", "INFO", "BOOT"))

    def test_log_event_shim_writes_v2(self):
        with redirect_stdout(io.StringIO()):
            line = log.log_event("INFO", "URL_LOADED", "screen=1 url=https://x/a")
        r = json.loads(line)
        self.assertEqual((r["v"], r["code"], r["cat"], r["level"]),
                         (2, "PAGE_LOADED", "activity", "INFO"))
        self.assertEqual(r["data"], {"screen": "1", "url": "https://x/a",
                                     "v1_code": "URL_LOADED"})
        self.assertTrue(os.path.exists(os.path.join(log.LOG_DIR, "INFO.txt")))
        self.assertEqual(self.records(), [r])

    def test_sender_retries_without_duplicates(self):
        with redirect_stdout(io.StringIO()):
            for i in range(150):
                log.log_event("WARN", "URL_FAILED", f"n={i}")
        self.assertEqual(log.queue_length(), 150)
        M.rate_limit_once = True
        M.fail_after_store = 1
        self.give_token()
        log.LogSender(self.stop).start()
        self.assertTrue(self.wait_for(lambda: log.queue_length() == 0))
        self.assertEqual(len(M.stored_logs), 150)
        self.assertEqual(len(set(M.stored_logs)), 150)

    def test_waits_for_token(self):
        with redirect_stdout(io.StringIO()):
            log.log_event("INFO", "BOOT")
        log.LogSender(self.stop).start()
        time.sleep(0.5)
        self.assertEqual(log.queue_length(), 1)
        self.give_token()
        self.assertTrue(self.wait_for(lambda: log.queue_length() == 0))


class TestPassings(Base):
    def setUp(self):
        super().setUp()
        self.local = []
        passings.configure(local_writer=lambda fid, line: self.local.append((fid, line)))

    def test_local_first_then_sent_grouped_by_file(self):
        passings.record_passing("000123", "000001,11:39:55.4495,27-05-2026,100,001")
        passings.record_passing("000123", "000002,11:39:56.0000,27-05-2026,101,001")
        passings.record_passing("000124", "BLUE_START,,2,2,164837.956,,,K-2043")
        self.assertEqual(len(self.local), 3)
        self.give_token()
        results = []
        passings.PassingSender(self.stop, on_result=lambda b, r: results.append(r)).start()
        self.assertTrue(self.wait_for(lambda: passings.queue_length() == 0))
        self.assertEqual(M.stored_passings[0], "000123|000001,11:39:55.4495,27-05-2026,100,001")
        self.assertEqual(M.stored_passings[2], "000124|BLUE_START,,2,2,164837.956,,,K-2043")
        self.assertEqual(len(results), 2)        # one batch per fileId
        self.assertTrue(results[0]["forwarded"])

    def test_202_counts_as_delivered(self):
        M.relay_unreachable = True
        passings.record_passing("000123", "a")
        self.give_token()
        passings.PassingSender(self.stop).start()
        self.assertTrue(self.wait_for(lambda: passings.queue_length() == 0))
        self.assertEqual(M.stored_passings, ["000123|a"])

    def test_lost_reply_resend_same_key_no_duplicate(self):
        M.fail_after_store = 2
        for i in range(10):
            passings.record_passing("000123", f"line{i}")
        self.give_token()
        passings.PassingSender(self.stop).start()
        self.assertTrue(self.wait_for(lambda: passings.queue_length() == 0))
        self.assertEqual(len(M.stored_passings), 10)
        self.assertEqual(len(M.idem), 1)

    def test_pending_key_survives_restart(self):
        for i in range(3):
            passings.record_passing("000123", f"line{i}")
        batch = passings._next_batch(500)
        passings._save_pending(batch)            # as if the Pi rebooted mid-send
        self.give_token()
        passings.PassingSender(self.stop).start()
        self.assertTrue(self.wait_for(lambda: passings.queue_length() == 0))
        self.assertEqual(list(M.idem), [batch["key"]])

    def test_413_splits(self):
        M.max_passings = 4
        for i in range(10):
            passings.record_passing("000123", f"line{i}")
        self.give_token()
        passings.PassingSender(self.stop).start()
        self.assertTrue(self.wait_for(lambda: passings.queue_length() == 0))
        self.assertEqual(len(M.stored_passings), 10)

    def test_400_moves_to_failed_file(self):
        M.reject_passings = True
        passings.record_passing("000123", "garbage")
        self.give_token()
        with redirect_stdout(io.StringIO()):
            passings.PassingSender(self.stop).start()
            self.assertTrue(self.wait_for(lambda: passings.queue_length() == 0))
        with open(passings.failed_file()) as f:
            self.assertIn("passing_invalid\t000123\tgarbage", f.read())

    def test_capability_denied_keeps_queue(self):
        M.capability_denied = True
        passings.record_passing("000123", "a")
        self.give_token()
        sender = passings.PassingSender(self.stop)
        with redirect_stdout(io.StringIO()):
            sender.start()
            sender.join(5)
        self.assertTrue(sender.denied)
        self.assertEqual(passings.queue_length(), 1)

    def test_device_mismatch_does_not_stop_sender(self):
        M.mismatch_once = True
        passings.record_passing("000123", "a")
        self.give_token()
        sender = passings.PassingSender(self.stop)
        sender.start()
        self.assertTrue(self.wait_for(lambda: passings.queue_length() == 0))
        self.assertFalse(sender.denied)

    def test_checkin_chip_file_lines(self):
        self.configure(device_type="checkin")
        fid = api.safe_id("HYX-DAL-2026/SAT", 54) + "_3"
        self.assertEqual(fid, "HYX-DAL-2026-SAT_3")
        passings.record_passing(fid, "v1,1,2026-12-15T14:01:05.120Z,CHIP,ZHDCE55,1043,a3f1c2,0")
        self.give_token()
        passings.PassingSender(self.stop).start()
        self.assertTrue(self.wait_for(lambda: passings.queue_length() == 0))
        self.assertEqual(M.headers[-1]["X-Device-Type"], "checkin")
        self.assertTrue(M.stored_passings[0].startswith("HYX-DAL-2026-SAT_3|v1,1,"))

    def test_invalid_input(self):
        with self.assertRaises(passings.InvalidPassing):
            passings.record_passing("../etc", "a")
        with self.assertRaises(passings.InvalidPassing):
            passings.record_passing("000123", "  ")


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200


class TestUploads(Base):
    def setUp(self):
        super().setUp()
        self.configure(device_type="checkin")
        uploads.configure()
        self.results, self.failed = [], []

    def png(self, name="sig.png", data=PNG):
        path = os.path.join(self.work, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def record(self, uid="a3f1c2", data=PNG, name="sig.png", meta=None):
        return uploads.record_upload(
            "signatures", ["HYX-DAL-2026-SAT", uid], self.png(name, data),
            meta if meta is not None else
            {"X-Captured-At": "2026-12-15T14:03:24.900Z",
             "X-Transponder": "ZHDCE55", "X-Bib": "1043",
             "X-Comp-Day-Key": "HYX-DAL-2026/SAT"})

    def start(self):
        self.give_token()
        s = uploads.UploadSender(
            self.stop, on_result=lambda i, st, r: self.results.append((st, r)),
            on_failed=lambda i, e: self.failed.append(e))
        with redirect_stdout(io.StringIO()):
            s.start()
        return s

    def drained(self):
        return self.wait_for(lambda: uploads.queue_length() == 0)

    def test_201_new_object_with_metadata(self):
        self.record()
        self.start()
        self.assertTrue(self.drained())
        key = "signatures/HYX-DAL-2026-SAT/a3f1c2.png"
        self.assertEqual(M.objects[key], [PNG])
        h = M.object_meta[key]
        self.assertEqual(h["Content-Type"], "image/png")
        self.assertEqual(h["X-Transponder"], "ZHDCE55")
        self.assertEqual(h["X-Comp-Day-Key"], "HYX-DAL-2026/SAT")
        self.assertEqual(h["X-Device-Type"], "checkin")
        self.assertEqual(self.results[0][0], 201)
        self.assertFalse(self.results[0][1]["replaced"])
        self.assertEqual(os.listdir(uploads.QUEUE_DIR), ["failed"])

    def test_200_replace_and_capture_order(self):
        self.record(name="a.png")
        self.record(name="b.png", data=PNG + b"2")
        self.start()
        self.assertTrue(self.drained())
        key = "signatures/HYX-DAL-2026-SAT/a3f1c2.png"
        self.assertEqual(M.objects[key], [PNG, PNG + b"2"])
        self.assertEqual([r[0] for r in self.results], [201, 200])
        self.assertTrue(self.results[1][1]["replaced"])

    def test_lost_reply_replayed_key_no_duplicate(self):
        M.upload_fail_after_store = 1     # stored, then the reply is lost
        self.record()
        self.start()
        self.assertTrue(self.drained())
        self.assertEqual(len(M.objects["signatures/HYX-DAL-2026-SAT/a3f1c2.png"]), 1)
        self.assertEqual(len(M.upload_idem), 1)
        self.assertEqual(M.upload_puts, 2)
        self.assertEqual(self.results[0][0], 201)   # original reply replayed

    def test_key_survives_restart(self):
        self.record()
        with open(glob_one(uploads.QUEUE_DIR, "*.json")) as f:
            key = json.load(f)["key"]
        # Half-written item from a crash is cleaned up, the complete one kept.
        open(os.path.join(uploads.QUEUE_DIR, "99999999999999999999-000001.data"), "wb").close()
        open(os.path.join(uploads.QUEUE_DIR, "x.json.tmp"), "wb").close()
        uploads.configure()
        self.assertEqual(sorted(os.listdir(uploads.QUEUE_DIR))[-1], "failed")
        self.assertEqual(len(os.listdir(uploads.QUEUE_DIR)), 3)
        self.start()
        self.assertTrue(self.drained())
        self.assertEqual(list(M.upload_idem), [key])

    def test_400_moves_to_failed(self):
        self.record(data=b"not a png", name="bad.png")
        self.record(uid="next")
        self.start()
        self.assertTrue(self.drained())
        self.assertEqual(self.failed, ["invalid_image"])
        self.assertEqual(uploads.failed_count(), 1)
        self.assertIn("signatures/HYX-DAL-2026-SAT/next.png", M.objects)
        with open(glob_one(uploads.failed_dir(), "*.json")) as f:
            self.assertEqual(json.load(f)["error"], "invalid_image")
        with open(glob_one(uploads.failed_dir(), "*.data"), "rb") as f:
            self.assertEqual(f.read(), b"not a png")

    def test_413_moves_to_failed(self):
        self.record(data=PNG + b"\x00" * (2 * 1024 * 1024))
        self.start()
        self.assertTrue(self.drained())
        self.assertEqual(self.failed, ["too_large"])

    def test_sha256_mismatch_in_reply_keeps_file(self):
        M.upload_bad_sha_reply = True
        self.record()
        self.start()
        self.assertTrue(self.drained())
        self.assertEqual(self.failed, ["sha256_mismatch"])
        self.assertEqual(uploads.failed_count(), 1)

    def test_404_not_deployed_slow_retry(self):
        uploads.NOT_DEPLOYED_RETRY = 1.0
        M.uploads_not_deployed = 1
        self.record()
        s = self.start()
        self.assertTrue(self.wait_for(lambda: s.not_deployed, 5))
        time.sleep(0.5)
        self.assertEqual(M.upload_puts, 1)         # waits, no fast retry
        self.assertEqual(uploads.queue_length(), 1)
        self.assertTrue(self.drained())
        self.assertFalse(s.not_deployed)

    def test_429_and_5xx_backoff(self):
        M.upload_rate_limit_once = True
        M.upload_fail_after_store = 1
        self.record()
        self.start()
        self.assertTrue(self.drained())
        self.assertEqual(len(M.objects), 1)

    def test_capability_denied_keeps_queue(self):
        self.configure(device_type="presenter")
        self.record()
        s = self.start()
        s.join(5)
        self.assertTrue(s.denied)
        self.assertEqual(uploads.queue_length(), 1)

    def test_waits_for_token(self):
        self.record()
        uploads.UploadSender(self.stop).start()
        time.sleep(0.5)
        self.assertEqual(M.upload_puts, 0)
        self.give_token()
        self.assertTrue(self.drained())

    def test_header_values_percent_encoded(self):
        self.record(meta={"X-Comp-Day-Key": "Zürich 50%", "X-Bib": ""})
        self.start()
        self.assertTrue(self.drained())
        h = M.object_meta["signatures/HYX-DAL-2026-SAT/a3f1c2.png"]
        self.assertEqual(h["X-Comp-Day-Key"], "Z%C3%BCrich 50%25")
        self.assertEqual(h["X-Bib"], "")

    def test_invalid_input(self):
        path = self.png()
        with self.assertRaises(uploads.InvalidUpload):
            uploads.record_upload("signatures", ["../x", "a"], path)
        with self.assertRaises(uploads.InvalidUpload):
            uploads.record_upload("signatures", ["a", "b"], path,
                                  {"X-Content-SHA256": "x"})
        with self.assertRaises(uploads.InvalidUpload):
            uploads.record_upload("signatures", [], path)
        self.assertEqual(uploads.queue_length(), 0)

    def test_safe_id_and_capabilities(self):
        self.assertEqual(api.safe_id("HYX-DAL-2026/SAT"), "HYX-DAL-2026-SAT")
        self.assertEqual(api.safe_id(""), "default")
        self.assertEqual(api.safe_id("bib-1043"), "bib-1043")
        self.assertEqual(len(api.safe_id("x" * 100, 54)), 54)
        self.give_token()
        self.assertIsNone(api.device_capabilities())
        M.capabilities = ["heartbeat", "uploads:signatures"]
        self.assertIn("uploads:signatures", api.device_capabilities())


def glob_one(folder, pattern):
    import glob
    found = glob.glob(os.path.join(folder, pattern))
    assert len(found) == 1, found
    return found[0]


TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")


class TestLogV2(Base):
    def setUp(self):
        super().setUp()
        self.out = io.StringIO()
        self._redirect = redirect_stdout(self.out)
        self._redirect.__enter__()
        self.addCleanup(self._redirect.__exit__, None, None, None)

    # --- envelope ---------------------------------------------------------

    def test_envelope_and_seq(self):
        log.event("PAGE_LOADED", screen=1, url="https://x/a")
        log.event("DISPLAY_MISSING", msg="Expected 2 screens,\n1 connected",
                  expected=2, connected=["HDMI-1"])
        a, b = self.records()
        self.assertEqual(list(a), ["v", "ts", "seq", "session", "device", "type",
                                   "fw", "client", "level", "cat", "code", "data"])
        self.assertTrue(TS_RE.match(a["ts"]), a["ts"])
        self.assertEqual((a["seq"], b["seq"]), (1, 2))
        self.assertEqual(a["session"], b["session"])
        self.assertEqual((a["device"], a["type"], a["fw"], a["client"]),
                         (DEVICE, "relay", "3.0.0", rrkiosk.__version__))
        self.assertEqual((b["level"], b["cat"]), ("WARN", "hardware"))
        self.assertEqual(b["msg"], "Expected 2 screens, 1 connected")
        self.assertEqual(b["data"], {"expected": 2, "connected": ["HDMI-1"]})
        self.assertNotIn("msg", a)

    def test_level_override_and_debug_is_local_only(self):
        log.event("PAGE_LOADED", "DEBUG", screen=1, url="u")
        self.assertEqual(log.queue_length(), 0)
        with open(os.path.join(log.LOG_DIR, "DEBUG.txt")) as f:
            self.assertNotIn('"seq"', f.read())
        r = log.event("RR_API_FAILED", "ERROR", call="lookup", error="timeout")
        self.assertEqual((r["seq"], r["level"]), (1, "ERROR"))

    def test_strict_rejects_unknown_code_and_missing_keys(self):
        with self.assertRaises(log.LogError):
            log.event("NOT_A_CODE")
        with self.assertRaises(log.LogError):
            log.event("PAGE_FAILED", screen=1)            # url, error missing
        with self.assertRaises(log.LogError):
            log.event("PAGE_LOADED", "LOUD", screen=1, url="u")
        self.assertEqual(log.queue_length(), 0)
        log.STRICT = False
        try:
            r = log.event("NOT_A_CODE")
        finally:
            log.STRICT = True
        self.assertEqual((r["cat"], r["level"]), ("unknown", "INFO"))

    def test_deny_list_and_token_never_written(self):
        self.give_token()
        log.event("CHIP_RETURN", outcome="returned", uid="u1", bib="1043",
                  Name="Jane Doe", data={"Location": "Dallas",
                                         "nested": {"e-mail": "x", "EMAIL": "y",
                                                    "ListApiKey": "k", "ok": 1}},
                  note=f"token {TOKEN}")
        r = self.records()[0]
        self.assertEqual(r["data"]["nested"], {"e-mail": "x", "ok": 1}
                         if not log.is_denied_key("e-mail") else {"ok": 1})
        for key in ("Name", "Location"):
            self.assertNotIn(key, r["data"])
        self.assertEqual((r["data"]["uid"], r["data"]["bib"]), ("u1", "1043"))
        raw = "".join(log._read_queue())
        self.assertNotIn(TOKEN, raw)
        self.assertNotIn("Jane", raw)
        self.assertIn("rrk_q3Zk8Tb1...", raw)

    def test_registry_is_consistent(self):
        for code, info in log.CODES.items():
            self.assertRegex(code, r"^[A-Z][A-Z0-9_]+$")
            self.assertIn(info["cat"], log.CATEGORIES, code)
            self.assertIn(info["level"], log.LEVELS, code)
            self.assertTrue(info["description"], code)
            for key in info["data"]:
                self.assertFalse(log.is_denied_key(key),
                                 f"{code} requires deny-listed key {key}")
        legacy = log.REGISTRY["legacy"]
        for v1, m in legacy["codes"].items():
            self.assertIn(m["code"], log.CODES, v1)
            self.assertIn(m.get("level", "INFO"), log.LEVELS, v1)
        for m in legacy["types"].values():
            self.assertIn(m["code"], log.CODES)
        for key in log.REGISTRY["indexed_keys"]:
            self.assertIn(key, log.REGISTRY["standard_keys"])

    # --- BOOT, SHUTDOWN, updates -----------------------------------------

    def test_boot_is_seq_1_with_standard_keys(self):
        with open(os.path.join(self.work, "passings", "passings_queue.txt"), "w") as f:
            f.write("000123\ta\n000123\tb\n")
        r = log.boot(device={"screens": ["HDMI-1"]}, handle_exit=False)
        self.assertEqual((r["seq"], r["code"], r["cat"]), (1, "BOOT", "lifecycle"))
        for key in log.CODES["BOOT"]["data"]:
            self.assertIn(key, r["data"])
        self.assertEqual(r["data"]["hw"], "Raspberry Pi 4")
        self.assertFalse(r["data"]["paired"])
        self.assertEqual(r["data"]["queue"], {"logs": 0, "passings": 2, "uploads": 0})
        self.assertEqual(r["data"]["device"], {"screens": ["HDMI-1"]})
        self.assertIsNone(log.boot(handle_exit=False))     # once per session
        self.assertEqual(len(self.records("BOOT")), 1)

    def test_configure_writes_boot(self):
        log._new_session()
        log.configure(handle_exit=False, boot_device={"debug": True})
        log.configure(handle_exit=False)
        boots = self.records("BOOT")
        self.assertEqual(len(boots), 1)
        self.assertEqual(boots[0]["seq"], 1)

    def test_update_marker_becomes_update_applied(self):
        project = os.path.dirname(api.TOKEN_FILE)   # token falls back to <project>/token
        self.assertTrue(log.record_update(project, "abc123", "def456", "1.1.0", "1.2.0"))
        r = log.boot(handle_exit=False)
        self.assertEqual(r["data"]["boot_reason"], "update")
        upd = self.records()[1]
        self.assertEqual((upd["seq"], upd["code"]), (2, "UPDATE_APPLIED"))
        self.assertEqual(upd["data"], {"from": "abc123", "to": "def456", "branch": None,
                                       "client_from": "1.1.0", "client_to": "1.2.0"})
        self.assertFalse(os.path.exists(log.update_marker_path()))

    def test_boot_git_keys(self):
        repo, git = self.make_repo("stable")
        log.PROJECT_DIR = repo
        r = log.boot(handle_exit=False)
        self.assertEqual(r["data"]["branch"], "stable")
        self.assertEqual(r["data"]["commit"], git("rev-parse", "--short", "HEAD"))
        self.assertIs(r["data"]["dirty"], False)

    def test_boot_git_keys_empty_without_repo(self):
        r = log.boot(handle_exit=False)              # PROJECT_DIR is no repo
        self.assertEqual({k: r["data"][k] for k in ("branch", "commit", "dirty")},
                         {"branch": None, "commit": None, "dirty": None})
        self.assertEqual(sysinfo.git_info(os.path.join(self.work, "missing")),
                         {"branch": None, "commit": None, "dirty": None})

    def test_git_info_dirty_and_detached(self):
        repo, git = self.make_repo("main")
        with open(os.path.join(repo, "a.txt"), "w") as f:
            f.write("local edit\n")
        self.assertEqual(sysinfo.git_info(repo),
                         {"branch": "main", "commit": git("rev-parse", "--short", "HEAD"),
                          "dirty": True})
        git("checkout", "-q", "--", "a.txt")
        git("checkout", "-q", "--detach")
        info = sysinfo.git_info(repo)
        self.assertEqual((info["branch"], info["dirty"]), ("detached", False))

    def test_update_applied_carries_branch(self):
        project = os.path.dirname(api.TOKEN_FILE)   # the marker sits here
        self.make_repo("main", repo=project)
        log.record_update(project, "abc123", "def456")   # branch read from git
        log.boot(handle_exit=False)
        self.assertEqual(self.records("UPDATE_APPLIED")[0]["data"]["branch"], "main")

        log._new_session()
        log.record_update(project, "def456", "0a1b2c", branch="stable")
        log.boot(handle_exit=False)
        self.assertEqual(self.records("UPDATE_APPLIED")[-1]["data"]["branch"], "stable")

    def test_update_failed_and_shutdown(self):
        project = os.path.dirname(api.TOKEN_FILE)
        log.record_update_failed(project, "submodule_update_failed", True)
        r = log.boot(handle_exit=False)
        self.assertNotEqual(r["data"]["boot_reason"], "update")
        upd = self.records("UPDATE_FAILED")[0]
        self.assertEqual(upd["data"], {"reason": "submodule_update_failed",
                                       "rolled_back": True})
        log.shutdown("test")
        log.shutdown("again")
        downs = self.records("SHUTDOWN")
        self.assertEqual(len(downs), 1)
        self.assertEqual(downs[0]["data"]["reason"], "test")
        self.assertGreaterEqual(downs[0]["data"]["uptime_s"], 0)

    # --- records the client writes itself --------------------------------

    def test_paired_on_screen(self):
        list(api.pair())
        r = self.records("PAIRED")[0]
        self.assertEqual(r["data"], {"account": "Acme Timing", "method": "screen",
                                     "label": "Stage"})

    def test_paired_by_cli_is_picked_up_by_service(self):
        self.assertFalse(api.has_token())
        # As `rrkiosk pair` does in its own process:
        api.update_device_file(paired_account="Acme Timing", paired_label="Stage")
        os.makedirs(os.path.dirname(api.TOKEN_FILE), exist_ok=True)
        with open(api.TOKEN_FILE, "w") as f:
            f.write(TOKEN)
        self.assertTrue(api.has_token())
        r = self.records("PAIRED")[0]
        self.assertEqual((r["data"]["account"], r["data"]["method"]),
                         ("Acme Timing", "cli"))

    def test_token_revoked_once_with_reason(self):
        self.give_token()
        M.revoked = True
        for _ in range(3):
            with self.assertRaises(api.AuthError):
                api.heartbeat("x")
        revoked = self.records("TOKEN_REVOKED")
        self.assertEqual(len(revoked), 1)
        self.assertEqual(revoked[0]["data"]["reason"], "unauthorized")
        self.assertEqual(revoked[0]["data"]["error"], "token_revoked")

        M.revoked = False
        self.configure(device_id="K-9999")
        with self.assertRaises(api.DeviceMismatch):
            api.heartbeat("x")
        self.assertEqual(self.records("TOKEN_REVOKED")[-1]["data"]["reason"],
                         "device_mismatch")

    def test_settings_changed_lists_keys_hides_secrets(self):
        self.give_token()
        M.settings = {"PresenterUrl": "https://example.com/a",
                      "UpdateApiKey": "SECRET-UPDATE", "ListApiKey": "SECRET-LIST"}
        api.heartbeat("x")
        api.heartbeat("x")                       # 304: no new record
        M.etag = '"v2"'
        M.settings = dict(M.settings, PresenterUrl="https://example.com/b")
        api.heartbeat("x")
        first, second = self.records("SETTINGS_CHANGED")
        self.assertEqual(first["data"]["changed"],
                         ["ListApiKey", "PresenterUrl", "UpdateApiKey"])
        self.assertEqual(first["data"]["values"],
                         {"PresenterUrl": "https://example.com/a"})
        self.assertEqual((first["data"]["source"], first["data"]["etag"]),
                         ("heartbeat", '"v1"'))
        self.assertEqual(second["data"]["changed"], ["PresenterUrl"])
        self.assertNotIn("SECRET", "".join(log._read_queue()))

    def test_server_unreachable_then_restored(self):
        self.give_token()
        saved, after = api.API_BASE, api.UNREACHABLE_AFTER
        api.UNREACHABLE_AFTER = 0
        self.addCleanup(setattr, api, "UNREACHABLE_AFTER", after)
        api.API_BASE = "http://127.0.0.1:1/kiosk/api/v1"
        try:
            for _ in range(2):
                with self.assertRaises(api.ApiError):
                    api.heartbeat("x")
        finally:
            api.API_BASE = saved
        api.heartbeat("x")
        api.heartbeat("x")
        down = self.records("SERVER_UNREACHABLE")
        self.assertEqual(len(down), 1)
        self.assertEqual(down[0]["data"]["error"], "network_error")
        self.assertTrue(TS_RE.match(down[0]["data"]["since"]))
        self.assertEqual(len(self.records("SERVER_RESTORED")), 1)

    def test_passings_rejected_and_denied_are_logged(self):
        M.reject_passings = True
        passings.record_passing("000123", "garbage")
        self.give_token()
        sender = passings.PassingSender(self.stop)
        sender.start()
        self.assertTrue(self.wait_for(lambda: self.records("PASSINGS_REJECTED")))
        r = self.records("PASSINGS_REJECTED")[0]
        self.assertEqual((r["level"], r["data"]),
                         ("ERROR", {"file_id": "000123", "count": 1,
                                    "error": "passing_invalid"}))
        M.reject_passings = False
        M.capability_denied = True
        passings.record_passing("000124", "a")
        sender.join(5)
        self.assertTrue(sender.denied)
        self.assertEqual(self.records("PASSINGS_DENIED")[0]["data"],
                         {"file_id": "000124", "error": "capability_denied"})

    def test_upload_failed_is_logged(self):
        self.configure(device_type="checkin")
        path = os.path.join(self.work, "bad.png")
        with open(path, "wb") as f:
            f.write(b"not a png")
        item_id = uploads.record_upload("signatures", ["cdk", "uid1"], path)
        self.give_token()
        uploads.UploadSender(self.stop).start()
        self.assertTrue(self.wait_for(lambda: self.records("UPLOAD_FAILED")))
        r = self.records("UPLOAD_FAILED")[0]
        self.assertEqual(r["data"], {"kind": "signatures", "id": item_id,
                                     "reason": "invalid_image"})

    def test_queue_trimmed_is_logged(self):
        saved = log.QUEUE_CAP
        log.QUEUE_CAP = 10
        self.addCleanup(setattr, log, "QUEUE_CAP", saved)
        log._appends_since_trim = 0
        for i in range(500):
            log.event("PASSING_RECORDED", file_id="000123", count=i)
        trimmed = self.records("LOG_QUEUE_TRIMMED")
        self.assertEqual(len(trimmed), 1)
        self.assertEqual(trimmed[0]["data"], {"dropped": 490, "cap": 10})

    # --- sender -----------------------------------------------------------

    def test_sender_sends_v1_leftovers_as_text_then_ndjson(self):
        for i in range(3):
            log.enqueue(log.build_line("INFO", "BOOT", f"old={i}"))
        log.event("PAGE_LOADED", screen=1, url="u")
        log.enqueue(log.build_line("WARN", "URL_FAILED", "old"))
        self.assertEqual(log.queue_counts(), {"v1": 4, "v2": 1})
        self.give_token()
        log.LogSender(self.stop).start()
        self.assertTrue(self.wait_for(lambda: log.queue_length() == 0))
        self.assertEqual(M.log_ctypes,
                         ["text/plain", "application/x-ndjson", "text/plain"])
        self.assertEqual(len(M.stored_logs), 5)

    def test_rejected_batch_is_logged_once(self):
        M.reject_logs = 100              # server refuses everything for a while
        log.event("PAGE_LOADED", screen=1, url="u")
        self.give_token()
        log.LogSender(self.stop).start()
        self.assertTrue(self.wait_for(lambda: len(M.log_ctypes) >= 2))
        time.sleep(0.5)
        self.assertEqual(len(M.log_ctypes), 2)      # no endless loop of notes
        M.reject_logs = 0
        log.event("PAGE_LOADED", screen=2, url="u")
        self.assertTrue(self.wait_for(lambda: log.queue_length() == 0))
        sent = [json.loads(l) for l in M.stored_logs]
        self.assertEqual([r["code"] for r in sent], ["PAGE_LOADED"])

    # --- v1 shim ------------------------------------------------------------

    def test_shim_transponder_dispense_attempts(self):
        code, level, data = log.map_v1("TRANSPONDER", "NO_SCAN,MISMATCH",
                                       '{"Battery": 3.1, "ElapsedSecs": 12, '
                                       '"AssignedUID": "u9", "FileName": "f.jpg"}',
                                       "ZHDCE55", "QR1", "u1")
        self.assertEqual((code, level), ("DISPENSE_ATTEMPT", "WARN"))
        self.assertEqual(data, {"battery": 3.1, "elapsed_s": 12,
                                "assigned_uid": "u9", "scan_file": "f.jpg",
                                "transponder": "ZHDCE55", "qr": "QR1", "uid": "u1",
                                "outcome": "rejected",
                                "reasons": ["NO_SCAN", "MISMATCH"],
                                "v1_code": "NO_SCAN,MISMATCH"})
        code, level, data = log.map_v1("TRANSPONDER", "SUCCESS")
        self.assertEqual((code, level, data["outcome"]),
                         ("DISPENSE_ATTEMPT", "INFO", "ok"))
        self.assertEqual(log.map_v1("INFO", "ASSIGNMENT_ERROR")[:2],
                         ("CHECKIN_WRITE", "ERROR"))
        self.assertEqual(log.map_v1("INFO", "SESSION_START",
                                    '{"DeviceFW": "2.0", "LocalIP": "1.2.3.4"}'),
                         ("BOOT", "INFO", {"fw": "2.0", "ip": "1.2.3.4",
                                           "v1_code": "SESSION_START"}))

    def test_shim_checkin_drops_names(self):
        line = log.log_event("INFO", "CHECKIN_RETURNED", json.dumps(
            {"CompDayKey": "HYX/SAT", "Bib": "1043", "Name": "Jane Doe",
             "Location": "Dallas", "EventID": "123", "File": "f_1", "Count": 3}))
        r = json.loads(line)
        self.assertEqual((r["code"], r["data"]["outcome"]), ("CHIP_RETURN", "returned"))
        self.assertEqual(r["data"], {"comp_day_key": "HYX/SAT", "bib": "1043",
                                     "event_id": "123", "file_id": "f_1",
                                     "count": 3, "outcome": "returned",
                                     "v1_code": "CHECKIN_RETURNED"})
        self.assertNotIn("Jane", "".join(log._read_queue()))

    def test_shim_other_mappings(self):
        self.assertEqual(log.map_v1("WARN", "TOKEN_REVOKED", "device_mismatch")[2],
                         {"reason": "device_mismatch"})
        self.assertEqual(log.map_v1("WARN", "TOKEN_REVOKED", "token_revoked")[2],
                         {"reason": "unauthorized", "error": "token_revoked"})
        self.assertEqual(log.map_v1("INFO", "SETTINGS_CHANGED",
                                    "source=heartbeat keys=A,B")[2],
                         {"source": "heartbeat", "changed": ["A", "B"]})
        self.assertEqual(log.map_v1("INFO", "STATUS_OK",
                                    "operational, no errors")[2],
                         {"details": "operational, no errors"})
        self.assertEqual(log.map_v1("WARN", "USB_BOX_POWERLOSS_FAILED")[:2],
                         ("TIMING_BOX_CONFIG", "WARN"))
        code, level, data = log.map_v1("CUSTOM", "SOMETHING_NEW", "x=1")
        self.assertEqual((code, level, data), ("SOMETHING_NEW", "INFO",
                                               {"x": "1", "v1_type": "CUSTOM"}))
        # Unknown v1 codes are written, never raise, even in strict mode.
        r = json.loads(log.log_event("CUSTOM", "SOMETHING_NEW"))
        self.assertEqual(r["cat"], "unknown")
        self.assertTrue(os.path.exists(os.path.join(log.LOG_DIR, "CUSTOM.txt")))

    def test_shim_boot_after_client_boot_and_dedup(self):
        log.boot(handle_exit=False)
        r = json.loads(log.log_event("INFO", "BOOT", "fw=3.0.0 hw=Pi paired=True"))
        self.assertEqual((r["code"], r["seq"]), ("BOOT_DETAILS", 2))
        list(api.pair())                                   # client writes PAIRED
        log.log_event("INFO", "PAIRED", "account=Acme")    # firmware's own copy
        self.assertEqual(len(self.records("PAIRED")), 1)   # sent once
        with open(os.path.join(log.LOG_DIR, "INFO.txt")) as f:
            self.assertIn("account", f.read())              # kept locally


class TestStatus(Base):
    def test_change_only(self):
        st = status.DeviceStatus()
        with redirect_stdout(io.StringIO()):
            st.report({})                                   # first check: OK
            st.set("DISPLAY_MISSING", expected=2, connected=["HDMI-1"])
            st.set("DISPLAY_MISSING", expected=2, connected=[])   # no new record
            st.report({"DISPLAY_MISSING": {"expected": 2, "connected": []},
                       "TIMING_BOX_MISSING": {"port": "/dev/ttyUSB0"}})
            self.assertTrue(st.clear("DISPLAY_MISSING"))
            self.assertFalse(st.clear("DISPLAY_MISSING"))
            st.set("TIMING_BOX_MISSING", "WARN")              # level change: logged
            st.report([])
            st.report([])                                     # nothing new
        recs = [json.loads(l) for l in log._read_queue()]
        self.assertEqual([r["code"] for r in recs],
                         ["STATUS_OK", "DISPLAY_MISSING", "TIMING_BOX_MISSING",
                          "STATUS_CLEARED", "TIMING_BOX_MISSING", "STATUS_OK"])
        self.assertEqual(recs[0]["data"], {"cleared": []})
        self.assertEqual(recs[2]["level"], "ERROR")
        self.assertEqual(recs[3]["data"]["code"], "DISPLAY_MISSING")
        self.assertIn("duration_s", recs[3]["data"])
        self.assertEqual(recs[4]["level"], "WARN")
        self.assertEqual(recs[5]["data"]["cleared"], ["TIMING_BOX_MISSING"])
        self.assertTrue(st.ok)

    def test_module_functions(self):
        with redirect_stdout(io.StringIO()):
            status.set("GPIO_UNAVAILABLE", pin=17, role="gate")
            self.assertEqual(status.problems(), {"GPIO_UNAVAILABLE": {"pin": 17, "role": "gate"}})
            status.clear_all()
        self.assertTrue(status.ok())


class TestCli(Base):
    def run_cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["--device-file", api.device_file_path(), *args])
        return code, out.getvalue()

    def test_pair_status_unpair(self):
        code, out = self.run_cli("pair", "--allow-root")
        self.assertEqual(code, 0)
        self.assertIn("7K4Q-9MXT", out)
        self.assertIn("Paired to Acme Timing", out)
        self.assertNotIn(TOKEN, out)

        code, out = self.run_cli("status", "--check")
        self.assertIn("rrk_q3Zk8Tb1", out)
        self.assertIn("Acme Timing / Stage", out)
        self.assertNotIn(TOKEN, out)

        code, out = self.run_cli("unpair", "--yes", "--allow-root")
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(api.TOKEN_FILE))


if __name__ == "__main__":
    unittest.main(verbosity=2)
