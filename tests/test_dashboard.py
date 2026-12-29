import fcntl
import http.client
import json
import shutil
import sqlite3
import subprocess
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from relaymind.controller import controller
from relaymind.dashboard import Dashboard, provider_list
from relaymind.providers import PolicyEvidence, ProviderError, Quota
from relaymind.simulation import simulated_routes
from relaymind.store import MIGRATION_2, MIGRATION_3, MIGRATION_4, MIGRATION_5, SCHEMA
from tests import test_core, test_routing
from tests.test_routing import ScriptedAdapter

BROWSER_CHECK = Path(__file__).parents[2] / "zaffirons-compounding-development/tools/browser-check.js"


class DashboardCase(unittest.TestCase):
    setUp = test_routing.RoutingTests.setUp
    git = test_routing.RoutingTests.git
    cli = test_core.CoreTests.cli
    routes = ()

    def route(self, name, adapter, **changes):
        # The dashboard uses the real time, so these reviews have to end in the real future.
        route = test_routing.RoutingTests.route(self, name, adapter, free_until=time.time() + 1000)
        return replace(route, **{"review": replace(route.review, valid_until=time.time() + 1000), **changes})

    def plan(self, *steps, policy="zero-cost"):
        with controller(self.repo) as app:
            return app.plan("demo", list(steps), policy=policy)

    def start(self, load=None):
        server = Dashboard(self.repo, load or (lambda: self.routes))
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.server = server
        return server

    def ask(self, method, path, *, status=200, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        connection.request(method, path, headers={"Authorization": f"Bearer {self.server.key}", **headers})
        response = connection.getresponse()
        self.headers, body = response.headers, response.read()
        self.assertEqual(response.status, status, body)
        return json.loads(body) if "json" in response.headers["Content-Type"] else body.decode()

    def until(self, condition):
        deadline = time.monotonic() + 15
        while not (found := condition()):
            self.assertLess(time.monotonic(), deadline, "Waited too long")
            time.sleep(.02)
        return found

    def project(self, pid=1):
        return self.ask("GET", f"/api/projects/{pid}")

    def states(self):
        return [task["state"] for task in self.project()["tasks"]]


class AccessTests(DashboardCase):
    def test_other_sites_and_other_users_get_nothing(self):
        self.plan("first", policy="offline")
        server = self.start()
        self.assertEqual(server.server_address[0], "127.0.0.1")
        own = f"127.0.0.1:{server.server_port}"
        for path in ("/", "/app.js", "/style.css"):
            self.assertNotIn(server.key, self.ask("GET", path, Authorization="", Host=own))
            self.assertIn("default-src 'none'", self.headers["Content-Security-Policy"])
            self.assertIsNone(self.headers["Access-Control-Allow-Origin"])
        for headers, status in (({"Authorization": ""}, 401), ({"Authorization": "Bearer wrong"}, 401),
                                ({"Authorization": "Bearer \u00e9"}, 401),
                                ({"Host": f"attacker.example:{server.server_port}"}, 403), ({"Host": "127.0.0.1"}, 403)):
            for method, path in (("GET", "/api/projects"), ("GET", "/api/projects/1"), ("GET", "/api/providers"),
                                 ("POST", "/api/projects/1/pause"), ("POST", "/api/projects/1/run")):
                with self.subTest(headers=headers, path=path):
                    self.assertEqual(list(self.ask(method, path, status=status, **headers)), ["error"])
        project = self.project()
        self.assertEqual((project["paused"], project["tasks"][0]["state"]), (0, "QUEUED"))

    def test_unknown_addresses(self):
        self.plan("first")
        self.start()
        for method, path in (("GET", "/../store.py"), ("GET", "/web/app.js"), ("GET", "/api/projects/1/run"),
                             ("POST", "/api/projects/1"), ("POST", "/api/providers"), ("GET", "/api/projects/x")):
            self.ask(method, path, status=404)
        for method, path in (("GET", "/api/projects/7"), ("POST", "/api/projects/7/run"), ("POST", "/api/projects/7/pause")):
            self.assertEqual(self.ask(method, path, status=400)["error"], "Unknown project")


class ProjectTests(DashboardCase):
    def test_pause_during_a_request_keeps_its_work_and_sends_no_other(self):
        asked, answer = threading.Event(), threading.Event()
        self.addCleanup(answer.set)

        def slow():
            asked.set()
            answer.wait(10)

        adapter = ScriptedAdapter(slow)
        self.routes = [self.route("one", adapter)]
        self.plan("first", "second", "third")
        self.start()
        self.ask("POST", "/api/projects/1/run")
        self.assertTrue(asked.wait(10))
        self.assertEqual(self.states(), ["RUNNING", "QUEUED", "QUEUED"])
        self.ask("POST", "/api/projects/1/pause")  # Would hang here if it waited for the lease.
        self.assertEqual(json.loads(self.cli("status", "1"))["paused"], 1)  # So would this.
        project = self.project()
        self.assertTrue(project["running"] and project["working"] and project["paused"])
        answer.set()
        self.until(lambda: not self.project()["running"])
        self.assertEqual(self.states(), ["COMMITTED", "QUEUED", "QUEUED"])
        self.assertEqual(len(adapter.calls), 1)
        self.ask("POST", "/api/projects/1/run")
        self.until(lambda: self.states() == ["COMMITTED"] * 3)
        project = self.until(lambda: not (now := self.project())["running"] and now)
        self.assertEqual((project["paused"], project["working"], project["error"]), (0, False, None))
        self.assertEqual([task["needs"] for task in project["tasks"]], [[], [1], [2]])
        self.assertEqual(project["events"][0]["type"], "COMMITTED")
        [row] = self.ask("GET", "/api/projects")["projects"]
        self.assertEqual((row["done"], row["tasks"], row["stuck"]), (3, 3, 0))

    def test_resume_before_the_pause_took_effect(self):
        asked, answer = threading.Event(), threading.Event()
        self.addCleanup(answer.set)
        adapter = ScriptedAdapter(lambda: (asked.set(), answer.wait(10)))
        self.routes = [self.route("one", adapter)]
        self.plan("first", "second")
        self.start()
        self.ask("POST", "/api/projects/1/run")
        self.assertTrue(asked.wait(10))
        self.ask("POST", "/api/projects/1/pause")
        self.ask("POST", "/api/projects/1/run")
        answer.set()
        self.until(lambda: self.states() == ["COMMITTED"] * 2)
        self.assertEqual(len(adapter.calls), 2)

    def test_pause_stops_the_change_to_another_provider(self):
        def fail():
            with controller(self.repo, lease=False) as other:
                other.pause(1, True)
            raise ProviderError(503)

        backup = ScriptedAdapter()
        self.plan("first")
        with controller(self.repo, routes=[self.route("one", ScriptedAdapter(fail), priority=1),
                                           self.route("two", backup)]) as app:
            app.run(1)
            self.assertEqual(app.db.execute("SELECT state FROM tasks").fetchone()[0], "QUEUED")
        self.assertEqual(backup.calls, [])

    def test_errors_are_shown(self):
        self.plan("first")
        self.start()
        self.assertIn("--provider-config", self.ask("POST", "/api/projects/1/run", status=400)["error"])
        self.routes = [self.route("one", ScriptedAdapter(RuntimeError("something odd")))]
        self.ask("POST", "/api/projects/1/run")
        project = self.until(lambda: (now := self.project())["error"] and now)
        self.assertEqual((project["running"], project["error"]), (False, "something odd"))
        self.ask("POST", "/api/projects/1/run")
        project = self.until(lambda: not (now := self.project())["running"] and now)
        self.assertEqual((project["error"], project["tasks"][0]["state"]), (None, "COMMITTED"))

    def test_upgrading_an_old_database_waits_for_the_lease(self):
        state = Path(self.repo, ".git/relaymind")
        state.mkdir()
        old = sqlite3.connect(state / "state.db")
        old.executescript(SCHEMA + MIGRATION_2 + MIGRATION_3 + MIGRATION_4 + MIGRATION_5)
        old.close()
        opened = threading.Event()

        def look():
            with controller(self.repo, lease=False):
                opened.set()

        with (state / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            thread = threading.Thread(target=look)
            thread.start()
            self.assertFalse(opened.wait(.3))
        thread.join(10)
        self.assertTrue(opened.is_set())


class ProviderTests(DashboardCase):
    def test_shows_what_the_router_would_decide(self):
        now, terms = time.time(), PolicyEvidence("terms", time.time() + 1000, no_sale=True, automation_allowed=True)
        self.routes = [
            self.route("used", ScriptedAdapter(), priority=9),
            self.route("limited", ScriptedAdapter(ProviderError(429, retry_after=60)), priority=10),
            self.route("refused", ScriptedAdapter(ProviderError(401)), priority=11),
            self.route("expired", ScriptedAdapter(), free_until=now - 1),
            self.route("keyless", ScriptedAdapter(), enabled=False),
            self.route("public", ScriptedAdapter(), review=terms),
        ]
        self.plan("first")
        with controller(self.repo, routes=self.routes) as app:
            app.run(1)
        self.start()
        data = self.ask("GET", "/api/providers")
        found = {route["provider"]: route for route in data["providers"]}
        self.assertEqual([route["provider"] for route in data["providers"]][:3], ["refused", "limited", "used"])
        self.assertEqual(found["used"]["accepts"], ["public", "private"])
        self.assertEqual(found["used"]["quotas"]["requests"]["used"], 1)
        self.assertEqual(found["used"]["quotas"]["tokens"]["used"], 2)
        self.assertAlmostEqual(found["used"]["quotas"]["tokens"]["frees_at"], now + 60, delta=15)
        self.assertAlmostEqual(found["limited"]["cooldown_until"], now + 60, delta=15)
        self.assertEqual(found["refused"]["disabled_reason"], "access_denied")
        self.assertEqual((found["expired"]["refusal"], found["expired"]["accepts"]), ("free_route_unverified", []))
        self.assertEqual(found["keyless"]["refusal"], "disabled")
        self.assertEqual(found["public"]["accepts"], ["public"])
        self.assertEqual(found["public"]["quotas"]["tokens"], {"limit": 50, "window_seconds": 60, "used": 0, "frees_at": None})

    def test_reads_the_configuration_again_and_reports_mistakes(self):
        loads = [lambda: [], lambda: simulated_routes()]

        def load():
            if not loads:
                raise ValueError("Invalid provider review at entry 1")
            return loads.pop(0)()

        self.start(load)
        self.assertEqual(self.ask("GET", "/api/providers")["providers"], [])
        self.assertIsNone(self.ask("GET", "/api/providers")["providers"][0]["review_ends"])
        self.assertIn("entry 1", self.ask("GET", "/api/providers", status=400)["error"])

    def test_request_on_its_way_counts_as_used(self):
        route = self.route("one", ScriptedAdapter(), quotas={"requests": Quota(3, 60)})
        self.plan("first")
        with controller(self.repo, routes=[route]) as app:
            seen = []
            with patch.object(route.adapter, "invoke", side_effect=lambda *_: seen.extend(provider_list(app)) or 1 / 0), \
                    self.assertRaises(ZeroDivisionError):
                app.run(1)
        self.assertEqual((seen[0]["answering"], seen[0]["quotas"]["requests"]["used"]), (True, 1))


@unittest.skipUnless(shutil.which("node") and BROWSER_CHECK.exists(), "needs Node.js and ZCD beside this repository")
class BrowserTests(DashboardCase):
    def test_page_in_a_real_browser(self):
        self.routes = [route for route in simulated_routes() if route.provider != "sim-primary"]
        text = "<img src=x onerror=document.title='broken'>"
        with controller(self.repo) as app:
            app.plan(text, [text], policy="zero-cost", privacy="public")
        self.start()
        scenario = Path(__file__).with_name("dashboard_page.mjs")
        sizes, output = ("1280x900", "375x800"), []
        for size in sizes:
            result = subprocess.run(["node", BROWSER_CHECK, "--out", self.repo, "--page", self.server.address,
                                     "--sizes", size, "--scenario", scenario], capture_output=True, text=True, timeout=100)
            output.append(result.stdout + result.stderr)
            if "Playwright is not installed" in output[-1]:
                self.skipTest("needs Playwright")
            self.assertEqual(result.returncode, 0, output[-1])
            with controller(self.repo) as app:
                app.plan(text, [text], policy="zero-cost", privacy="public")


if __name__ == "__main__":
    unittest.main()
