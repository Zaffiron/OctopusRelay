"""Quota admission and dispatch accounting. Mutations run under the controller transaction."""

import math
import random
import time
from dataclasses import dataclass

from .providers import Route, RouteSafetyError, policy_rejection
from .store import event


@dataclass(frozen=True)
class Admission:
    route: Route
    usage: dict[str, int]
    at: float


class Router:
    def __init__(self, db, routes, *, clock=time.time, jitter=random.uniform):
        self.db = db
        self.clock = clock
        self.jitter = jitter
        routes = tuple(routes)
        # Account-wide quotas cannot be inferred from independent model limits.
        if len({r.provider for r in routes}) != len(routes):
            raise ValueError("Configure at most one route per provider")
        if any(not value or "/" in value
               for route in routes for value in (route.provider, route.account)):
            raise ValueError("Provider and account identifiers must be nonempty and contain no slash")
        if any(not route.model for route in routes):
            raise ValueError("Routes require an explicit model")
        self.routes = sorted(routes, key=lambda route: (-route.priority, route.key))

    def select(self, task, request, excluded):
        now = self.clock()
        # A reservation left by any project belongs to an interrupted request.
        # Under the repository lease there can be no other dispatch in progress.
        self.db.execute(
            """UPDATE quota_charges SET used=reserved, reserved=0, settled_at=?
               WHERE settled_at IS NULL""", (now,)
        )
        deadlines = []
        for route in self.routes:
            reason = policy_rejection(route, request, now)
            deadline = None
            if reason is None:
                state = self.db.execute("SELECT * FROM provider_state WHERE route=?", (route.key,)).fetchone()
                if state and state["disabled_reason"]:
                    reason = state["disabled_reason"]
                elif state and state["cooldown_until"] and state["cooldown_until"] > now:
                    deadline = state["cooldown_until"]
                    reason = "cooldown"
                elif route.key in excluded:
                    reason = "attempted_this_run"
                else:
                    reason, deadline, usage = self.check_quota(route, request, now)
                    if reason is None:
                        return Admission(route, usage, now), None
            if deadline is not None:
                deadlines.append(deadline)
            event(self.db, task["project"], "ROUTE_SKIPPED", task=task["id"],
                  route=route.key, reason=reason, retry_at=deadline)
        return None, min(deadlines, default=None)

    def check_quota(self, route, request, now):
        if "requests" not in route.quotas or any(
            type(q.limit) is not int or q.limit < 0
            or type(q.window_seconds) is not int or q.window_seconds <= 0
            for q in route.quotas.values()
        ):
            return "quota_unknown", None, {}
        estimates = {"requests": 1, **route.adapter.estimate_usage(request)}
        usage = {dimension: estimates.get(dimension) for dimension in route.quotas}
        if any(type(amount) is not int or amount < (1 if dimension == "requests" else 0)
               for dimension, amount in usage.items()):
            return "usage_unknown", None, {}
        deadlines = []
        for dimension, quota in route.quotas.items():
            if usage[dimension] > quota.limit:
                return "request_exceeds_quota", None, {}
            charges = self.db.execute(
                """SELECT settled_at, used FROM quota_charges
                   WHERE route=? AND dimension=? AND settled_at>?
                   ORDER BY settled_at, attempt""",
                (route.key, dimension, now - quota.window_seconds),
            ).fetchall()
            excess = usage[dimension] + sum(row["used"] for row in charges) - quota.limit
            if excess <= 0:
                continue
            for row in charges:
                excess -= row["used"]
                if excess <= 0:
                    deadlines.append(row["settled_at"] + quota.window_seconds)
                    break
        if deadlines:
            return "quota_exhausted", max(deadlines), {}
        return None, None, usage

    def reserve(self, attempt, admission):
        self.db.executemany(
            """INSERT INTO quota_charges(attempt,route,dimension,reserved_at,reserved)
               VALUES(?,?,?,?,?)""",
            ((attempt, admission.route.key, dimension, admission.at, amount)
             for dimension, amount in admission.usage.items()),
        )

    def settle(self, attempt, actual=None):
        now = self.clock()
        for row in self.db.execute(
            "SELECT dimension,reserved FROM quota_charges WHERE attempt=? AND settled_at IS NULL",
            (attempt,),
        ).fetchall():
            used = actual.get(row["dimension"]) if actual is not None else None
            minimum = 1 if row["dimension"] == "requests" else 0
            if type(used) is not int or used < minimum:
                used = row["reserved"]
            self.db.execute(
                """UPDATE quota_charges SET used=?, reserved=0, settled_at=?
                   WHERE attempt=? AND dimension=?""",
                (used, now, attempt, row["dimension"]),
            )

    def success(self, route):
        self.db.execute("DELETE FROM provider_state WHERE route=?", (route.key,))

    def failure(self, attempt, route, error):
        self.settle(attempt)
        if error.draft:
            self.db.execute("INSERT INTO provider_drafts VALUES(?,?)", (attempt, error.draft[:65536]))
        disabled = None
        cooldown = None
        failures = 0
        if isinstance(error, RouteSafetyError):
            reason = disabled = "route_safety_violation"
        elif error.status == 402:
            reason = disabled = "billing_required"
        elif error.status == 429:
            reason = "rate_limited"
            delay = error.retry_after
            if type(delay) in (int, float) and math.isfinite(delay) and delay >= 0:
                cooldown = self.clock() + max(delay, 1)
            else:
                disabled = "rate_limit_reset_unknown"
        elif error.status in (401, 403):
            reason = disabled = "access_denied"
        elif error.status is None or 500 <= error.status < 600:
            reason = "transient_failure"
            state = self.db.execute(
                "SELECT transient_failures FROM provider_state WHERE route=?", (route.key,)
            ).fetchone()
            failures = min(8, (state["transient_failures"] if state else 0) + 1)
            cooldown = self.clock() + 2 ** (failures - 1) + self.jitter(0, 1)
        else:
            return "request_rejected"
        self.db.execute(
            """INSERT INTO provider_state VALUES(?,?,?,?)
               ON CONFLICT(route) DO UPDATE SET disabled_reason=excluded.disabled_reason,
               cooldown_until=excluded.cooldown_until, transient_failures=excluded.transient_failures""",
            (route.key, disabled, cooldown, failures),
        )
        return reason
