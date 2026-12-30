import json
import os
import shutil
import subprocess
import threading
import time
import unittest
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch

from relaymind import coder, dashboard, phone
from relaymind.providers import Request
from relaymind.settings import Settings
from tests.test_coder import ModelServer, make_coder
from tests.test_dashboard import BROWSER_CHECK, AppCase

NAME = "pc.tail1.ts.net"
# Keeps its rules in a file, like the real one. The shapes come from the source of Tailscale 1.107.
TAILSCALE = """#!/usr/bin/env python3
import json, sys
from pathlib import Path
home = Path(__file__).parent
with open(home / "calls", "a") as calls: calls.write(" ".join(sys.argv[1:]) + "\\n")
status, rules = json.loads((home / "status").read_text()), home / "rules"
if sys.argv[1] == "status": print(json.dumps(status))
elif sys.argv[1:3] == ["serve", "status"]: print(rules.read_text() if rules.exists() else "{}")
elif (home / "refuses").exists(): sys.exit("Access denied: serve config denied")
elif sys.argv[-1] == "off": rules.unlink()
else:
    port = next(a.split("=")[1] for a in sys.argv if a.startswith("--http="))
    rules.write_text(json.dumps({"TCP": {port: {"HTTP": True}}, "Web": {
        status["Self"]["DNSName"][:-1] + ":" + port: {"Handlers": {"/": {"Proxy": sys.argv[-1]}}}}}))
"""


class PhoneCase(AppCase):
    def setUp(self):
        super().setUp()
        self.tools = self.home / "tools"
        self.tools.mkdir()
        self.connect()
        (self.tools / "tailscale").write_text(TAILSCALE)
        (self.tools / "tailscale").chmod(0o755)
        os.environ["PATH"] = f"{self.tools}:{os.environ['PATH']}"

    def connect(self, name=NAME, state="Running", magic=True):
        (self.tools / "status").write_text(json.dumps({
            "BackendState": state, "Self": {"DNSName": name + "."}, "CurrentTailnet": {"MagicDNSEnabled": magic}}))

    def away(self, method, path, body=None, key="", host=f"pc:{phone.PORT}", **options):
        return self.ask(method, path, body, Host=host, Authorization=f"Bearer {key}", **options)

    def pair(self, name="My phone"):
        code = self.ask("POST", "/api/phone/code", {})["code"]
        return self.away("POST", "/api/approve", {"code": f"{code[:4]} {code[4:]}", "name": name})["key"]


