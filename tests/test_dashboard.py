import fcntl
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import patch

from relaymind.account_checks import PROVIDERS
from relaymind.cloud_config import KEY_NAMES
from relaymind.controller import controller
from relaymind.dashboard import Dashboard, RELOAD_ENV, ask_running, open_app, provider_list, reload_process, source_stamp, stop_running
from relaymind.folders import _as_shown, browse, open_folder
from relaymind.providers import PolicyEvidence, ProviderError, Quota
from relaymind.repository import Repository
from relaymind.settings import Settings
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
        server = Dashboard([Path(self.repo)], load or (lambda: self.routes))
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.server = server
        return server

    def ask(self, method, path, body=None, *, status=200, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(connection.close)
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers={"Authorization": f"Bearer {self.server.key}", **headers})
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
        return self.ask("GET", f"/api/folders/0/projects/{pid}")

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
            for method, path in (("GET", "/api/folders/0/projects"), ("GET", "/api/folders/0/projects/1"), ("GET", "/api/folders/0/providers"),
                                 ("POST", "/api/folders/0/projects/1/pause"), ("POST", "/api/folders/0/projects/1/run"),
                                 ("GET", "/api/state"), ("GET", "/api/browse"), ("POST", "/api/folders"),
                                 ("POST", "/api/services"), ("POST", "/api/services/start"), ("POST", "/api/code"), ("POST", "/api/folders/0/projects")):
                with self.subTest(headers=headers, path=path):
                    self.assertEqual(list(self.ask(method, path, status=status, **headers)), ["error"])
        project = self.project()
        self.assertEqual((project["paused"], project["tasks"][0]["state"]), (0, "QUEUED"))

    def test_unknown_addresses(self):
        self.plan("first")
        self.start()
        for method, path in (("GET", "/../store.py"), ("GET", "/web/app.js"), ("GET", "/api/folders/0/projects/1/run"),
                             ("POST", "/api/folders/0/projects/1"), ("POST", "/api/folders/0/providers"), ("GET", "/api/folders/0/projects/x")):
            self.ask(method, path, status=404)
        for method, path in (("GET", "/api/folders/0/projects/7"), ("POST", "/api/folders/0/projects/7/run"), ("POST", "/api/folders/0/projects/7/pause")):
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
        self.ask("POST", "/api/folders/0/projects/1/run")
        self.assertTrue(asked.wait(10))
        self.assertEqual(self.states(), ["RUNNING", "QUEUED", "QUEUED"])
        self.ask("POST", "/api/folders/0/projects/1/pause")  # Would hang here if it waited for the lease.
        self.assertEqual(json.loads(self.cli("status", "1"))["paused"], 1)  # So would this.
        project = self.project()
        self.assertTrue(project["running"] and project["working"] and project["paused"])
        answer.set()
        self.until(lambda: not self.project()["running"])
        self.assertEqual(self.states(), ["COMMITTED", "QUEUED", "QUEUED"])
        self.assertEqual(len(adapter.calls), 1)
        self.ask("POST", "/api/folders/0/projects/1/run")
        self.until(lambda: self.states() == ["COMMITTED"] * 3)
        project = self.until(lambda: not (now := self.project())["running"] and now)
        self.assertEqual((project["paused"], project["working"], project["error"]), (0, False, None))
        self.assertEqual([task["needs"] for task in project["tasks"]], [[], [1], [2]])
        self.assertEqual(project["events"][0]["type"], "COMMITTED")
        [row] = self.ask("GET", "/api/folders/0/projects")["projects"]
        self.assertEqual((row["done"], row["tasks"], row["stuck"]), (3, 3, 0))

    def test_resume_before_the_pause_took_effect(self):
        asked, answer = threading.Event(), threading.Event()
        self.addCleanup(answer.set)
        adapter = ScriptedAdapter(lambda: (asked.set(), answer.wait(10)))
        self.routes = [self.route("one", adapter)]
        self.plan("first", "second")
        self.start()
        self.ask("POST", "/api/folders/0/projects/1/run")
        self.assertTrue(asked.wait(10))
        self.ask("POST", "/api/folders/0/projects/1/pause")
        self.ask("POST", "/api/folders/0/projects/1/run")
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
        self.assertIn("No AI services", self.ask("POST", "/api/folders/0/projects/1/run", status=400)["error"])
        self.routes = [self.route("one", ScriptedAdapter(RuntimeError("something odd")))]
        self.ask("POST", "/api/folders/0/projects/1/run")
        project = self.until(lambda: (now := self.project())["error"] and now)
        self.assertEqual((project["running"], project["error"]), (False, "something odd"))
        self.ask("POST", "/api/folders/0/projects/1/run")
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


