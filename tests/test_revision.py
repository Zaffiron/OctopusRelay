import json
import time
import unittest

from relaymind import revision
from relaymind.controller import Coding, controller
from relaymind.dashboard import project_status
from relaymind.providers import ProviderError
from tests.test_coding import FIX, WRONG, CodeWorker, CodingCase, answer
from tests.test_dashboard import DashboardCase
from tests.test_review import APPROVE
from tests.test_supervisor import proposal, task


def adds(name):
    return answer((f"{name}.py", "", f"{name} = 1\n"))


class RevisionTests(CodingCase):
    def plan(self, app, *steps, **coding):
        return app.plan("the goal", list(steps), policy="zero-cost", supervise=not steps, coding=Coding(["true"], **coding))

    def tasks(self, app, pid=1):
        """{objective: (state, objectives of the tasks it needs)}"""
        found = project_status(app, pid)["tasks"]
        names = {item["id"]: item["objective"] for item in found}
        return {item["objective"]: (item["state"], [names[other] for other in item["needs"]]) for item in found if item["kind"] == "work"}

    def test_add_change_and_remove(self):
        worker = CodeWorker(*map(adds, "abcd"))
        with self.app(self.route("one", worker)) as app:
            pid = self.plan(app, "one", "two", "three")
            app.run(pid, single_step=True)
            new = revision.add_task(app, pid, " four ", "it works", [1], [3])
            self.assertEqual(revision.change_task(app, 2, "second"), pid)
            self.assertEqual(self.tasks(app), {"one": ("COMMITTED", []), "second": ("QUEUED", ["one"]),
                                               "three": ("QUEUED", ["second", "four"]), "four": ("QUEUED", ["one"])})
            revision.remove_task(app, 2)
            self.assertEqual(self.tasks(app)["three"], ("QUEUED", ["one", "four"]))
            app.run(pid)
            self.assertEqual([request.objective for request in worker.requests], ["one", "four", "three"])
            self.assertIn("it works", worker.requests[1].context)
            self.assertNotIn("second", worker.requests[1].context)
            self.assertEqual({state for state, _ in self.tasks(app).values()}, {"COMMITTED"})
            # A finished project can get more work.
            revision.add_task(app, pid, "five", needs=[new])
            app.run(pid)
            self.assertEqual(self.tasks(app)["five"], ("COMMITTED", ["four"]))
            self.assertEqual(project_status(app, pid)["removed"], [{"id": 2, "objective": "second"}])

    def test_a_new_text_gives_new_tries_and_drops_the_old_change(self):
        reviewer = CodeWorker(ProviderError(503), APPROVE)
        with self.app(self.route("writer", CodeWorker(adds("old"), adds("new")), model="w", free_models=frozenset({"w"})),
                      self.route("reviewer", reviewer, model="r", free_models=frozenset({"r"}), priority=-1)) as app:
            pid = self.plan(app, "one", "two", review=True)
            app.run(pid)
            self.assertIsNotNone(app._candidate({"id": 1}))
            revision.change_task(app, 1, needs=[])  # Nothing changes, so the work stays.
            self.assertIsNotNone(app._candidate({"id": 1}))
            revision.change_task(app, 1, "another")
            self.assertIsNone(app._candidate({"id": 1}))
            self.now += 100
            app.run(pid, single_step=True)
            ref = app.project(pid)["ref"]
        self.assertEqual(self.git("show", ref + ":new.py"), "new = 1")
        self.assertNotIn("old.py", self.git("ls-tree", "--name-only", ref))

    def test_a_task_that_gave_up_can_be_changed(self):
        with self.app(self.route("one", CodeWorker(WRONG, WRONG, FIX))) as app:
            pid = self.start(app, stuck="ask")
            app.run(pid)
            self.assertEqual(self.tasks(app)["fix double"][0], "NEEDS_REVIEW")
            revision.change_task(app, 1, "fix it by multiplying")
            app.run(pid)
            self.assertEqual(self.tasks(app)["fix it by multiplying"][0], "COMMITTED")

    def test_what_is_refused(self):
        with self.app(self.route("one", CodeWorker(adds("a")))) as app:
            pid = self.plan(app, "one", "two", "three")
            app.run(pid, single_step=True)
            other = self.plan(app, "elsewhere")
            text = app.plan("text", ["words"], policy="zero-cost")
            app.hand_over(2)
            before = self.tasks(app)
            for call, message in (
                    (lambda: revision.change_task(app, 1, "x"), "already accepted"), (lambda: revision.remove_task(app, 1), "already accepted"),
                    (lambda: revision.change_task(app, 2, "x"), "Give it back"), (lambda: revision.request_plan(app, pid, "x"), "Give it back"),
                    (lambda: revision.change_task(app, 3, " "), "Say what"), (lambda: revision.change_task(app, 3, "x" * 5000), "longer"),
                    (lambda: revision.change_task(app, 3, "use password=abc"), "secret"), (lambda: revision.request_plan(app, pid, ""), "Say what"),
                    (lambda: revision.request_plan(app, pid, "use password=abc"), "secret"),
                    (lambda: revision.change_task(app, 3, needs=[3]), "wait for each other"),
                    (lambda: revision.add_task(app, pid, "x", needs=[3], before=[3]), "wait for each other"),
                    (lambda: revision.add_task(app, pid, "x", needs=[4]), "Unknown"), (lambda: revision.add_task(app, pid, "x", needs=["1"]), "Unknown"),
                    (lambda: revision.add_task(app, pid, "x", needs="1"), "Unknown"), (lambda: revision.add_task(app, pid, "x", before=[1]), "already accepted"),
                    (lambda: revision.remove_task(app, 4), "only task"), (lambda: revision.remove_task(app, 99), "Unknown"),
                    (lambda: revision.add_task(app, text, "x"), "change code"), (lambda: revision.keep_plan(app, pid), "No new plan")):
                with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                    call()
            self.assertEqual((self.tasks(app), len(self.tasks(app, other))), (before, 1))

    def test_change_a_task_that_a_run_is_holding(self):
        """The second task waits for the only route while the person changes it. The run then does the new one."""
        for removed in (False, True):
            def change():
                time.sleep(1)
                with controller(self.repo, lease=False) as other:
                    [(first, second)] = self.rows(other, "SELECT max(id*(state='RUNNING')), max(id*(state='QUEUED')) FROM tasks")
                    with self.assertRaisesRegex(ValueError, "right now"):
                        revision.remove_task(other, first)
                    if removed:
                        revision.remove_task(other, second)
                    else:
                        revision.change_task(other, second, "changed")
                return adds("first")
            worker = CodeWorker(change, adds("second"))
            with self.subTest(removed=removed), self.app(self.route("one", worker)) as app:
                pid = self.plan(app, "one", "two")
                app.db.execute("DELETE FROM dependencies")
                app.run(pid, parallel=2)
                self.assertEqual([request.objective for request in worker.requests][1:], [] if removed else ["changed"])
                self.assertEqual({state for state, _ in self.tasks(app, pid).values()}, {"COMMITTED"})

    def test_an_ai_plans_the_rest(self):
        worker = CodeWorker(proposal(task("one"), task("two"), task("three")), adds("a"),
                            proposal(task("new two"), task("new three", 1)), adds("b"), adds("c"))
        with self.app(self.route("one", worker)) as app:
            pid = self.plan(app)
            for _ in range(2):
                app.run(pid, single_step=True)
            revision.request_plan(app, pid, "without a database")
            for call in (lambda: revision.add_task(app, pid, "x"), lambda: revision.remove_task(app, 3), lambda: app.hand_over(3),
                         lambda: revision.request_plan(app, pid, "again")):
                with self.assertRaisesRegex(ValueError, "plan is being made"):
                    call()
            self.assertTrue(app.run(pid, single_step=True))
            self.assertEqual(self.tasks(app), {"one": ("COMMITTED", []), "new two": ("QUEUED", []), "new three": ("QUEUED", [])})
            context = worker.requests[2].context
            for part in ("without a database", "Finished:\n- one", "- two\n- three", "a = 1"):
                self.assertIn(part, context)
            app.run(pid)
            status = project_status(app, pid)
            self.assertEqual({state for state, _ in self.tasks(app).values()}, {"COMMITTED"})
            self.assertEqual([(plan["version"], plan["wish"]) for plan in status["plans"]], [(2, "without a database"), (1, "")])
            self.assertEqual(len(status["removed"]), 2)

    def test_no_new_plan_comes_back(self):
        worker = CodeWorker(adds("a"), b"no", b"no", b"no", adds("b"))
        with self.app(self.route("one", worker)) as app:
            pid = self.plan(app, "one", "two")
            app.run(pid, single_step=True)
            revision.request_plan(app, pid, "better")
            for _ in range(4):
                app.run(pid)
            self.assertEqual((len(worker.requests), self.tasks(app)["two"][0]), (4, "QUEUED"))
            revision.keep_plan(app, pid)
            app.run(pid)
            self.assertEqual(self.tasks(app), {"one": ("COMMITTED", []), "two": ("COMMITTED", ["one"])})

    def test_killed_or_out_of_quota_while_planning_again(self):
        def killed():
            raise KeyboardInterrupt

        worker = CodeWorker(adds("a"), killed, ProviderError(429, retry_after=60), proposal(task("new")), adds("b"))
        route = self.route("one", worker)
        with self.app(route) as app:
            pid = self.plan(app, "one", "two")
            app.run(pid, single_step=True)
            revision.request_plan(app, pid, "better")
            with self.assertRaises(KeyboardInterrupt):
                app.run(pid)
        with self.app(route) as app:
            app.run(pid)
            self.assertEqual((app.retry_at(pid), self.tasks(app)["two"][0]), (self.now + 60, "QUEUED"))
        self.now += 61
        with self.app(route) as app:
            app.run(pid)
            self.assertEqual(self.tasks(app), {"one": ("COMMITTED", []), "new": ("COMMITTED", [])})
            self.assertEqual(self.rows(app, "SELECT count(*) FROM plans"), [(1,)])

    def test_asked_during_a_run(self):
        """The task that is being worked on is finished first. Then the same run makes the plan, and goes on with it."""
        def ask():
            with controller(self.repo, lease=False) as other:
                revision.request_plan(other, 1, "better")
            return adds("a")

        worker = CodeWorker(ask, proposal(task("new")), adds("b"))
        with self.app(self.route("one", worker)) as app:
            app.run(self.plan(app, "one", "two"))
            self.assertEqual(self.tasks(app), {"one": ("COMMITTED", []), "new": ("COMMITTED", [])})

    def test_problems_of_open_tasks_reach_the_planner(self):
        worker = CodeWorker(WRONG, WRONG, proposal(task("new")))
        with self.app(self.route("one", worker)) as app:
            pid = self.start(app, stuck="ask")
            app.run(pid)
            revision.request_plan(app, pid, "do not use password handling")
            app.run(pid, single_step=True)
            self.assertIn("2 wrong answers so far. The last problem: failed", worker.requests[2].context)
            self.assertEqual(self.tasks(app), {"new": ("QUEUED", [])})


