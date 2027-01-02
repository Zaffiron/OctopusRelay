import json
import unittest
from functools import partial
from unittest.mock import patch

from relaymind import sandbox
from relaymind.changes import MAX_REJECTED_CHANGES
from relaymind.controller import ADD_A_TEST, REPAIR_RULE, Coding
from relaymind.dashboard import project_status
from relaymind.providers import ProviderError, Quota
from tests.test_coding import FIX, WRONG, CodeWorker, CodingCase, answer, doubles
from tests.test_review import APPROVE, REJECT

WORSE = doubles("n - 7")


class StuckTests(CodingCase):
    def named(self, model, worker, **changes):
        return self.route(model, worker, model=model, free_models=frozenset({model}), **changes)

    def writers(self, app):
        return [(row[0].partition("/")[0], row[1]) for row in self.rows(app, "SELECT provider,status FROM attempts ORDER BY id")]

    def state(self, app):
        return self.rows(app, "SELECT state,retry_at FROM tasks ORDER BY id")[-1]

    def test_another_model_takes_over_and_sees_the_last_answer_and_both_problems(self):
        first, second = CodeWorker(WRONG, WORSE, APPROVE), CodeWorker(FIX)
        with self.app(self.named("a", first, priority=5), self.named("b", second)) as app:
            pid = self.start(app, review=True)
            app.run(pid)
            self.assertEqual(self.state(app)[0], "COMMITTED")
            self.assertEqual(self.writers(app), [("a", "CHECK_FAILED"), ("a", "CHECK_FAILED"), ("b", "COMMITTED"), ("a", "REVIEWED")])
            [event] = self.rows(app, "SELECT payload FROM events WHERE type='TAKEN_OVER'")
            self.assertEqual(json.loads(event[0])["provider"], "b/local/b")
        [request] = second.requests
        self.assertLess(request.context.index("-5 != 4"), request.context.index("3 != 4"))
        self.assertIn("return n - 7", request.context)
        self.assertNotIn("return n + 1", request.context)

    def test_the_same_model_elsewhere_is_not_another_model(self):
        with self.app(self.named("a", CodeWorker(WRONG, WRONG), priority=5),
                      self.route("elsewhere", CodeWorker(), model="x/A:free", free_models=frozenset({"x/A:free"}), priority=4),
                      self.named("b", CodeWorker(WRONG))) as app:
            app.run(self.start(app))
            self.assertEqual([name for name, _ in self.writers(app)], ["a", "a", "b"])
            self.assertEqual(self.state(app)[0], "NEEDS_REVIEW")

    def test_rejected_reviews_count_and_new_tries_start_afresh(self):
        a, b = CodeWorker(FIX, doubles("n + n"), REJECT, FIX), CodeWorker(REJECT, REJECT, doubles("2 * n"), APPROVE)
        with self.app(self.named("a", a, priority=5), self.named("b", b)) as app:
            pid = self.start(app, review=True)
            app.run(pid)
            self.assertEqual(self.state(app)[0], "NEEDS_REVIEW")
            self.assertEqual([name for name, status in self.writers(app) if status == "REVIEW_REJECTED"], ["a", "a", "b"])
            app.retry(1, "look again")
            app.run(pid)
            self.assertEqual((self.state(app)[0], self.writers(app)[-2:]), ("COMMITTED", [("a", "COMMITTED"), ("b", "REVIEWED")]))

    def test_a_small_edit_repairs_the_last_try(self):
        half = answer(("calc.py", "", "def double(n):\n    return n + 1\n"), ("extra.py", "", "x = 1\n"), ("junk.py", "", "y = 1\n"))
        repair = answer(("calc.py", "n + 1", "n * 2"), ("junk.py", "", ""))
        worker = CodeWorker(half, repair)
        with self.app(self.named("a", worker)) as app:
            pid = self.start(app)
            app.run(pid)
            ref = app.project(pid)["ref"]
            self.assertEqual(self.git("diff", "--name-only", "HEAD", ref).split(), ["calc.py", "extra.py"])
            self.assertEqual(self.git("show", f"{ref}:calc.py").strip(), "def double(n):\n    return n * 2")
            self.assertEqual(self.git("rev-list", "--count", f"HEAD..{ref}"), "1")
            self.assertEqual(app.repo.head("HEAD"), app.repo.head(f"{ref}^"))
        first, second = (request.context for request in worker.requests)
        self.assertNotIn(REPAIR_RULE, first)
        for part in (REPAIR_RULE, "3 != 4", "Content of extra.py"):
            self.assertIn(part, second)

    def test_what_was_wrong_with_the_last_try_comes_before_a_failed_repair(self):
        worker = CodeWorker(WRONG, answer(("calc.py", "not there", "x")), answer(("calc.py", "n + 1", "n * 2")))
        with self.app(self.named("a", worker)) as app:
            app.run(self.start(app))
            self.assertEqual(self.state(app)[0], "COMMITTED")
        third = worker.requests[2].context
        self.assertLess(third.index("3 != 4"), third.index("find_not_found"))

    def test_a_last_try_that_a_model_cannot_see_whole_is_not_built_on(self):
        long = answer(("calc.py", "", "def double(n):\n    return n + 1\n" + "# filler\n" * 600))
        a, b = CodeWorker(long, long, APPROVE), CodeWorker(answer(("calc.py", "return n", "return n * 2")))
        with self.app(self.named("a", a, priority=5, context_bytes=4000), self.named("b", b, context_bytes=4000)) as app:
            app.run(self.start(app, review=True))
            self.assertEqual(self.state(app)[0], "COMMITTED")
        self.assertNotIn(REPAIR_RULE, b.requests[0].context)

    def test_a_last_try_counts_only_on_the_same_files(self):
        with self.app(self.named("a", CodeWorker(WRONG, WRONG, WRONG))) as app:
            app.run(self.start(app))
            task = {"id": 1}
            base = app.repo.head("HEAD")
            self.assertIn(b"n + 1", app._last_try(task, base, app.repo.files(base))["contents"]["calc.py"])
            self.commit({"other.py": "x = 1\n"})
            moved = app.repo.head("HEAD")
            self.assertIsNone(app._last_try(task, moved, app.repo.files(moved)))

    def test_the_real_limit_and_the_advice_after_a_check_that_never_ends(self):
        hangs = answer(("calc.py", "", "while True: pass\n"))
        worker = CodeWorker(hangs, *[WRONG] * 5)
        with patch("relaymind.controller.MAX_REJECTED_CHANGES", MAX_REJECTED_CHANGES), \
                patch("relaymind.sandbox.run", partial(sandbox.run, limits=sandbox.Limits(seconds=2))), \
                self.app(self.named("a", worker)) as app:
            app.run(self.start(app))
            self.assertEqual((self.state(app)[0], len(self.writers(app))), ("NEEDS_REVIEW", 6))
        self.assertIn("__init__.py", worker.requests[0].context)
        self.assertIn("a loop that never ends", worker.requests[1].context)

    def test_a_try_without_a_test_does_not_replace_a_better_one(self):
        worker = CodeWorker(WRONG, WRONG, WRONG)
        with self.app(self.named("a", worker)) as app:
            app.run(self.start(app))
            files, task = app.repo.files(app.repo.head("HEAD")), {"id": 1}
            newest = app._last_try(task, app.repo.head("HEAD"), files)["id"]
            app.db.execute("UPDATE checks SET output=? WHERE attempt=?", (b"NO TESTS RAN", newest))
            self.assertLess(app._last_try(task, app.repo.head("HEAD"), files)["id"], newest)
            app.db.execute("UPDATE checks SET output=?", (b"NO TESTS RAN",))
            self.assertEqual(app._last_try(task, app.repo.head("HEAD"), files)["id"], newest)

    def test_says_what_to_do_if_the_check_found_no_test(self):
        worker = CodeWorker(FIX, WRONG, WRONG)
        with self.app(self.named("a", worker)) as app:
            app.run(app.plan("double", ["fix it"], policy="zero-cost", coding=Coding("python3 -m unittest -k nothing".split())))
        self.assertIn(ADD_A_TEST, worker.requests[1].context)

    def test_with_one_model_everything_stays_as_it_was(self):
        with self.app(self.named("a", CodeWorker(WRONG, WRONG, FIX))) as app:
            app.run(self.start(app))
            self.assertEqual(self.state(app)[0], "COMMITTED")
            self.assertEqual(self.rows(app, "SELECT * FROM events WHERE type='TAKEN_OVER'"), [])

    def test_waits_a_short_time_for_the_other_model(self):
        b = CodeWorker(ProviderError(429, retry_after=30), FIX)
        with self.app(self.named("a", CodeWorker(WRONG, WRONG), priority=5), self.named("b", b)) as app:
            pid = self.start(app)
            app.run(pid)
            self.assertEqual(self.state(app), ("RETRY_WAIT", self.now + 30))
            self.now += 31
            app.run(pid)
            self.assertEqual((self.state(app)[0], self.writers(app)[-1]), ("COMMITTED", ("b", "COMMITTED")))

    def test_does_not_wait_for_a_model_that_cannot_come(self):
        cases = {"off": ({"enabled": False}, 0), "refused": ({}, 1), "long pause": ({}, 1), "no quota": ({"quotas": {"requests": Quota(0, 60)}}, 0)}
        errors = {"refused": ProviderError(401), "long pause": ProviderError(429, retry_after=3600)}
        for name, (changes, asked) in cases.items():
            b = CodeWorker(*([errors[name]] if name in errors else []))
            with self.subTest(name), self.app(self.named("a-" + name.replace(" ", ""), CodeWorker(WRONG, WRONG, FIX), priority=5),
                                              self.named("b-" + name.replace(" ", ""), b, **changes)) as app:
                pid = app.plan("goal", ["fix double"], policy="zero-cost", coding=Coding(["python3", "-m", "unittest"]))
                app.run(pid)
                self.assertEqual((self.state(app)[0], len(b.requests)), ("COMMITTED", asked))

    def test_does_not_wait_for_ever_for_a_service_that_keeps_refusing(self):
        b = CodeWorker(*[ProviderError(429, retry_after=1)] * 3)
        with self.app(self.named("a", CodeWorker(WRONG, WRONG, FIX), priority=5), self.named("b", b)) as app:
            pid = self.start(app)
            for _ in range(3):
                app.run(pid)
                self.now += 5
            self.assertEqual((self.state(app)[0], len(b.requests)), ("COMMITTED", 3))

    def test_stop_for_the_person_instead(self):
        b = CodeWorker()
        with self.app(self.named("a", CodeWorker(WRONG, WRONG, WRONG, WRONG), priority=5), self.named("b", b)) as app:
            pid = self.start(app, stuck="ask")
            app.run(pid)
            self.assertEqual((self.state(app)[0], len(self.writers(app)), b.requests), ("NEEDS_REVIEW", 2, []))
            self.assertIn("return n + 1", app.hand_over(1))
            self.assertIsNone(app.take_answer(1, "Chat", json.dumps(FIX)))
            app.run(pid)
            self.assertEqual(self.state(app)[0], "COMMITTED")

    def test_rejected_keeps_a_short_safe_output_excerpt_for_the_page(self):
        with self.app(self.named("a", CodeWorker(WRONG, WRONG, WRONG))) as app:
            app.run(self.start(app))
            attempt = app.db.execute("SELECT attempt FROM checks ORDER BY attempt").fetchone()[0]
            app.db.execute("UPDATE checks SET output=? WHERE attempt=?",
                           (b"x" * 4000 + b"\npassword = 'abcdefgh12345'\nAssertionError: 3 != 4\n", attempt))
            rejected = app.rejected(1)
        output = rejected[0]["output"]
        self.assertLessEqual(len(output), 1200)
        self.assertIn("[line removed: it looks like a secret]", output)
        self.assertIn("AssertionError: 3 != 4", output)
        self.assertNotIn("abcdefgh12345", output)

    def test_a_stopped_task_explains_the_failure_and_makes_its_own_retry_hint(self):
        worker = CodeWorker(WRONG, WRONG, WRONG, FIX)
        with self.app(self.named("a", worker)) as app:
            pid = self.start(app)
            app.run(pid)
            self.assertEqual(self.state(app)[0], "NEEDS_REVIEW")
            task = project_status(app, pid)["tasks"][0]
            last = task["rejected"][-1]
            self.assertIn("expected 4 but got 3", last["explanation"])
            self.assertIn("expected 4 but got 3", last["hint"])
            app.retry(1)
            hint = app.db.execute("SELECT hint FROM tasks WHERE id=1").fetchone()[0]
            self.assertEqual(hint, last["hint"])
        with self.app(self.named("a", worker)) as app:
            app.run(pid)
            self.assertEqual(self.state(app)[0], "COMMITTED")
        self.assertIn(hint, worker.requests[3].context)

    def test_runner_auto_retries_once_with_the_generated_hint(self):
        from relaymind.runner import run_project
        worker = CodeWorker(*[WRONG] * 6)
        route = self.named("a", worker)
        with self.app(route) as app:
            pid = self.start(app)
        with patch("relaymind.runner.controller", side_effect=lambda directory, routes: self.app(*routes)):
            run_project(self.repo, pid, (route,))
        with self.app(route) as app:
            task = dict(app.db.execute("SELECT state, auto_tries, hint FROM tasks WHERE id=1").fetchone())
            self.assertEqual((task["state"], task["auto_tries"]), ("NEEDS_REVIEW", 1))
            self.assertIn("expected 4 but got 3", task["hint"])
            self.assertEqual(app.db.execute(
                "SELECT count(*) FROM events WHERE type='QUEUED' AND payload LIKE '%auto_retry%'").fetchone()[0], 1)
        self.assertEqual(len(worker.requests), 6)
        self.assertIn("The person in charge says this about the task: " + task["hint"], worker.requests[3].context)

    def test_runner_does_not_auto_retry_when_the_person_asked_to_take_it(self):
        from relaymind.runner import run_project
        worker = CodeWorker(WRONG, WRONG)
        route = self.named("a", worker)
        with self.app(route) as app:
            pid = self.start(app, stuck="ask")
        with patch("relaymind.runner.controller", side_effect=lambda directory, routes: self.app(*routes)):
            run_project(self.repo, pid, (route,))
        with self.app(route) as app:
            task = dict(app.db.execute("SELECT state, auto_tries FROM tasks WHERE id=1").fetchone())
        self.assertEqual((task["state"], task["auto_tries"]), ("NEEDS_REVIEW", 0))
        self.assertEqual(len(worker.requests), 2)

    def test_projects_from_before_this_choice(self):
        with self.app(self.named("a", CodeWorker(WRONG, WRONG), priority=5), self.named("b", CodeWorker(FIX))) as app:
            pid = self.start(app)
            app.db.execute("UPDATE projects SET coding=json_remove(coding, '$.stuck')")
            app.run(pid)
            self.assertEqual(self.writers(app)[-1], ("b", "COMMITTED"))
            with self.assertRaisesRegex(ValueError, "stuck"):
                self.start(app, stuck="maybe")


if __name__ == "__main__":
    unittest.main()
