import base64
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import app, runtime
from config import BotConfig
from security import check_bind_allowed

CREDS = {"DASHBOARD_USER": "daya", "DASHBOARD_PASSWORD": "correct-horse-battery", "AUTO_START_PAPER": "false"}
NO_CREDS = {"DASHBOARD_USER": "", "DASHBOARD_PASSWORD": "", "AUTO_START_PAPER": "false"}
CSRF = {"X-Requested-With": "ema-dashboard"}


def basic(user: str, pw: str) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


class TestDashboardAuth(unittest.TestCase):
    def setUp(self):
        self._cfg = runtime.config
        runtime.config = BotConfig(mode="PAPER", feed_source="SIMULATOR")

    def tearDown(self):
        if runtime.running:
            runtime.stop("test")
        runtime.config = self._cfg

    def test_every_route_requires_credentials_when_configured(self):
        with patch.dict(os.environ, CREDS), TestClient(app, client=("203.0.113.9", 4000)) as c:
            for method, path in (("GET", "/"), ("GET", "/api/state"), ("POST", "/api/start"),
                                 ("POST", "/api/stop"), ("POST", "/api/square-off"), ("POST", "/api/config"),
                                 ("GET", "/docs"), ("GET", "/openapi.json")):
                r = c.request(method, path, headers=CSRF)
                self.assertEqual(r.status_code, 401, path)
                self.assertIn("Basic", r.headers.get("www-authenticate", ""))
            self.assertEqual(c.get("/api/state", headers=basic("daya", "wrong-password-x")).status_code, 401)
            self.assertEqual(c.get("/api/state", headers=basic("daya", CREDS["DASHBOARD_PASSWORD"])).status_code, 200)
            with self.assertRaises(WebSocketDisconnect):
                with c.websocket_connect("/ws") as ws:
                    ws.receive_json()
            with c.websocket_connect("/ws", headers=basic("daya", CREDS["DASHBOARD_PASSWORD"])) as ws:
                self.assertIn("running", ws.receive_json())

    def test_post_needs_csrf_header_and_live_needs_server_opt_in(self):
        auth = basic("daya", CREDS["DASHBOARD_PASSWORD"])
        with patch.dict(os.environ, CREDS), TestClient(app, client=("203.0.113.9", 4000)) as c:
            self.assertEqual(c.post("/api/stop", headers=auth).status_code, 403)  # no CSRF header
            live = {"data": {"mode": "LIVE", "feed_source": "SAHI", "sahi_key_id": "k", "sahi_secret": "s"}}
            r = c.post("/api/start", json=live, headers={**auth, **CSRF})
            self.assertEqual(r.status_code, 400)
            self.assertIn("ALLOW_LIVE_TRADING", r.json()["detail"])
            self.assertFalse(runtime.running)
            self.assertEqual(c.post("/api/stop", headers={**auth, **CSRF}).status_code, 200)
            self.assertEqual(c.post("/api/square-off", headers={**auth, **CSRF}).status_code, 200)

    def test_without_credentials_only_direct_loopback_is_served(self):
        with patch.dict(os.environ, NO_CREDS):
            with TestClient(app, client=("203.0.113.9", 4000)) as c:
                self.assertEqual(c.get("/api/state").status_code, 403)
            with TestClient(app, client=("127.0.0.1", 4000)) as c:
                self.assertEqual(c.get("/api/state").status_code, 200)
                # a reverse proxy on the same box forwards a remote client: still refused
                self.assertEqual(c.get("/api/state", headers={"X-Forwarded-For": "198.51.100.7"}).status_code, 403)

    def test_distinct_wrong_guesses_lock_out_even_the_right_password(self):
        with patch.dict(os.environ, CREDS), TestClient(app, client=("203.0.113.77", 4000)) as c:
            for i in range(10):
                c.get("/api/state", headers=basic("daya", f"guess-number-{i}"))
            # locked: right and wrong credentials get the same answer (no correctness oracle)
            self.assertEqual(c.get("/api/state", headers=basic("daya", CREDS["DASHBOARD_PASSWORD"])).status_code, 429)
            self.assertEqual(c.get("/api/state", headers=basic("daya", "guess-number-99")).status_code, 429)
            # other clients are unaffected
        with patch.dict(os.environ, CREDS), TestClient(app, client=("203.0.113.78", 4000)) as c2:
            self.assertEqual(c2.get("/api/state", headers=basic("daya", CREDS["DASHBOARD_PASSWORD"])).status_code, 200)

    def test_stale_tab_repeating_old_password_never_locks_out(self):
        old = basic("daya", "the-old-password-1")
        with patch.dict(os.environ, CREDS), TestClient(app, client=("203.0.113.79", 4000)) as c:
            for _ in range(50):  # stale tab: /ws retries and /api/state probes with the same old creds
                self.assertEqual(c.get("/api/state", headers=old).status_code, 401)
                with self.assertRaises(WebSocketDisconnect):
                    with c.websocket_connect("/ws", headers=old) as ws:
                        ws.receive_json()
            self.assertEqual(c.get("/api/state", headers=basic("daya", CREDS["DASHBOARD_PASSWORD"])).status_code, 200)

    def test_lock_expires_and_repeats_do_not_extend_it(self):
        import security
        mw = security.DashboardAuthMiddleware(app=None)
        clock = [1000.0]
        with patch.object(security.time, "monotonic", lambda: clock[0]):
            for i in range(10):
                mw._record_failure("ip", f"Basic g{i}".encode())
            self.assertTrue(mw._locked("ip"))
            clock[0] += 200
            mw._record_failure("ip", b"Basic g3")  # repeat: must not refresh its timestamp
            clock[0] += 101  # 301 s after the first failures
            self.assertFalse(mw._locked("ip"))

    def test_frontend_stops_reconnecting_on_auth_errors(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text()
        self.assertIn("showSignInAgain", html)
        self.assertIn("[401, 403, 429].includes(res.status)", html)
        self.assertIn("if (wsStopped) return;", html)

    def test_frontend_settings_exist_in_config_and_text_is_never_parsed_as_html(self):
        import re
        from pathlib import Path
        from config import BotConfig
        html = (Path(__file__).resolve().parent.parent / "static" / "index.html").read_text()
        form = html[html.index('<fieldset id="form">'):html.index("</fieldset>")]
        ids = re.findall(r'<(?:input|select) id="(\w+)"', form)
        self.assertGreater(len(ids), 25)
        self.assertEqual([i for i in ids if not hasattr(BotConfig(), i)], [])
        self.assertNotIn(".innerHTML", html)

    def test_bind_guard(self):
        with patch.dict(os.environ, NO_CREDS):
            check_bind_allowed("127.0.0.1")
            with self.assertRaises(SystemExit):
                check_bind_allowed("0.0.0.0")
        with patch.dict(os.environ, {"DASHBOARD_USER": "u", "DASHBOARD_PASSWORD": "short"}):
            with self.assertRaises(SystemExit):
                check_bind_allowed("0.0.0.0")
        with patch.dict(os.environ, CREDS):
            check_bind_allowed("0.0.0.0")


if __name__ == "__main__":
    unittest.main()


class TestMinPasswordLength(unittest.TestCase):
    def test_configurable_minimum_with_hard_floor_of_8(self):
        ten = {"DASHBOARD_USER": "u", "DASHBOARD_PASSWORD": "abcdefghij"}
        with patch.dict(os.environ, {**ten, "DASHBOARD_MIN_PASSWORD_LENGTH": ""}):
            with self.assertRaises(SystemExit):
                check_bind_allowed("0.0.0.0")  # default 12
        with patch.dict(os.environ, {**ten, "DASHBOARD_MIN_PASSWORD_LENGTH": "10"}):
            check_bind_allowed("0.0.0.0")
        seven = {"DASHBOARD_USER": "u", "DASHBOARD_PASSWORD": "abcdefg", "DASHBOARD_MIN_PASSWORD_LENGTH": "4"}
        with patch.dict(os.environ, seven):
            with self.assertRaises(SystemExit):
                check_bind_allowed("0.0.0.0")  # floor 8 wins over 4
        with patch.dict(os.environ, {**ten, "DASHBOARD_MIN_PASSWORD_LENGTH": "abc"}):
            with self.assertRaises(SystemExit):
                check_bind_allowed("0.0.0.0")
