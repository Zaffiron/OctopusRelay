import itertools
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relaymind import sandbox
from relaymind.changes import CHECKING, MAX_CHANGES, MAX_FILE_BYTES, ChangeError, apply_changes, parse_answer
from relaymind.context import Context
from relaymind.controller import Coding
from relaymind.providers import ProviderError, Result
from relaymind.repository import File, Repository
from relaymind.store import MIGRATION_2, MIGRATION_3, SCHEMA, connect
from tests import test_routing

CHECK = "/usr/bin/python3 -m unittest"
TEST = """import unittest
from calc import double

class T(unittest.TestCase):
    def test(self):
        self.assertEqual(double(2), 4)
"""
BROKEN, FIXED = "def double(n):\n    return n\n", "def double(n):\n    return n * 2\n"


def answer(*changes, **fields):
    return {"changes": [dict(zip(("path", "find", "replace"), change)) for change in changes],
            "summary": "done", "unresolved": [], **fields}


class AnswerTests(unittest.TestCase):
    def assert_reason(self, reason, call, *args, **options):
        with self.assertRaises(ChangeError) as caught:
            call(*args, **options)
        self.assertEqual(str(caught.exception), reason)
        return caught.exception.detail

    def test_rejects_malformed_answers(self):
        good = answer(("a.py", "", "x"))
        self.assertEqual(parse_answer(json.dumps(good).encode()), good)
        cases = {
            "answer_not_json": [b"```json\n{}\n```", b"\xff", b"[" * 60000],
            "answer_too_large": [b" " * 300000],
            "answer_wrong_fields": [[], {}, {**good, "command": "rm"}, answer(("a", "", 1)), answer(("a", "")),
                                    answer(("a", "", "\ud800")), {**good, "changes": ["x"]}],
            "answer_invalid_notes": [{**good, "summary": 1}, {**good, "unresolved": "none"},
                                     {**good, "summary": "x" * 5000}],
            "answer_invalid_change_count": [answer(), {**good, "changes": {}},
                                            answer(*[("a", "", "x")] * (MAX_CHANGES + 1))],
        }
        for reason, outputs in cases.items():
            for output in outputs:
                with self.subTest(reason=reason, output=str(output)[:60]):
                    self.assert_reason(reason, parse_answer,
                                       output if isinstance(output, bytes) else json.dumps(output).encode())

    def apply(self, *changes, contents=None, links=(), **options):
        contents = contents or {}
        files = {path: File("100644", "0" * 40, len(content)) for path, content in contents.items()}
        files.update({path: File("120000", "0" * 40, 4) for path in links})
        return apply_changes(answer(*changes), files, contents.__getitem__, **options)

    def test_applies_edits_in_order(self):
        result = self.apply(("a.py", "one", "two"), ("a.py", "two", "three"), ("new/b.py", "", "b"),
                            ("same.py", "x", "x"), contents={"a.py": b"one\r\n", "same.py": b"x"})
        self.assertEqual(result, {"a.py": b"three\r\n", "new/b.py": b"b"})

    def test_a_copy_may_differ_in_blank_lines_and_line_ends(self):
        body = b"def a():  \n    x = 1\n\n\n    return x\n\ndef b():\n    return 1\n"
        for find in ("def a():\n    x = 1\n    return x\n", "\ndef a():\n    x = 1  \n\n    return x"):
            self.assertEqual(self.apply(("a.py", find, "\ndef a():\n    return 2\n"), contents={"a.py": body}),
                             {"a.py": b"def a():\n    return 2\n\ndef b():\n    return 1\n"})
        for find in ("def a():\nx = 1\n", "  \n \n", "def a():\n    return x"):
            self.assert_reason("find_not_found", self.apply, ("a.py", find, "y"), contents={"a.py": body})
        self.assert_reason("find_not_found", self.apply, ("a.py", "x\n\ny", "z"), contents={"a.py": b"x\ny\nx\ny\n"})

    def test_a_copy_may_be_moved_as_a_whole(self):
        """Seen live: a correct repair was refused, because one line had lost four of its spaces."""
        body = b"while True:\n    if boss:\n        if hp:\n            show(hp)\n    ask()\n"
        wanted = {"a.py": b"while True:\n    if boss:\n        if hp > 0:\n            show(hp)\n\n            hint()\n    ask()\n"}
        self.assertEqual(self.apply(("a.py", "    if hp:\n        show(hp)\n", "    if hp > 0:\n        show(hp)\n\n        hint()\n"),
                                    contents={"a.py": body}), wanted)
        self.assertEqual(self.apply(("a.py", "          if hp:\n              show(hp)", "          if hp > 0:\n              show(hp)\n\n              hint()"),
                                    contents={"a.py": body}), wanted)
        twice = body + b"def b():\n  if hp:\n      show(hp)\n"
        for find, replace, content in (("      if hp:\n          show(hp)", "", twice),  # It could be either.
                                       ("      if hp:\n        show(hp)", "", body),  # The lines moved against each other.
                                       ("          if hp:\n              show(hp)", "if hp > 0:", body)):  # The new text cannot move as much.
            self.assert_reason("find_not_found", self.apply, ("a.py", find, replace), contents={"a.py": content})

    def test_rejects_edits_that_do_not_fit(self):
        contents = {"a.py": b"xx", "bin": b"\xff", "big": b"x" * (MAX_FILE_BYTES + 1), "folder/c": b""}
        for reason, change in (("find_not_found", ("a.py", "y", "z")), ("find_not_unique", ("a.py", "x", "z")),
                               ("find_not_found", ("new.py", "y", "z")), ("file_not_text", ("bin", "y", "z")),
                               ("file_too_large", ("big", "y", "z")), ("no_changes", ("a.py", "", "xx")),
                               ("file_too_large", ("new.py", "", "x" * (MAX_FILE_BYTES + 1))),
                               ("path_conflicts", ("folder", "", "x")), ("path_conflicts", ("a.py/b", "", "x"))):
            with self.subTest(change=str(change)[:60]):
                self.assert_reason(reason, self.apply, change, contents=contents)

    def test_paths_that_no_worker_may_write(self):
        for path in ("", "/etc/passwd", "../x", "a/../../x", "a//b", "./a", "a/", "a\\b", "a\nb", "a /b", "x" * 600):
            with self.subTest(path=path[:20]):
                self.assert_reason("path_invalid", self.apply, (path, "", "x"))
        for path in (".git/config", ".GIT/hooks/x", "sub/.git/config", ".github/workflows/x.yml", ".gitattributes",
                     ".gitmodules", ".husky/pre-commit", "CLAUDE.md", ".vscode/tasks.json", "git~1/config"):
            with self.subTest(path=path):
                self.assert_reason("path_governs_other_tools", self.apply, (path, "", "x"))
        self.assertEqual(self.apply((".gitignore", "", "x")), {".gitignore": b"x"})
        self.assert_reason("path_not_a_file", self.apply, ("link", "", "x"), links=["link"])
        self.assert_reason("path_conflicts", self.apply, ("link/x", "", "x"), links=["link"])

    def test_scope_and_protected_tests(self):
        self.assertEqual(self.apply(("src/a", "", "x"), allowed=["src"]), {"src/a": b"x"})
        for path in ("srcs/a", "a"):
            self.assert_reason("path_out_of_scope", self.apply, (path, "", "x"), allowed=["src"])
        for path in ("tests/a.py", "test_a.py", "pkg/a_test.go", "a.test.ts", "a.spec.js", "conftest.py",
                     "package.json", "pyproject.toml", "sub/Makefile"):
            with self.subTest(path=path):
                self.assertTrue(CHECKING.search(path))
                self.assert_reason("path_protected", self.apply, (path, "", "x"), contents={path: b""},
                                   protected={path})
                # A new file, or one that a worker added earlier, may change.
                self.assertEqual(self.apply((path, "", "x"), contents={path: b""}), {path: b"x"})
        for path in ("latest.py", "contest.py", "src/attestation.py"):
            self.assertFalse(CHECKING.search(path), path)


