"""Quota admission and dispatch accounting. Mutations run under the controller transaction."""

import math
import random
import time
from dataclasses import dataclass

from .providers import Request, Route, RouteSafetyError, policy_rejection
from .provider_registry import quota_base
from .store import event


@dataclass(frozen=True)
class Admission:
    route: Route
    request: Request
    usage: dict[str, int]
    at: float


# How long a task waits for a preferred route before one of the others may have it.
PATIENCE_SECONDS = 600
PATIENCE_FAILURES = 3
# A provider-named wait on a 5xx must not override bounded backoff indefinitely.
MAX_TRANSIENT_WAIT = 300


class Router:
    def __init__(self, db, routes, *, clock=time.time, jitter=random.uniform):
        self.db = db
        self.clock = clock
        self.jitter = jitter
        routes = tuple(routes)
        if len({r.key for r in routes}) != len(routes):
            raise ValueError("Configure each model of a provider once")
        if any(not value or "/" in value
               for route in routes for value in (route.provider, route.account)):
            raise ValueError("Provider and account identifiers must be nonempty and contain no slash")
        if any(not route.model for route in routes):
            raise ValueError("Routes require an explicit model")
        self.routes = sorted(routes, key=lambda route: (-route.priority, route.key))

    def clone(self, db):
        """The same routes for another database connection."""
        return Router(db, self.routes, clock=self.clock, jitter=self.jitter)

    def recover(self):
        """Charge the reservations of interrupted requests in full.

        Only for the start of a run: under the repository lease no request can be in progress then.
        """
        self.db.execute(
            """UPDATE quota_charges SET used=reserved, reserved=0, settled_at=?
               WHERE settled_at IS NULL""", (self.clock(),)
        )

    def select(self, task, request_for, excluded, barred=(), last=()):
        """Return (admission, retry time, whether to wait for a route that is answering another task).

        request_for(route) builds the request, because routes accept different amounts of context.
        excluded routes failed in this run and may be tried again later. barred ones never fit this request.
        last holds routes that get it only if no other can take it now or soon.
        """
        now = self.clock()
        deadlines, skipped, busy, soon = [], [], False, False
        for route in sorted(self.routes, key=lambda route: route.key in last):
            if route.key in last and (busy or soon):
                break
            request = request_for(route)
            reason = policy_rejection(route, request, now)
            if route.key in barred:
                reason = "wrote_the_change" if request.kind == "review" else reason or "not_asked_again"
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
                    if state:  # It was only overloaded or busy, and that break is over: a new run may ask it again.
                        deadline = now
                elif self.db.execute("SELECT 1 FROM quota_charges WHERE route=? AND settled_at IS NULL",
                                     (route.key,)).fetchone():
                    # One request at a time for each route. That also keeps the quota sums exact.
                    reason, busy = "answering_another_task", True
                else:
                    reason, deadline, usage = self.check_quota(route, request, now)
                    if reason is None:
                        self._log_skipped(task, skipped)
                        return Admission(route, request, usage, now), None, False
            if deadline is not None:
                deadlines.append(deadline)
                # A service that keeps refusing names a short time again and again. Do not wait for that.
                soon = soon or self._is_soon(state, deadline, now)
            skipped.append({"route": route.key, "reason": reason, "retry_at": deadline})
        if not busy:
            self._log_skipped(task, skipped)
        return None, min(deadlines, default=None), busy

    @staticmethod
    def _is_soon(state, deadline, now):
        return deadline <= now + PATIENCE_SECONDS and not (state and state["transient_failures"] >= PATIENCE_FAILURES)

    def reachable(self, route, request):
        """Whether a route may answer this request, now or soon enough to wait for it."""
        now = self.clock()
        state = self.db.execute("SELECT * FROM provider_state WHERE route=?", (route.key,)).fetchone()
        if policy_rejection(route, request, now) or state and state["disabled_reason"]:
            return False
        if state and state["cooldown_until"] and state["cooldown_until"] > now:
            return self._is_soon(state, state["cooldown_until"], now)
        reason, deadline, _ = self.check_quota(route, request, now)
        return reason is None or deadline is not None and self._is_soon(state, deadline, now)

    def _log_skipped(self, task, skipped):
        for details in skipped:
            event(self.db, task["project"], "ROUTE_SKIPPED", task=task["id"], **details)

    def check_quota(self, route, request, now):
        bases = {quota_base(name) for name in route.quotas}
        if "requests" not in bases or any(
            type(q.limit) is not int or q.limit < 0
            or type(q.window_seconds) is not int or q.window_seconds <= 0
            for q in route.quotas.values()
        ):
            return "quota_unknown", None, {}
        estimates = {"requests": 1, **route.adapter.estimate_usage(request)}
        usage = {base: estimates.get(base) for base in bases}
        if any(type(amount) is not int or amount < (1 if base == "requests" else 0)
               for base, amount in usage.items()):
            return "usage_unknown", None, {}
        deadlines = []
        for dimension, quota in route.quotas.items():
            amount = usage[quota_base(dimension)]
            if amount > quota.limit:
                return "request_exceeds_quota", None, {}
            charges = self.db.execute(
                """SELECT settled_at, used FROM quota_charges
                   WHERE route=? AND dimension=? AND settled_at>?
                   ORDER BY settled_at, attempt""",
                (route.key, dimension, now - quota.window_seconds),
            ).fetchall()
            excess = amount + sum(row["used"] for row in charges) - quota.limit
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

    def usage(self, route):
        """How much of each quota is taken, and when the first part of it becomes free again."""
        now = self.clock()
        report = {}
        for dimension, quota in route.quotas.items():
            row = self.db.execute(
                """SELECT coalesce(sum(used + reserved), 0) AS used, min(settled_at) AS oldest FROM quota_charges
                   WHERE route=? AND dimension=? AND (settled_at IS NULL OR settled_at>?)""",
                (route.key, dimension, now - quota.window_seconds)).fetchone()
            report[dimension] = {
                "limit": quota.limit, "window_seconds": quota.window_seconds, "used": row["used"],
                "frees_at": row["oldest"] + quota.window_seconds if row["oldest"] else None}
        return report

    def reserve(self, attempt, admission):
        self.db.executemany(
            """INSERT INTO quota_charges(attempt,route,dimension,reserved_at,reserved)
               VALUES(?,?,?,?,?)""",
            ((attempt, admission.route.key, dimension, admission.at, admission.usage[quota_base(dimension)])
             for dimension in admission.route.quotas),
        )

    def settle(self, attempt, actual=None):
        now = self.clock()
        for row in self.db.execute(
            "SELECT dimension,reserved FROM quota_charges WHERE attempt=? AND settled_at IS NULL",
            (attempt,),
        ).fetchall():
            base = quota_base(row["dimension"])
            used = actual.get(base) if actual is not None else None
            minimum = 1 if base == "requests" else 0
            if type(used) is not int or used < minimum:
                used = row["reserved"]
            self.db.execute(
                """UPDATE quota_charges SET used=?, reserved=0, settled_at=?
                   WHERE attempt=? AND dimension=?""",
                (used, now, attempt, row["dimension"]),
            )

    def success(self, route):
        self.db.execute("DELETE FROM provider_state WHERE route=?", (route.key,))

    def unpark(self, key):
        """Let a route that was stopped for good answer again. A known waiting time stays in force."""
        return self.db.execute("DELETE FROM provider_state WHERE route=? AND disabled_reason IS NOT NULL",
                               (key,)).rowcount

    def failure(self, attempt, route, error):
        # A 429 refuses the request before any token is used. The request itself still counts.
        self.settle(attempt, {"tokens": 0} if error.status == 429 and not error.draft else None)
        if error.draft:
            self.db.execute("INSERT INTO provider_drafts VALUES(?,?)", (attempt, error.draft[:65536]))
        disabled = None
        cooldown = None
        failures = 0
        state = self.db.execute(
            "SELECT transient_failures FROM provider_state WHERE route=?", (route.key,)
        ).fetchone()
        if isinstance(error, RouteSafetyError):
            reason = disabled = "route_safety_violation"
        elif error.status == 402:
            reason = disabled = "billing_required"
        elif error.status == 429:
            reason = "rate_limited"
            delay = error.retry_after
            if type(delay) in (int, float) and math.isfinite(delay) and delay >= 0:
                # An overloaded service may name the same few seconds forever, so wait longer each time.
                failures = min(8, (state["transient_failures"] if state else 0) + 1)
                cooldown = self.clock() + max(delay, 2 ** (failures - 1))
            else:
                disabled = "rate_limit_reset_unknown"
        elif error.status in (401, 403):
            reason = disabled = "access_denied"
        elif error.status is None or 500 <= error.status < 600:
            reason = "transient_failure"
            failures = min(8, (state["transient_failures"] if state else 0) + 1)
            delay = error.retry_after
            if type(delay) in (int, float) and math.isfinite(delay) and delay >= 0:
                cooldown = self.clock() + max(min(delay, MAX_TRANSIENT_WAIT), 2 ** (failures - 1))
            else:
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
