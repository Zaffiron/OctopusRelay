import json
import os
import shutil
import signal
import unittest
from unittest.mock import patch

from relaymind import sandbox
from relaymind.controller import Coding
from relaymind.providers import ProviderError
from relaymind.review import ReviewError, as_feedback, model_name, parse_review
from tests.test_coding import BROKEN, CHECK, FIX, FIXED, WRONG, CodeWorker, CodingCase, answer, doubles

APPROVE = {"verdict": "approve", "problems": [], "summary": "Doubles the number"}
REJECT = {"verdict": "reject", "summary": "Doubles",
          "problems": [{"path": "calc.py", "problem": "double(None) raises, return None instead"}]}
OTHER_FIX = doubles("n + n")


class VerdictTests(unittest.TestCase):
    def test_accepts_only_a_complete_and_consistent_verdict(self):
        for review in (APPROVE, REJECT):
            self.assertEqual(parse_review(json.dumps(review).encode()), review)
        problem = REJECT["problems"][0]
        cases = {
            "review_not_json": [b"", b"approve", b"\xff", b"[" * 60000, b" " * 70000],
            "review_wrong_fields": [[], {}, {**APPROVE, "score": 1}, {**APPROVE, "verdict": "APPROVE"},
                                    {**APPROVE, "verdict": ["approve"]}, {**APPROVE, "summary": None},
                                    {**APPROVE, "summary": "x" * 5000}, {**REJECT, "problems": "bad"},
                                    {**REJECT, "problems": ["bad"]}, {**REJECT, "problems": [{**problem, "line": 1}]},
                                    {**REJECT, "problems": [problem] * 21}],
            "review_contradicts_itself": [{**REJECT, "verdict": "approve"}, {**APPROVE, "verdict": "reject"}],
        }
        for reason, outputs in cases.items():
            for output in outputs:
                with self.subTest(reason=reason, output=str(output)[:60]), self.assertRaises(ReviewError) as caught:
                    parse_review(output if isinstance(output, bytes) else json.dumps(output).encode())
                self.assertEqual(str(caught.exception), reason)

    def test_feedback_and_model_names(self):
        self.assertIn("- calc.py: double(None) raises", as_feedback(REJECT))
        self.assertEqual(model_name("openai/gpt-oss-20b:free"), model_name("GPT-OSS-20B"))
        self.assertNotEqual(model_name("openai/gpt-oss-20b"), model_name("openai/gpt-oss-120b"))


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not installed, so reviews are NOT tested")
class ReviewTests(CodingCase):
    def start(self, app, *steps, **coding):
        return super().start(app, *steps, **{"review": True, **coding})

    def pair(self, writer, reviewer, **changes):
        """A writer that is preferred, and a reviewer at the same provider with another model."""
        return (self.route("one", writer, priority=10),
                self.route("one", reviewer, model="judge", free_models=frozenset({"judge"}), **changes))

    def statuses(self, app):
        return self.rows(app, "SELECT provider, status FROM attempts ORDER BY id")

    def head(self, app, pid):
        return self.git("show", f"{app.project(pid)['ref']}:calc.py") + "\n"

    def test_change_is_accepted_after_another_model_approves(self):
        writer, reviewer = CodeWorker(FIX), CodeWorker(APPROVE)
        with self.app(*self.pair(writer, reviewer)) as app:
            pid = self.start(app)
            app.run(pid)
            app.run(pid)
            self.assertEqual(self.head(app, pid), FIXED)
            self.assertEqual(self.statuses(app), [("one/local/echo", "COMMITTED"), ("one/local/judge", "REVIEWED")])
            evidence = json.loads(app.db.execute("SELECT evidence FROM checkpoints").fetchone()[0])
        self.assertEqual((evidence["author"], evidence["reviewer"], evidence["review"]),
                         ("one/local/echo", "one/local/judge", "Doubles the number"))
        request, = reviewer.requests
        self.assertEqual((request.kind, request.objective), ("review", "fix double"))
        for shown in ("-    return n\n+    return n * 2", FIXED, "Ran 1 test"):
            self.assertIn(shown, request.context)

    def test_reviewer_sees_the_lines_around_a_change_in_a_file_that_does_not_fit(self):
        body = "import os\n" + "# a\n" * 5 + BROKEN + "# filler\n" * 1500
        self.commit({"calc.py": body})
        reviewer = CodeWorker(APPROVE)
        with self.app(*self.pair(CodeWorker(answer(("calc.py", "return n", "return n * 2"))), reviewer, context_bytes=4000)) as app:
            app.run(self.start(app))
        context = reviewer.requests[0].context
        self.assertNotIn("Content of calc.py", context)
        self.assertIn("+    return n * 2", context)
        self.assertIn(" import os\n", context)

    def test_a_service_that_was_overloaded_for_a_moment_can_review_later(self):
        def write():
            self.now += 60  # Longer than the break of the other one.
            return FIX

        first, second = CodeWorker(ProviderError(503), APPROVE), CodeWorker(write)
        with self.app(*self.pair(first, second)) as app:
            pid = self.start(app)
            app.run(pid)
            self.assertEqual(self.rows(app, "SELECT state FROM tasks"), [("RETRY_WAIT",)])  # And not BLOCKED, for ever.
            self.assertLessEqual(app.retry_at(pid), self.now)
            app.run(pid)
            self.assertEqual(self.head(app, pid), FIXED)
        self.assertEqual([request.kind for request in first.requests], ["code", "review"])

    def test_rejection_goes_back_to_the_writer(self):
        writer, reviewer = CodeWorker(FIX, OTHER_FIX), CodeWorker(REJECT, APPROVE)
        with self.app(*self.pair(writer, reviewer)) as app:
            pid = self.start(app)
            app.run(pid)
            self.assertIn("n + n", self.head(app, pid))
            self.assertEqual([status for _, status in self.statuses(app)],
                             ["REVIEW_REJECTED", "REVIEWED", "COMMITTED", "REVIEWED"])
            self.assertEqual(self.git("rev-list", "--count", f"HEAD..{app.project(pid)['ref']}"), "1")
            # Reviews can quote private code, so they stay out of the event log.
            self.assertFalse(self.rows(app, "SELECT 1 FROM events WHERE payload LIKE '%raises%'"))
        self.assertIn("double(None) raises", writer.requests[1].context)
        self.assertIn("return n * 2", writer.requests[1].context)

    def test_approval_cannot_save_a_failed_check(self):
        writer, reviewer = CodeWorker(WRONG, WRONG), CodeWorker(WRONG, APPROVE)
        with self.app(*self.pair(writer, reviewer)) as app:
            pid = self.start(app)
            app.run(pid)
            self.assertEqual(self.rows(app, "SELECT state FROM tasks"), [("NEEDS_REVIEW",)])
            self.assertEqual(app.repo.head(app.project(pid)["ref"]), self.git("rev-parse", "HEAD"))
        # It took the third try, but nobody asked it for a review.
        self.assertEqual([request.kind for request in reviewer.requests], ["code"])

    def test_failed_checks_and_rejections_share_one_limit(self):
        writer, reviewer = CodeWorker(FIX, WRONG, REJECT), CodeWorker(REJECT, FIX)
        with self.app(*self.pair(writer, reviewer)) as app:
            pid = self.start(app)
            app.run(pid)
            self.assertEqual(self.rows(app, "SELECT state FROM tasks"), [("NEEDS_REVIEW",)])
            rejected = app.rejected(self.rows(app, "SELECT id FROM tasks")[0][0])
        self.assertEqual([row["status"] for row in rejected], ["REVIEW_REJECTED", "CHECK_FAILED", "REVIEW_REJECTED"])
        self.assertEqual(rejected[2]["review"], REJECT)
        self.assertIsNone(rejected[1]["review"])

    def test_unreadable_reviews_never_accept_and_stop_for_review(self):
        writer, reviewer = CodeWorker(FIX), CodeWorker(b"LGTM", {**REJECT, "verdict": "approve"}, b"")
        with self.app(*self.pair(writer, reviewer)) as app:
            pid = self.start(app)
            app.run(pid)
            self.assertEqual(self.rows(app, "SELECT state FROM tasks"), [("NEEDS_REVIEW",)])
            self.assertEqual(self.rows(app, "SELECT count(*) FROM checkpoints"), [(0,)])
        self.assertEqual((len(writer.requests), len(reviewer.requests)), (1, 3))

    def test_a_route_that_only_reviews_never_writes_not_even_as_the_preferred_one(self):
        writer, reviewer = CodeWorker(FIX), CodeWorker(APPROVE)
        with self.app(*self.pair(writer, reviewer, only_reviews=True, priority=20)) as app:
            app.run(self.start(app))
            self.assertEqual(self.statuses(app), [("one/local/echo", "COMMITTED"), ("one/local/judge", "REVIEWED")])
        self.assertEqual([request.kind for request in reviewer.requests], ["review"])

    def test_after_an_unreadable_review_another_model_reviews(self):
        first, second = CodeWorker(b'{"verdict": "app'), CodeWorker(APPROVE)
        judge, spare = (self.route("one", worker, model=name, free_models=frozenset({name}), priority=priority, only_reviews=True)
                        for worker, name, priority in ((first, "judge", 5), (second, "spare", 1)))
        with self.app(self.route("one", CodeWorker(FIX), priority=10), judge, spare) as app:
            app.run(self.start(app))
            self.assertEqual(self.statuses(app), [("one/local/echo", "COMMITTED"), ("one/local/judge", "INVALID_REVIEW"),
                                                  ("one/local/spare", "REVIEWED")])

    def test_stopped_unreadable_review_is_explained_and_writes_a_hint(self):
        from relaymind.dashboard import project_status
        writer = CodeWorker(FIX)
        reviewer = CodeWorker(b"LGTM", b"LGTM", b"LGTM")
        with self.app(*self.pair(writer, reviewer)) as app:
            pid = self.start(app)
            app.run(pid)
            task = project_status(app, pid)["tasks"][0]
            self.assertEqual(task["state"], "NEEDS_REVIEW")
            last = task["rejected"][-1]
            self.assertEqual(last["status"], "INVALID_REVIEW")
            self.assertIn("complete JSON object", last["explanation"])
            self.assertIn("verdict", last["hint"])
            app.retry(1)
            hint = app.db.execute("SELECT hint FROM tasks WHERE id=1").fetchone()[0]
            self.assertEqual(hint, last["hint"])

    def test_checked_change_waits_for_its_reviewer_across_restarts(self):
        writer = CodeWorker(FIX)
        with self.app(*self.pair(writer, CodeWorker(ProviderError(429, retry_after=30)))) as app:
            pid = self.start(app)
            app.run(pid)
            self.assertEqual(self.rows(app, "SELECT state, retry_at FROM tasks"), [("RETRY_WAIT", 130)])
        self.now = 130
        with self.app(*self.pair(writer, CodeWorker(APPROVE))) as app:
            app.run(pid)
            self.assertEqual(self.head(app, pid), FIXED)
        # The writer was available all along, but it may not review itself or write twice.
        self.assertEqual(len(writer.requests), 1)

    def test_same_model_at_another_provider_does_not_review(self):
        copy = CodeWorker()
        with self.app(*self.pair(CodeWorker(FIX), CodeWorker(APPROVE)),
                      self.route("two", copy, model="lab/ECHO:free", priority=5,
                                 free_models=frozenset({"lab/ECHO:free"}))) as app:
            app.run(self.start(app))
            self.assertEqual(self.rows(app, "SELECT state FROM tasks"), [("COMMITTED",)])
            self.assertTrue(self.rows(app, "SELECT 1 FROM events WHERE payload LIKE '%wrote_the_change%'"))
        self.assertEqual(copy.requests, [])

    def test_no_request_is_spent_without_a_second_model(self):
        worker = CodeWorker(FIX)
        spare = self.pair(worker, CodeWorker(), enabled=False)
        for routes in (spare[:1], spare):
            with self.app(*routes) as app:
                for supervise in (False, True):
                    pid = app.plan("make it work", [] if supervise else ["fix double"], policy="zero-cost",
                                   supervise=supervise, coding=Coding(CHECK.split(), review=True))
                    with self.assertRaisesRegex(ValueError, "second model"):
                        app.run(pid)
        self.assertEqual(worker.requests, [])

    def test_reviewer_never_sees_what_secret_files_held(self):
        self.commit({"deploy.sh": "export DB_PASSWORD=hunter2hunter2\nA=private-line\n", ".env": "A=other-line\n"})
        change = answer(("calc.py", "return n", "return n * 2"), ("deploy.sh", "", "echo\n"), (".env", "", "B=1\n"))
        reviewer = CodeWorker(APPROVE)
        with self.app(*self.pair(CodeWorker(change), reviewer)) as app:
            app.run(self.start(app))
            self.assertEqual(self.rows(app, "SELECT state FROM tasks"), [("COMMITTED",)])
        context = reviewer.requests[0].context
        for hidden in ("hunter2", "private-line", "other-line"):
            self.assertNotIn(hidden, context)
        self.assertIn("2 changed files are not shown", context)
        self.assertIn("+    return n * 2", context)

    def test_kill_during_review_keeps_the_checked_change(self):
        def kill():
            os.kill(os.getpid(), signal.SIGKILL)

        for name, reply, publish in (("during request", kill, False), ("before publishing", APPROVE, True)):
            with self.subTest(name):
                self.now += 60
                with self.app() as app:
                    pid = self.start(app)
                    ref = app.project(pid)["ref"]
                    app.repo.advance(ref, "0" * 40, app.project(pid)["base"])
                child = os.fork()
                if child == 0:
                    try:
                        with self.app(*self.pair(CodeWorker(FIX), CodeWorker(reply))) as app:
                            if publish:
                                app.repo.advance = lambda *args: kill()
                            app.run(pid)
                    finally:
                        os._exit(1)
                self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), -signal.SIGKILL)
                writer = CodeWorker()
                with self.app(*self.pair(writer, CodeWorker(APPROVE))) as app, \
                        patch("relaymind.sandbox.run", wraps=sandbox.run) as check:
                    app.run(pid)
                    self.assertEqual(self.head(app, pid), FIXED)
                    self.assertEqual(self.git("rev-list", "--count", f"HEAD..{ref}"), "1")
                    self.assertNotIn(CHECK.split(), [call.args[2] for call in check.call_args_list])
                self.assertEqual(writer.requests, [])
