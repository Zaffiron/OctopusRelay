import json
import os
import signal
import unittest

from relaymind.providers import ProviderError, Result
from relaymind.supervisor import (ACCEPTED_OBJECTIVE_BYTES, MAX_OBJECTIVE_BYTES, MAX_PROPOSAL_BYTES, MAX_TASKS, ProposalError,
                                  as_one_task, needs, parse_proposal)
from tests import test_routing


def task(objective, *independent_of, needs=()):
    return {"objective": objective, "depends_on": list(needs), "independent_of": list(independent_of),
            "acceptance": "done"}


def proposal(*tasks, **changes):
    return {"plan_version": 1, "tasks": list(tasks) or [task("one"), task("two")],
            "rationale": "because", "risks": ["none known"], **changes}


class Supervisor:
    """Answers plan requests from a script and echoes work."""

    def __init__(self, *plans):
        self.plans = list(plans)
        self.planned = 0

    def estimate_usage(self, request):
        return {"tokens": 5}

    def invoke(self, model, request):
        if request.kind == "work":
            return Result((request.objective + "\n").encode())
        self.planned += 1
        answer = self.plans.pop(0)
        if callable(answer):
            answer()
        if isinstance(answer, Exception):
            raise answer
        return Result(answer if isinstance(answer, bytes) else json.dumps(answer).encode())


class ProposalTests(unittest.TestCase):
    def test_accepts_a_valid_proposal(self):
        self.assertEqual(parse_proposal(json.dumps(proposal()).encode(), 1), proposal())

    def test_a_long_objective_with_line_breaks_is_no_reason_to_refuse_a_plan(self):
        [found] = parse_proposal(json.dumps(proposal(task(" a game:\n- a room\n" + "x" * MAX_OBJECTIVE_BYTES))).encode(), 1)["tasks"]
        self.assertEqual(found["objective"], "a game: - a room " + "x" * MAX_OBJECTIVE_BYTES)

    def test_a_task_waits_for_all_earlier_ones_that_it_does_not_call_independent(self):
        self.assertEqual(needs(proposal(task("a"), task("b", 1), task("c"), task("d", 2, 3), task("e", 1, 2, needs=[2]))),
                         [[], [], [1, 2], [1], [2, 3, 4]])

    def test_the_steps_of_a_small_goal_become_one_task(self):
        steps = proposal(task("a room"), task("a boss"))
        [joined] = as_one_task(steps, "Make a Tiny game")["tasks"]
        self.assertEqual(joined, {"objective": "Do all of this as one change: (1) a room (2) a boss",
                                  "acceptance": "(1) done (2) done", "depends_on": [], "independent_of": []})
        long = proposal(*[task("x" * MAX_OBJECTIVE_BYTES)] * 3)
        [whole] = as_one_task(long, "Make a tiny\ngame")["tasks"]
        self.assertTrue(whole["objective"].endswith(": Make a tiny game"))
        self.assertNotIn("xx", whole["objective"] + whole["acceptance"])
        for plan, goal in ((steps, "Make a game"), (steps, "Tell a minister"), (long, "tiny " * 500), (proposal(task("a")), "a tiny game")):
            self.assertIs(as_one_task(plan, goal), plan)

    def test_rejects_malformed_or_unauthorized_proposals(self):
        extra = {**task("one"), "command": "rm"}
        cases = {
            "proposal_not_json": [b"```json\n{}\n```", b"\xff", b"[" * 60000],
            "proposal_too_large": [b" " * (MAX_PROPOSAL_BYTES + 1)],
            "proposal_wrong_fields": [[], {}, proposal(extra), proposal("one"), proposal(policy="paid"),
                                      proposal({**task("one"), "acceptance": None})],
            "proposal_stale_version": [proposal(plan_version=2), proposal(plan_version=True)],
            "proposal_invalid_notes": [proposal(rationale=1), proposal(risks="none"), proposal(risks=[1])],
            "proposal_invalid_task_count": [proposal(tasks=[]), proposal(tasks={}),
                                            proposal(*[task("x")] * (MAX_TASKS + 1))],
            "proposal_invalid_objective": [proposal(task(o)) for o in (
                "", " \n", "one\0two", 1, "x" * (ACCEPTED_OBJECTIVE_BYTES + 1), "\ud800")],
            "proposal_contains_secret": [proposal(task("use api_key=example"))],
            # Itself, a later task, an unknown one, a duplicate, and a wrong type.
            "proposal_invalid_dependency": [
                proposal(task("one", 1)), proposal(task("one", 2), task("two")), proposal(task("one", 0)),
                proposal(task("one"), task("two", 1, 1)), proposal(task("one"), task("two", True)),
                proposal({**task("one"), "independent_of": None}),
                proposal(task("one", needs=[1])), proposal({**task("one"), "depends_on": None})],
        }
        for reason, answers in cases.items():
            for answer in answers:
                with self.subTest(reason=reason, answer=str(answer)[:60]):
                    data = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
                    with self.assertRaisesRegex(ProposalError, f"^{reason}$"):
                        parse_proposal(data, 1)


