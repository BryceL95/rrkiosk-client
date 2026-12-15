"""
Tests for rrkiosk-client against a mock /kiosk/api/v1 server.

    python tests/test_rrkiosk.py

The repo root is the package, so it is loaded under the name "rrkiosk"
whatever the folder is called.
"""

import importlib.util
import io
import json
import os
import shutil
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

from rrkiosk import api, log, passings, cli  # noqa: E402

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
            return self._send(200, {"device_id": DEVICE, "type": "relay",
                                    "label": "Stage", "account_name": "Acme Timing"})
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
            if self.headers.get("If-None-Match") == M.etag:
                return self._send(304)
            return self._send(200, {"settings": M.settings,
                                    "server_time": time.time()},
                              {"ETag": M.etag})
        if p == "/logs":
            lines = body.decode().split("\n")
            if len(lines) > 100:
                return self._err(413, "too_large")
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
        log.configure(log_dir=os.path.join(self.work, "logs"))
        passings.configure(queue_dir=os.path.join(self.work, "passings"))
        passings.BATCH_SIZE = 500

    def tearDown(self):
        self.stop.set()
        log.wake_sender()
        passings.wake_sender()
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
    def test_line_format(self):
        with redirect_stdout(io.StringIO()):
            line = log.log_event("INFO", "BOOT", "fw=3.0.0; bad\nline")
        fields = line.split(";")
        self.assertEqual(len(fields), 11)
        self.assertEqual((fields[1], fields[2], fields[4], fields[5], fields[6]),
                         (DEVICE, "0", "relay", "INFO", "BOOT"))
        self.assertTrue(os.path.exists(os.path.join(log.LOG_DIR, "INFO.txt")))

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

    def test_invalid_input(self):
        with self.assertRaises(passings.InvalidPassing):
            passings.record_passing("../etc", "a")
        with self.assertRaises(passings.InvalidPassing):
            passings.record_passing("000123", "  ")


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