class AppCase(DashboardCase):
    """A dashboard with settings that the page can change."""

    def setUp(self):
        super().setUp()
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        self.settings = Settings(self.home / "settings")
        keys = patch.dict(os.environ)
        keys.start()
        self.addCleanup(keys.stop)
        for name in KEY_NAMES.values():
            os.environ.pop(name, None)

    def begin(self, *folders):
        server = Dashboard(folders, self.settings.routes, settings=self.settings)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.server = server
        return server

    def entry(self, model="openai/gpt-oss-20b", **changes):
        until = time.time() + 1000
        return {"provider": "groq", "account": "main", "model": model, "token_limits": {"prompt": 100, "completion": 100},
                "pricing": {"reference": "checked", "valid_until": until, "provider_enforced_free_only": True},
                "privacy": {"reference": "read", "valid_until": until, "no_sale": True, "automation_allowed": True},
                "quotas": {"requests": {"limit": 5, "window_seconds": 60}}, **changes}

    def services(self):
        return self.ask("GET", "/api/folders/0/providers")["providers"]


class AppTests(AppCase):
    """What a person does with the page alone: no command line and no files written by hand."""

    def test_folders(self):
        self.begin()
        self.assertEqual(self.ask("GET", "/api/state")["folders"], [])
        (self.home / "plain").mkdir()
        (self.home / "plain" / "file").write_text("x")
        subprocess.run(["git", "init", "-q", self.home / "empty"], check=True)
        for path, create, message in (
                ("", False, "Enter"), ("relative", False, "full path"), (str(self.home / "nowhere"), False, "does not exist"),
                (str(self.home / "plain"), False, "not a Git repository"), (str(self.home / "empty"), False, "no commit"),
                (str(self.home / "plain"), True, "not empty")):
            with self.subTest(path=path, create=create):
                self.assertIn(message, self.ask("POST", "/api/folders", {"path": path, "create": create}, status=400)["error"])
        self.assertEqual(list((self.home / "plain").iterdir()), [self.home / "plain" / "file"])
        self.assertEqual(self.ask("POST", "/api/folders", {"path": str(self.home / "new"), "create": True}), {"folder": 0})
        self.assertEqual(self.ask("POST", "/api/folders", {"path": self.repo}), {"folder": 1})
        self.assertEqual(self.ask("POST", "/api/folders", {"path": str(self.home / "new")}), {"folder": 0})
        self.assertEqual(self.settings.folders(), [self.home / "new", Path(self.repo).resolve()])
        listing = self.ask("GET", f"/api/browse?path={self.home}")
        self.assertEqual([(item["name"], item["project"]) for item in listing["folders"]],
                         [("empty", True), ("new", True), ("plain", False), ("settings", False)])
        self.assertEqual(self.ask("GET", "/api/folders/9/projects", status=400)["error"], "Unknown folder")

    def test_services_and_keys(self):
        self.begin(Path(self.repo))
        state = self.ask("GET", "/api/state")
        self.assertEqual(state["instance"], self.ask("GET", "/api/instance")["instance"])
        metadata = state["provider_metadata"]
        self.assertEqual(metadata["cloudflare"]["quota_units"], ["requests"])
        self.assertEqual(metadata["derouter"]["extra_quotas"][0]["name"], "requests@60")
        self.assertEqual(metadata["zai"]["privacy_ceiling"], "open")
        self.assertIn("API key", self.ask("POST", "/api/services", {"entry": self.entry()}, status=400)["error"])
        secret = "gsk_" + "a" * 30
        self.ask("POST", "/api/services", {"entry": self.entry(), "key": secret})
        self.ask("POST", "/api/services", {"entry": self.entry("openai/gpt-oss-120b")})
        self.assertEqual([route["accepts"] for route in self.services()], [["open", "public"]] * 2)
        files = {path.name: path for path in self.settings.directory.iterdir()}
        self.assertEqual(set(files), {"keys.json", "services.json"})
        self.assertEqual({path.stat().st_mode & 0o777 for path in files.values()}, {0o600})
        self.assertEqual(self.settings.directory.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(secret, files["services.json"].read_text())
        self.assertNotIn(secret, json.dumps([self.services(), self.ask("GET", "/api/state")]))
        self.assertEqual(self.settings.routes()[0].adapter._credential(), secret)

        before = files["services.json"].read_text()
        for entry, message in ((self.entry(model="groq/compound"), "Unsupported"), (self.entry(), "once"),
                               (self.entry("other", api_key=secret), "Unknown setting"),
                               (self.entry("other", pricing={}), "Missing review"), ([], "Unknown setting")):
            with self.subTest(message=message):
                self.assertIn(message, self.ask("POST", "/api/services", {"entry": entry}, status=400)["error"])
        self.assertEqual(files["services.json"].read_text(), before)

        name = "groq/main/openai/gpt-oss-20b"
        self.ask("POST", "/api/services", {"entry": self.entry(enabled=False), "replaces": name})
        found = {route["key"]: route for route in self.services()}
        self.assertEqual((found[name]["refusal"], found[name]["entry"]["enabled"]), ("disabled", False))
        self.ask("POST", "/api/services/remove", {"service": name})
        self.assertEqual([route["model"] for route in self.services()], ["openai/gpt-oss-120b"])
        self.ask("POST", "/api/services/remove", {"service": name}, status=400)
        second = "groq/second/other"
        self.ask("POST", "/api/services", {"entry": self.entry("other", account="second")})
        self.assertIn(second, [route["key"] for route in self.services()])

    def test_a_suggested_priority_change_can_be_applied_from_the_page(self):
        self.begin(Path(self.repo))
        secret = "gsk_" + "a" * 30
        first, second = "groq/main/openai/gpt-oss-20b", "groq/main/openai/gpt-4090"
        self.ask("POST", "/api/services", {"entry": self.entry(priority=10), "key": secret})
        self.ask("POST", "/api/services", {"entry": self.entry("openai/gpt-4090", priority=20)})
        self.ask("POST", "/api/folders/0/providers/priority", {"service": first, "from": 10, "to": 21})
        routes = {route["key"]: route for route in self.services()}
        self.assertEqual((routes[first]["priority"], routes[second]["priority"]), (21, 20))
        self.assertIn("changed meanwhile", self.ask(
            "POST", "/api/folders/0/providers/priority", {"service": first, "from": 10, "to": 30},
            status=400)["error"])
        self.assertIn("not in the configuration", self.ask(
            "POST", "/api/folders/0/providers/priority", {"service": "gone/main/model", "from": 1, "to": 2},
            status=400)["error"])
        self.assertIn("priority change", self.ask(
            "POST", "/api/folders/0/providers/priority", {"service": first, "from": "21", "to": 30},
            status=400)["error"])
        self.assertEqual([route["priority"] for route in self.services()], [21, 20])

    def test_a_stopped_service_can_be_used_again_but_a_waiting_time_stays(self):
        adapters = [ScriptedAdapter(ProviderError(401)), ScriptedAdapter(ProviderError(429, retry_after=60))]
        routes = [self.route("refused", adapters[0]), self.route("limited", adapters[1])]
        self.plan("first")
        with controller(self.repo, routes=routes) as app:
            app.run(1)
        self.begin(Path(self.repo))
        for route in routes:
            self.ask("POST", "/api/folders/0/providers/unpark", {"service": route.key})
        with controller(self.repo, routes=routes) as app:
            found = {route["provider"]: route for route in provider_list(app)}
        self.assertIsNone(found["refused"]["disabled_reason"])
        self.assertIsNotNone(found["limited"]["cooldown_until"])

    def test_create_a_project(self):
        self.begin(Path(self.repo))
        form = {"goal": " Add codes ", "privacy": "public", "check": "python3 -m unittest -k 'a b'"}
        for change, message in (({"goal": " "}, "nonempty"), ({"check": ""}, "command"), ({"check": "'"}, "quotation"),
                                ({"privacy": "any"}, "privacy"), ({"goal": "use password=abc"}, "secret"),
                                ({"allowed": "../x"}, "relative")):
            with self.subTest(change=change):
                self.assertIn(message, self.ask("POST", "/api/folders/0/projects", {**form, **change}, status=400)["error"].lower()
                              .replace("no closing ", ""))
        self.assertEqual(self.ask("POST", "/api/folders/0/projects", form), {"project": 1})
        self.ask("POST", "/api/folders/0/projects", {**form, "steps": "one\n\n two \n", "allowed": "src\ndocs", "review": False,
                                                     "edit_tests": True, "stuck": "ask", "consensus": True})
        self.ask("POST", "/api/folders/0/projects", {**form, "consensus": True})
        self.assertEqual([self.project(number)["coding"]["consensus"] for number in (2, 3)], [False, True])
        first, second = self.project(1), self.project(2)
        self.assertEqual((first["goal"], first["policy"], first["privacy"]), ("Add codes", "zero-cost", "public"))
        self.assertEqual([task["kind"] for task in first["tasks"]], ["plan"])
        self.assertEqual(first["coding"], {"check": ["python3", "-m", "unittest", "-k", "a b"], "read_only": [],
                                           "allowed": [], "edit_tests": False, "review": True, "stuck": "switch", "consensus": False})
        self.assertEqual([task["objective"] for task in second["tasks"]], ["one", "two"])
        self.assertEqual(second["coding"]["stuck"], "ask")
        self.ask("POST", "/api/folders/0/projects", {**form, "stuck": "maybe"}, status=400)
        self.assertEqual((second["coding"]["allowed"], second["coding"]["review"], second["coding"]["edit_tests"]),
                         (["src", "docs"], False, True))

    def test_read_and_take_over_the_result(self):
        path = "/api/folders/0/projects/1"
        with controller(self.repo, routes=[self.route("one", ScriptedAdapter())]) as app:
            app.plan("demo", ["first"], policy="zero-cost")
            app.run(1)
        self.begin(Path(self.repo))
        self.assertIn("+first", self.ask("GET", path + "/changes")["changes"])
        self.assertFalse(self.project()["merged"])
        output = Path(self.repo, "relaymind-output/task-1.txt")
        output.parent.mkdir()
        output.write_text("mine")  # Git must not write over it.
        self.assertIn("Nothing was changed", self.ask("POST", path + "/merge", {}, status=400)["error"])
        self.git("add", "-A")
        self.assertIn("does not fit", self.ask("POST", path + "/merge", {}, status=400)["error"])
        self.git("-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "mine")
        self.assertIn("same places", self.ask("POST", path + "/merge", {}, status=400)["error"])
        self.assertEqual((output.read_text(), self.git("status", "--porcelain")), ("mine", ""))
        self.git("reset", "-q", "--hard", "HEAD^")
        self.ask("POST", path + "/merge", {})
        self.assertEqual((output.read_text(), self.git("status", "--porcelain")), ("first\n", ""))
        self.assertTrue(self.project()["merged"])

    def test_unrelated_uncommitted_change_does_not_block_merge(self):
        Path(self.repo, "notes.txt").write_text("one\n")
        self.git("add", "notes.txt")
        self.git("-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "notes")
        with controller(self.repo, routes=[self.route("one", ScriptedAdapter())]) as app:
            app.plan("demo", ["first"], policy="zero-cost")
            app.run(1)
        Path(self.repo, "notes.txt").write_text("my change\n")
        with controller(self.repo) as app:
            app.merge(1)
        self.assertEqual(Path(self.repo, "notes.txt").read_text(), "my change\n")
        self.assertEqual(Path(self.repo, "relaymind-output/task-1.txt").read_text(), "first\n")
        self.assertEqual(self.git("status", "--porcelain"), "M notes.txt")

    def test_overlapping_uncommitted_file_is_backed_up_before_merge(self):
        Path(self.repo, "start_game.py").write_text("start\n")
        self.git("add", "start_game.py")
        self.git("-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "start")
        with controller(self.repo, routes=[self.route("one", ScriptedAdapter())]) as app:
            pid = app.plan("demo", ["first"], policy="zero-cost")
            project = app.project(pid)
            base = app.repo.head("HEAD")
        work = self.home / "merge-work"
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(work), base], cwd=self.repo, check=True)
        try:
            (work / "start_game.py").write_text("relay\n")
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", "add", "start_game.py"],
                           cwd=work, check=True)
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "relay"],
                           cwd=work, check=True)
            revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=work, check=True, capture_output=True,
                                      text=True).stdout.strip()
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(work)], cwd=self.repo, check=True)
        Path(self.repo, "start_game.py").write_text("mine\n")
        with controller(self.repo) as app:
            app._project_head = lambda _project: revision
            result = app.merge(pid)
        self.assertEqual(result, {"backups": ["start_game.py.local-backup"]})
        self.assertEqual(Path(self.repo, "start_game.py").read_text(), "relay\n")
        self.assertEqual(Path(self.repo, "start_game.py.local-backup").read_text(), "mine\n")

    def test_the_result_never_replaces_ignored_files(self):
        """By default git merge overwrites these without a word, and so does a merge that it undoes again."""
        name, folder = "relaymind-output/task-1.txt", "relaymind-output"
        with controller(self.repo, routes=[self.route("one", ScriptedAdapter())]) as app:
            app.plan("demo", ["first"], policy="zero-cost")
            app.run(1)
            root, start = Path(self.repo), self.git("rev-parse", "HEAD")
            commit = ("-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "mine")
            cases = {"same file": ("*.txt", name), "in an ignored folder": (folder + "/", name),
                     "a file where the result has a folder": (folder, folder),
                     "a folder where the result has a file": ("*.log", name + "/x.log")}
            for case, (pattern, local) in cases.items():
                for other in (None, "other.md", name):  # Nothing, or a commit of my own that fits or conflicts.
                    if other == name and local != name:
                        continue
                    with self.subTest(case=case, other=other):
                        self.git("reset", "-q", "--hard", start)
                        path = root / local
                        if other:
                            (root / other).parent.mkdir(exist_ok=True)
                            (root / other).write_text("committed")
                            self.git("add", "-f", other)
                            self.git(*commit)
                        if other == name:  # Not in my branch any more, but still in my folder.
                            self.git("rm", "-q", "--cached", name)
                            self.git(*commit)
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text("mine")
                        (root / ".git/info/exclude").write_text(pattern + "\n")
                        head = self.git("rev-parse", "HEAD")
                        with self.assertRaisesRegex(ValueError, "Nothing was changed"):
                            app.merge(1)
                        self.assertEqual((path.read_text(), self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")),
                                         ("mine", head, ""))
                        shutil.rmtree(root / folder) if (root / folder).is_dir() else path.unlink()
            # Out of the way, it fits, also next to work of my own. No trace of the merge folder is left.
            self.git("reset", "-q", "--hard", start)
            (root / "other.md").write_text("committed")
            self.git("add", "other.md")
            self.git(*commit)
            app.merge(1)
            self.assertEqual(((root / name).read_text(), (root / "other.md").read_text()), ("first\n", "committed"))
            self.assertEqual(len(self.git("worktree", "list").splitlines()), 1)

    def test_double_click_again_restarts_and_goes_on_with_what_ran(self):
        shown, pages, servers, said = threading.Semaphore(0), [], [], []
        asked, answer = threading.Semaphore(0), threading.Event()
        self.addCleanup(answer.set)

        def slow():
            asked.release()
            answer.wait(20)

        def show(port, code):
            pages.append((port, code))
            shown.release()
            return True

        def start():
            thread = threading.Thread(target=open_app, args=(self.settings,), kwargs={"port": 0, "parallel": 1, "show": show}, daemon=True)
            thread.start()
            self.assertTrue(shown.acquire(timeout=10))
            self.server = self.until(lambda: len(servers) == len(pages) and servers[-1])
            self.addCleanup(self.server.shutdown)
            return thread

        self.assertIsNone(ask_running(self.settings, "code"))
        self.settings.remember_folders([self.home / "deleted", Path(self.repo)])
        for step in ("first", "second"):
            self.plan(step)
        routes, original = [self.route("one", ScriptedAdapter(slow, slow, slow))], Dashboard.serve_forever
        with patch("builtins.print", side_effect=lambda text, **_: said.append(text)), \
                patch.object(Settings, "routes", return_value=routes), \
                patch("relaymind.dashboard.Dashboard.serve_forever", autospec=True,
                      side_effect=lambda server: servers.append(server) or original(server, .02)):
            old = start()
            self.ask("POST", "/api/folders/0/projects/1/run", {})
            self.assertTrue(asked.acquire(timeout=10))
            self.ask("POST", "/api/folders/0/projects/2/run", {})
            self.ask("POST", "/api/folders/0/projects/2/pause", {})
            start()
            old.join(10)
            self.assertFalse(old.is_alive())
            self.assertIn("Octopus Relay was started again in another window. This one is done.", said)
            self.assertNotIn("Please close its window. This one goes on by itself then.", said)
            self.assertIsNot(servers[0], servers[1])
            self.assertTrue(self.project(1)["running"])
            self.assertEqual((self.project(2)["running"], self.project(2)["paused"]), (False, 1))
            answer.set()
            self.until(lambda: self.project(1)["tasks"][0]["state"] == "COMMITTED" and not self.project(1)["running"])
        self.assertEqual((self.settings.directory / "running.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(pages[1][0], self.server.server_port)
        code = pages[1][1]
        self.assertNotEqual(code, self.server.key)
        self.assertEqual(self.ask("POST", "/api/enter", {"code": code}, Authorization=""), {"key": self.server.key})
        self.assertIn("already used", self.ask("POST", "/api/enter", {"code": code}, Authorization="", status=400)["error"])
        for path in ("code", "stop"):
            self.ask("POST", f"/api/{path}", {}, Authorization="", status=401)
        self.assertEqual([folder["path"] for folder in self.ask("GET", "/api/state")["folders"]], [self.repo])

    def test_source_stamp_detects_python_changes(self):
        directory = self.home / "sources"
        directory.mkdir()
        path = directory / "one.py"
        path.write_text("x = 1\n")
        first = source_stamp(directory)
        path.write_text("x = 2\n")
        self.assertNotEqual(source_stamp(directory), first)
        (directory / "__pycache__").mkdir()
        (directory / "__pycache__" / "one.py").write_text("ignored")
        self.assertEqual(set(source_stamp(directory)), {str(path)})

    def test_app_restarts_when_python_sources_change(self):
        pages, servers, said, restarts = [], [], [], []
        shown = threading.Semaphore(0)

        def show(port, code):
            pages.append((port, code))
            shown.release()
            return True

        calls = {"count": 0}
        def stamp():
            calls["count"] += 1
            return {"a": 1} if calls["count"] == 1 else {"a": 2}

        original = Dashboard.serve_forever
        def serve_forever(server, poll_interval=.5):
            servers.append(server)
            return original(server, .02)

        with patch("relaymind.dashboard.source_stamp", side_effect=stamp), \
                patch("relaymind.dashboard.Dashboard.serve_forever", autospec=True, side_effect=serve_forever), \
                patch("builtins.print", side_effect=lambda text, **_: said.append(str(text))):
            thread = threading.Thread(target=open_app, args=(self.settings,),
                                      kwargs={"port": 0, "parallel": 1, "show": show, "restart": restarts.append},
                                      daemon=True)
            thread.start()
            self.assertTrue(shown.acquire(timeout=10))
            self.until(lambda: len(restarts) == 1)
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertTrue(any("Source files changed" in text for text in said))
        self.assertEqual(len(pages), 1)
        self.assertEqual(len(servers), 1)
        self.assertEqual(restarts[0]["key"], servers[0].key)
        self.assertEqual(restarts[0]["port"], servers[0].server_port)
        self.assertEqual(restarts[0]["runs"], [])

    def test_reloaded_app_keeps_key_and_does_not_open_another_window(self):
        pages, servers, restarts = [], [], []
        calls = {"count": 0}
        def stamp():
            calls["count"] += 1
            return {"a": 1} if calls["count"] == 1 else {"a": 2}

        original = Dashboard.serve_forever
        def serve_forever(server, poll_interval=.5):
            servers.append(server)
            return original(server, .02)

        def show(port, code):
            pages.append((port, code))
            return True

        saved = json.dumps({"runs": [], "port": 0, "key": "saved-key", "window": True})
        with patch.dict(os.environ, {RELOAD_ENV: saved}), \
                patch("relaymind.dashboard.source_stamp", side_effect=stamp), \
                patch("relaymind.dashboard.Dashboard.serve_forever", autospec=True, side_effect=serve_forever), \
                patch("builtins.print"):
            thread = threading.Thread(target=open_app, args=(self.settings,),
                                      kwargs={"port": 0, "parallel": 1, "show": show, "restart": restarts.append},
                                      daemon=True)
            thread.start()
            self.until(lambda: len(restarts) == 1)
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(pages, [])
        self.assertEqual(servers[0].key, "saved-key")
        self.assertEqual(restarts[0]["key"], "saved-key")
        self.assertNotIn(RELOAD_ENV, os.environ)

    def test_reload_process_replaces_python_interpreter(self):
        with patch("relaymind.dashboard.os.execv") as execv, patch.dict(os.environ, {}, clear=False):
            reload_process({"runs": [], "port": 8765, "key": "k", "window": True})
            self.assertEqual(json.loads(os.environ[RELOAD_ENV]),
                             {"runs": [], "port": 8765, "key": "k", "window": True})
        execv.assert_called_once_with(sys.executable, [sys.executable, "-m", "relaymind", *sys.argv[1:]])

    def test_double_click_reloads_an_open_window_instead_of_opening_another(self):
        pages, servers = [], []
        shown = threading.Semaphore(0)

        def show(port, code):
            pages.append((port, code))
            shown.release()
            return True

        original = Dashboard.serve_forever
        def serve_forever(server, poll_interval=.5):
            servers.append(server)
            return original(server, .02)

        def poll_state():
            try:
                connection = http.client.HTTPConnection("127.0.0.1", servers[0].server_port, timeout=5)
                try:
                    connection.request("GET", "/api/state", headers={"Authorization": f"Bearer {servers[0].key}"})
                    return connection.getresponse().status == 200
                finally:
                    connection.close()
            except OSError:
                return False

        with patch("relaymind.dashboard.Dashboard.serve_forever", autospec=True, side_effect=serve_forever), \
                patch("builtins.print"):
            first = threading.Thread(target=open_app, args=(self.settings,),
                                     kwargs={"port": 0, "parallel": 1, "show": show}, daemon=True)
            first.start()
            self.assertTrue(shown.acquire(timeout=10))
            self.until(lambda: len(servers) == 1 and poll_state())
            second = threading.Thread(target=open_app, args=(self.settings,),
                                      kwargs={"port": 0, "parallel": 1, "show": show}, daemon=True)
            second.start()
            self.until(lambda: len(servers) == 2)
            first.join(10)
            self.assertFalse(first.is_alive())
            self.assertEqual(len(pages), 1)
            self.assertEqual(servers[1].key, servers[0].key)
            self.assertEqual(servers[1].server_port, servers[0].server_port)
            servers[1].stop()
            servers[1].shutdown()
            second.join(10)
        self.assertFalse(second.is_alive())

    def test_an_earlier_version_is_waited_for(self):
        server, said = self.begin(), []
        self.settings.started(server.server_port, server.key)

        def say(text, **_):
            said.append(text)
            if "close its window" in text:
                threading.Thread(target=lambda: (server.shutdown(), server.server_close())).start()

        with patch.object(Dashboard, "stop", side_effect=ValueError("Not found")), patch("builtins.print", side_effect=say):
            self.assertEqual(stop_running(self.settings), [])
        self.assertEqual(len(said), 2)

    def test_the_file_to_double_click(self):
        root = Path(__file__).parents[1]
        windows = (root / "Octopus Relay.bat").read_bytes().decode()
        self.assertEqual(windows.count("\r\n"), windows.count("\n"))
        # Whatever wsl.exe says or asks must be visible, and its error -1 must not pass for success.
        self.assertNotRegex(windows.replace("pause >nul", ""), r">|\nif errorlevel")
        self.assertRegex(windows, r"\nwsl.exe --install -d Ubuntu")  # Missing Linux is installed, not only explained.
        # A key press must never close the window under a text that promises to continue.
        self.assertEqual(len(re.findall(r"\npause", windows)), len(re.findall(r"echo Press any key to close this window.\r\npause >nul", windows)))
        self.assertEqual(set(re.findall(r"goto (\w+)", windows)) - set(re.findall(r"\n:(\w+)", windows)), set())
        for name in ("start.sh", "Octopus Relay.command"):
            self.assertTrue(os.access(root / name, os.X_OK))
            self.assertNotIn(b"\r", (root / name).read_bytes())
        copy = self.home / "a folder with spaces"
        copy.mkdir()
        for name in ("start.sh", "Octopus Relay.command"):
            shutil.copy(root / name, copy)
        (copy / "relaymind").mkdir()
        (copy / "relaymind" / "__main__.py").write_text("import sys; print('started', sys.argv[1:])")
        tools = self.home / "tools"
        tools.mkdir()
        (tools / "bwrap").symlink_to("/bin/true")
        result = subprocess.run([copy / "Octopus Relay.command"], cwd="/", capture_output=True, text=True, timeout=20, input="n\n",
                                env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"})
        self.assertEqual((result.returncode, result.stdout.splitlines()[-1]), (0, "started ['app']"), result.stderr)
        self.assertEqual(re.findall(r"\[. of .\]", result.stdout), ["[1 of 3]", "[2 of 3]", "[3 of 3]"])
        self.assertIn("python3: found", result.stdout)

    def test_the_window_shows_installing_and_what_went_wrong(self):
        tools = self.home / "tools"
        tools.mkdir()
        for name in ("sh", "dirname", "date", "uname", "python3"):
            (tools / name).symlink_to(shutil.which(name))
        for name in ("sudo", "apt-get"):
            (tools / name).write_text("#!/bin/sh\necho \"installer: $*\"\nexit 1\n")
            (tools / name).chmod(0o755)
        script = Path(__file__).parents[1] / "start.sh"
        for reply, expected in (("y", ["installer: apt-get update", "The installation FAILED"]), ("n", ["Not installed."])):
            with self.subTest(reply=reply):
                result = subprocess.run(["/bin/sh", script, "1"], capture_output=True, text=True, timeout=20, input=f"{reply}\n\n",
                                        env={"PATH": str(tools), "HOME": str(self.home)})
                for text in ("[2 of 4]", "[3 of 4]", "git: missing", "bubblewrap: missing", "PROBLEM: Octopus Relay needs Git", *expected):
                    self.assertIn(text, result.stdout)
                self.assertEqual(result.returncode, 1)

    def test_the_folder_window_of_windows(self):
        self.begin()
        with patch("relaymind.repository.release", return_value="Linux"):
            self.assertFalse(self.ask("GET", "/api/state")["folder_window"])
            self.ask("POST", "/api/folders/choose", {}, status=404)
        tools = self.home / "tools"
        tools.mkdir()
        (tools / "wslpath").write_text(f"""#!/bin/sh
printf '%s\\n' "$*" >> '{self.home}/asked'
case "$2" in 'X:\\'*) exit 1;; 'C:\\'*) echo '{self.repo}';; *) echo 'C:\\script.ps1';; esac
""")
        (tools / "powershell.exe").write_text(f"""#!/bin/sh
printf '%s\\n' "$*" >> '{self.home}/asked'
while [ -e '{self.home}/wait' ]; do sleep .02; done
. '{self.home}/answer'
""")
        for tool in tools.iterdir():
            tool.chmod(0o755)
        answer = self.home / "answer"
        with patch("relaymind.repository.release", return_value="6.6-microsoft-standard-WSL2"), \
                patch.dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}"):
            self.assertTrue(self.ask("GET", "/api/state")["folder_window"])
            answer.write_text("printf %s 'C:\\Users\\a person\\Pröject'")
            self.assertEqual(self.ask("POST", "/api/folders/choose", {}), {"path": self.repo})
            asked = (self.home / "asked").read_text()
            self.assertIn("-File C:\\script.ps1", asked)
            self.assertIn("-u C:\\Users\\a person\\Pröject", asked)
            answer.write_text(":")
            self.assertEqual(self.ask("POST", "/api/folders/choose", {}), {"path": None})
            for reply, message in (("exit 1", "did not open"), ("printf %s 'X:\\far'", "cannot reach")):
                answer.write_text(reply)
                self.assertIn(message, self.ask("POST", "/api/folders/choose", {}, status=400)["error"])
            # One window at a time, and the page still answers while it is open.
            answer.write_text(":")
            (self.home / "wait").touch()
            first = threading.Thread(target=self.ask, args=("POST", "/api/folders/choose", {}))
            first.start()
            self.until(self.server.choosing.locked)
            self.assertIn("already open", self.ask("POST", "/api/folders/choose", {}, status=400)["error"])
            self.assertEqual(self.ask("POST", "/api/folders", {"path": self.repo}), {"folder": 0})
            (self.home / "wait").unlink()
            first.join(10)

    def test_the_list_starts_at_the_windows_files(self):
        users = self.home / "Users"
        for name in ("Public", "Default", "ember"):
            (users / name).mkdir(parents=True)
        with patch("relaymind.repository.release", return_value="microsoft"), patch("relaymind.folders.WINDOWS_USERS", users):
            self.assertEqual(browse()["path"], str(users / "ember"))
            self.assertEqual([place["name"] for place in browse()["places"]], ["Windows files", "Linux files"])
            (users / "other").mkdir()
            self.assertEqual(browse()["path"], str(users))
            self.assertEqual([_as_shown(path) for path in ("/mnt/c", "/mnt/d/My files/x", "/mnt/data", "/home/ember")],
                             ["C:\\", "D:\\My files\\x", "/mnt/data", "/home/ember"])

    def test_a_project_on_a_windows_drive(self):
        git = partial(subprocess.run, cwd=self.repo, check=True, capture_output=True, text=True)
        Path(self.repo, "text.txt").write_text("one\ntwo\n")
        git(["git", "add", "-A"])
        git(["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "text"])
        with controller(self.repo) as app:  # As an earlier version did, inside the folder.
            old = app.plan("goal", ["one"])
        # Git for Windows writes Windows line ends, and only its own settings say so.
        for name in git(["git", "ls-files"]).stdout.splitlines():
            Path(self.repo, name).unlink()
        git(["git", "-c", "core.autocrlf=true", "checkout", "--", "."])
        os.utime(Path(self.repo, "text.txt"), (1, 1))  # Linux sees other times than Windows noted.
        self.assertTrue(git(["git", "status", "--porcelain"]).stdout)
        with patch("relaymind.repository.on_windows_drive", return_value=True), patch.dict(os.environ, HOME=str(self.home)):
            with controller(self.repo) as app:
                self.assertEqual(app.project(old)["goal"], "goal")
                app.run(old)
                app.merge(old)
                state = app.repo.state()
                self.assertEqual(app.repo.state(), state)
            self.assertTrue(state.is_relative_to(self.home / ".local/share/octopus-relay"))
            self.assertEqual(state.stat().st_mode & 0o777, 0o700)
            made = Path(self.repo, "relaymind-output/task-1.txt")
            self.assertEqual(made.read_bytes(), b"one\r\n")
            self.assertEqual(Path(self.repo, "text.txt").read_bytes(), b"one\r\ntwo\r\n")
            self.assertEqual(git(["git", "-c", "core.autocrlf=true", "status", "--porcelain"]).stdout, "")
            # The same address with another repository in it is another project.
            (Repository(self.repo).common / "relaymind" / "id").unlink()
            self.assertNotEqual(Repository(self.repo).state(), state)

    def test_line_ends_are_left_alone_without_windows_files(self):
        with patch("relaymind.repository.on_windows_drive", return_value=True):
            self.assertEqual(Repository(self.repo).line_ends(), [])

    def test_browse_keeps_to_folders(self):
        (self.home / ".hidden").mkdir()
        (self.home / "file").write_text("x")
        self.assertEqual([item["name"] for item in browse(str(self.home))["folders"]], ["settings"])
        for path in (str(self.home / "file"), "relative"):
            with self.assertRaises(ValueError):
                browse(path)
        (self.home / "nothing in it").mkdir()
        self.assertEqual(open_folder(str(self.home / "nothing in it")), self.home / "nothing in it")
        inner = open_folder(str(self.home / "made"), create=True) / "inner"
        inner.mkdir()
        self.assertEqual(open_folder(str(inner)), self.home / "made")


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
            self.route("seller", ScriptedAdapter(), review=replace(terms, no_sale=False, approved_classification="open")),
            self.route("judge", ScriptedAdapter(), only_reviews=True),
        ]
        self.plan("first")
        with controller(self.repo, routes=self.routes) as app:
            app.run(1)
        self.start()
        data = self.ask("GET", "/api/folders/0/providers")
        checks = data["account_checks"]
        self.assertEqual(checks["stats"]["total"], len(PROVIDERS))
        self.assertEqual(checks["stats"]["current"] + checks["stats"]["proposed"], len(PROVIDERS))
        self.assertIn("separate OS user", " ".join(checks["advice"]))
        self.assertEqual({method["key"]: method["count"] for method in checks["stats"]["methods"]}["phone"], 3)
        self.assertEqual(len(checks["providers"]), len(PROVIDERS))
        found = {route["provider"]: route for route in data["providers"]}
        self.assertEqual(data["outcomes"]["min_samples"], 20)
        self.assertIsInstance(data["outcomes"]["suggestions"], list)
        work = data["outcomes"]["routes"]["used/local/echo"]["work"]
        self.assertEqual((work["decided"], work["successes"], work["failures"], work["enough"]), (1, 1, 0, False))
        self.assertEqual(data["outcomes"]["routes"]["refused/local/echo"]["work"]["not_answered_by_reason"],
                         {"access_denied": 1})
        self.assertEqual([route["provider"] for route in data["providers"]][:3], ["refused", "limited", "used"])
        self.assertEqual(found["used"]["accepts"], ["open", "public", "private"])
        self.assertEqual(found["used"]["quotas"]["requests"]["used"], 1)
        self.assertEqual(found["used"]["quotas"]["tokens"]["used"], 2)
        self.assertAlmostEqual(found["used"]["quotas"]["tokens"]["frees_at"], now + 60, delta=15)
        self.assertAlmostEqual(found["limited"]["cooldown_until"], now + 60, delta=15)
        self.assertEqual(found["refused"]["disabled_reason"], "access_denied")
        self.assertEqual((found["expired"]["refusal"], found["expired"]["accepts"]), ("free_route_unverified", []))
        self.assertEqual(found["keyless"]["refusal"], "disabled")
        self.assertEqual(found["public"]["accepts"], ["open", "public"])
        self.assertEqual((found["seller"]["accepts"], found["seller"]["refusal"]), (["open"], None))
        self.assertEqual((found["judge"]["only_reviews"], found["judge"]["refusal"]), (True, None))
        self.assertEqual(found["public"]["quotas"]["tokens"], {"limit": 50, "window_seconds": 60, "used": 0, "frees_at": None})

    def test_reads_the_configuration_again_and_reports_mistakes(self):
        loads = [lambda: [], lambda: simulated_routes()]

        def load():
            if not loads:
                raise ValueError("Invalid provider review at entry 1")
            return loads.pop(0)()

        self.start(load)
        self.assertEqual(self.ask("GET", "/api/folders/0/providers")["providers"], [])
        self.assertIsNone(self.ask("GET", "/api/folders/0/providers")["providers"][0]["review_ends"])
        self.assertIn("entry 1", self.ask("GET", "/api/folders/0/providers", status=400)["error"])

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
        self.routes = [replace(route, quotas={"requests": Quota(100, 60)}) for route in simulated_routes()
                       if route.provider != "sim-primary"]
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