class PhoneTests(PhoneCase):
    def test_a_phone_is_let_in_with_a_code_and_can_be_removed(self):
        self.begin(Path(self.repo))
        self.assertEqual(self.ask("GET", "/api/phone"), {"installed": True, "on": False, "addresses": [], "devices": []})
        self.away("GET", "/", status=403)
        self.assertIn("first", self.ask("POST", "/api/phone/code", {}, status=400)["error"])
        self.assertEqual(self.ask("POST", "/api/phone/on", {})["addresses"], ["http://pc:8765", f"http://{NAME}:8765"])
        self.assertEqual((self.tools / "calls").read_text().splitlines()[-1],
                         f"serve --bg --yes --http=8765 http://localhost:{self.server.server_port}")
        self.away("GET", "/")  # The page itself holds nothing private.
        self.away("GET", "/api/state", status=401)
        self.assertIn("No code", self.away("POST", "/api/approve", {"code": ""}, status=400)["error"])
        key = self.pair()
        for host in ("pc:8765", f"PC.Tail1.ts.net:8765"):
            state = self.away("GET", "/api/state", key=key, host=host)
        self.assertEqual((state["away"], state["folder_window"], len(state["folders"])), (True, False, 1))
        self.away("GET", "/api/folders/0/projects", key=key)
        # Neither key works in the other place.
        self.away("GET", "/api/state", key=self.server.key, status=401)
        self.ask("GET", "/api/state", Authorization=f"Bearer {key}", status=401)
        saved = self.settings.directory / "devices.json"
        self.assertNotIn(key, saved.read_text())
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        device, = self.ask("GET", "/api/phone")["devices"]
        self.assertEqual((device["name"], sorted(device)), ("My phone", ["added", "id", "name"]))
        self.assertEqual(self.ask("POST", "/api/phone/remove", {"device": device["id"]})["devices"], [])
        self.away("GET", "/api/state", key=key, status=401)

    def test_what_only_the_computer_may_do(self):
        self.begin(Path(self.repo))
        self.ask("POST", "/api/phone/on", {})
        key = self.pair()
        for method, path in (("POST", "stop"), ("POST", "code"), ("POST", "enter"), ("POST", "folders/choose"), ("GET", "phone"),
                             ("POST", "phone/code"), ("POST", "phone/on"), ("POST", "phone/off"), ("POST", "phone/remove")):
            with self.subTest(path):
                self.away(method, f"/api/{path}", {} if method == "POST" else None, key=key, status=403)
        self.assertFalse(self.server.stopping)
        # Funnel would be the open internet, also with a good key.
        for path in ("/", "/api/state"):
            self.away("GET", path, key=key, status=403, **{"Tailscale-Funnel-Request": "?1"})
        for host in ("pc", "pc:80", "other:8765", f"evil.{NAME}:8765", ""):
            self.away("GET", "/api/state", key=key, host=host, status=403)

    def test_codes_cannot_be_guessed_or_used_twice(self):
        self.begin()
        self.ask("POST", "/api/phone/on", {})
        code = self.ask("POST", "/api/phone/code", {})["code"]
        self.assertRegex(code, "^[0-9]{8}$")
        wrong = f"{(int(code) + 1) % 10 ** 8:08}"
        for _ in range(phone.CODE_TRIES):
            self.assertIn("wrong", self.away("POST", "/api/approve", {"code": wrong}, status=400)["error"])
        self.assertIn("No code", self.away("POST", "/api/approve", {"code": code}, status=400)["error"])
        code = self.ask("POST", "/api/phone/code", {})["code"]
        self.away("POST", "/api/approve", {"code": code})
        self.away("POST", "/api/approve", {"code": code}, status=400)
        code = self.ask("POST", "/api/phone/code", {})["code"]
        self.server.phone.code_ends = time.monotonic() - 1
        self.away("POST", "/api/approve", {"code": code}, status=400)
        self.assertEqual(len(self.server.phone.devices), 1)

    def test_what_keeps_tailscale_from_working(self):
        self.begin()
        turn_on = lambda: self.ask("POST", "/api/phone/on", {}, status=400)["error"]
        self.connect(state="NeedsLogin")
        self.assertIn("sign in", turn_on())
        self.connect(magic=False)
        self.assertIn("MagicDNS", turn_on())
        self.connect()
        (self.tools / "refuses").touch()
        self.assertIn("Access denied", turn_on())
        (self.tools / "refuses").unlink()
        # A rule of the person's own is never replaced.
        for rule in ({"TCP": {"8765": {"TCPForward": "localhost:22"}}},
                     {"TCP": {"8765": {"HTTP": True}}, "Web": {f"{NAME}:8765": {"Handlers": {"/": {"Proxy": "http://localhost:3000"}}}}}):
            (self.tools / "rules").write_text(json.dumps(rule))
            self.assertIn("something else", turn_on())
            self.assertEqual(json.loads((self.tools / "rules").read_text()), rule)
        self.assertFalse(self.ask("GET", "/api/phone")["on"])
        with patch("relaymind.phone.program", return_value=None):
            self.assertIn("not installed", turn_on())
            self.assertFalse(self.ask("GET", "/api/phone")["installed"])

    def test_a_restart_keeps_the_phone_and_turning_off_closes_the_way(self):
        self.begin()
        self.ask("POST", "/api/phone/on", {})
        key = self.pair()
        self.settings = Settings(self.settings.directory)
        self.begin()  # Has another port, so the rule of before has to change.
        self.away("GET", "/api/state", key=key, status=403)
        self.connect(state="Starting")  # As just after the computer was started.
        with patch.object(dashboard, "PHONE_WAITS", (0,)), patch.object(dashboard.time, "sleep", side_effect=lambda _: self.connect()):
            dashboard.reopen_phone(self.server)
        self.assertIn(f"localhost:{self.server.server_port}", (self.tools / "rules").read_text())
        self.away("GET", "/api/state", key=key)
        self.ask("POST", "/api/phone/off", {})
        self.assertFalse((self.tools / "rules").exists())
        self.away("GET", "/api/state", key=key, status=403)
        dashboard.reopen_phone(self.server)
        self.assertFalse(self.ask("GET", "/api/phone")["on"])

    @unittest.skipUnless(shutil.which("node") and BROWSER_CHECK.exists(), "needs Node.js and ZCD beside this repository")
    def test_connecting_in_a_real_browser(self):
        self.connect("pc.localhost")  # Browsers find such names on this computer.
        self.begin(Path(self.repo))
        with patch.object(phone, "PORT", self.server.server_port):
            result = subprocess.run(["node", BROWSER_CHECK, "--out", self.repo, "--page", self.server.address, "--sizes", "375x800",
                                     "--scenario", Path(__file__).with_name("phone_page.mjs")], capture_output=True, text=True, timeout=100)
        if "Playwright is not installed" in result.stdout + result.stderr:
            self.skipTest("needs Playwright")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class WakeTests(AppCase):
    """The local model starts by itself for a request."""

    def setUp(self):
        super().setUp()
        folder = make_coder(self.home)
        self.model = HTTPServer(("127.0.0.1", 0), ModelServer)
        self.model.seen, self.model.status, self.model.retry_after = [], 200, None
        self.model.reply = json.dumps({"model": "coder", "choices": [{"finish_reason": "stop", "message": {"content": "hi"}}]}).encode()
        self.addCleanup(self.model.server_close)
        threading.Thread(target=self.model.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
        self.addCleanup(self.model.shutdown)
        self.starts, self.loaded = [], False
        found = {"name": "Coder", "model": "coder", "port": self.model.server_port}
        for change in (patch.object(coder, "find", return_value=folder), patch.object(coder, "describe", return_value=found),
                       patch.object(coder, "can_start", return_value=True), patch.object(coder, "start", side_effect=self.opened),
                       patch.object(dashboard, "WAKE_POLL_SECONDS", .01),
                       patch("relaymind.local_server.answers", side_effect=lambda port: self.loaded)):
            change.start()
            self.addCleanup(change.stop)
        self.begin(Path(self.repo))
        self.settings.save_service(self.entry("coder", provider="local", port=self.model.server_port))
        self.adapter = self.server.load_routes()[0].adapter

    def opened(self, folder):
        self.starts.append(folder)

    def request(self):
        return self.adapter.invoke("coder", Request("x", "public", "work")).output

    def test_requests_wait_for_one_start(self):
        answers = []
        threads = [threading.Thread(target=lambda: answers.append(self.request())) for _ in range(3)]
        for thread in threads:
            thread.start()
        self.until(lambda: self.starts)
        time.sleep(.1)
        self.assertEqual((len(self.starts), self.model.seen), (1, []))
        self.loaded = True
        for thread in threads:
            thread.join(10)
        self.assertEqual((answers, len(self.starts)), ([b"hi\n"] * 3, 1))
        self.request()
        self.assertEqual(len(self.starts), 1)

    def test_a_start_that_fails_is_not_repeated(self):
        with patch.object(dashboard, "LOADING_SECONDS", .05):
            self.request()
            self.request()
            self.assertEqual(len(self.starts), 1)
            self.assertTrue(self.services()[0]["server"]["failed"])
            self.ask("POST", "/api/services/start", {})  # The person tries again.
            self.assertEqual(len(self.starts), 2)

    def test_a_model_that_runs_or_is_not_the_coders_is_left_alone(self):
        self.loaded = True
        self.request()
        self.loaded = False
        self.server.wake_model(1)
        self.assertEqual(self.starts, [])


if __name__ == "__main__":
    unittest.main()
