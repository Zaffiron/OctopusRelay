import json
import shutil
import unittest

from relaymind import goal, revision
from relaymind.controller import Coding, controller
from relaymind.dashboard import project_list, project_view
from relaymind.providers import ProviderError, Quota, Result
from relaymind.repository import Repository
from tests.test_coding import CodingCase, answer
from tests.test_review import APPROVE
from tests.test_supervisor import proposal, task

WANTED = {"requirements": ["It can be played", "Rooms differ"]}
LISTED = {**WANTED, "is_contest": False, "failure": "", "is_random": False, "variety": ""}
PLAYED = {"number": 1, "evidence": "play() in a.py asks for moves", "met": True}
FULL = {"results": [PLAYED, {"number": 2, "evidence": "generate() draws them", "met": True}], "summary": "A game", "seen": "It can be lost"}
LACKS = {"results": [PLAYED, {"number": 2, "evidence": "generate() always makes the same three", "met": False}],
         "summary": "The same game every time", "seen": "The same rooms twice"}


class AnswerTests(unittest.TestCase):
    def refuse(self, read, cases):
        for reason, outputs in cases.items():
            for output in outputs:
                with self.subTest(reason=reason, output=str(output)[:60]), self.assertRaises(goal.CheckError) as caught:
                    read(output if isinstance(output, bytes) else json.dumps(output).encode())
                self.assertEqual(str(caught.exception), reason)

    def test_accepts_only_a_complete_list(self):
        self.assertEqual(goal.parse_list(json.dumps({**LISTED, "failure": "not for a tool"}).encode()), WANTED)
        game = goal.parse_list(json.dumps({**LISTED, "is_contest": True, "failure": "It dies", "is_random": True, "variety": "Rooms"}).encode())
        self.assertEqual(game["requirements"], [*WANTED["requirements"], goal.FAILURE + "It dies", goal.VARIETY + "Rooms"])
        bare = goal.parse_list(json.dumps({**LISTED, "is_contest": True}).encode())["requirements"][-1]
        self.assertTrue(bare.startswith(goal.FAILURE) and len(bare) > len(goal.FAILURE))
        forgotten = json.dumps(LISTED).encode()
        self.assertTrue(goal.parse_list(forgotten, "a game with one boss")["requirements"][-1].startswith(goal.FAILURE))
        self.assertEqual(goal.parse_list(forgotten, "a tool for a bossy user"), WANTED)
        self.refuse(goal.parse_list, {
            "answer_not_json": [b"", b"\xff", b"[" * 60000],
            "goal_check_wrong_fields": [
                [], {}, WANTED, {**LISTED, "more": 1}, {**LISTED, "is_random": True, "variety": 1}, {**LISTED, "is_contest": 1}, {**LISTED, "failure": None},
                *({**LISTED, "requirements": bad} for bad in ("x", [], ["x"] * 11, [""], [1], ["x" * 501], ["use password=abc"]))]})

    def test_accepts_only_a_comparison_with_every_requirement(self):
        found = goal.parse_check(json.dumps(LACKS).encode(), WANTED["requirements"])
        self.assertEqual([(item["requirement"], item["met"]) for item in found["requirements"]], [("It can be played", True), ("Rooms differ", False)])
        self.assertEqual(goal.missing(found), [found["requirements"][1]])
        self.refuse(lambda output: goal.parse_check(output, WANTED["requirements"]), {
            "answer_not_json": [b"", b"fine", b"\xff", b"[" * 60000, b" " * 70000],
            "goal_check_wrong_fields": [[], {}, {**FULL, "met": True}, {**FULL, "summary": ""}, {**FULL, "results": "x"},
                                        *({**FULL, "results": bad} for bad in ([], [PLAYED], [PLAYED, PLAYED], ["x", "y"])),
                                        *({**FULL, "results": [{**PLAYED, **bad}, FULL["results"][1]]} for bad in (
                                            {"met": 1}, {"met": "true"}, {"number": True}, {"evidence": " "}, {"evidence": "x" * 5000}, {"more": 1}))]})


