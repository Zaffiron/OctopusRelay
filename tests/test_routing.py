import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from relaymind.runner import run_project

from relaymind.controller import controller
from relaymind.providers import PolicyEvidence, ProviderError, Quota, Result, Route, RouteSafetyError
from relaymind.repository import Repository
from relaymind.store import SCHEMA


class ScriptedAdapter:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def estimate_usage(self, request):
        return {"tokens": 5}

    def invoke(self, model, request):
        self.calls.append((model, request.objective))
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            if callable(outcome):
                outcome()
        return Result((request.objective + "\n").encode(), {"tokens": 2})


class RoutingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = tmp.name
        self.git("init", "-q")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.org",
                 "commit", "--allow-empty", "-qm", "base")
        self.now = 100.0

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def route(self, provider, adapter, **changes):
        route = Route(
            provider=provider, account="local", model="echo", adapter=adapter,
            quotas={"requests": Quota(10, 60), "tokens": Quota(50, 60)},
            review=PolicyEvidence("policy-review", 500, no_sale=True, automation_allowed=True,
                                  no_training=True, retention_days=0, subprocessors="none",
                                  region="local", deletion="automatic", approved_classification="private"),
            free_models=frozenset({"echo"}), pricing_reference="price-review", free_until=500,
            paid_fallback=False, enabled=True,
        )
        return replace(route, **changes)

    def app(self, *routes):
        return controller(self.repo, routes=routes, clock=lambda: self.now, jitter=lambda *_: 0)

    def tasks(self, app, project):
        return app.db.execute("SELECT * FROM tasks WHERE project=? ORDER BY id", (project,)).fetchall()

    def test_429_preserves_draft_and_fails_over_without_repeating_accepted_batch(self):
        primary = ScriptedAdapter(None, ProviderError(429, retry_after=30, draft=b"untrusted partial"))
        backup = ScriptedAdapter()
        a = self.route("primary", primary, priority=10)
        b = self.route("backup", backup)
        with self.app(a, b) as app:
            pid = app.plan("demo", ["first", "second", "third"], policy="zero-cost")
            app.run(pid, single_step=True)
            ref = app.project(pid)["ref"]
            first = self.git("rev-parse", ref)
        with self.app(a, b) as app:
            app.run(pid)
            app.run(pid)
            self.assertEqual([t["state"] for t in self.tasks(app, pid)], ["COMMITTED"] * 3)
            self.assertEqual(self.git("rev-list", "--count", f"{first}..{ref}"), "2")
            self.assertEqual(self.git("show", f"{ref}:relaymind-output/task-2.txt"), "second")
            self.assertEqual(app.db.execute("SELECT body FROM provider_drafts").fetchone()[0],
                             b"untrusted partial")
            self.assertEqual(app.db.execute("SELECT cooldown_until FROM provider_state").fetchone()[0], 130)
            events = app.db.execute("SELECT payload FROM events WHERE project=?", (pid,))
            self.assertFalse(any("untrusted partial" in row[0] for row in events))
        self.assertEqual(primary.calls, [("echo", "first"), ("echo", "second")])
        self.assertEqual(backup.calls, [("echo", "second"), ("echo", "third")])

    def test_network_backoff_and_auth_failure_survive_restart(self):
        primary = ScriptedAdapter(TimeoutError(), ProviderError(503))
        backup = ScriptedAdapter(ProviderError(401))
        a = self.route("primary", primary, priority=10)
        b = self.route("backup", backup)
        with self.app(a, b) as app:
            pid = app.plan("demo", [], policy="zero-cost")
            app.run(pid)
            task = self.tasks(app, pid)[0]
            self.assertEqual((task["state"], task["retry_at"]), ("RETRY_WAIT", 101))
        with self.app(a, b) as app:
            app.run(pid)
            self.assertEqual(len(primary.calls), 1)
            self.now = 101
            app.run(pid)
            task = self.tasks(app, pid)[0]
            self.assertEqual((task["state"], task["retry_at"]), ("RETRY_WAIT", 103))
            self.now = 103
            app.run(pid)
            self.assertEqual(self.tasks(app, pid)[0]["state"], "COMMITTED")
            self.assertEqual(app.db.execute(
                "SELECT disabled_reason FROM provider_state WHERE route=?", (b.key,)
            ).fetchone()[0], "access_denied")
        self.assertEqual(len(primary.calls), 3)
        self.assertEqual(len(backup.calls), 1)

    def test_route_safety_failure_keeps_the_safe_reason_in_its_event(self):
        route = self.route("provider", ScriptedAdapter(RouteSafetyError(reason="model_label_mismatch")))
        with self.app(route) as app:
            pid = app.plan("demo", [], policy="zero-cost")
            app.run(pid)
            payload = json.loads(app.db.execute(
                "SELECT payload FROM events WHERE type='QUEUED' AND payload LIKE '%provider%' "
                "ORDER BY seq DESC LIMIT 1").fetchone()[0])
            self.assertEqual((payload["reason"], payload["detail"]),
                             ("route_safety_violation", "model_label_mismatch"))
            self.assertEqual(app.db.execute(
                "SELECT disabled_reason FROM provider_state WHERE route=?", (route.key,)).fetchone()[0],
                "route_safety_violation")

    def test_overload_retry_after_sets_the_wait(self):
        adapter = ScriptedAdapter(ProviderError(529, retry_after=30))
        route = self.route("provider", adapter)
        with self.app(route) as app:
            pid = app.plan("demo", [], policy="zero-cost")
            app.run(pid)
            task = self.tasks(app, pid)[0]
            self.assertEqual((task["state"], task["retry_at"]), ("RETRY_WAIT", 130))
            self.assertEqual(app.db.execute("SELECT cooldown_until FROM provider_state").fetchone()[0], 130)

    def test_large_5xx_retry_after_is_bounded(self):
        adapter = ScriptedAdapter(ProviderError(503, retry_after=10 ** 6))
        route = self.route("provider", adapter)
        with self.app(route) as app:
            pid = app.plan("demo", [], policy="zero-cost")
            app.run(pid)
            task = self.tasks(app, pid)[0]
            self.assertEqual((task["state"], task["retry_at"]), ("RETRY_WAIT", 400))

    def test_all_routes_exhausted_waits_for_enough_quota(self):
        adapter = ScriptedAdapter()
        route = self.route("provider", adapter, quotas={
            "requests": Quota(1, 20), "tokens": Quota(5, 40),
        })
        with self.app(route) as app:
            pid = app.plan("demo", ["one", "two"], policy="zero-cost")
            app.run(pid)
            second = self.tasks(app, pid)[1]
            self.assertEqual((second["state"], second["retry_at"]), ("RETRY_WAIT", 140))
            charges = app.db.execute("SELECT dimension, reserved, used FROM quota_charges ORDER BY dimension")
            self.assertEqual([tuple(row) for row in charges], [("requests", 0, 1), ("tokens", 0, 2)])
        with self.app(route) as app:
            self.now = 120
            app.run(pid)
            self.assertEqual(len(adapter.calls), 1)
            self.now = 140
            app.run(pid)
            self.assertEqual(self.tasks(app, pid)[1]["state"], "COMMITTED")

    def test_policy_rejects_before_adapter_estimation_or_invocation(self):
        class UntouchableAdapter:
            def estimate_usage(self, request):
                raise AssertionError("Policy must run first")

            def invoke(self, model, request):
                raise AssertionError("Policy must run first")

        approved = self.route("provider", UntouchableAdapter())
        may_sell = replace(approved, review=replace(approved.review, no_sale=False, approved_classification="open"))
        cases = [
            (replace(approved, free_models=frozenset({"another-model"})), "private", "demo",
             "free_route_unverified"),
            (replace(approved, paid_fallback=True), "public", "demo", "free_route_unverified"),
            (replace(approved, free_until=100), "public", "demo", "free_route_unverified"),
            (replace(approved, review=None), "private", "demo", "privacy_unverified"),
            (replace(approved, review=replace(approved.review, valid_until=100)), "public", "demo",
             "privacy_unverified"),
            (replace(approved, review=replace(approved.review, no_training=False)), "private", "demo",
             "private_data_terms_unverified"),
            (approved, "confidential", "demo", "classification_not_approved"),
            (may_sell, "public", "demo", "classification_not_approved"),
            (may_sell, "private", "demo", "classification_not_approved"),
            (replace(approved, review=replace(may_sell.review, approved_classification="public")), "open", "demo", "privacy_unverified"),
            (may_sell, "open", "api_key=example", "secret_or_unclassified"),
            (approved, "secret", "demo", "secret_or_unclassified"),
            (approved, "public", "api_key=example", "secret_or_unclassified"),
            (replace(approved, quotas={}), "public", "demo", "quota_unknown"),
        ]
        for route, privacy, objective, reason in cases:
            with self.subTest(reason=reason), self.app(route) as app:
                pid = app.plan(objective, [], policy="zero-cost", privacy=privacy)
                app.run(pid)
                self.assertEqual(self.tasks(app, pid)[0]["state"], "BLOCKED")
                self.assertEqual(app.db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)
                payload = app.db.execute(
                    "SELECT payload FROM events WHERE project=? AND type='ROUTE_SKIPPED'", (pid,)
                ).fetchone()[0]
                self.assertEqual(json.loads(payload)["reason"], reason)
                self.assertNotIn("api_key=example", payload)

    def test_an_open_project_uses_services_with_and_without_the_promise_not_to_sell(self):
        for changes in ({"no_sale": False, "approved_classification": "open"}, {"approved_classification": "public", "no_training": False}):
            route = self.route("provider", ScriptedAdapter())
            route = replace(route, review=replace(route.review, **changes))
            with self.subTest(**changes), self.app(route) as app:
                pid = app.plan("demo", [], policy="zero-cost", privacy="open")
                app.run(pid)
                self.assertEqual(self.tasks(app, pid)[0]["state"], "COMMITTED")

    def test_distinct_models_and_accounts_per_provider(self):
        one = self.route("provider", ScriptedAdapter())
        other = replace(one, model="other", free_models=frozenset({"other"}))
        with self.app(one, other):
            pass
        with self.app(one, replace(one, account="second")):
            pass
        with self.assertRaises(ValueError), self.app(one, one):
            pass

    def test_multiple_quota_windows_for_one_unit(self):
        adapter = ScriptedAdapter()
        route = self.route("provider", adapter, quotas={"requests": Quota(10, 100), "requests@60": Quota(1, 60)})
        with self.app(route) as app:
            pid = app.plan("demo", ["first", "second"], policy="zero-cost")
            app.run(pid)
            tasks = self.tasks(app, pid)
            self.assertEqual((tasks[0]["state"], tasks[1]["state"], tasks[1]["retry_at"]),
                             ("COMMITTED", "RETRY_WAIT", 160))
            usage = app.router.usage(route)
            self.assertEqual(set(usage), {"requests", "requests@60"})
            self.assertEqual(usage["requests@60"]["used"], 1)
            self.now = 160
            app.run(pid)
            self.assertEqual(self.tasks(app, pid)[1]["state"], "COMMITTED")
        self.assertEqual(len(adapter.calls), 2)

    def test_automation_permission_is_not_gated(self):
        route = self.route("provider", ScriptedAdapter())
        route = replace(route, review=replace(route.review, automation_allowed=False))
        with self.app(route) as app:
            pid = app.plan("demo", [], policy="zero-cost")
            app.run(pid)
            self.assertEqual(self.tasks(app, pid)[0]["state"], "COMMITTED")

    def test_repeated_429s_wait_longer_each_time(self):
        adapter = ScriptedAdapter(*[ProviderError(429, retry_after=2)] * 5)
        with self.app(self.route("provider", adapter)) as app:
            pid = app.plan("demo", [], policy="zero-cost")
            waits = []
            for _ in range(5):
                app.run(pid)
                waits.append(app.retry_at(pid) - self.now)
                self.now = app.retry_at(pid)
            self.assertEqual(waits, [2, 2, 4, 8, 16])
            app.run(pid)
            self.assertEqual(self.tasks(app, pid)[0]["state"], "COMMITTED")

    def test_429_without_reset_stays_parked(self):
        adapter = ScriptedAdapter(ProviderError(429))
        with self.app(self.route("provider", adapter)) as app:
            pid = app.plan("demo", [], policy="zero-cost")
            app.run(pid)
            self.now = 250
            app.run(pid)
            self.assertEqual(len(adapter.calls), 1)
            self.assertEqual(self.tasks(app, pid)[0]["state"], "BLOCKED")
            self.assertIsNone(self.tasks(app, pid)[0]["retry_at"])

    def test_interrupted_request_keeps_reservation_as_used(self):
        def stop():
            os.kill(os.getpid(), signal.SIGKILL)

        adapter = ScriptedAdapter(stop)
        route = self.route("provider", adapter, quotas={"requests": Quota(1, 20)})
        with self.app(route) as app:
            pid = app.plan("demo", [], policy="zero-cost")
            other = app.plan("another project", [], policy="zero-cost")
        child = os.fork()
        if child == 0:
            try:
                with self.app(route) as app:
                    app.run(pid)
            finally:
                os._exit(1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), -signal.SIGKILL)
        healthy = ScriptedAdapter()
        with self.app(replace(route, adapter=healthy)) as app:
            charge = app.db.execute("SELECT reserved,used FROM quota_charges").fetchone()
            self.assertEqual(tuple(charge), (1, 0))
            self.now = 150
            app.run(other)
            self.assertEqual(self.tasks(app, other)[0]["retry_at"], 170)
            app.run(pid)
            charge = app.db.execute("SELECT reserved,used FROM quota_charges").fetchone()
            self.assertEqual(tuple(charge), (0, 1))
            self.assertEqual(self.tasks(app, pid)[0]["state"], "RETRY_WAIT")
            self.assertEqual(healthy.calls, [])
            self.now = 170
            app.run(pid)
            self.assertEqual(self.tasks(app, pid)[0]["state"], "COMMITTED")
            self.assertEqual(app.db.execute(
                "SELECT count(*) FROM events WHERE type='COMMITTED'"
            ).fetchone()[0], 1)

    def test_old_database_stays_offline(self):
        state = Repository(self.repo).common / "relaymind"
        state.mkdir()
        db = sqlite3.connect(Path(state, "state.db"))
        with db:
            db.executescript(SCHEMA)
            base = self.git("rev-parse", "HEAD")
            db.execute("INSERT INTO projects(id, ref, goal, base) VALUES(1,'refs/relaymind/old','old',?)",
                       (base,))
            db.execute("INSERT INTO tasks(project,objective,acceptance) VALUES(1,'old','old\n')")
        db.close()
        adapter = ScriptedAdapter()
        with self.app(self.route("provider", adapter)) as app:
            self.assertEqual(app.project(1)["privacy"], "private")
            app.run(1)
            self.assertEqual(self.tasks(app, 1)[0]["state"], "COMMITTED")
            self.assertEqual(adapter.calls, [])

    def test_cli_simulation_requires_explicit_opt_in(self):
        def cli(*args):
            return json.loads(subprocess.check_output(
                [sys.executable, "-m", "relaymind", "--repo", self.repo, *args], text=True,
            ))

        cli("plan", "demo", "--routing", "zero-cost")
        self.assertEqual(cli("run", "1", "--wait-for-quota")["tasks"][0]["state"], "BLOCKED")
        result = cli("run", "1", "--simulate-providers")
        self.assertEqual([(t["kind"], t["state"]) for t in result["tasks"]],
                         [("plan", "ACCEPTED"), ("work", "COMMITTED")])
        self.assertEqual(result["plans"][0]["supervisor"], "sim-backup/local/echo")
        with self.app() as app:
            self.assertEqual([tuple(row) for row in app.db.execute(
                "SELECT provider,status FROM attempts ORDER BY id"
            )], [("sim-primary/local/echo", "RATE_LIMITED"), ("sim-backup/local/echo", "ACCEPTED"),
                ("sim-backup/local/echo", "COMMITTED")])

    def test_foreground_wakes_at_earliest_known_reset_and_fails_over(self):
        first = ScriptedAdapter(ProviderError(429, retry_after=30))
        second = ScriptedAdapter(ProviderError(429, retry_after=20))
        routes = (self.route("first", first, priority=10), self.route("second", second))
        with self.app(*routes) as app:
            pid = app.plan("demo", [], policy="zero-cost")

        def sleep(seconds):
            self.assertGreater(seconds, 0)
            self.assertLess(self.now, 120)
            self.assertEqual(len(first.calls), 1)
            self.assertEqual(len(second.calls), 1)
            self.now += seconds

        with patch("relaymind.runner.controller", side_effect=lambda directory, routes: self.app(*routes)), \
                patch("sys.stderr", new_callable=io.StringIO) as stderr:
            run_project(self.repo, pid, routes, wait_for_quota=True, clock=lambda: self.now, sleep=sleep)
        self.assertIn("120.000", stderr.getvalue())
        self.assertEqual(self.now, 120)
        self.assertEqual(len(first.calls), 1)
        self.assertEqual(len(second.calls), 2)
        with self.app(*routes) as app:
            self.assertEqual(self.tasks(app, pid)[0]["state"], "COMMITTED")

    def test_pause_while_waiting_then_resume_creates_one_checkpoint(self):
        adapter = ScriptedAdapter(ProviderError(429, retry_after=2))
        route = self.route("provider", adapter)
        with self.app(route) as app:
            pid = app.plan("demo", [], policy="zero-cost")
            ref = app.project(pid)["ref"]

        def pause_during_sleep(seconds):
            self.assertEqual(self.now, 100)
            # Acquiring the lease here verifies the foreground sleeper released it.
            with self.app(route) as app:
                app.pause(pid, True)
            self.now += seconds

        def sleep_after_restart(seconds):
            self.assertEqual(self.now, 101)
            self.assertEqual(len(adapter.calls), 1)
            self.now += seconds

        with patch("relaymind.runner.controller", side_effect=lambda directory, routes: self.app(*routes)), \
                patch("sys.stderr", new_callable=io.StringIO):
            run_project(self.repo, pid, (route,), wait_for_quota=True, clock=lambda: self.now,
                        sleep=pause_during_sleep)
            with self.app(route) as app:
                self.assertTrue(app.project(pid)["paused"])
                self.assertEqual(app.retry_at(pid), 102)
            run_project(self.repo, pid, (route,), resume=True, wait_for_quota=True,
                        clock=lambda: self.now, sleep=sleep_after_restart)
            run_project(self.repo, pid, (route,), wait_for_quota=True, clock=lambda: self.now,
                        sleep=self.fail)

        with self.app(route) as app:
            self.assertEqual(self.tasks(app, pid)[0]["state"], "COMMITTED")
            self.assertEqual(app.db.execute("SELECT count(*) FROM checkpoints").fetchone()[0], 1)
            self.assertEqual(app.db.execute(
                "SELECT count(*) FROM events WHERE type='COMMITTED'"
            ).fetchone()[0], 1)
        self.assertEqual(self.git("rev-list", "--count", "HEAD.." + ref), "1")
