"""Track how each AI route does on real tasks, from the attempts kept in this repository.

Every attempt is already stored with its route, request kind and final status; checks keep the test output,
reviews keep the reviewer's answer and provider drafts keep the raw reply.  This module only classifies those
kept records into successes, wrong answers and failures to answer, and adds a sample-size gate and a 95%
Wilson interval.  It never changes routing by itself.
"""

import math

from .benchmark import POLICY as BENCHMARK_POLICY

# A route and task kind need this many judged answers before a rate is shown as meaningful.
MIN_SAMPLES = 20
CONFIDENCE = 95.0
Z_95 = 1.959963984540054

SKILLS = ("code", "review", "plan", "list", "try", "goal", "work")

SUCCESS = {
    "code": {"COMMITTED"},
    "review": {"REVIEWED"},
    "plan": {"PROPOSED", "ACCEPTED"},
    "list": {"LISTED"},
    "try": {"TRIED"},
    "goal": {"JUDGED"},
    "work": {"COMMITTED", "PREPARED"},
}

QUALITY_FAILURE = {
    "code": {"INVALID_CHANGE", "CHECK_FAILED", "REVIEW_REJECTED"},
    "review": {"INVALID_REVIEW"},
    "plan": {"INVALID_PROPOSAL", "INVALID_DECISION"},
    "list": {"INVALID_CHECK"},
    "try": {"INVALID_CHECK"},
    "goal": {"INVALID_CHECK"},
    "work": {"INVALID_CHANGE", "CHECK_FAILED"},
}

# These are service availability failures, not evidence that a model is worse at a kind of task.
NOT_ANSWERED = {
    "RATE_LIMITED": "rate_limited",
    "RATE_LIMIT_RESET_UNKNOWN": "rate_limited",
    "TRANSIENT_FAILURE": "transient_failure",
    "REQUEST_REJECTED": "request_rejected",
    "ACCESS_DENIED": "access_denied",
    "BILLING_REQUIRED": "billing_required",
    "ROUTE_SAFETY_VIOLATION": "route_safety_violation",
    "INTERRUPTED": "interrupted",
}

# Not finished, or not the worker's fault.
PENDING = {"LEASED", "RUNNING", "VALIDATING", "CHECKED", "QUEUED", None, ""}
NEUTRAL = {"CONFLICT", "DROPPED", "CANCELLED", "REMOVED"}


def wilson(successes, total, z=Z_95):
    """Return the 95% Wilson score interval (low, high) for a success rate, or None without samples."""
    if not total:
        return None
    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denominator
    return max(0.0, centre - margin), min(1.0, centre + margin)


def _skill(row):
    """The request kind recorded on the attempt, with a fallback for older attempt rows."""
    kind = row["kind"]
    if kind in SKILLS:
        return kind
    status = row["status"] or ""
    task_kind = row["task_kind"]
    if status in ("REVIEWED", "INVALID_REVIEW"):
        return "review"
    if task_kind == "plan" or status in ("PROPOSED", "INVALID_PROPOSAL", "INVALID_DECISION"):
        return "plan"
    if task_kind == "goal" or status in ("LISTED", "TRIED", "JUDGED"):
        return "goal"
    if task_kind in ("work", "removed"):
        return "code" if row["coding"] else "work"
    return "work"


def _reason(status, check_status):
    if status == "CHECK_FAILED" and check_status in ("timeout", "memory"):
        return check_status
    if status == "INVALID_CHANGE" and check_status:
        return check_status
    return status.lower()


def _bucket():
    return {"attempts": 0, "decided": 0, "successes": 0, "failures": 0, "not_answered": 0,
            "failures_by_reason": {}, "not_answered_by_reason": {}}


def _finish(stat, min_samples):
    decided = stat["decided"]
    rate = stat["successes"] / decided if decided else None
    interval = wilson(stat["successes"], decided)
    stat["success_rate"] = round(rate, 4) if rate is not None else None
    stat["low"] = round(interval[0], 4) if interval else None
    stat["high"] = round(interval[1], 4) if interval else None
    stat["enough"] = decided >= min_samples


