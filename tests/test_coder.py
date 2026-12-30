import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from relaymind import coder, local_server
from relaymind.cloud_config import routes_from
from relaymind.providers import ProviderError
from relaymind.providers import Request as Task
from tests.test_dashboard import BROWSER_CHECK, AppCase

MODELS = {"providers": {"polystrata": {"baseUrl": "http://127.0.0.1:8080/v1", "models": [
    {"id": "qwen4-35b-a3b-ud-iq2_xs", "name": "Qwen4 Local", "contextWindow": 65536, "maxTokens": 16384}]}}}
WSL = "6.6-microsoft-standard-WSL2"


def make_coder(parent, models=MODELS):
    folder = Path(parent, "AI-Companion-Z", "coder")
    for path, text in (("config/pi/models.json", json.dumps(models)), (coder.START_SCRIPT, "@echo off\r\n")):
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text, encoding="utf-8")
    return folder


class ModelServer(BaseHTTPRequestHandler):
    status, reply, retry_after = 200, b"{}", None

    def do_POST(self):
        self.server.seen.append((self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(self.server.status)
        self.send_header("Content-Length", str(len(self.server.reply)))
        if self.server.retry_after:
            self.send_header("Retry-After", self.server.retry_after)
        self.end_headers()
        self.wfile.write(self.server.reply)

    def do_GET(self):
        self.send_error(404)

    def log_message(self, *args):
        pass


@unittest.skipUnless(shutil.which("curl"), "needs curl")
class WindowsSideTests(unittest.TestCase):
    """A server that this Linux cannot reach, but Windows can. The real curl plays the part of the one in Windows."""

    def setUp(self):
        tools = tempfile.TemporaryDirectory()
        self.addCleanup(tools.cleanup)
        self.calls = Path(tools.name, "calls")
        curl = Path(tools.name, "curl.exe")
        curl.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{self.calls}'\nexec '{shutil.which('curl')}' \"$@\"\n")
        curl.chmod(0o755)
        self.server = HTTPServer(("127.0.0.1", 0), ModelServer)
        self.server.seen, self.server.status, self.server.reply, self.server.retry_after = [], 200, b"{}", None
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        for change in (patch("relaymind.repository.release", return_value=WSL),
                       patch("relaymind.local_server._listens_here", return_value=False),
                       # A proxy that does not exist: the request only arrives if it is not used.
                       patch.dict(os.environ, {"PATH": f"{tools.name}:{os.environ['PATH']}", "http_proxy": "http://127.0.0.1:9", "no_proxy": ""})):
            change.start()
            self.addCleanup(change.stop)

    def route(self):
        until = time.time() + 1000
        return routes_from([{
            "provider": "local", "account": "main", "model": "coder", "port": self.server.server_port,
            "pricing": {"reference": "x", "valid_until": until, "provider_enforced_free_only": True},
            "privacy": {"reference": "x", "valid_until": until, "no_sale": True, "automation_allowed": True},
            "token_limits": {"prompt": 100, "completion": 50}, "quotas": {"requests": {"limit": 5, "window_seconds": 60}}}], lambda _: None)[0]

    def test_a_request_goes_through_windows_once_and_unchanged(self):
        text = 'Pröject "quotes" 100% & \\ \n' + "x" * 200_000  # More than a command line can hold.
        self.server.reply = json.dumps({"model": "coder", "usage": {"total_tokens": 7}, "choices": [
            {"finish_reason": "stop", "message": {"content": "{\"a\": \"ü\\n\"}"}}]}).encode()
        result = self.route().adapter.invoke("coder", Task(text, "public", "code"))
        self.assertEqual((result.output.decode(), result.usage), ('{"a": "ü\\n"}', {"tokens": 7}))
        (path, headers, body), = self.server.seen
        self.assertEqual((path, headers["Content-Type"]), ("/v1/chat/completions", "application/json"))
        self.assertEqual(json.loads(body)["messages"][1]["content"], text)
        self.assertNotIn("quotes", self.calls.read_text())  # Other users can read a command line.

    def test_errors_are_those_of_any_other_service(self):
        route = self.route()
        for status, retry_after in ((429, "3"), (503, None), (302, None)):
            self.server.status, self.server.retry_after = status, retry_after
            with self.subTest(status), self.assertRaises(ProviderError) as caught:
                route.adapter.invoke("coder", Task("x", "public", "code"))
            self.assertEqual((caught.exception.status, caught.exception.retry_after), (status, retry_after and 3.0))
        self.server.status, self.server.reply = 502, b'{"error": {"code": "structured_output_failed"}}'
        self.assertEqual(route.adapter.invoke("coder", Task("x", "public", "code")).output, b"")

    def test_a_server_that_is_off(self):
        port = self.server.server_port
        self.assertTrue(local_server.answers(port))  # Even a 404 is an answer.
        self.server.shutdown()
        self.server.server_close()
        self.assertFalse(local_server.answers(port))
        with self.assertRaises(URLError):
            local_server.LocalOpener(None).open(Request(f"http://127.0.0.1:{port}/", data=b"{}"), 5)

    def test_a_server_in_linux_is_asked_directly(self):
        with patch("relaymind.local_server._listens_here", return_value=True), self.assertRaises(HTTPError):
            local_server.LocalOpener(build_opener(ProxyHandler({}))).open(
                Request(f"http://127.0.0.1:{self.server.server_port}/"), 5)
        self.assertFalse(self.calls.exists())


class CoderTests(AppCase):
    """The coder's model on the page."""

    def setUp(self):
        super().setUp()
        self.place = self.home / "GitHub"
        self.project_folder = self.place / "project"
        subprocess.run(["git", "clone", "-q", self.repo, self.project_folder], check=True)
        # The checkout of this test may itself have AI-Companion-Z beside it.
        elsewhere = patch("relaymind.coder.__file__", str(self.home / "Relay" / "relaymind" / "coder.py"))
        elsewhere.start()
        self.addCleanup(elsewhere.stop)

    def test_the_coder_is_found_beside_a_project_and_described(self):
        self.begin(self.project_folder)
        self.assertIsNone(self.ask("GET", "/api/state")["coder"])
        make_coder(self.place)
        self.assertEqual(self.ask("GET", "/api/state")["coder"], {
            "name": "Qwen4 Local", "model": "qwen4-35b-a3b-ud-iq2_xs", "port": 8080, "context_bytes": 45056,
            "token_limits": {"prompt": 45056, "completion": 16384}, "can_start": False})

    def test_unexpected_settings_are_no_offer(self):
        for change in ({"baseUrl": "http://192.168.1.5:8080/v1"}, {"baseUrl": "http://127.0.0.1/v1"}, {"models": []}):
            with self.subTest(change):
                folder = make_coder(self.place, {"providers": {"polystrata": {**MODELS["providers"]["polystrata"], **change}}})
                self.assertIsNone(coder.describe(folder))
        (folder / "config/pi/models.json").write_text("{")
        self.assertIsNone(coder.describe(folder))

    def test_the_model_is_started_once(self):
        folder = make_coder(self.place)
        tools = self.home / "tools"
        tools.mkdir()
        (tools / "wslpath").write_text("#!/bin/sh\necho \"C:\\\\it's here\"\n")
        (tools / "powershell.exe").write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{self.home}/started'\n[ ! -e '{self.home}/broken' ]\n")
        for tool in tools.iterdir():
            tool.chmod(0o755)
        self.begin(Path(self.repo), self.project_folder)
        entry = self.entry(coder.describe(folder)["model"], provider="local", port=8080)
        self.ask("POST", "/api/services", {"entry": entry})
        with patch("relaymind.local_server.answers", return_value=False) as answers:
            self.assertEqual(self.services()[0]["server"], {"state": "stopped", "can_start": False})
            self.assertIn("yourself", self.ask("POST", "/api/services/start", {}, status=400)["error"])
            with patch("relaymind.repository.release", return_value=WSL), patch("relaymind.coder.on_windows_drive", return_value=True), \
                    patch.dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}"):
                (self.home / "broken").touch()
                self.assertIn("did not open", self.ask("POST", "/api/services/start", {}, status=400)["error"])
                (self.home / "broken").unlink()
                self.assertEqual(self.services()[0]["server"], {"state": "stopped", "can_start": True})
                self.ask("POST", "/api/services/start", {})
                self.assertEqual(self.services()[0]["server"]["state"], "starting")
                self.assertIn("already", self.ask("POST", "/api/services/start", {}, status=400)["error"])
                started = (self.home / "started").read_text().splitlines()
                self.assertEqual(len(started), 2)
                self.assertIn("-FilePath 'C:\\it''s here'", started[-1])
            asked = answers.call_count
            self.services()
            self.assertEqual(answers.call_count, asked)  # The page asks often, and each look starts a program.
            answers.return_value = True
            self.server.probes.clear()
            self.assertEqual(self.services()[0]["server"]["state"], "running")

    @unittest.skipUnless(shutil.which("node") and BROWSER_CHECK.exists(), "needs Node.js and ZCD beside this repository")
    def test_adding_it_in_a_real_browser(self):
        make_coder(self.place)
        self.begin(Path(self.repo), self.project_folder)
        with patch("relaymind.local_server.answers", return_value=False):
            for size in ("1280x900", "375x800"):
                result = subprocess.run(["node", BROWSER_CHECK, "--out", self.repo, "--page", self.server.address, "--sizes", size,
                                         "--scenario", Path(__file__).with_name("coder_page.mjs")], capture_output=True, text=True, timeout=100)
                if "Playwright is not installed" in result.stdout + result.stderr:
                    self.skipTest("needs Playwright")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                entry, = self.settings.entries()
                self.assertEqual({name: entry[name] for name in ("provider", "model", "port", "context_bytes", "token_limits", "priority")}, {
                    "provider": "local", "model": "qwen4-35b-a3b-ud-iq2_xs", "port": 8080, "context_bytes": 45056,
                    "token_limits": {"prompt": 45056, "completion": 16384}, "priority": 20})
                self.assertEqual(list(entry["quotas"]), ["requests"])
                self.settings.remove_service(self.services()[0]["key"])


if __name__ == "__main__":
    unittest.main()