class PageTests(DashboardCase):
    def test_change_the_plan_on_the_page(self):
        self.routes = [self.route("one", CodeWorker(proposal(task("new")), adds("a")))]
        self.start()
        with controller(self.repo, lease=False) as app:
            app.plan("goal", ["one", "two"], policy="zero-cost", coding=Coding(["true"]))
        path = "/api/folders/0/"
        self.ask("POST", path + "projects/1/add", {"objective": "three", "acceptance": "", "needs": [1], "before": [2]})
        self.ask("POST", path + "tasks/2/edit", {"objective": "second", "acceptance": "done", "needs": [3]})
        self.ask("POST", path + "tasks/1/remove", {})
        self.assertEqual([(item["objective"], item["needs"]) for item in self.project()["tasks"]], [("second", [3]), ("three", [])])
        self.assertIn("wait for each other", self.ask("POST", path + "tasks/3/edit", {"objective": "three", "needs": [2]}, status=400)["error"])
        self.assertFalse(self.project()["running"])  # Changing a plan does not start it.
        self.ask("POST", path + "projects/1/replan", {"wish": "shorter"})
        found = self.until(lambda: not (now := self.project())["running"] and now)
        self.assertEqual([(item["objective"], item["state"]) for item in found["tasks"] if item["kind"] == "work"], [("new", "COMMITTED")])
        self.assertIn("No new plan", self.ask("POST", path + "projects/1/keep", {}, status=400)["error"])


if __name__ == "__main__":
    unittest.main()
