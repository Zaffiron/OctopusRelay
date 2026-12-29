from contextlib import contextmanager
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from relaymind.controller import controller
from relaymind.store import transaction


class CoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = tmp.name
        self.git("init", "-q")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org",
                 "commit", "--allow-empty", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def cli(self, *args):
        return subprocess.check_output(
            [sys.executable, "-m", "relaymind", "--repo", self.repo, *args], text=True
        )

    def test_cli(self):
        self.cli("plan", "demo", "--step", "first", "--step", "second")
        self.cli("pause", "1")
        self.assertEqual(json.loads(self.cli("run", "1"))["tasks"][0]["state"], "QUEUED")
        result = json.loads(self.cli("resume", "1"))
        self.assertEqual([t["state"] for t in result["tasks"]], ["COMMITTED"] * 2)
        self.assertEqual(self.git("show", result["ref"] + ":relaymind-output/task-2.txt"), "second")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_crashes(self):
        for boundary in ("LEASED", "RUNNING", "VALIDATING", "OBJECT", "PREPARED",
                         "ADVANCED", "COMPLETING", "COMMITTED"):
            with self.subTest(boundary=boundary):
                with controller(self.repo) as app:
                    pid = app.plan("demo", [])
                    ref = app.project(pid)["ref"]
                child = os.fork()
                if child == 0:
                    try:
                        self.crash_at(pid, boundary)
                    finally:
                        os._exit(1)
                self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), -signal.SIGKILL)
                with controller(self.repo) as app:
                    app.run(pid)
                    app.run(pid)
                    events = app.db.execute(
                        "SELECT payload FROM events WHERE project=? AND type='COMMITTED'", (pid,)
                    ).fetchall()
                    self.assertEqual(len(events), 1)
                    self.assertEqual(json.loads(events[0][0])["revision"], app.repo.head(ref))
                    self.assertEqual(self.git("rev-list", "--count", self.base + ".." + ref), "1")

    def crash_at(self, pid, boundary):
        def stop(point):
            if point == boundary:
                os.kill(os.getpid(), signal.SIGKILL)

        with controller(self.repo) as app:
            latest = None
            advance = app.repo.advance
            prepare = app.repo.prepare
            transition = app.transition

            def after_advance(ref, base, revision):
                advance(ref, base, revision)
                if base == self.base:
                    stop("ADVANCED")

            def after_prepare(*args):
                result = prepare(*args)
                stop("OBJECT")
                return result

            def after_transition(task, state, **details):
                nonlocal latest
                latest = state
                transition(task, state, **details)
                if state == "COMMITTED":
                    stop("COMPLETING")

            @contextmanager
            def observed_transaction(db):
                with transaction(db):
                    yield
                stop(latest)

            app.repo.advance = after_advance
            app.repo.prepare = after_prepare
            app.transition = after_transition
            with patch("relaymind.controller.transaction", observed_transaction):
                app.run(pid)

    def test_invalid_output_blocks_dependency(self):
        with controller(self.repo) as app, patch("relaymind.controller.mock_worker", return_value=b"bad"):
            pid = app.plan("demo", ["first", "second"])
            app.run(pid)
            states = [r[0] for r in app.db.execute("SELECT state FROM tasks ORDER BY id")]
            self.assertEqual(states, ["NEEDS_REVIEW", "QUEUED"])
            self.assertEqual(app.repo.head(app.project(pid)["ref"]), self.base)

    def test_stale_fence(self):
        with controller(self.repo) as app:
            app.plan("demo", [])
            task = dict(app.db.execute("SELECT * FROM tasks").fetchone())
            app.claim(task)
            old = task.copy()
            with transaction(app.db):
                app.transition(task, "QUEUED")
            app.claim(task)
            with self.assertRaises(ValueError), transaction(app.db):
                app.transition(old, "RUNNING")

    def test_conflict_preserves_competing_commit(self):
        with controller(self.repo) as app:
            pid = app.plan("demo", [])
            ref = app.project(pid)["ref"]
            app.repo.advance(ref, "0" * len(self.base), self.base)
            task = dict(app.db.execute("SELECT * FROM tasks").fetchone())
            app.execute(task, self.base)
            competing = app.repo.git("commit-tree", "HEAD^{tree}", "-p", self.base, "-m", "external")
            app.repo.advance(ref, self.base, competing)
            with self.assertRaisesRegex(ValueError, "conflict"):
                app.run(pid)
            self.assertEqual(app.repo.head(ref), competing)
            self.assertEqual(app.db.execute("SELECT state FROM tasks").fetchone()[0], "PREPARED")

    def test_plan_atomicity(self):
        for before_commit in (True, False):
            child = os.fork()
            if child == 0:
                try:
                    with controller(self.repo) as app:
                        if before_commit:
                            app.db.set_trace_callback(
                                lambda sql: os.kill(os.getpid(), signal.SIGKILL)
                                if sql == "COMMIT" else None
                            )
                        app.plan("demo", ["one", "two"])
                        os.kill(os.getpid(), signal.SIGKILL)
                finally:
                    os._exit(1)
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), -signal.SIGKILL)
            with controller(self.repo) as app:
                count = 0 if before_commit else 1
                for table, expected in (("projects", count), ("tasks", 2 * count), ("events", count)):
                    self.assertEqual(app.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0],
                                     expected)
