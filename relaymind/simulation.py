"""Local adapters for exercising planning and routing from the CLI."""

import json

from .providers import PolicyEvidence, ProviderError, Quota, Result, Route


class SimulatedProvider:
    def __init__(self, rate_limited=False):
        self.rate_limited = rate_limited

    def estimate_usage(self, request):
        return {}

    def invoke(self, model, request):
        if self.rate_limited:
            raise ProviderError(429, retry_after=60)
        if request.kind == "plan":
            return Result(json.dumps({
                "plan_version": 1,
                "tasks": [{"objective": request.objective, "depends_on": [], "independent_of": [], "acceptance": "Simulated"}],
                "rationale": "The simulator keeps the goal as one task", "risks": [],
            }).encode())
        if request.kind == "code":
            return Result(json.dumps({
                "changes": [{"path": "relaymind-simulated.txt", "find": "", "replace": request.objective + "\n"}],
                "summary": "The simulator writes the objective to a file", "unresolved": [],
            }).encode())
        if request.kind == "goal":
            return Result(b'{"seen": "Simulated", "results": [{"number": 1, "evidence": "Simulated", "met": true}], "summary": "Simulated"}')
        if request.kind == "try":
            return Result(b'{"runs": [], "words": [], "won": "", "reactions": []}')
        if request.kind == "list":
            return Result(json.dumps({"requirements": [request.objective[:500]], "is_contest": False, "failure": "", "is_random": False, "variety": ""}).encode())
        if request.kind == "review":
            return Result(b'{"verdict": "approve", "problems": [], "summary": "Simulated"}')
        return Result((request.objective + "\n").encode())


def simulated_routes():
    return [
        Route(
            provider=provider, account="local", model=model,
            adapter=SimulatedProvider(rate_limited=rate_limited),
            quotas={"requests": Quota(10, 60)}, priority=priority,
            review=PolicyEvidence(
                "Local simulation", float("inf"), no_sale=True, automation_allowed=True,
                no_training=True, retention_days=0, subprocessors="none",
                region="local", deletion="no provider copies",
                approved_classification="confidential",
            ),
            free_models=frozenset({model}), pricing_reference="Local simulation",
            free_until=float("inf"), paid_fallback=False, enabled=True,
        )
        for provider, model, rate_limited, priority in (
            ("sim-primary", "echo", True, 10), ("sim-backup", "echo", False, 0),
            ("sim-reviewer", "echo-reviewer", False, -10))
    ]
