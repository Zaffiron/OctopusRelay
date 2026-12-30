import json
import unittest

from relaymind.controller import Coding
from relaymind.dashboard import project_status
from relaymind.providers import ProviderError
from relaymind.supervisor import as_material
from tests.test_coding import CodeWorker, CodingCase
from tests.test_supervisor import proposal, task

A, B, C, FINAL = (proposal(task(f"{name} one"), task(f"{name} two"), rationale=f"because {name}") for name in "abcz")


class ConsensusTests(CodingCase):
    def named(self, model, *answers, **changes):
        worker = CodeWorker(*answers)
        return self.route(model, worker, model=model, free_models=frozenset({model}), **changes)

    def consult(self, app):
        return app.plan("the goal", [], policy="zero-cost", supervise=True, coding=Coding(["true"], consensus=True))

    def plan_with(self, *routes, runs=1, wait=0):
        """Run only the planning. Return the status, the attempts and the number of requests of each route."""
        with self.app(*routes) as app:
            pid = self.consult(app)
            for _ in range(runs):
                if self.rows(app, f"SELECT * FROM plans WHERE project={pid}"):
                    break
                app.run(pid, single_step=True)
                self.now += wait
            status = project_status(app, pid)
            attempts = self.rows(app, "SELECT provider,status FROM attempts ORDER BY id")
        return status, [(name.partition("/")[0], state) for name, state in attempts]

    def objectives(self, status):
        return [item["objective"] for item in status["tasks"] if item["kind"] == "work"]

    def test_the_model_that_did_not_propose_decides(self):
        routes = [self.named("a", A, priority=3), self.named("b", B, priority=2), self.named("c", FINAL)]
        status, attempts = self.plan_with(*routes)
        self.assertEqual(attempts, [("a", "PROPOSED"), ("b", "PROPOSED"), ("c", "ACCEPTED")])
        self.assertEqual(self.objectives(status), ["z one", "z two"])
        self.assertEqual((status["plans"][0]["supervisor"], [item["proposal"] for item in status["plans"][0]["proposals"]]), ("c/local/c", [A, B]))
        first, second, judge = (route.adapter.requests[0].context for route in routes)
        self.assertNotIn("a one", second)
        for text in ("a one", "b two", "because a", "=== Proposal 2 ==="):
            self.assertIn(text, judge)
        self.assertNotIn("a/local", judge)
        self.assertEqual({route.adapter.requests[0].kind for route in routes}, {"plan"})

    def test_at_most_three_propose(self):
        _, attempts = self.plan_with(self.named("a", A, priority=5), self.named("b", B, priority=4), self.named("c", C, priority=3),
                                     self.named("d", FINAL, priority=2), self.named("e", priority=1))
        self.assertEqual(attempts, [("a", "PROPOSED"), ("b", "PROPOSED"), ("c", "PROPOSED"), ("d", "ACCEPTED")])

    def test_two_models_or_one(self):
        _, attempts = self.plan_with(self.named("a", A, FINAL, priority=3), self.named("b", B))
        self.assertEqual(attempts, [("a", "PROPOSED"), ("b", "PROPOSED"), ("a", "ACCEPTED")])
        status, attempts = self.plan_with(self.named("alone", A), self.route("again", CodeWorker(), model="x/alone:free",
                                                                               free_models=frozenset({"x/alone:free"}), priority=-1))
        self.assertEqual((attempts[3:], self.objectives(status)), ([("alone", "PROPOSED")], ["a one", "a two"]))
        self.assertEqual(status["plans"][0]["supervisor"], "alone/local/alone")

    def test_unavailable_models_are_left_out(self):
        long = self.named("long", ProviderError(429, retry_after=7200), priority=9)
        refused = self.named("refused", ProviderError(401), priority=8)
        odd = self.named("odd", ProviderError(400), priority=7)
        status, attempts = self.plan_with(long, refused, odd, self.named("a", A, FINAL), self.named("b", B))
        self.assertEqual([item for item in attempts if item[1] in ("PROPOSED", "ACCEPTED")],
                         [("a", "PROPOSED"), ("b", "PROPOSED"), ("a", "ACCEPTED")])
        self.assertEqual(self.objectives(status), ["z one", "z two"])

    def test_waits_a_short_time_and_keeps_what_it_has(self):
        a, b = self.named("a", A, FINAL, priority=2), self.named("b", ProviderError(429, retry_after=30), B)
        with self.app(a, b) as app:
            pid = self.consult(app)
            app.run(pid)
            self.assertEqual((app.retry_at(pid), len(app.proposals(1))), (self.now + 30, 1))
            self.assertEqual(project_status(app, pid)["plans"][0]["proposals"][0]["proposal"], A)
        self.now += 31
        with self.app(a, b) as app:
            app.run(pid, single_step=True)
            self.assertEqual(self.rows(app, "SELECT count(*) FROM plans"), [(1,)])
        self.assertEqual((len(a.adapter.requests), len(b.adapter.requests)), (2, 2))

    def test_a_service_that_keeps_refusing_does_not_hold_the_plan(self):
        status, attempts = self.plan_with(self.named("a", A, priority=2), runs=4, wait=5, *[
            self.named("b", *[ProviderError(429, retry_after=1)] * 3)])
        self.assertEqual((self.objectives(status), len(attempts)), (["a one", "a two"], 4))

    def test_wrong_formats(self):
        # A bad proposal costs its author a place. A bad decision goes to the next one, and then the first proposal stands.
        _, attempts = self.plan_with(self.named("a", b"no", priority=3), self.named("b", B, FINAL, priority=2), self.named("c", C))
        self.assertEqual(attempts, [("a", "INVALID_PROPOSAL"), ("b", "PROPOSED"), ("c", "PROPOSED"), ("b", "ACCEPTED")])
        status, attempts = self.plan_with(self.named("k", A, b"{}", priority=3), self.named("l", B, b"no", priority=2))
        self.assertEqual([state for _, state in attempts[4:]], ["PROPOSED", "PROPOSED", "INVALID_DECISION", "INVALID_DECISION"])
        self.assertEqual((self.objectives(status), status["plans"][0]["supervisor"]), (["a one", "a two"], "k/local/k"))

    def test_killed_while_the_second_one_answers(self):
        def killed():
            raise KeyboardInterrupt

        a, b = self.named("a", A, FINAL, priority=2), self.named("b", killed, B)
        with self.app(a, b) as app:
            pid = self.consult(app)
            with self.assertRaises(KeyboardInterrupt):
                app.run(pid)
        with self.app(a, b) as app:
            app.run(pid, single_step=True)
            self.assertEqual(self.objectives(project_status(app, pid)), ["z one", "z two"])
        self.assertEqual(len(a.adapter.requests), 2)  # Its proposal was kept.

    def test_only_wrong_formats_stop_for_review(self):
        status, attempts = self.plan_with(self.named("a", b"no", b"no", b"no"), runs=4)
        self.assertEqual((len(attempts), status["tasks"][0]["state"]), (3, "NEEDS_REVIEW"))

    def test_proposals_too_large_to_compare(self):
        big = proposal(*[task("x" * 900) for _ in range(12)])
        status, attempts = self.plan_with(self.named("a", big, context_bytes=9000, priority=2), self.named("b", B, context_bytes=9000))
        self.assertEqual((len(self.objectives(status)), attempts), (12, [("a", "PROPOSED"), ("b", "PROPOSED")]))

    def test_pause_between_two_proposals(self):
        def pause():
            app.pause(pid, True)
            return A

        b = self.named("b", B)
        with self.app(self.named("a", pause, priority=2), b) as app:
            pid = self.consult(app)
            app.run(pid)
            self.assertEqual((len(app.proposals(1)), b.adapter.requests), (1, []))

    def test_secrets_in_a_proposal_stay_here(self):
        leaky = proposal({**task("a one"), "acceptance": "password = 'abcdefgh12345'"})
        c = self.named("c", FINAL)
        self.plan_with(self.named("a", leaky, priority=3), self.named("b", B, priority=2), c)
        self.assertNotIn("abcdefgh12345", c.adapter.requests[0].context)
        self.assertIn("needs: 1", as_material([A]))


if __name__ == "__main__":
    unittest.main()
