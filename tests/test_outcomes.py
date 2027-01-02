import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from relaymind import outcomes
from relaymind.controller import controller
from relaymind.dashboard import Dashboard
from relaymind.repository import Repository
from relaymind.store import (MIGRATION_2, MIGRATION_3, MIGRATION_4, MIGRATION_5, MIGRATION_6, MIGRATION_7, MIGRATION_8,
                             SCHEMA, VERSION, connect)
from tests.test_coding import RepositoryCase
from tests.test_routing import ScriptedAdapter


class OutcomeTests(RepositoryCase):
    def setUp(self):
        super().setUp()
        self._projects = 0

    def project(self, app, *, coding=True, policy="zero-cost"):
        self._projects += 1
        return app.db.execute(
            "INSERT INTO projects(goal,base,ref,policy,coding) VALUES('goal','base',?,?,?)",
            (f"refs/relaymind/test-{self._projects}", policy,
             json.dumps({"check": ["true"]}) if coding else None)).lastrowid

    def task(self, app, pid, kind="work"):
        return app.db.execute("INSERT INTO tasks(project,objective,acceptance,kind) VALUES(?,?,?,?)",
                              (pid, "task", "", kind)).lastrowid

    def attempt(self, app, tid, provider, status, *, kind=None, check=None):
        fence = app.db.execute("SELECT coalesce(max(fence), 0) + 1 FROM attempts WHERE task=?", (tid,)).fetchone()[0]
        aid = app.db.execute("INSERT INTO attempts(task,fence,provider,kind,status) VALUES(?,?,?,?,?)",
                             (tid, fence, provider, kind, status)).lastrowid
        if check is not None:
            app.db.execute("INSERT INTO checks(attempt,status,output) VALUES(?,?,?)", (aid, check, b""))
        return aid

    def test_counts_keep_failure_reasons_and_wait_for_enough_samples(self):
        with self.app() as app:
            pid = self.project(app)
            tid = self.task(app, pid)
            for _ in range(19):
                self.attempt(app, tid, "one/local/echo", "COMMITTED", kind="code")
            result = outcomes.summary(app)
            code = result["routes"]["one/local/echo"]["code"]
            self.assertEqual((code["decided"], code["successes"], code["failures"], code["enough"]),
                             (19, 19, 0, False))
            self.assertIsNone(code["failures_by_reason"].get("timeout"))

            self.attempt(app, tid, "one/local/echo", "CHECK_FAILED", kind="code", check="timeout")
            result = outcomes.summary(app)
            code = result["routes"]["one/local/echo"]["code"]
        self.assertEqual((code["decided"], code["successes"], code["failures"], code["enough"]),
                         (20, 19, 1, True))
        self.assertEqual(code["failures_by_reason"], {"timeout": 1})
        self.assertAlmostEqual(code["success_rate"], 0.95, places=4)
        self.assertLess(code["low"], code["success_rate"])
        self.assertGreater(code["high"], code["success_rate"])
        low, high = outcomes.wilson(19, 20)
        self.assertEqual((code["low"], code["high"]), (round(low, 4), round(high, 4)))
        self.assertEqual(result["min_samples"], 20)
        self.assertEqual(result["confidence"], 95.0)

    def test_unavailable_service_is_kept_but_is_not_a_wrong_answer(self):
        with self.app() as app:
            pid = self.project(app)
            tid = self.task(app, pid)
            self.attempt(app, tid, "one/local/echo", "COMMITTED", kind="code")
            self.attempt(app, tid, "one/local/echo", "RATE_LIMITED", kind="code")
            self.attempt(app, tid, "one/local/echo", "TRANSIENT_FAILURE", kind="code")
            self.attempt(app, tid, "one/local/echo", "INTERRUPTED", kind="code")
            stat = outcomes.summary(app)["routes"]["one/local/echo"]["code"]
        self.assertEqual((stat["decided"], stat["successes"], stat["failures"], stat["not_answered"]),
                         (1, 1, 0, 3))
        self.assertEqual(stat["failures_by_reason"], {})
        self.assertEqual(stat["not_answered_by_reason"],
                         {"rate_limited": 1, "transient_failure": 1, "interrupted": 1})
        self.assertEqual(stat["attempts"], 4)
        self.assertFalse(stat["enough"])

    def test_skills_legacy_rows_and_ignored_records(self):
        with self.app() as app:
            coding = self.project(app)
            work = self.task(app, coding)
            self.attempt(app, work, "one/local/echo", "INVALID_CHANGE", kind="code", check="find_not_found")
            self.attempt(app, work, "one/local/echo", "REVIEWED", kind="review")
            self.attempt(app, work, "one/local/echo", "INVALID_REVIEW", kind="review")
            self.attempt(app, work, "one/local/echo", "CHECKED", kind="code")  # Still waiting for review.
            self.attempt(app, work, "one/local/echo", "CONFLICT", kind="code")  # Not the worker's fault.
            # Rows made before attempts.kind existed use their task kind or final status.
            self.attempt(app, work, "one/local/echo", "CHECK_FAILED")
            plan = self.task(app, coding, "plan")
            self.attempt(app, plan, "one/local/echo", "INVALID_PROPOSAL")
            goal = self.task(app, coding, "goal")
            self.attempt(app, goal, "one/local/echo", "JUDGED")
            # Other providers and kinds of projects are excluded from real-task statistics.
            self.attempt(app, work, "manual/chat/mine", "INVALID_CHANGE", kind="code")
            self.attempt(app, work, "mock", "COMMITTED", kind="code")
            benchmark = self.project(app, policy="benchmark")
            exercise = self.task(app, benchmark, "exercise")
            self.attempt(app, exercise, "one/local/echo", "UNSOLVED", kind="code")
            self.attempt(app, work, "one/local/echo", "FUTURE_FAILURE", kind="code")
            result = outcomes.summary(app)
        skills = result["routes"]["one/local/echo"]
        self.assertEqual(set(skills), {"code", "review", "plan", "goal"})
        self.assertEqual(skills["code"]["successes"], 0)
        self.assertEqual(skills["code"]["failures"], 3)
        self.assertEqual(skills["code"]["failures_by_reason"],
                         {"find_not_found": 1, "check_failed": 1, "future_failure": 1})
        self.assertEqual((skills["review"]["successes"], skills["review"]["failures"],
                          skills["review"]["failures_by_reason"]), (1, 1, {"invalid_review": 1}))
        self.assertEqual((skills["plan"]["successes"], skills["plan"]["failures"]), (0, 1))
        self.assertEqual((skills["goal"]["successes"], skills["goal"]["failures"]), (1, 0))
        self.assertNotIn("manual/chat/mine", result["routes"])
        self.assertNotIn("mock", result["routes"])

    def test_wilson_interval_bounds(self):
        self.assertIsNone(outcomes.wilson(0, 0))
        self.assertEqual(outcomes.wilson(0, 10)[0], 0.0)
        self.assertGreater(outcomes.wilson(0, 10)[1], 0.0)
        self.assertAlmostEqual(outcomes.wilson(10, 10)[1], 1.0)
        low, high = outcomes.wilson(5, 10)
        self.assertLess(low, 0.5)
        self.assertGreater(high, 0.5)

    def test_controller_records_the_request_kind(self):
        route = self.route("one", ScriptedAdapter())
        with self.app(route) as app:
            pid = app.plan("demo", ["first"], policy="zero-cost")
            app.run(pid)
            row = app.db.execute("SELECT provider,kind,status FROM attempts").fetchone()
            stat = outcomes.summary(app)["routes"]["one/local/echo"]["work"]
        self.assertEqual(tuple(row), ("one/local/echo", "work", "COMMITTED"))
        self.assertEqual((stat["successes"], stat["decided"], stat["enough"]), (1, 1, False))

    def test_dashboard_pools_outcomes_from_all_folders_to_reach_the_sample_size(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        other = Path(temporary.name) / "other"
        Repository.init(str(other))
        with self.app() as app:
            pid = self.project(app)
            tid = self.task(app, pid)
            for _ in range(19):
                self.attempt(app, tid, "one/local/echo", "COMMITTED", kind="code")
        with controller(other, lease=False) as app:
            self._projects = 0
            pid = self.project(app)
            tid = self.task(app, pid)
            self.attempt(app, tid, "one/local/echo", "CHECK_FAILED", kind="code", check="timeout")
        server = Dashboard([Path(self.repo), other], lambda: ())
        self.addCleanup(server.server_close)
        data = server._in_folder("GET", 0, "providers", {})
        code = data["outcomes"]["routes"]["one/local/echo"]["code"]
        self.assertEqual((code["decided"], code["successes"], code["failures"], code["enough"]),
                         (20, 19, 1, True))
        self.assertEqual(code["failures_by_reason"], {"timeout": 1})
        self.assertEqual(data["outcomes"]["routes"]["one/local/echo"]["code"]["attempts"], 20)

    def test_combine_pools_raw_counts_and_recomputes_the_interval(self):
        one = {"min_samples": 20, "confidence": 95.0, "routes": {"r/local/echo": {"code": {
            "attempts": 10, "decided": 10, "successes": 8, "failures": 2, "not_answered": 1,
            "failures_by_reason": {"check_failed": 2}, "not_answered_by_reason": {"rate_limited": 1}}}}}
        two = {"min_samples": 20, "confidence": 95.0, "routes": {"r/local/echo": {"code": {
            "attempts": 10, "decided": 10, "successes": 6, "failures": 4, "not_answered": 2,
            "failures_by_reason": {"check_failed": 3, "timeout": 1},
            "not_answered_by_reason": {"transient_failure": 2}}}}}
        pooled = outcomes.combine([one, two])["routes"]["r/local/echo"]["code"]
        self.assertEqual((pooled["attempts"], pooled["decided"], pooled["successes"], pooled["failures"],
                          pooled["not_answered"], pooled["enough"]), (20, 20, 14, 6, 3, True))
        self.assertEqual(pooled["failures_by_reason"], {"check_failed": 5, "timeout": 1})
        self.assertEqual(pooled["not_answered_by_reason"], {"rate_limited": 1, "transient_failure": 2})
        low, high = outcomes.wilson(14, 20)
        self.assertEqual((pooled["low"], pooled["high"]), (round(low, 4), round(high, 4)))
        self.assertEqual(outcomes.combine([]), {"min_samples": 20, "confidence": 95.0, "routes": {}})

    def test_suggests_a_priority_raise_with_the_statistics_behind_it(self):
        with self.app() as app:
            pid = self.project(app)
            tid = self.task(app, pid)
            for _ in range(20):
                self.attempt(app, tid, "a/local/echo", "COMMITTED", kind="code")
            for number in range(20):
                self.attempt(app, tid, "b/local/echo", "COMMITTED" if number < 5 else "CHECK_FAILED",
                             kind="code", check="failed" if number % 2 else "timeout" if number >= 5 else None)
            summary = outcomes.summary(app)
        result = outcomes.suggestions(summary, {"a/local/echo": 10, "b/local/echo": 20})
        self.assertEqual(len(result), 1)
        found = result[0]
        self.assertEqual((found["route"], found["against"], found["from"], found["to"], found["against_priority"]),
                         ("a/local/echo", "b/local/echo", 10, 21, 20))
        evidence = found["evidence"][0]
        self.assertEqual(evidence["skill"], "code")
        self.assertEqual((evidence["better"]["successes"], evidence["better"]["decided"],
                          evidence["better"]["success_rate"], evidence["better"]["enough"]),
                         (20, 20, 1.0, True))
        self.assertEqual((evidence["worse"]["successes"], evidence["worse"]["decided"],
                          evidence["worse"]["failures_by_reason"]),
                         (5, 20, {"check_failed": 8, "timeout": 7}))
        self.assertEqual(evidence["better"]["not_answered_by_reason"], {})
        self.assertLess(evidence["worse"]["high"], evidence["better"]["low"])

    def test_no_suggestion_when_samples_are_small_overlapping_or_already_ordered(self):
        with self.app() as app:
            pid = self.project(app)
            tid = self.task(app, pid)
            for _ in range(10):
                self.attempt(app, tid, "small-a/local/echo", "COMMITTED", kind="code")
                self.attempt(app, tid, "small-b/local/echo", "CHECK_FAILED", kind="code", check="failed")
            for _ in range(20):
                self.attempt(app, tid, "over-a/local/echo", "COMMITTED", kind="code")
                self.attempt(app, tid, "over-b/local/echo", "COMMITTED" if _ < 15 else "CHECK_FAILED",
                             kind="code", check="failed")
                self.attempt(app, tid, "clear-a/local/echo", "COMMITTED", kind="code")
                self.attempt(app, tid, "clear-b/local/echo", "COMMITTED" if _ < 5 else "CHECK_FAILED",
                             kind="code", check="failed")
            summary = outcomes.summary(app)
        self.assertEqual(outcomes.suggestions(summary, {"small-a/local/echo": 10, "small-b/local/echo": 20}), [])
        self.assertEqual(outcomes.suggestions(summary, {"over-a/local/echo": 10, "over-b/local/echo": 20}), [])
        # Clear difference, but a is already first.
        self.assertEqual(outcomes.suggestions(summary, {"clear-a/local/echo": 20, "clear-b/local/echo": 20}), [])
        self.assertEqual(outcomes.suggestions(summary, {"clear-a/local/echo": 30, "clear-b/local/echo": 20}), [])
        self.assertEqual([(x["route"], x["to"]) for x in outcomes.suggestions(
            summary, {"clear-a/local/echo": 10, "clear-b/local/echo": 20})], [("clear-a/local/echo", 21)])

    def test_conflicting_skills_do_not_produce_a_priority_suggestion(self):
        with self.app() as app:
            pid = self.project(app)
            tid = self.task(app, pid)
            for _ in range(20):
                self.attempt(app, tid, "a/local/echo", "COMMITTED", kind="code")
                self.attempt(app, tid, "a/local/echo", "INVALID_REVIEW", kind="review")
                self.attempt(app, tid, "b/local/echo", "CHECK_FAILED", kind="code", check="failed")
                self.attempt(app, tid, "b/local/echo", "REVIEWED", kind="review")
            summary = outcomes.summary(app)
        self.assertEqual(outcomes.suggestions(summary, {"a/local/echo": 10, "b/local/echo": 20}), [])

    def test_equal_priority_tie_uses_alphabetical_order_for_suggestions(self):
        with self.app() as app:
            pid = self.project(app)
            tid = self.task(app, pid)
            for _ in range(20):
                self.attempt(app, tid, "a/local/echo", "COMMITTED", kind="code")
                self.attempt(app, tid, "b/local/echo", "CHECK_FAILED", kind="code", check="failed")
                self.attempt(app, tid, "z/local/echo", "COMMITTED", kind="code")
                self.attempt(app, tid, "y/local/echo", "CHECK_FAILED", kind="code", check="failed")
            summary = outcomes.summary(app)
        self.assertEqual(outcomes.suggestions(summary, {"a/local/echo": 10, "b/local/echo": 10}), [])
        self.assertEqual(outcomes.suggestions(summary, {"b/local/echo": 20, "a/local/echo": 20}), [])
        found = outcomes.suggestions(summary, {"z/local/echo": 10, "y/local/echo": 10})
        self.assertEqual([(x["route"], x["against"], x["to"]) for x in found],
                         [("z/local/echo", "y/local/echo", 11)])

    def test_version_8_database_is_upgraded_with_attempt_kinds(self):
        path = Path(self.repo, "old.db")
        db = sqlite3.connect(path)
        db.executescript(SCHEMA + MIGRATION_2 + MIGRATION_3 + MIGRATION_4 + MIGRATION_5 + MIGRATION_6 + MIGRATION_7
                         + MIGRATION_8 + "INSERT INTO projects(goal,base,ref) VALUES('old','x','y');")
        db.close()
        db = connect(path)
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], VERSION)
        columns = {row[1] for row in db.execute("PRAGMA table_info(attempts)")}
        self.assertIn("kind", columns)
        db.close()


if __name__ == "__main__":
    unittest.main()