class RepositoryCase(unittest.TestCase):
    git = test_routing.RoutingTests.git
    route = test_routing.RoutingTests.route
    app = test_routing.RoutingTests.app

    def setUp(self):
        test_routing.RoutingTests.setUp(self)
        self.commit({"calc.py": BROKEN, "test_calc.py": TEST})

    def commit(self, files):
        for name, content in files.items():
            path = Path(self.repo, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content if isinstance(content, bytes) else content.encode())
        self.git("add", "-A")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "files")


class ContextTests(RepositoryCase):
    def context(self, task="fix it", **options):
        repo = Repository(self.repo)
        return Context(repo, repo.files("HEAD"), goal="the goal", task=task, check="run tests", **options)

    def test_best_match_first_whole_files_only_and_within_the_limit(self):
        self.commit({"other.py": "# nothing here\n" * 30, "big.py": "double\n" * 20000, "image.bin": b"\0\xff"})
        context = self.context("Fix double in calc.py")
        text = context.text(100_000)
        self.assertLess(text.index("Content of calc.py"), text.index("Content of other.py"))
        self.assertIn(BROKEN, text)
        self.assertIn("big.py\n", text)
        for hidden in ("Content of big.py", "Content of image.bin"):
            self.assertNotIn(hidden, text)
        small = context.text(400)
        self.assertLessEqual(len(small.encode()), 400)
        self.assertIn("Content of calc.py", small)
        self.assertNotIn("Content of other.py", small)

    def test_files_that_look_secret_stay_local(self):
        key = "gsk_" + "a1" * 12
        self.commit({".env": "A=1", "config/prod.pem": "x", "settings.py": 'API_KEY = "abcdef123456"\n',
                     "deploy.sh": "export DB_PASSWORD=hunter2hunter2\n", "note.md": key,
                     "typed.py": "def login(token: str, password: str = None):\n    token = read_token()\n"})
        context = self.context()
        self.assertEqual(sorted(context.withheld),
                         [".env", "config/prod.pem", "deploy.sh", "note.md", "settings.py"])
        text = context.text(100_000)
        for hidden in ("abcdef123456", "hunter2", key):
            self.assertNotIn(hidden, text)
        self.assertIn("token = read_token()", text)

    def test_feedback_is_cleaned_and_bounded(self):
        context = self.context()
        context.reject("x" * 9000 + '\npassword = "abcdefgh1234"\nAssertionError', "previous answer")
        text = context.text(50_000)
        self.assertIn("AssertionError", text)
        self.assertIn("previous answer", text)
        self.assertNotIn("abcdefgh1234", text)
        self.assertLess(text.count("x"), 3200)

    def test_a_long_problem_is_cut_to_fit_instead_of_left_out(self):
        context = self.context()
        context.reject("x" * 2500 + "\nAssertionError: 198 wins")
        text = context.text(3000)
        self.assertIn("AssertionError: 198 wins", text)
        self.assertIn("[start cut off]", text)
        self.assertLessEqual(len(text.encode()), 3000)

    def test_files_that_are_needed_come_before_a_long_problem(self):
        context = self.context()
        context._ranked = [("other.py", "o" * 300), ("game.py", "g" * 2000)]
        context.reject("x" * 2500 + "\nAssertionError: 198 wins")
        self.assertFalse(context.shows(["game.py"], 3500))
        context.need(["game.py"])
        self.assertTrue(context.shows(["game.py"], 3500))
        self.assertIn("AssertionError: 198 wins", context.text(3500))
        self.assertLessEqual(len(context.text(3500).encode()), 3500)