class Model:
    """Writes a new file for each task, approves everything, and follows a script for plans and goal checks."""

    def __init__(self, *checks, plans=()):
        self.checks, self.plans, self.requests, self.wanted, self.runs = list(checks), list(plans), [], LISTED, {"runs": []}

    def estimate_usage(self, request):
        return {"requests": 1}

    def asked(self, kind):
        return [request for request in self.requests if request.kind == kind]

    def invoke(self, model, request):
        self.requests.append(request)
        reply = {"code": answer((f"{request.objective.replace(' ', '_')}.py", "", "x = 1\n")), "review": APPROVE, "list": self.wanted, "try": self.runs}.get(request.kind)
        if reply is None:
            reply = (self.checks if request.kind == "goal" else self.plans).pop(0)
        if callable(reply):
            reply = reply()
        if isinstance(reply, BaseException):
            raise reply
        return Result(reply if isinstance(reply, bytes) else json.dumps(reply).encode())


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not installed, so the goal check is NOT tested")
class GoalTests(CodingCase):
    def models(self, *checks, plans=None):
        """The first writes and plans. The second is another model, so it reviews and compares."""
        self.writer = Model(plans=plans or [proposal(task("one")), *(proposal(task(name)) for name in ("two", "three", "four"))])
        self.judge = Model(*checks)
        quotas = {"requests": Quota(100, 60)}
        return self.app(self.route("one", self.writer, priority=10, quotas=quotas),
                        self.route("one", self.judge, model="judge", free_models=frozenset({"judge"}), quotas=quotas))

    def plan(self, app, *steps, **coding):
        return app.plan("a game", list(steps), policy="zero-cost", supervise=not steps, coding=Coding(["true"], **{"review": True, **coding}))

    def work(self, app):
        return self.rows(app, "SELECT objective, state FROM tasks WHERE kind='work' ORDER BY id")

    def test_a_result_that_does_everything_is_finished(self):
        for single_step in (False, True):
            with self.subTest(single_step=single_step), self.models(FULL) as app:
                pid = self.plan(app)
                while app.run(pid, single_step=single_step):
                    if single_step and self.work(app)[-1][1] == "COMMITTED":
                        self.assertEqual(project_view(app, pid)["goal_open"], not self.judge.asked("goal"))
                view = project_view(app, pid)
                self.assertFalse(view["goal_open"])
                self.assertEqual((view["goal_check"]["summary"], view["goal_check"]["route"]), ("A game", "one/local/judge"))
                [listing] = self.writer.asked("list")
                self.assertNotIn("Content of", listing.context)
                self.assertIn("- Rooms differ", self.writer.asked("plan")[0].context)
                self.assertEqual(view["expected"], WANTED["requirements"])
                [request] = self.judge.asked("goal")
                self.assertIn("2. Rooms differ", request.context)
                self.assertEqual(request.objective, "a game")
                self.assertIn("=== Content of one.py ===", request.context)
                app.run(pid)  # It is not asked again for the same result.
                self.assertEqual(len(self.judge.asked("goal")), 1)

    def test_what_is_missing_is_planned_and_done(self):
        with self.models(LACKS, FULL) as app:
            pid = self.plan(app)
            app.run(pid)
            self.assertEqual(self.work(app), [("one", "COMMITTED"), ("two", "COMMITTED")])
            wanted = self.writer.asked("plan")[1].context
            for text in ("Rooms differ", "always makes the same three", "- one", goal.OLD_TESTS):
                self.assertIn(text, wanted)
            self.assertNotIn("play() in a.py", wanted)
            view = project_view(app, pid)
            self.assertEqual((view["goal_open"], view["goal_check"]["summary"]), (False, "A game"))
            self.assertEqual([row["payload"]["missing"] for row in view["events"] if row["type"] == "GOAL_CHECKED"], [0, 1])

    def test_it_stops_after_some_rounds_and_the_person_decides(self):
        for choice in ("keep", "replan", "add", "retry"):
            with self.subTest(choice), self.models(LACKS, LACKS, LACKS, FULL) as app:
                pid = self.plan(app)
                app.run(pid)
                self.assertEqual(len(self.work(app)), 1 + goal.MAX_ROUNDS)
                self.assertEqual(self.rows(app, "SELECT state FROM tasks WHERE kind='goal' ORDER BY id"), [("ACCEPTED",)] * 3 + [("NEEDS_REVIEW",)])
                [listed] = [item for item in project_list(app) if item["id"] == pid]
                self.assertEqual((listed["done"], listed["tasks"], listed["stuck"]), (3, 4, 1))
                app.run(pid)
                self.assertEqual(len(self.judge.asked("goal")), 3)
                if choice == "keep":
                    revision.keep_plan(app, pid)
                elif choice == "replan":
                    revision.request_plan(app, pid, "rooms must differ")
                elif choice == "add":
                    revision.add_task(app, pid, "four")
                else:
                    [(tid,)] = self.rows(app, "SELECT id FROM tasks WHERE state='NEEDS_REVIEW'")
                    app.retry(tid, "they do differ")
                app.run(pid)
                view = project_view(app, pid)
                self.assertFalse(view["goal_open"])
                self.assertFalse([item for item in view["tasks"] if item["state"] == "NEEDS_REVIEW"])
                self.assertEqual(len(self.judge.asked("goal")), 3 if choice == "keep" else 4)
                self.assertEqual(len(self.work(app)), 4 if choice in ("replan", "add") else 3)
                if choice == "retry":
                    self.assertIn("they do differ", self.judge.asked("goal")[-1].context)
                if choice == "replan":
                    self.assertIn("rooms must differ", self.judge.asked("goal")[-1].context)
                with self.assertRaisesRegex(ValueError, "No new plan"):
                    revision.keep_plan(app, pid)
            shutil.rmtree(Repository(self.repo).state())  # The next choice starts from nothing.

    def test_only_reviewed_plans_by_an_ai_are_compared(self):
        with self.models() as app:
            app.run(self.plan(app, "one"))
            app.run(self.plan(app, review=False))
            self.assertEqual([request.kind for request in self.judge.requests + self.writer.requests if request.kind in ("goal", "list")], [])

    def test_the_list_can_wait_and_can_fail(self):
        with self.models(FULL) as app:
            self.writer.wanted = self.judge.wanted = ProviderError(503)
            pid = self.plan(app)
            app.run(pid)
            self.assertEqual((self.work(app), self.writer.asked("plan")), ([], []))
            self.assertIsNotNone(app.retry_at(pid))
            self.now += 100
            self.writer.wanted = self.judge.wanted = {}
            app.run(pid)
            self.assertEqual(self.work(app), [("one", "COMMITTED")])  # The plan was made without it.
            self.assertTrue(project_view(app, pid)["goal_open"])
            self.writer.wanted = LISTED
            app.run(pid)  # Nothing can be compared without a list, so it is asked for again.
            self.assertFalse(project_view(app, pid)["goal_open"])

    def test_wrong_answers_waiting_and_no_answer(self):
        with self.models(ProviderError(503), b"fine", b"fine") as app:
            self.writer.checks = [ProviderError(503), b"fine", b"fine"]
            pid = self.plan(app)
            app.run(pid)
            [(state,)] = self.rows(app, "SELECT state FROM tasks WHERE kind='goal' AND acceptance!=''")
            self.assertEqual(state, "RETRY_WAIT")
            self.assertTrue(project_view(app, pid)["goal_open"])
            for _ in range(4):
                self.now += 60
                app.run(pid)
            [(state,)] = self.rows(app, "SELECT state FROM tasks WHERE kind='goal' AND acceptance!=''")
            self.assertEqual(state, "NEEDS_REVIEW")
            self.assertIsNone(goal.latest(app.db, pid))
            revision.keep_plan(app, pid)
            self.assertFalse(project_view(app, pid)["goal_open"])

    def test_a_restart_and_a_person_during_the_check(self):
        def add():
            with controller(self.repo, lease=False) as other:
                revision.add_task(other, 1, "two")
            return LACKS

        with self.models(KeyboardInterrupt(), add, FULL) as app:
            pid = self.plan(app)
            with self.assertRaises(KeyboardInterrupt):
                app.run(pid)
            app.run(pid)
            self.assertEqual(self.work(app), [("one", "COMMITTED"), ("two", "COMMITTED")])
            self.assertEqual(len(self.writer.asked("plan")), 1)  # The answer for the old result counts for nothing.
            self.assertEqual(project_view(app, pid)["goal_check"]["summary"], "A game")