def summary(app, *, min_samples=MIN_SAMPLES):
    """Aggregate all kept real-task attempts in this repository by route and skill."""
    routes = {}
    for row in app.db.execute(
            """SELECT attempts.provider, attempts.kind, attempts.status, checks.status AS check_status,
                      tasks.kind AS task_kind, projects.coding
               FROM attempts JOIN tasks ON tasks.id=attempts.task
               JOIN projects ON projects.id=tasks.project
               LEFT JOIN checks ON checks.attempt=attempts.id
               WHERE projects.policy!=? ORDER BY attempts.id""", (BENCHMARK_POLICY,)):
        route, status = row["provider"], row["status"]
        if not route or route.split("/", 2)[0] in ("manual", "mock"):
            continue
        if status in PENDING or status in NEUTRAL:
            continue
        skill = _skill(row)
        stat = routes.setdefault(route, {}).setdefault(skill, _bucket())
        stat["attempts"] += 1
        if status in SUCCESS[skill]:
            stat["decided"] += 1
            stat["successes"] += 1
        elif status in QUALITY_FAILURE[skill]:
            stat["decided"] += 1
            stat["failures"] += 1
            reason = _reason(status, row["check_status"])
            stat["failures_by_reason"][reason] = stat["failures_by_reason"].get(reason, 0) + 1
        elif status in NOT_ANSWERED:
            stat["not_answered"] += 1
            reason = NOT_ANSWERED[status]
            stat["not_answered_by_reason"][reason] = stat["not_answered_by_reason"].get(reason, 0) + 1
        else:
            # Keep a future or unexpected final status visible as a failure instead of dropping it.
            stat["decided"] += 1
            stat["failures"] += 1
            reason = status.lower()
            stat["failures_by_reason"][reason] = stat["failures_by_reason"].get(reason, 0) + 1
    for skills in routes.values():
        for skill, stat in skills.items():
            _finish(stat, min_samples)
    return {"min_samples": min_samples, "confidence": CONFIDENCE, "routes": routes}


def combine(summaries):
    """Pool several folder summaries into one track record, then recompute rates and intervals."""
    summaries = list(summaries)
    min_samples = summaries[0]["min_samples"] if summaries else MIN_SAMPLES
    confidence = summaries[0]["confidence"] if summaries else CONFIDENCE
    routes = {}
    for summary in summaries:
        for route, skills in summary.get("routes", {}).items():
            for skill, stat in skills.items():
                pooled = routes.setdefault(route, {}).setdefault(skill, _bucket())
                for name in ("attempts", "decided", "successes", "failures", "not_answered"):
                    pooled[name] += stat.get(name, 0)
                for field in ("failures_by_reason", "not_answered_by_reason"):
                    for reason, count in stat.get(field, {}).items():
                        pooled[field][reason] = pooled[field].get(reason, 0) + count
    for skills in routes.values():
        for skill, stat in skills.items():
            _finish(stat, min_samples)
    return {"min_samples": min_samples, "confidence": confidence, "routes": routes}


def _brief(stat):
    keys = ("attempts", "decided", "successes", "failures", "not_answered", "success_rate", "low", "high",
            "enough", "failures_by_reason", "not_answered_by_reason")
    return {key: stat.get(key) for key in keys}


def suggestions(summary, priorities):
    """Suggest priority changes where two mature records clearly disagree with the current order.

    A change is suggested only when both routes have enough judged answers for the skill, their 95% intervals
    do not overlap, and another skill does not clearly point the other way. The page shows these; nothing is
    changed automatically.
    """
    routes = summary.get("routes", {})
    evidence = {}
    for skill in SKILLS:
        entries = [(route, stats[skill]) for route, stats in routes.items()
                   if route in priorities and skill in stats and stats[skill].get("enough")]
        for number, (better, better_stat) in enumerate(entries):
            for worse, worse_stat in entries[number + 1:]:
                if better_stat["low"] > worse_stat["high"]:
                    evidence.setdefault((better, worse), {})[skill] = (better_stat, worse_stat)
                elif worse_stat["low"] > better_stat["high"]:
                    evidence.setdefault((worse, better), {})[skill] = (worse_stat, better_stat)
    found = []
    for (better, worse), by_skill in evidence.items():
        if (worse, better) in evidence:
            continue  # One is better at one thing and the other at another; priority cannot express that.
        current, against = priorities[better], priorities[worse]
        if current > against or current == against and better < worse:
            continue  # Already ahead in the router's order.
        found.append({
            "route": better, "against": worse, "from": current, "to": against + 1,
            "against_priority": against,
            "evidence": [{"skill": skill, "better": _brief(better_stat), "worse": _brief(worse_stat)}
                         for skill, (better_stat, worse_stat) in by_skill.items()],
        })
    return sorted(found, key=lambda item: (item["route"], item["against"]))