class CodeWorker:
    """Answers code requests from a script."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def estimate_usage(self, request):
        return {"tokens": 1}

    def invoke(self, model, request):
        self.requests.append(request)
        reply = self.answers.pop(0)
        if callable(reply):
            reply = reply()
        if isinstance(reply, Exception):
            raise reply
        return Result(reply if isinstance(reply, bytes) else json.dumps(reply).encode())


def doubles(expression):
    """An answer that replaces the whole file, so it fits on the project and on an earlier try."""
    return answer(("calc.py", "", f"def double(n):\n    return {expression}\n"))


FIX = doubles("n * 2")
tries = itertools.count(1)


class Wrong(dict):
    """The same mistake in new words each time, because repeating an answer to the letter changes nothing."""

    def __call__(self):
        return doubles(f"n + 1  # {next(tries)}")


WRONG = Wrong(doubles("n + 1"))


class CodingCase(RepositoryCase):
    def setUp(self):
        super().setUp()
        # Most tests of the limit need only to reach it. test_stuck checks the real one.
        limit = patch("relaymind.controller.MAX_REJECTED_CHANGES", 3)
        limit.start()
        self.addCleanup(limit.stop)

    def start(self, app, *steps, **coding):
        return app.plan("make it work", list(steps) or ["fix double"], policy="zero-cost",
                        coding=Coding(CHECK.split(), **coding))

    def route(self, name, worker, **changes):
        return test_routing.RoutingTests.route(self, name, worker, **{"context_bytes": 20000, **changes})

    def rows(self, app, sql):
        return [tuple(row) for row in app.db.execute(sql)]


class CodingSetupTests(CodingCase):
    def test_rejects_unusable_settings(self):
        with self.app() as app:
            for policy, steps, coding in (
                ("offline", ["x"], Coding(["true"])), ("zero-cost", ["x"], Coding([])),
                ("zero-cost", ["x"], Coding(["true"], allowed=["../x"])),
                ("zero-cost", ["x"], Coding(["true"], allowed=["/x"])),
                ("zero-cost", ["use password=abc"], Coding(["true"])),
                ("zero-cost", ["x"], Coding(["env", "TOKEN=abc", "true"])),
                ("zero-cost", ["x"], Coding(["true"], read_only=[self.repo])),
            ):
                with self.subTest(coding=coding), self.assertRaises(ValueError):
                    app.plan("goal", steps, policy=policy, coding=coding)
            self.assertEqual(self.rows(app, "SELECT count(*) FROM projects"), [(0,)])

    def test_no_request_is_spent_when_the_sandbox_does_not_work(self):
        worker = CodeWorker(FIX)
        with self.app(self.route("one", worker)) as app, patch("shutil.which", return_value=None):
            pid = self.start(app)
            with self.assertRaisesRegex(sandbox.SandboxError, "bubblewrap"):
                app.run(pid)
            self.assertEqual(self.rows(app, "SELECT state FROM tasks"), [("QUEUED",)])
        self.assertEqual(worker.requests, [])

    def test_commit_keeps_modes_and_changes_only_the_named_files(self):
        self.commit({"run.sh": "old"})
        self.git("update-index", "--chmod=+x", "run.sh")
        self.git("-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "mode")
        repo = Repository(self.repo)
        base = repo.head("HEAD")
        revision, digest = repo.commit(base, {"id": 7, "objective": "Do it"}, {"run.sh": b"new", "a/ü b.txt": b"x"})
        before, after = repo.files(base), repo.files(revision)
        self.assertEqual({path for path in after if after[path] != before.get(path)}, {"run.sh", "a/ü b.txt"})
        self.assertEqual(after["run.sh"].mode, "100755")
        self.assertEqual(dict(repo.read(after, ["run.sh", "a/ü b.txt"])), {"run.sh": b"new", "a/ü b.txt": b"x"})
        self.assertEqual(self.git("log", "-1", "--format=%B", revision), "RelayMind task 7\n\nDo it")
        self.assertEqual(len(digest), 64)

    def test_version_3_database_is_upgraded(self):
        path = Path(self.repo, "old.db")
        db = sqlite3.connect(path)
        db.executescript(SCHEMA + MIGRATION_2 + MIGRATION_3
                         + "INSERT INTO projects(goal,base,ref) VALUES('old','x','y');")
        db.close()
        db = connect(path)
        self.assertEqual(tuple(db.execute("SELECT goal,coding FROM projects").fetchone()), ("old", None))
        self.assertEqual(db.execute("SELECT count(*) FROM checks").fetchone()[0], 0)
        db.close()


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not installed, so coding projects are NOT tested")
class CodingTests(CodingCase):
    def content(self, app, pid, path="calc.py"):
        return self.git("show", f"{app.project(pid)['ref']}:{path}") + "\n"

    def test_change_is_accepted_when_the_check_passes(self):
        worker = CodeWorker(FIX)
        head = self.git("rev-parse", "HEAD")
        with self.app(self.route("one", worker)) as app:
            pid = self.start(app)
            app.run(pid)
            app.run(pid)
            self.assertEqual(self.content(app, pid), FIXED)
            evidence = json.loads(app.db.execute("SELECT evidence FROM checkpoints").fetchone()[0])
            self.assertEqual(evidence["check"], CHECK)
            self.assertIn("OK", evidence["output"])
        self.assertEqual(len(worker.requests), 1)
        self.assertEqual(worker.requests[0].kind, "code")
        self.assertIn(BROKEN, worker.requests[0].context)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_failed_check_is_repaired_with_its_output(self):
        worker = CodeWorker(WRONG, FIX)
        with self.app(self.route("one", worker)) as app:
            pid = self.start(app)
            app.run(pid)
            self.assertEqual(self.content(app, pid), FIXED)
            self.assertEqual(self.rows(app, "SELECT status FROM attempts ORDER BY id"),
                             [("CHECK_FAILED",), ("COMMITTED",)])
            self.assertEqual(self.rows(app, "SELECT status FROM checks ORDER BY attempt"), [("failed",), ("passed",)])
            # Test output can quote private code, so it stays out of the event log.
            self.assertFalse(self.rows(app, "SELECT 1 FROM events WHERE payload LIKE '%AssertionError%'"))
            self.assertEqual(self.git("rev-list", "--count", f"HEAD..{app.project(pid)['ref']}"), "1")
        self.assertIn("AssertionError: 3 != 4", worker.requests[1].context)
        self.assertIn("return n + 1", worker.requests[1].context)

    def test_three_wrong_answers_stop_for_review_across_restarts(self):
        first = CodeWorker(WRONG, ProviderError(429, retry_after=5))
        with self.app(self.route("one", first)) as app:
            pid = self.start(app, "fix double", "later")
            app.run(pid)
        self.now += 10
        second = CodeWorker(b"not json", WRONG)
        with self.app(self.route("one", second)) as app:
            app.run(pid)
            app.run(pid)
            self.assertEqual(self.rows(app, "SELECT state FROM tasks ORDER BY id"), [("NEEDS_REVIEW",), ("QUEUED",)])
            self.assertEqual(app.repo.head(app.project(pid)["ref"]), self.git("rev-parse", "HEAD"))
        self.assertEqual(len(second.requests), 2)
        self.assertIn("AssertionError", second.requests[0].context)
        self.assertIn("not one complete JSON", second.requests[1].context)

    def test_a_stopped_task_gets_new_tries_and_a_hint(self):
        worker = CodeWorker(WRONG, WRONG, WRONG, WRONG, WRONG, FIX)
        with self.app(self.route("one", worker)) as app:
            pid = self.start(app)
            with self.assertRaisesRegex(ValueError, "Only a task that stopped"):
                app.retry(1)
            app.run(pid)
            self.assertEqual(self.rows(app, "SELECT state FROM tasks"), [("NEEDS_REVIEW",)])
            for hint, message in (("x" * 2001, "longer"), ("password=abc", "secret")):
                with self.assertRaisesRegex(ValueError, message):
                    app.retry(1, hint)
            with self.assertRaisesRegex(ValueError, "Unknown task"):
                app.retry(9)
            self.assertEqual(app.retry(1, " Multiply by two "), pid)
        with self.app(self.route("one", worker)) as app:
            app.run(pid)
            self.assertEqual(self.content(app, pid), FIXED)
        self.assertEqual(len(worker.requests), 6)
        self.assertNotIn("Multiply by two", worker.requests[2].context)
        for request in worker.requests[3:]:
            self.assertIn("The person in charge says this about the task: Multiply by two\n", request.context)
        self.assertIn("AssertionError", worker.requests[3].context)

    def test_tests_cannot_be_weakened_unless_allowed(self):
        cheat = answer(("test_calc.py", "4", "2"))
        worker = CodeWorker(cheat, FIX)
        with self.app(self.route("one", worker)) as app:
            app.run(self.start(app))
            self.assertEqual(self.rows(app, "SELECT status FROM attempts ORDER BY id"),
                             [("INVALID_CHANGE",), ("COMMITTED",)])
        with self.app(self.route("one", CodeWorker(cheat))) as app:
            pid = self.start(app, edit_tests=True)
            app.run(pid)
            self.assertIn("assertEqual(double(2), 2)", self.content(app, pid, "test_calc.py"))

    def test_two_providers_build_on_each_other(self):
        extra = "from calc import double\n\ndef quadruple(n):\n    return double(double(n))\n"
        test = TEST.replace("double", "quadruple").replace("calc", "more").replace("4", "8")
        first = CodeWorker(FIX, ProviderError(429, retry_after=300))
        second = CodeWorker(answer(("more.py", "", extra), ("test_more.py", "", test)))
        with self.app(self.route("one", first, priority=10), self.route("two", second)) as app:
            pid = self.start(app, "fix double", "add quadruple in more.py")
            app.run(pid)
            self.assertEqual(self.rows(app, "SELECT provider FROM attempts WHERE status='COMMITTED' ORDER BY id"),
                             [("one/local/echo",), ("two/local/echo",)])
            self.assertEqual(self.content(app, pid, "more.py"), extra)
        self.assertIn(FIXED, second.requests[0].context)
        self.assertIn("- fix double", second.requests[0].context)

    def test_each_route_gets_as_much_context_as_it_accepts(self):
        self.commit({"long.py": "# filler\n" * 300})
        small, large = CodeWorker(ProviderError(503)), CodeWorker(FIX)
        with self.app(self.route("small", small, context_bytes=1500, priority=1), self.route("large", large)) as app:
            app.run(self.start(app))
        self.assertLessEqual(len(small.requests[0].text.encode()), 1500)
        self.assertNotIn("filler", small.requests[0].context)
        self.assertIn("filler", large.requests[0].context)

    def test_a_small_goal_is_done_in_one_change(self):
        steps = [{"objective": name, "depends_on": [], "independent_of": [], "acceptance": "seen"} for name in ("one", "two")]
        worker = CodeWorker({"plan_version": 1, "rationale": "", "risks": [], "tasks": steps}, FIX)
        with self.app(self.route("one", worker)) as app:
            app.run(app.plan("a tiny repair", [], policy="zero-cost", supervise=True, coding=Coding(CHECK.split())))
            self.assertEqual(self.rows(app, "SELECT objective, state FROM tasks WHERE kind='work'"),
                             [("Do all of this as one change: (1) one (2) two", "COMMITTED")])

    def test_worker_code_cannot_reach_the_repository(self):
        attack = answer(("calc.py", "", FIXED + f"import os\nassert not os.path.exists({self.repo!r})\n"
                                                "assert 'SECRET' not in os.environ\n"))
        with patch.dict(os.environ, {"SECRET": "x"}), self.app(self.route("one", CodeWorker(attack))) as app:
            app.run(self.start(app))
            self.assertEqual(self.rows(app, "SELECT state FROM tasks"), [("COMMITTED",)])

    def test_supervisor_sees_the_repository_and_its_criteria_reach_the_worker(self):
        plan = {"plan_version": 1, "rationale": "", "risks": [], "tasks": [
            {"objective": "fix double", "depends_on": [], "independent_of": [], "acceptance": "double(2) is 4"}]}
        worker = CodeWorker(plan, FIX)
        with self.app(self.route("one", worker)) as app:
            pid = app.plan("make it work", [], policy="zero-cost", supervise=True, coding=Coding(CHECK.split()))
            app.run(pid)
            self.assertEqual(self.content(app, pid), FIXED)
        self.assertEqual([request.kind for request in worker.requests], ["plan", "code"])
        self.assertIn(BROKEN, worker.requests[0].context)
        self.assertIn("The task is done when: double(2) is 4", worker.requests[1].context)

    def test_kill_at_every_step_leaves_one_commit(self):
        def kill():
            os.kill(os.getpid(), signal.SIGKILL)

        def before(name):
            return lambda app: setattr(app.repo, name, lambda *args: kill())

        def in_check(app):
            run = sandbox.run
            app.stopper = patch("relaymind.sandbox.run", lambda repo, revision, command, **options:
                                run(repo, revision, command, **options) if command == ["true"] else kill())
            app.stopper.start()

        for name, prepare, reply in (
            ("during request", lambda app: None, kill), ("before commit", before("commit"), FIX),
            ("during check", in_check, FIX), ("before publishing", before("advance"), FIX),
        ):
            with self.subTest(name):
                self.now += 60
                with self.app() as app:
                    pid = self.start(app)
                    ref = app.project(pid)["ref"]
                    app.repo.advance(ref, "0" * 40, app.project(pid)["base"])
                child = os.fork()
                if child == 0:
                    try:
                        with self.app(self.route("one", CodeWorker(reply))) as app:
                            prepare(app)
                            # The ref exists already, so the first advance is the one that publishes.
                            app.run(pid)
                    finally:
                        os._exit(1)
                self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), -signal.SIGKILL)
                with self.app(self.route("one", CodeWorker(FIX))) as app:
                    app.run(pid)
                    self.assertEqual(self.content(app, pid), FIXED)
                    self.assertEqual(self.git("rev-list", "--count", f"HEAD..{ref}"), "1")

    def test_cli(self):
        def cli(*args):
            return json.loads(subprocess.check_output(
                [sys.executable, "-m", "relaymind", "--repo", self.repo, *args], text=True))

        cli("plan", "Say hello", "--routing", "zero-cost", "--check", "grep hello relaymind-simulated.txt",
            "--allow", "relaymind-simulated.txt")
        result = cli("run", "1", "--simulate-providers")
        self.assertEqual([task["state"] for task in result["tasks"]], ["ACCEPTED", "ACCEPTED", "COMMITTED", "ACCEPTED"])
        self.assertTrue(result["goal_check"]["requirements"][0]["met"])
        self.assertEqual(result["coding"]["allowed"], ["relaymind-simulated.txt"])
        with self.assertRaises(subprocess.CalledProcessError):
            subprocess.run([sys.executable, "-m", "relaymind", "--repo", self.repo, "plan", "x", "--edit-tests"],
                           check=True, capture_output=True)
