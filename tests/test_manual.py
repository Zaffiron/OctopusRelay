import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from relaymind.controller import Coding, controller
from relaymind.manual import MAX_PROMPT_BYTES, answer_in, chat_route
from tests.test_coding import FIX, FIXED, WRONG, CodeWorker, CodingCase, answer
from tests.test_dashboard import DashboardCase
from tests.test_review import APPROVE, REJECT


class AnswerInChatTests(unittest.TestCase):
    def test_finds_the_object_in_what_a_chat_writes(self):
        body = answer(("README.md", "", "Use {braces}:\n```sh\nrun\n```\n"))
        for text in ("%s", "Sure! {here} it is:\n```json\n%s\n```\nAnything {else}?", 'Not {"this": 1} but %s'):
            self.assertEqual(json.loads(answer_in(text % json.dumps(body, indent=2))), body)
        for text in ("no object", '{"changes": [', "{" * 5000, ""):
            self.assertEqual(answer_in(text), text.encode())

    def test_names(self):
        self.assertEqual(chat_route(" Some/Model 5 "), "manual/chat/Some/Model 5")
        for name in ("", " ", "a\nb", "x" * 81, None):
            with self.assertRaises(ValueError):
                chat_route(name)


class ManualTests(CodingCase):
    def states(self, app):
        return [state for state, in self.rows(app, "SELECT state FROM tasks ORDER BY id")]

    def statuses(self, app):
        return self.rows(app, "SELECT provider,status FROM attempts ORDER BY id")

    def head(self, app, pid):
        return self.git("show", f"{app.project(pid)['ref']}:calc.py") + "\n"

    def test_answer_from_a_chat_is_checked_reviewed_and_merged(self):
        self.commit({"config.py": "password = 'abcdefgh12345'\n"})
        reviewer = CodeWorker(APPROVE)
        with self.app(self.route("one", reviewer)) as app:
            pid = self.start(app, review=True)
            text = app.hand_over(1)
            for part in ("fix double", "def double(n):", '"changes"', "Tests and test settings that existed"):
                self.assertIn(part, text)
            self.assertNotIn("abcdefgh12345", text)
            self.assertLessEqual(len(text.encode()), MAX_PROMPT_BYTES)
            self.assertEqual(self.states(app), ["MANUAL"])
            app.run(pid)  # Nobody else works on it meanwhile.
            self.assertEqual((self.states(app), reviewer.requests), (["MANUAL"], []))
            wrong = app.take_answer(1, "My model", json.dumps(WRONG))
            self.assertIn("AssertionError", wrong)
            self.assertIn("Why this answer was refused", wrong)
            self.assertIn("Hint for the repair", wrong)
            self.assertIn("not one complete JSON", app.take_answer(1, "My model", "sorry"))
            prompt = app.hand_over(1)
            self.assertIn("not one complete JSON", prompt)
            self.assertIn("Why the last answer was refused", prompt)
            self.assertIn("Hint for the repair", prompt)
            self.assertLessEqual(len(prompt.encode()), MAX_PROMPT_BYTES)
            self.assertEqual(self.states(app), ["MANUAL"])
        with self.app(self.route("one", reviewer)) as app:
            self.assertIsNone(app.take_answer(1, "My model", f"Here:\n```\n{json.dumps(FIX)}\n```"))
            self.assertEqual(self.git("rev-parse", "HEAD"), app.project(pid)["base"])
            app.run(pid)
            self.assertEqual(self.head(app, pid), FIXED)
            self.assertEqual(self.statuses(app), [
                ("manual/chat/My model", "CHECK_FAILED"), ("manual/chat/My model", "INVALID_CHANGE"),
                ("manual/chat/My model", "COMMITTED"), ("one/local/echo", "REVIEWED")])
            with self.assertRaisesRegex(ValueError, "it is done"):
                app.hand_over(1)

    def test_the_same_model_does_not_review_its_own_answer(self):
        reviewer = CodeWorker(APPROVE)
        with self.app(self.route("one", reviewer)) as app:
            pid = self.start(app, review=True)
            app.hand_over(1)
            app.take_answer(1, "Echo", json.dumps(FIX))
            app.run(pid)
            self.assertEqual((self.states(app), reviewer.requests), (["BLOCKED"], []))

    def test_wrong_answers_of_a_chat_leave_the_tries_of_the_services(self):
        with self.app(self.route("one", CodeWorker(WRONG, WRONG, WRONG))) as app:
            pid = self.start(app)
            app.hand_over(1)
            for _ in range(4):
                app.take_answer(1, "Chat", json.dumps(WRONG))
            app.give_back(1)
            app.run(pid)
            self.assertEqual([status for _, status in self.statuses(app)], ["CHECK_FAILED"] * 7)
            self.assertEqual(self.states(app), ["NEEDS_REVIEW"])
            self.assertIn("return n + 1", app.hand_over(1))  # A stopped task can go to a chat as well.
            self.assertIsNone(app.take_answer(1, "Chat", json.dumps(FIX)))

    def test_work_accepted_meanwhile_is_kept(self):
        with self.app(self.route("one", CodeWorker(answer(("other.py", "", "x = 1\n"))))) as app:
            pid = app.plan("goal", ["fix double", "add other"], policy="zero-cost", coding=Coding(["true"]))
            app.db.execute("DELETE FROM dependencies")
            app.hand_over(1)
            app.run(pid)
            self.assertEqual(self.states(app), ["MANUAL", "COMMITTED"])
            self.assertIsNone(app.take_answer(1, "Chat", json.dumps(FIX)))
            app.run(pid)
            self.assertEqual(self.states(app), ["COMMITTED"] * 2)
            self.assertEqual(self.head(app, pid), FIXED)
            self.assertEqual(self.git("show", f"{app.project(pid)['ref']}:other.py"), "x = 1")

    def test_a_task_taken_over_while_it_waits_for_a_route_does_not_stop_the_run(self):
        for answered in (False, True):
            def take_over():
                time.sleep(1)  # By now the second task waits for the only route.
                with controller(self.repo, lease=False) as other:
                    second = other.db.execute("SELECT max(id) FROM tasks WHERE state='QUEUED'").fetchone()[0]
                    other.hand_over(second)
                    if answered:
                        self.assertIsNone(other.take_answer(second, "Chat", json.dumps(answer(("b.py", "", "b = 1\n")))))
                return answer(("a.py", "", "a = 1\n"))
            worker = CodeWorker(take_over)
            with self.subTest(answered=answered), self.app(self.route("one", worker)) as app:
                pid = app.plan("goal", ["one", "two"], policy="zero-cost", coding=Coding(["true"]))
                app.db.execute("DELETE FROM dependencies")
                app.run(pid, parallel=2)
                # The same run also merges the answer, because the task is a free one again.
                self.assertCountEqual(self.states(app)[-2:], ["COMMITTED", "COMMITTED" if answered else "MANUAL"])
                self.assertEqual(len(worker.requests), 1)
                app.run(pid)
                self.assertCountEqual(self.states(app)[-2:], ["COMMITTED", "COMMITTED" if answered else "MANUAL"])

    def test_what_cannot_be_handed_over(self):
        with self.app(self.route("one", CodeWorker())) as app:
            self.start(app, "first", "second")
            for call, message in ((lambda: app.hand_over(2), "wait for others"), (lambda: app.hand_over(9), "Unknown"),
                                  (lambda: app.give_back(1), "not with you"), (lambda: app.take_answer(1, "Chat", "{}"), "not with you"),
                                  (lambda: app.approve(1, "x"), "No change")):
                with self.assertRaisesRegex(ValueError, message):
                    call()
            app.plan("text", ["words"], policy="zero-cost")
            with self.assertRaisesRegex(ValueError, "only in projects that change code"):
                app.hand_over(3)
            app.hand_over(1)
            with self.assertRaisesRegex(ValueError, "name of the AI model"):
                app.take_answer(1, "", json.dumps(FIX))

    def test_an_interrupted_check_leaves_the_task_with_the_person(self):
        with self.app() as app:
            self.start(app)
            app.hand_over(1)
            with patch("relaymind.controller.sandbox.run", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                app.take_answer(1, "Chat", json.dumps(FIX))
            self.assertEqual((self.states(app), self.statuses(app)), (["MANUAL"], []))

    def test_a_person_approves_exactly_the_change_they_read(self):
        writer = CodeWorker(FIX)
        with self.app(self.route("one", writer), self.route("two", CodeWorker(ConnectionError()), model="judge",
                                                            free_models=frozenset({"judge"}))) as app:
            pid = self.start(app, review=True)
            app.run(pid)
            self.assertEqual(self.states(app), ["RETRY_WAIT"])
            revision, changes = app.waiting_change(1)
            self.assertIn("+    return n * 2", changes)
            with self.assertRaisesRegex(ValueError, "different one now"):
                app.approve(1, self.git("rev-parse", "HEAD"))
            with self.assertRaisesRegex(ValueError, "already has a change"):
                app.hand_over(1)
            app.approve(1, revision)
            with self.assertRaisesRegex(ValueError, "No change"):
                app.approve(1, revision)
            app.run(pid)
            self.assertEqual((self.states(app), self.head(app, pid)), (["COMMITTED"], FIXED))
            evidence = json.loads(app.db.execute("SELECT evidence FROM checkpoints").fetchone()[0])
        self.assertEqual((evidence["author"], evidence["reviewer"]), ("one/local/echo", "manual/you/person"))

    def test_approval_after_unreadable_reviews_but_not_after_a_rejection(self):
        for reviews, waiting in (([b"?"] * 3, True), ([REJECT] * 3, False)):
            with self.subTest(waiting=waiting), self.app(
                    self.route("one", CodeWorker(FIX, FIX, FIX)),
                    self.route("two", CodeWorker(*reviews), model="judge", free_models=frozenset({"judge"}))) as app:
                pid = self.start(app, review=True)
                app.run(pid)
                tid = app.db.execute("SELECT max(id) FROM tasks").fetchone()[0]
                self.assertEqual(self.states(app)[-1], "NEEDS_REVIEW")
                if not waiting:
                    with self.assertRaisesRegex(ValueError, "No change"):
                        app.waiting_change(tid)
                    continue
                app.approve(tid, app.waiting_change(tid)[0])
                app.run(pid)
                self.assertEqual(self.states(app)[-1], "COMMITTED")


class PageTests(DashboardCase):
    def test_a_whole_project_without_any_ai_service(self):
        Path(self.repo, "calc.py").write_text("def double(n):\n    return n\n")
        self.git("add", "-A")
        self.git("-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "calc")
        with controller(self.repo) as app:
            app.plan("goal", ["fix double", "later"], policy="zero-cost", coding=Coding(["true"], review=True))
        self.start()
        task = "/api/folders/0/tasks/1"
        self.assertIn("def double", self.ask("POST", task + "/handover", {})["prompt"])
        self.assertEqual(self.ask("GET", "/api/folders/0/projects")["projects"][0]["stuck"], 1)
        self.assertEqual(self.ask("POST", task + "/giveback", {}), {})
        self.ask("POST", task + "/handover", {})
        self.assertIn("JSON", self.ask("POST", task + "/answer", {"model": "Chat", "answer": "x" * 200_000})["problem"])
        self.assertEqual(self.ask("POST", task + "/answer", {"model": "Chat", "answer": json.dumps(FIX)}), {})
        found = self.until(lambda: (now := self.project()["tasks"][0])["state"] == "BLOCKED" and now)
        self.assertTrue(found["review_waiting"] and found["change_checked"])
        change = self.ask("GET", task + "/change")
        self.assertIn("+    return n * 2", change["changes"])
        self.ask("POST", task + "/approve", {"revision": change["revision"]})
        project = self.until(lambda: not (now := self.project())["running"] and [t["state"] for t in now["tasks"]] == ["COMMITTED", "BLOCKED"] and now)
        self.assertIsNone(project["error"])

    def test_a_paused_project_stays_paused(self):
        with controller(self.repo) as app:
            app.plan("goal", ["new file"], policy="zero-cost", coding=Coding(["true"]))
            app.pause(1, True)
        self.start()
        self.ask("POST", "/api/folders/0/tasks/1/handover", {})
        self.ask("POST", "/api/folders/0/tasks/1/answer", {"model": "Chat", "answer": json.dumps(answer(("a", "", "x")))})
        project = self.project()
        self.assertEqual((project["paused"], project["running"], project["tasks"][0]["state"]), (1, False, "QUEUED"))


if __name__ == "__main__":
    unittest.main()
