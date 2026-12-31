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
else:
    options = dict(a[2:].split("=") for a in sys.argv if a.startswith("--") and "=" in a)
    port, path, served = options["http"], options.get("set-path"), json.loads(rules.read_text()) if rules.exists() else {}
    host = status["Self"]["DNSName"][:-1] + ":" + port
    handlers = served.get("Web", {}).get(host, {}).get("Handlers", {})
    if sys.argv[-1] == "off":
        if (path or "/") not in handlers: sys.exit("error: failed to remove web serve: handler does not exist")
        # Without a path, the real one removes all of them.
        for gone in [path] if path else list(handlers): del handlers[gone]
        if not handlers: del served["Web"][host], served["TCP"][port]
    else:
        served.setdefault("TCP", {})[port] = {"HTTP": True}
        served.setdefault("Web", {}).setdefault(host, {"Handlers": {}})["Handlers"][path or "/"] = {"Proxy": sys.argv[-1]}
    rules.write_text(json.dumps(served))
    if (home / "fails-late").exists(): sys.exit("timeout")
"""


class PhoneCase(AppCase):
    def setUp(self):
        super().setUp()
        self.tools = self.home / "tools"
        self.tools.mkdir()
        self.connect()
        fake = self.tools / "tailscale"
        fake.write_text(TAILSCALE)
        fake.chmod(0o755)
        patcher = patch.object(phone, "program", return_value=str(fake))
        patcher.start()
        self.addCleanup(patcher.stop)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{self.tools}:{old_path}"
        self.addCleanup(lambda: os.environ.__setitem__("PATH", old_path))

    def connect(self, name=NAME, state="Running", magic=True):
        (self.tools / "status").write_text(json.dumps({
            "BackendState": state, "Self": {"DNSName": name + "."}, "CurrentTailnet": {"MagicDNSEnabled": magic}}))

    def away(self, method, path, body=None, key="", host=f"pc:{phone.PORT}", **options):
        return self.ask(method, path, body, Host=host, Authorization=f"Bearer {key}", **options)

    def rules(self):
        """What Tailscale serves: {port: {path: target}}."""
        path = self.tools / "rules"
        served = json.loads(path.read_text()) if path.exists() else {}
        return {int(host.rsplit(":")[-1]): {mount: rule.get("Proxy") for mount, rule in web["Handlers"].items()}
                for host, web in served.get("Web", {}).items()}

    def serve(self, target, port=8765, path="/"):
        """The person changes the rules without this app."""
        subprocess.run([self.tools / "tailscale", "serve", "--bg", f"--http={port}", f"--set-path={path}", target], check=True)

    def saved(self):
        return json.loads((self.settings.directory / "phone.json").read_text())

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
        self.assertEqual((self.tools / "calls").read_text().splitlines()[-2],
                         f"serve --bg --yes --http=8765 --set-path=/ http://localhost:{self.server.server_port}")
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
        self.assertEqual(self.rules(), {})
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


class OwnershipTests(PhoneCase):
    """Relay removes and replaces only the rule that it made, as Tailscale has it now."""

    def setUp(self):
        super().setUp()
        self.phone = phone.Phone(self.settings)

    def restart(self):
        self.phone = phone.Phone(self.settings)

    def approved(self):
        self.phone.new_code()
        return self.phone.approve(self.phone.code, "My phone")["key"]

    def test_a_rule_that_was_changed_outside_stays(self):
        self.serve("http://localhost:4000", port=9000)
        self.phone.turn_on(8000)
        key = self.approved()
        self.serve("http://localhost:3000")
        self.phone.turn_off()
        self.assertEqual(self.rules(), {9000: {"/": "http://localhost:4000"}, 8765: {"/": "http://localhost:3000"}})
        self.assertEqual(self.phone.hosts(), [])
        self.assertTrue(self.phone.knows(key))
        self.restart()
        self.assertTrue(self.phone.knows(key))
        self.assertFalse(self.phone.wanted())
        with self.assertRaisesRegex(ValueError, "something else"):
            self.phone.turn_on(8000)
        self.assertEqual(self.rules()[8765], {"/": "http://localhost:3000"})

    def test_a_file_of_the_first_version_proves_nothing_by_itself(self):
        for target in ("http://localhost:3000", "http://localhost:8000"):
            with self.subTest(target):
                self.settings.write("phone.json", {"on": True, "port": 8000})
                self.serve(target)
                self.restart()
                self.phone.turn_off()
                self.assertEqual(self.rules(), {8765: {"/": target}} if "3000" in target else {})
        # There, "port" stayed behind after turning off. It is no claim any more.
        self.settings.write("phone.json", {"on": False, "port": 8000})
        self.serve("http://localhost:8000")
        self.phone.turn_off()
        self.assertEqual(self.rules(), {8765: {"/": "http://localhost:8000"}})

    def test_other_paths_on_the_same_port_stay(self):
        self.phone.turn_on(8000)
        self.serve("http://localhost:3000", path="/files")
        self.phone.turn_on(8001)
        self.assertEqual(self.rules(), {8765: {"/": "http://localhost:8001", "/files": "http://localhost:3000"}})
        self.phone.turn_off()
        self.assertEqual(self.rules(), {8765: {"/files": "http://localhost:3000"}})

    def test_rules_of_another_kind_are_not_ours(self):
        ours = {"/": {"Proxy": "http://localhost:8000"}}
        web = lambda handlers: {f"{NAME}:8765": {"Handlers": handlers}}
        for served in ({"TCP": {"8765": {"HTTPS": True}}, "Web": web(ours)},
                       {"TCP": {"8765": {"TCPForward": "localhost:8000"}}},
                       {"TCP": {"8765": {"HTTP": True}}, "Web": web({"/": {**ours["/"], "AcceptAppCaps": ["example.com/cap/x"]}})},
                       {"TCP": {"8765": {"HTTP": True}}, "Web": web({"/": {"Path": "/srv"}})},
                       {"Foreground": {"session": {"TCP": {"8765": {"HTTP": True}}, "Web": web(ours)}}}):
            with self.subTest(served):
                self.settings.write("phone.json", {"on": True, "ports": [8000]})
                (self.tools / "rules").write_text(json.dumps(served))
                with self.assertRaisesRegex(ValueError, "something else"):
                    self.phone.turn_on(8000)
                self.phone.turn_off()
                self.assertEqual(json.loads((self.tools / "rules").read_text()), served)

    def test_a_rule_that_is_already_gone(self):
        self.phone.turn_on(8000)
        (self.tools / "rules").unlink()
        self.phone.turn_off()
        self.assertEqual(self.saved(), {"on": False, "ports": []})

    def test_a_failed_activation_claims_nothing(self):
        (self.tools / "refuses").touch()
        with self.assertRaisesRegex(ValueError, "Access denied"):
            self.phone.turn_on(8000)
        self.assertEqual(self.saved(), {"on": False, "ports": []})
        self.assertEqual(self.phone.hosts(), [])
        (self.tools / "refuses").unlink()
        self.serve("http://localhost:8000")  # Now somebody else makes such a rule.
        self.restart()
        self.phone.turn_off()
        self.assertEqual(self.rules(), {8765: {"/": "http://localhost:8000"}})

    def test_a_failed_activation_after_a_restart_keeps_the_old_claim(self):
        self.phone.turn_on(8000)
        key = self.approved()
        (self.tools / "refuses").touch()
        self.restart()
        with self.assertRaisesRegex(ValueError, "Access denied"):
            self.phone.turn_on(8001)
        self.assertEqual(self.saved(), {"on": True, "ports": [8000]})  # The next start tries again.
        (self.tools / "refuses").unlink()
        self.restart()
        self.phone.turn_on(8002)
        self.assertEqual(self.rules(), {8765: {"/": "http://localhost:8002"}})
        self.assertTrue(self.phone.knows(key))

    def test_an_error_after_the_rule_was_changed(self):
        (self.tools / "fails-late").touch()
        self.phone.turn_on(8000)
        self.assertEqual((self.rules()[8765], len(self.phone.hosts())), ({"/": "http://localhost:8000"}, 2))
        self.phone.turn_off()
        self.assertEqual((self.rules(), self.saved()), ({}, {"on": False, "ports": []}))

    def test_an_end_in_the_middle_knows_the_old_and_the_new_rule(self):
        for real in (8000, 8001):  # The app ended before or after Tailscale changed the rule.
            with self.subTest(real):
                self.settings.write("phone.json", {"on": True, "ports": [8000, 8001]})
                self.serve(f"http://localhost:{real}")
                self.restart()
                self.phone.turn_on(8002)
                self.assertEqual((self.rules()[8765], self.saved()["ports"]), ({"/": "http://localhost:8002"}, [8002]))

    def test_an_activation_that_nobody_can_check_stays_noted(self):
        real, asked = phone._rule, []

        def once(name, ports):
            asked.append(ports)
            if len(asked) > 1:
                raise ValueError("Tailscale did not answer")
            return real(name, ports)

        with patch.object(phone, "_rule", once), self.assertRaisesRegex(ValueError, "did not answer"):
            self.phone.turn_on(8000)
        self.assertEqual(self.saved(), {"on": False, "ports": [8000]})
        self.phone.turn_off()
        self.assertEqual(self.rules(), {})

    def test_turning_off_without_tailscale_can_be_finished_later(self):
        self.phone.turn_on(8000)
        self.connect(state="Stopped")
        with self.assertRaisesRegex(ValueError, "not connected"):
            self.phone.turn_off()
        self.assertEqual((self.phone.hosts(), self.phone.wanted()), ([], False))
        self.connect(magic=False)
        self.phone.turn_off()
        self.assertEqual(self.rules(), {})

    def test_a_restart_leaves_a_rule_that_was_changed_meanwhile(self):
        self.phone.turn_on(8000)
        self.serve("http://localhost:3000")
        self.begin()
        with patch.object(dashboard, "PHONE_WAITS", ()):
            dashboard.reopen_phone(self.server)
        self.assertEqual(self.rules(), {8765: {"/": "http://localhost:3000"}})
        self.assertFalse(self.server.phone.state()["on"])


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
