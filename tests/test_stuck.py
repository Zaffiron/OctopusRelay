import json
import unittest

from relaymind.controller import Coding
from relaymind.providers import ProviderError, Quota
from tests.test_coding import FIX, WRONG, CodeWorker, CodingCase, answer
from tests.test_review import APPROVE, REJECT

WORSE = answer(("calc.py", "return n", "return n - 7"))


class StuckTests(CodingCase):
    def named(self, model, worker, **changes):
        return self.route(model, worker, model=model, free_models=frozenset({model}), **changes)

    def writers(self, app):
        return [(row[0].partition("/")[0], row[1]) for row in self.rows(app, "SELECT provider,status FROM attempts ORDER BY id")]

    def state(self, app):
        return self.rows(app, "SELECT state,retry_at FROM tasks ORDER BY id")[-1]

    def test_another_model_takes_over_and_sees_both_answers(self):
        first, second = CodeWorker(WRONG, WORSE, APPROVE), CodeWorker(FIX)
        with self.app(self.named("a", first, priority=5), self.named("b", second)) as app:
            pid = self.start(app, review=True)
            app.run(pid)
            self.assertEqual(self.state(app)[0], "COMMITTED")
            self.assertEqual(self.writers(app), [("a", "CHECK_FAILED"), ("a", "CHECK_FAILED"), ("b", "COMMITTED"), ("a", "REVIEWED")])
            [event] = self.rows(app, "SELECT payload FROM events WHERE type='TAKEN_OVER'")
            self.assertEqual(json.loads(event[0])["provider"], "b/local/b")
        [request] = second.requests
        self.assertLess(request.context.index("return n - 7"), request.context.index("return n + 1"))

    def test_the_same_model_elsewhere_is_not_another_model(self):
        with self.app(self.named("a", CodeWorker(WRONG, WRONG), priority=5),
                      self.route("elsewhere", CodeWorker(), model="x/A:free", free_models=frozenset({"x/A:free"}), priority=4),
                      self.named("b", CodeWorker(WRONG))) as app:
            app.run(self.start(app))
            self.assertEqual([name for name, _ in self.writers(app)], ["a", "a", "b"])
            self.assertEqual(self.state(app)[0], "NEEDS_REVIEW")

    def test_rejected_reviews_count_and_new_tries_start_afresh(self):
        a, b = CodeWorker(FIX, FIX, REJECT, FIX), CodeWorker(REJECT, REJECT, FIX, APPROVE)
        with self.app(self.named("a", a, priority=5), self.named("b", b)) as app:
            pid = self.start(app, review=True)
            app.run(pid)
            self.assertEqual(self.state(app)[0], "NEEDS_REVIEW")
            self.assertEqual([name for name, status in self.writers(app) if status == "REVIEW_REJECTED"], ["a", "a", "b"])
            app.retry(1, "look again")
            app.run(pid)
            self.assertEqual((self.state(app)[0], self.writers(app)[-2:]), ("COMMITTED", [("a", "COMMITTED"), ("b", "REVIEWED")]))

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
