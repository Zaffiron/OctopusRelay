import json
import os
import shutil
import signal
import sqlite3
import threading
import time
import unittest
from pathlib import Path

from relaymind.controller import Coding
from relaymind.providers import ProviderError, Quota, Result
from relaymind.repository import Repository
from relaymind.store import MIGRATION_2, MIGRATION_3, MIGRATION_4, MIGRATION_5, SCHEMA, connect
from tests.test_coding import CHECK, CodingCase, answer
from tests.test_review import APPROVE
from tests.test_supervisor import proposal, task

LINES = "".join(f"line{number} = {number}\n" for number in range(12))


class Team:
    """Answers by objective, so the order in which threads ask does not matter."""

    def __init__(self, **answers):
        self.answers = {objective: list(replies) for objective, replies in answers.items()}
        self.requests = []
        self.active = self.most = 0
        self.lock = threading.Lock()
        self.meet = None  # The first two requests wait for each other, which proves that they overlap.

    def estimate_usage(self, request):
        return {"tokens": 1}

    def invoke(self, model, request):
        with self.lock:
            self.requests.append(request)
            self.active += 1
            self.most = max(self.most, self.active)
            reply = self.answers[request.objective].pop(0) if request.kind != "review" else APPROVE
        try:
            if self.meet and len(self.requests) <= 2:
                self.meet.wait()
            if callable(reply):
                reply = reply()
            if isinstance(reply, Exception):
                raise reply
            return Result(json.dumps(reply).encode())
        finally:
            with self.lock:
                self.active -= 1


