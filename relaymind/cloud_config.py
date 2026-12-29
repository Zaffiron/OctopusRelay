"""Load local account-specific reviews. A configuration file never contains API keys."""

import json
import math
import os
import re
from pathlib import Path

from .cloud_adapters import CloudflareAdapter, GroqAdapter, OpenRouterAdapter
from .providers import PolicyEvidence, Quota, Route

GROQ_MODEL = re.compile(r"(?!.*compound)[a-z0-9_.-]+(?:/[a-z0-9_.-]+)*", re.IGNORECASE)
OPENROUTER_FREE_MODEL = re.compile(r"(?!openrouter/)[a-z0-9_.-]+/[a-z0-9_.-]+:free", re.IGNORECASE)
CLOUDFLARE_MODEL = re.compile(r"@cf/[a-z0-9_.-]+/[a-z0-9_.-]+", re.IGNORECASE)
CLOUDFLARE_ACCOUNT = re.compile(r"[0-9a-f]{32}")
OPENROUTER_ENDPOINT = re.compile(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)?")


def _config_route(entry):
    provider = entry["provider"]
    account = entry["account"]
    model = entry["model"]
    pricing = entry["pricing"]
    privacy = PolicyEvidence(**entry["privacy"])
    token_limits = entry["token_limits"]
    context = entry.get("context_bytes", 4096)
    priority = entry.get("priority", 0)
    if not isinstance(account, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", account):
        raise ValueError("Invalid account identifier")
    if (pricing.get("provider_enforced_free_only") is not True
            or not isinstance(pricing["reference"], str)
            or not pricing["reference"].strip()):
        raise ValueError("Missing review of provider-enforced free-only billing")
    if not isinstance(privacy.reference, str) or not privacy.reference.strip():
        raise ValueError("Missing privacy review reference")
    if any(value is not None and (not isinstance(value, str) or not value.strip())
           for value in (privacy.subprocessors, privacy.region, privacy.deletion)):
        raise ValueError("Privacy review details must be nonempty text")
    for expiry in (pricing["valid_until"], privacy.valid_until):
        if type(expiry) not in (int, float) or not math.isfinite(expiry) or expiry <= 0:
            raise ValueError("Reviews require finite Unix expiration timestamps")
    for value in (context, token_limits["prompt"], token_limits["completion"]):
        if type(value) is not int or not 0 < value <= 2**31 - 1:
            raise ValueError("Invalid request or token limit")
    plan_format = entry.get("plan_format", "json_object")
    if plan_format not in ("json_object", "json_schema"):
        raise ValueError("plan_format must be json_object or json_schema")
    if type(priority) is not int:
        raise ValueError("Invalid route priority")
    quotas = {}
    for name, quota in entry["quotas"].items():
        if name not in ("requests", "tokens"):
            raise ValueError("Chat adapters support request and total token limits")
        quotas[name] = Quota(**quota)
    if "requests" not in quotas:
        raise ValueError("Cloud routes require a reviewed request quota")
    if any(type(q.limit) is not int or not 0 < q.limit <= 2**31 - 1
           or type(q.window_seconds) is not int or not 0 < q.window_seconds <= 2**31 - 1
           for q in quotas.values()):
        raise ValueError("Invalid quota")

    if provider == "groq" and GROQ_MODEL.fullmatch(model):
        adapter_type, credential_name = GroqAdapter, "GROQ_API_KEY"
        options = {}
    elif provider == "openrouter" and OPENROUTER_FREE_MODEL.fullmatch(model):
        endpoint = entry["endpoint"]
        if not OPENROUTER_ENDPOINT.fullmatch(endpoint):
            raise ValueError("OpenRouter requires a single reviewed downstream provider slug")
        adapter_type, credential_name = OpenRouterAdapter, "OPENROUTER_API_KEY"
        options = {"endpoint": endpoint}
    elif provider == "cloudflare" and CLOUDFLARE_MODEL.fullmatch(model):
        if not CLOUDFLARE_ACCOUNT.fullmatch(account):
            raise ValueError("The account of a Cloudflare route is its 32-character account ID")
        adapter_type, credential_name = CloudflareAdapter, "CLOUDFLARE_API_TOKEN"
        options = {"account": account}
    else:
        raise ValueError("Unsupported provider or model for zero-cost routing")

    adapter = adapter_type(
        credential=lambda: os.environ.get(credential_name), model=model,
        prompt_token_limit=token_limits["prompt"], completion_token_limit=token_limits["completion"],
        plan_format=plan_format, **options,
    )
    return Route(
        provider=provider, account=account, model=model, adapter=adapter, quotas=quotas,
        review=privacy, free_models=frozenset({model}), pricing_reference=pricing["reference"],
        free_until=pricing["valid_until"], paid_fallback=False, enabled=bool(os.environ.get(credential_name)),
        priority=priority, context_bytes=context,
    )


def load_cloud_routes(path):
    entries = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise ValueError("Provider configuration must be a JSON array of route reviews")
    routes = []
    for index, entry in enumerate(entries, 1):
        try:
            routes.append(_config_route(entry))
        except ValueError as error:
            raise ValueError(f"Invalid provider review at entry {index}. {error}") from None
        except (KeyError, TypeError, AttributeError, OverflowError):
            raise ValueError(f"Invalid provider review at entry {index}") from None
    # Groq limits each model by itself. OpenRouter's free limit covers all free models of an account
    # together, which separate quotas per route cannot express.
    # Cloudflare's daily allowance is shared by all models as well.
    for provider, name in (("openrouter", "OpenRouter"), ("cloudflare", "Cloudflare")):
        if sum(route.provider == provider for route in routes) > 1:
            raise ValueError(f"Configure at most one {name} route")
    return routes