class SupervisedPlanTests(unittest.TestCase):
    setUp = test_routing.RoutingTests.setUp
    git = test_routing.RoutingTests.git
    route = test_routing.RoutingTests.route
    app = test_routing.RoutingTests.app

    def start(self, app):
        return app.plan("the goal", [], policy="zero-cost", supervise=True)

    def rows(self, app, sql):
        return [tuple(row) for row in app.db.execute(sql)]

    def test_exhausted_supervisor_is_replaced_and_its_plan_runs(self):
        first = Supervisor(ProviderError(429, retry_after=300))
        second = Supervisor(proposal())
        routes = self.route("first", first, priority=10), self.route("second", second)
        with self.app(*routes) as app:
            pid = self.start(app)
            app.run(pid)
            self.assertEqual(self.rows(app, "SELECT kind,objective,state FROM tasks ORDER BY id"), [
                ("plan", "the goal", "ACCEPTED"), ("work", "one", "COMMITTED"), ("work", "two", "COMMITTED")])
            stored = self.rows(app, "SELECT version,supervisor,proposal FROM plans")
            self.assertEqual(stored, [(1, routes[1].key, json.dumps(proposal()))])
            app.run(pid)
        self.assertEqual((first.planned, second.planned), (1, 1))

    def test_all_supervisors_exhausted_waits_then_resumes(self):
        supervisor = Supervisor(ProviderError(429, retry_after=30), proposal())
        with self.app(self.route("only", supervisor)) as app:
            pid = self.start(app)
            app.run(pid)
            self.assertEqual(app.retry_at(pid), 130)
            self.assertEqual(self.rows(app, "SELECT kind,state FROM tasks"), [("plan", "RETRY_WAIT")])
            self.now = 130
            app.pause(pid, True)
            app.run(pid)
            self.assertEqual(supervisor.planned, 1)
            app.pause(pid, False)
            # One step at a time, so the caller can release the lease after planning.
            self.assertTrue(app.run(pid, single_step=True))
            self.assertEqual(self.rows(app, "SELECT state FROM tasks ORDER BY id"),
                             [("ACCEPTED",), ("QUEUED",), ("QUEUED",)])

    def test_accepted_plan_needs_no_supervisor(self):
        class WorkerOnly(Supervisor):
            def invoke(self, model, request):
                assert request.kind == "work"
                return super().invoke(model, request)

        with self.app(self.route("planner", Supervisor(proposal()))) as app:
            pid = self.start(app)
            app.run(pid, single_step=True)
        with self.app(self.route("worker", WorkerOnly())) as app:
            app.run(pid)
            self.assertEqual(self.rows(app, "SELECT state FROM tasks WHERE kind='work'"),
                             [("COMMITTED",)] * 2)

    def test_malformed_proposal_goes_to_the_next_supervisor(self):
        bad, good = Supervisor(b"private words"), Supervisor(proposal())
        with self.app(self.route("bad", bad, priority=10), self.route("good", good)) as app:
            app.run(self.start(app))
            self.assertEqual(self.rows(app, "SELECT status FROM attempts WHERE task=1 ORDER BY id"),
                             [("INVALID_PROPOSAL",), ("ACCEPTED",)])
            self.assertEqual(self.rows(app, "SELECT body FROM provider_drafts"), [(b"private words",)])
            self.assertFalse(self.rows(app, "SELECT 1 FROM events WHERE payload LIKE '%private words%'"))

    def test_repeated_malformed_proposals_stop_for_review(self):
        supervisor = Supervisor(*[b"{}"] * 3, proposal())
        with self.app(self.route("bad", supervisor)) as app:
            pid = self.start(app)
            for _ in range(5):
                app.run(pid)
            self.assertEqual(supervisor.planned, 3)
            self.assertEqual(self.rows(app, "SELECT kind,state FROM tasks"), [("plan", "NEEDS_REVIEW")])
            app.retry(1)
            app.run(pid)
            self.assertEqual(supervisor.planned, 4)

    def test_stopped_plan_explains_its_rejected_answers_and_writes_a_hint(self):
        from relaymind.dashboard import project_status
        supervisor = Supervisor(*[b"{}"] * 3, proposal())
        with self.app(self.route("bad", supervisor)) as app:
            pid = self.start(app)
            for _ in range(5):
                app.run(pid)
            task = project_status(app, pid)["tasks"][0]
            self.assertEqual(task["state"], "NEEDS_REVIEW")
            last = task["rejected"][-1]
            self.assertEqual(last["status"], "INVALID_PROPOSAL")
            self.assertIn("plan answer did not have the required fields", last["explanation"])
            self.assertIn("plan_version", last["hint"])
            app.retry(1)
            hint = app.db.execute("SELECT hint FROM tasks WHERE id=1").fetchone()[0]
            self.assertEqual(hint, last["hint"])

    def test_kill_during_planning_leaves_one_accepted_plan(self):
        def kill():
            os.kill(os.getpid(), signal.SIGKILL)

        def before_commit(app):
            inserts = []

            def watch(sql):
                if sql.startswith("INSERT INTO plans"):
                    inserts.append(sql)
                elif sql == "COMMIT" and inserts:
                    kill()
            app.db.set_trace_callback(watch)

        def after_commit(app):
            supervise = app.supervise

            def finish(*args):
                supervise(*args)
                kill()
            app.supervise = finish

        for name, plan, prepare, accepted in (
            ("during request", kill, lambda app: None, 0),
            ("before commit", proposal(), before_commit, 0),
            ("after commit", proposal(), after_commit, 1),
        ):
            with self.subTest(name):
                self.now += 60  # Start each case with an empty quota window.
                with self.app() as app:
                    pid = self.start(app)
                child = os.fork()
                if child == 0:
                    try:
                        with self.app(self.route("planner", Supervisor(plan))) as app:
                            prepare(app)
                            app.run(pid)
                    finally:
                        os._exit(1)
                self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), -signal.SIGKILL)
                with self.app(self.route("planner", Supervisor(proposal()))) as app:
                    count = f"SELECT count(*) FROM plans WHERE project={pid}"
                    self.assertEqual(self.rows(app, count), [(accepted,)])
                    app.run(pid)
                    self.assertEqual(self.rows(app, count), [(1,)])
                    self.assertEqual(self.rows(
                        app, f"SELECT state FROM tasks WHERE project={pid} AND kind='work'"),
                        [("COMMITTED",)] * 2)

    def test_supervision_needs_a_zero_cost_project_without_steps(self):
        with self.app() as app:
            for steps, policy in ((["one"], "zero-cost"), ([], "offline")):
                with self.assertRaises(ValueError):
                    app.plan("goal", steps, policy=policy, supervise=True)