class RebaseTests(CodingCase):
    def test_combines_only_what_does_not_clash(self):
        self.commit({"a.py": LINES, "folder/x": "x", "raw": b"\0\1\2"})
        repo = Repository(self.repo)
        base = repo.head("HEAD")

        def change(**files):
            return repo.commit(base, {"id": 1, "objective": "x"},
                               {path.replace("__", "/"): content for path, content in files.items()})[0]

        top, end = LINES.replace("line0 = 0", "line0 = 'top'"), LINES.replace("line11 = 11", "line11 = 'end'")
        both = top.replace("line11 = 11", "line11 = 'end'")
        for name, mine, theirs, expected in (
            ("different files", {"b": b"1"}, {"c": b"2"}, ({"b": b"1"}, [])),
            ("different parts", {"a.py": top.encode()}, {"a.py": end.encode()}, ({"a.py": both.encode()}, [])),
            ("same lines", {"a.py": top.encode()}, {"a.py": LINES.replace("line0 = 0", "line0 = 1").encode()},
             ({}, ["a.py"])),
            ("same new file", {"b": b"1"}, {"b": b"1"}, ({}, [])),
            ("different new file", {"b": b"1"}, {"b": b"2"}, ({}, ["b"])),
            ("folder and file", {"b": b"1"}, {"b__c": b"2"}, ({}, ["b"])),
            ("file and folder", {"b__c": b"1"}, {"b": b"2"}, ({}, ["b/c"])),
            ("not text", {"raw": b"\0\1\3"}, {"raw": b"\0\1\4"}, ({}, ["raw"])),
        ):
            with self.subTest(name):
                self.assertEqual(repo.rebase(base, change(**mine), change(**theirs)), expected)

    def test_old_database_keeps_its_order_of_tasks(self):
        path = Path(self.repo, "old.db")
        db = sqlite3.connect(path)
        db.executescript(SCHEMA + MIGRATION_2 + MIGRATION_3 + MIGRATION_4 + MIGRATION_5 + """
            INSERT INTO projects(goal,base,ref) VALUES('old','x','y');
            INSERT INTO tasks(project,objective,acceptance) VALUES(1,'one','');
            INSERT INTO tasks(project,objective,acceptance,dependency) VALUES(1,'two','',1);""")
        db.close()
        db = connect(path)
        self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM dependencies")], [(2, 1)])
        db.close()


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not installed, so parallel tasks are NOT tested")
class ParallelTests(CodingCase):
    def setUp(self):
        super().setUp()
        self.commit({"calc.py": "def double(n):\n    return n * 2\n", "shared.py": LINES})

    def team(self, meet=True, **answers):
        team = Team(**answers)
        if meet:
            team.meet = threading.Barrier(2, timeout=30)
        return team

    def routes(self, team):
        """Two models that answer from the same script."""
        return (self.route("one", team, quotas=self.quotas()),
                self.route("one", team, model="judge", free_models=frozenset({"judge"}), quotas=self.quotas()))

    def quotas(self):
        return {"requests": Quota(100, 60)}

    def begin(self, app, *tasks, review=False):
        """A project whose plan has these tasks, given as (objective, numbers of the tasks it needs)."""
        pid = app.plan("goal", ["x"], policy="zero-cost", coding=Coding(CHECK.split(), review=review))
        app.db.execute("DELETE FROM tasks WHERE project=?", (pid,))
        app._accept_plan(pid, [(objective, "", list(needs)) for objective, *needs in tasks], "test")
        return pid

    def states(self, app, pid):
        return dict(self.rows(app, f"SELECT objective, state FROM tasks WHERE project={pid}"))

    def events(self, app, kind):
        return [json.loads(payload) for payload, in self.rows(app, f"SELECT payload FROM events WHERE type='{kind}'")]

    def show(self, app, pid, path):
        return self.git("show", f"{app.project(pid)['ref']}:{path}")

    def commits(self, app, pid):
        return int(self.git("rev-list", "--count", f"HEAD..{app.project(pid)['ref']}"))

    def test_independent_tasks_overlap_and_the_second_is_checked_again(self):
        team = self.team(a=[answer(("a.py", "", "A = 1\n"))], b=[answer(("b.py", "", "B = 1\n"))])
        with self.app(*self.routes(team)) as app:
            pid = self.begin(app, ("a",), ("b",), review=True)
            app.run(pid, parallel=2)
            self.assertEqual(self.states(app, pid), {"a": "COMMITTED", "b": "COMMITTED"})
            self.assertEqual((self.show(app, pid, "a.py"), self.show(app, pid, "b.py")), ("A = 1", "B = 1"))
            self.assertEqual(self.commits(app, pid), 2)
            self.assertEqual(self.git("rev-list", "--merges", app.project(pid)["ref"]), "")
            rebased, = self.events(app, "REBASED")
            self.assertEqual(rebased["revision"], app.repo.head(app.project(pid)["ref"]))
            evidence = [json.loads(row) for row, in self.rows(app, "SELECT evidence FROM checkpoints")]
            for item in evidence:
                self.assertNotEqual(item["author"], item["reviewer"])
            app.run(pid, parallel=2)
        self.assertEqual(team.most, 2)
        self.assertEqual(len(team.requests), 4)
        first = next(request for request in team.requests if request.objective == "a")
        self.assertIn("not part of this one:\n- b", first.context)

    def test_edits_to_different_parts_of_one_file_are_combined(self):
        team = self.team(a=[answer(("shared.py", "line0 = 0", "line0 = 'a'"))],
                         b=[answer(("shared.py", "line11 = 11", "line11 = 'b'"))])
        with self.app(*self.routes(team)) as app:
            pid = self.begin(app, ("a",), ("b",))
            app.run(pid, parallel=2)
            content = self.show(app, pid, "shared.py")
            self.assertIn("line0 = 'a'", content)
            self.assertIn("line11 = 'b'", content)
        self.assertEqual(len(team.requests), 2)

    def test_clashing_edits_are_done_again_on_top_of_the_accepted_ones(self):
        team = self.team(a=[answer(("shared.py", "line0 = 0", "line0 = 'a'")), answer(("a.py", "", "A = 1\n"))],
                         b=[answer(("shared.py", "line0 = 0", "line0 = 'b'")), answer(("b.py", "", "B = 1\n"))])
        with self.app(*self.routes(team)) as app:
            pid = self.begin(app, ("a",), ("b",))
            app.run(pid, parallel=2)
            self.assertEqual(self.states(app, pid), {"a": "COMMITTED", "b": "COMMITTED"})
            self.assertEqual(self.commits(app, pid), 2)
            conflict, = self.events(app, "CONFLICT")
            self.assertEqual(conflict["reason"], "conflict")
            accepted = self.show(app, pid, "shared.py").splitlines()[0]
        self.assertEqual(len(team.requests), 3)
        self.assertIn("same part of these files at the same time: shared.py", team.requests[2].context)
        self.assertIn(accepted, team.requests[2].context)

    def test_changes_that_only_fail_together_are_never_both_accepted(self):
        lonely = ("import os, unittest\n\nclass T(unittest.TestCase):\n    def test(self):\n"
                  "        self.assertFalse(os.path.exists('b.py'), 'b.py breaks this')\n")
        team = self.team(a=[answer(("test_a.py", "", lonely)), answer(("a.py", "", "A = 1\n"))],
                         b=[answer(("b.py", "", "B = 1\n")), answer(("c.py", "", "C = 1\n"))])
        with self.app(*self.routes(team)) as app:
            pid = self.begin(app, ("a",), ("b",))
            app.run(pid, parallel=2)
            self.assertEqual(self.states(app, pid), {"a": "COMMITTED", "b": "COMMITTED"})
            self.assertEqual([event["reason"] for event in self.events(app, "CONFLICT")], ["failed"])
            files = self.git("ls-tree", "--name-only", app.project(pid)["ref"]).splitlines()
            self.assertNotEqual("test_a.py" in files, "b.py" in files)
        self.assertIn("b.py breaks this", team.requests[2].context)

    def test_one_request_at_a_time_for_each_route(self):
        def slow(name):
            return lambda: time.sleep(0.3) or answer((name, "", "x = 1\n"))

        team = self.team(meet=False, a=[slow("a.py")], b=[slow("b.py")], c=[slow("c.py")])
        with self.app(self.routes(team)[0]) as app:
            pid = self.begin(app, ("a",), ("b",), ("c",))
            app.run(pid, parallel=3)
            self.assertEqual(set(self.states(app, pid).values()), {"COMMITTED"})
            self.assertEqual(self.events(app, "RETRY_WAIT") + self.events(app, "BLOCKED"), [])
        self.assertEqual(team.most, 1)

    def test_tasks_wait_for_what_the_plan_says_they_need(self):
        plan = proposal(task("a"), task("b", 1), task("both"))
        both = answer(("both.py", "", "from a import A\nfrom b import B\n"),
                      ("test_both.py", "", "import both\n"))
        team = self.team(meet=False, goal=[plan], a=[answer(("a.py", "", "A = 1\n"))],
                         b=[ProviderError(429, retry_after=30), answer(("b.py", "", "B = 1\n"))], both=[both])
        with self.app(self.routes(team)[0]) as app:
            pid = app.plan("goal", [], policy="zero-cost", supervise=True, coding=Coding(CHECK.split()))
            app.run(pid, parallel=2)
            self.assertEqual(self.states(app, pid)["both"], "QUEUED")
            self.assertEqual(app.retry_at(pid), 130)
            self.now = 130
            app.run(pid, parallel=2)
            self.assertEqual(self.states(app, pid)["both"], "COMMITTED")
        self.assertIn("B = 1", team.requests[-1].context)

    def test_a_stuck_task_holds_up_only_those_that_need_it(self):
        wrong = answer(("calc.py", "n * 2", "n"))
        team = self.team(meet=False, a=[wrong] * 3, b=[answer(("b.py", "", "B = 1\n"))], c=[])
        with self.app(*self.routes(team)) as app:
            pid = self.begin(app, ("a",), ("b",), ("c", 1))
            for _ in range(2):
                app.run(pid, parallel=2)
                self.assertEqual(self.states(app, pid), {"a": "NEEDS_REVIEW", "b": "COMMITTED", "c": "QUEUED"})

    def test_an_error_in_one_task_neither_hangs_nor_loses_the_other(self):
        def fault():
            raise KeyError("fault")

        for routes in (1, 2):
            with self.subTest(routes=routes):
                self.now += 60
                team = self.team(meet=False, a=[fault, answer(("a.py", "", "A = 1\n"))],
                                 b=[answer(("b.py", "", "B = 1\n"))])
                with self.app(*self.routes(team)[:routes]) as app:
                    pid = self.begin(app, ("a",), ("b",))
                    with self.assertRaisesRegex(KeyError, "fault"):
                        app.run(pid, parallel=2)
                    app.run(pid, parallel=2)
                    self.assertEqual(self.states(app, pid), {"a": "COMMITTED", "b": "COMMITTED"})
                    self.assertEqual(self.commits(app, pid), 2)

    def test_kill_while_merging_loses_and_repeats_nothing(self):
        for boundary in (1, 2):
            with self.subTest(boundary=boundary):
                self.now += 60
                with self.app() as app:
                    pid = self.begin(app, ("a",), ("b",))
                    ref = app.project(pid)["ref"]
                    app.repo.advance(ref, "0" * 40, app.project(pid)["base"])
                child = os.fork()
                if child == 0:
                    try:
                        team = self.team(a=[answer(("a.py", "", "A = 1\n"))], b=[answer(("b.py", "", "B = 1\n"))])
                        with self.app(*self.routes(team)) as app:
                            advance, calls = app.repo.advance, []

                            def kill(*args):
                                calls.append(args)
                                if len(calls) == boundary:
                                    os.kill(os.getpid(), signal.SIGKILL)
                                advance(*args)
                            app.repo.advance = kill
                            app.run(pid, parallel=2)
                    finally:
                        os._exit(1)
                self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), -signal.SIGKILL)
                again = self.team(meet=False, a=[answer(("a.py", "", "A = 1\n"))], b=[answer(("b.py", "", "B = 1\n"))])
                with self.app(*self.routes(again)) as app:
                    app.run(pid, parallel=2)
                    self.assertEqual(self.states(app, pid), {"a": "COMMITTED", "b": "COMMITTED"})
                    self.assertEqual(self.commits(app, pid), 2)
                    self.assertEqual(self.rows(app, f"""SELECT count(*) FROM events
                                                        WHERE type='COMMITTED' AND project={pid}"""), [(2,)])
                if boundary == 2:
                    self.assertEqual(again.requests, [])

    def test_interrupt_does_not_wait_for_requests(self):
        def interrupt():
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(60)

        with self.app() as app:
            pid = self.begin(app, ("a",), ("b",))
        started = time.monotonic()
        child = os.fork()
        if child == 0:
            code = 1
            try:
                signal.signal(signal.SIGINT, signal.default_int_handler)
                with self.app(*self.routes(self.team(meet=False, a=[interrupt], b=[interrupt]))) as app:
                    app.run(pid, parallel=2)
            except KeyboardInterrupt:
                code = 42
            finally:
                os._exit(code)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), 42)
        self.assertLess(time.monotonic() - started, 30)

    def test_a_commit_from_outside_stops_the_run(self):
        with self.app(*self.routes(self.team(meet=False, a=[answer(("a.py", "", "A = 1\n"))]))) as app:
            pid = self.begin(app, ("a",))
            base = app.project(pid)["base"]
            foreign = app.repo.git("commit-tree", "HEAD^{tree}", "-p", base, "-m", "external")
            app.repo.advance(app.project(pid)["ref"], "0" * 40, foreign)
            with self.assertRaisesRegex(ValueError, "diverged"):
                app.run(pid, parallel=2)
            self.assertEqual(app.repo.head(app.project(pid)["ref"]), foreign)

    def test_text_projects_stay_at_one_task_at_a_time(self):
        class Echo(Team):
            def invoke(self, model, request):
                return Result((request.objective + "\n").encode())

        with self.app(*self.routes(Echo())) as app:
            pid = app.plan("goal", ["x"], policy="zero-cost")
            app.db.execute("DELETE FROM tasks")
            app._accept_plan(pid, [("a", "a\n", []), ("b", "b\n", [])], "test")
            app.run(pid, parallel=2)
            self.assertEqual(self.states(app, pid), {"a": "COMMITTED", "b": "COMMITTED"})
