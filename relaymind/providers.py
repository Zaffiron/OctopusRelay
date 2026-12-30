"""Trusted adapter interface and the admission policy for zero-cost routes."""

import re
from dataclasses import dataclass, field
from typing import Mapping, Protocol

# From the least to the most protected. "open" is public data that a service may even sell. All others need its promise not to.
CLASSIFICATIONS = ("open", "public", "private", "confidential", "secret")
CREDENTIAL_KEYS = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|gsk_[A-Za-z0-9]{16,}|sk-[A-Za-z0-9_-]{16,}|"
    r"AKIA[A-Z0-9]{16})\b"
)
CREDENTIAL_MARKER = re.compile(
    CREDENTIAL_KEYS.pattern + r"|"
    r"(?i:\b(?:password|api[_ -]?key|token|secret)\s*[:=]\s*\S+|"
    r"\bauthorization\s*:\s*bearer\s+\S+)"
)


@dataclass(frozen=True)
class Request:
    objective: str
    classification: str
    kind: str = "work"  # "plan" asks for tasks, "code" for file changes, "review" for a verdict on one, "list" for what the goal means, "try" for how to try the result out, "goal" for a comparison with it, "work" for the text.
    context: str = ""  # Repository material, already cleared of files that look like secrets.

    @property
    def text(self):
        return f"{self.objective}\n\n{self.context}" if self.context else self.objective


@dataclass(frozen=True)
class Result:
    output: bytes
    usage: Mapping[str, int] = field(default_factory=dict)


class ProviderError(Exception):
    def __init__(self, status=None, *, retry_after=None, draft=b""):
        """Normalize a provider status and any Retry-After delay to seconds."""
        super().__init__("Provider request failed")
        self.status = status
        self.retry_after = retry_after
        self.draft = draft


class RouteSafetyError(ProviderError):
    """The response contradicted or omitted required route safety evidence."""


class Adapter(Protocol):
    def estimate_usage(self, request: Request) -> Mapping[str, int]:
        """Return conservative upper bounds using local computation only."""
        ...

    def invoke(self, model: str, request: Request) -> Result:
        """Invoke the exact model without internal retries or fallback."""
        ...


@dataclass(frozen=True)
class Quota:
    limit: int
    window_seconds: int


@dataclass(frozen=True)
class PolicyEvidence:
    reference: str
    valid_until: float
    no_sale: bool = False
    automation_allowed: bool = False
    no_training: bool = False
    retention_days: int | None = None
    subprocessors: str | None = None
    region: str | None = None
    deletion: str | None = None
    approved_classification: str = "public"


@dataclass(frozen=True)
class Route:
    provider: str
    account: str
    model: str
    adapter: Adapter
    quotas: Mapping[str, Quota]
    review: PolicyEvidence | None = None
    free_models: frozenset[str] = frozenset()
    pricing_reference: str = ""
    free_until: float = 0
    paid_fallback: bool = True
    enabled: bool = False
    priority: int = 0
    context_bytes: int = 4096
    only_reviews: bool = False  # For a model that judges well, but may not answer at the length of a change.

    @property
    def key(self):
        return f"{self.provider}/{self.account}/{self.model}"


def policy_rejection(route, request, now):
    if route.enabled is not True:
        return "disabled"
    if route.only_reviews and request.kind != "review":
        return "only_reviews"
    if (route.paid_fallback is not False or route.model not in route.free_models
            or not route.pricing_reference.strip() or not now < route.free_until):
        return "free_route_unverified"
    if request.classification not in CLASSIFICATIONS[:-1] or (
            CREDENTIAL_MARKER.search(request.objective) or CREDENTIAL_KEYS.search(request.context)):
        return "secret_or_unclassified"
    review = route.review
    if (not review or not review.reference.strip() or not now < review.valid_until
            or review.no_sale is not True and review.approved_classification != "open"
            or review.automation_allowed is not True
            or review.approved_classification not in CLASSIFICATIONS[:-1]):
        return "privacy_unverified"
    if CLASSIFICATIONS.index(request.classification) > CLASSIFICATIONS.index(review.approved_classification):
        return "classification_not_approved"
    if request.classification not in ("open", "public") and (
        review.no_training is not True or type(review.retention_days) is not int or review.retention_days < 0
        or not all((review.subprocessors, review.region, review.deletion))
    ):
        return "private_data_terms_unverified"
    if len(request.text.encode()) > route.context_bytes:
        return "context_too_large"
    return None
