"""Load local account-specific reviews. A configuration file never contains API keys."""

import json
import math
import os
import re
from pathlib import Path

from .cloud_adapters import (GeminiAdapter, GroqAdapter, KiloAdapter, LocalAdapter, MunitoAdapter, OpenRouterAdapter, RequestyAdapter,
                             VaayaAdapter, ZaiAdapter, ZroAdapter)
from .providers import PolicyEvidence, Quota, Route
from .browser_adapter import BrowserAdapter
from .browser_worker import origin

GROQ_MODEL = re.compile(r"(?!.*compound)[a-z0-9_.-]+(?:/[a-z0-9_.-]+)*", re.IGNORECASE)
OPENROUTER_FREE_MODEL = re.compile(r"(?!openrouter/)[a-z0-9_.-]+/[a-z0-9_.-]+:free", re.IGNORECASE)
# Requesty has no suffix for free models, and its others cost money or let the provider train on requests.
REQUESTY_FREE_MODELS = {"google/gemma-4-31b-it"}
# The models for text that Google's price list calls free of charge. It has no suffix for them and reports no cost.
GEMINI_FREE_MODELS = {"gemini-helium", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite",
                      "gemini-3.1-flash-lite", "gemini-3-flash-preview", "gemini-2.5-flash-lite"}
# The only text models that Z.ai lists as free. It has no suffix for them either, and does not report a cost.
ZAI_FREE_MODELS = {"glm-4.7-flash", "glm-4.5-flash"}
# Munito's others are about to become other names for this one, or have no free use.
MUNITO_FREE_MODELS = {"deepseek-ai/deepseek-v4.1-flash-1214"}
# Nvidia allows its free models there for trials only.
KILO_FREE_MODEL = re.compile(r"(?!(?:nvidia|openrouter|kilo-auto)/)[a-z0-9_.-]+/[a-z0-9_.-]+:free", re.IGNORECASE)
ZRO_FREE_MODELS = {"deepseek-v4.1-flash"}
VAAYA_FREE_MODEL = re.compile(r"(?!vaaya/)[a-z0-9_.-]+/[a-z0-9_.-]+:free", re.IGNORECASE)
# Ollama passes models with "cloud" in their tag on to its own servers, so those are not local.
LOCAL_MODEL = re.compile(r"(?!.*cloud)[a-z0-9_.-]+(?:/[a-z0-9_.-]+)*(?::[a-z0-9_.-]+)?", re.IGNORECASE)
OPENROUTER_ENDPOINT = re.compile(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)?")


# The names under which API keys are kept. Models on this computer need none.
KEY_NAMES = {"groq": "GROQ_API_KEY", "openrouter": "OPENROUTER_API_KEY",
             "requesty": "REQUESTY_API_KEY", "vaaya": "VAAYA_API_KEY",
             "zai": "ZAI_API_KEY", "gemini": "GEMINI_API_KEY",
             "munito": "MUNITO_API_KEY", "kilo": "KILO_API_KEY", "zro": "ZRO_API_KEY"}
# These count the free requests of all models of an account together, or do not say how they count.
SHARED_LIMIT = {"openrouter": "OpenRouter", "requesty": "Requesty", "vaaya": "Vaaya", "zai": "Z.ai",
                "kilo": "Kilo", "zro": "Zro"}


def _config_route(entry, key):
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
    switched_on = entry.get("enabled", True)
    if type(switched_on) is not bool:
        raise ValueError("enabled must be true or false")
    only_reviews = entry.get("only_reviews", False)
    if type(only_reviews) is not bool:
        raise ValueError("only_reviews must be true or false")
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
        adapter_type = GroqAdapter
        options = {}
    elif provider == "openrouter" and OPENROUTER_FREE_MODEL.fullmatch(model):
        endpoint = entry["endpoint"]
        if not OPENROUTER_ENDPOINT.fullmatch(endpoint):
            raise ValueError("OpenRouter requires a single reviewed downstream provider slug")
        adapter_type = OpenRouterAdapter
        options = {"endpoint": endpoint}
    elif provider == "requesty" and model in REQUESTY_FREE_MODELS:
        adapter_type = RequestyAdapter
        options = {}
    elif provider == "vaaya" and VAAYA_FREE_MODEL.fullmatch(model):
        adapter_type = VaayaAdapter
        options = {}
    elif provider == "gemini" and model in GEMINI_FREE_MODELS:
        adapter_type = GeminiAdapter
        options = {}
    elif provider == "zai" and model in ZAI_FREE_MODELS:
        adapter_type = ZaiAdapter
        options = {}
    elif provider == "munito" and model in MUNITO_FREE_MODELS:
        adapter_type = MunitoAdapter
        options = {}
    elif provider == "kilo" and KILO_FREE_MODEL.fullmatch(model):
        adapter_type = KiloAdapter
        options = {}
    elif provider == "zro" and model in ZRO_FREE_MODELS:
        adapter_type = ZroAdapter
        options = {}
    elif re.fullmatch(r"browser-[a-z0-9-]+", provider) and isinstance(model, str) and model.strip():
        if context > token_limits["prompt"]:
            raise ValueError("Browser context bound must not exceed the conservative prompt limit")
        if set(quotas) != {"requests"}:
            raise ValueError("Browser routes require a request-only quota; token usage is not observable")
        if privacy.automation_allowed is not True or entry.get("plan_format", "json_object") != "json_object":
            raise ValueError("Browser routes require explicitly allowed UI automation and requested JSON")
        adapter_type = BrowserAdapter
        options = {"config": entry["browser"]}
    elif provider == "local" and LOCAL_MODEL.fullmatch(model):
        port = entry["port"]
        if type(port) is not int or not 0 < port < 65536:
            raise ValueError("A local route needs the port of the model server on this computer")
        adapter_type = LocalAdapter
        options = {"port": port}
    else:
        raise ValueError("Unsupported provider or model for zero-cost routing")

    def credential():
        return key(KEY_NAMES[provider]) if provider in KEY_NAMES else "none"

    adapter = adapter_type(
        credential=credential, model=model,
        prompt_token_limit=token_limits["prompt"], completion_token_limit=token_limits["completion"],
        plan_format=plan_format, **options,
    )
    return Route(
        provider=provider, account=account, model=model, adapter=adapter, quotas=quotas,
        review=privacy, free_models=frozenset({model}), pricing_reference=pricing["reference"],
        free_until=pricing["valid_until"], paid_fallback=False, enabled=switched_on and bool(credential()),
        priority=priority, context_bytes=context, only_reviews=only_reviews,
    )


def read_entries(path):
    entries = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise ValueError("Provider configuration must be a JSON array of route reviews")
    return entries


def load_cloud_routes(path):
    return routes_from(read_entries(path), os.environ.get)


def routes_from(entries, key):
    """Check the entries. key(name) returns an API key, or None, whenever a request needs it."""
    routes = []
    for index, entry in enumerate(entries, 1):
        try:
            routes.append(_config_route(entry, key))
        except ValueError as error:
            raise ValueError(f"Invalid provider review at entry {index}. {error}") from None
        except (KeyError, TypeError, AttributeError, OverflowError):
            raise ValueError(f"Invalid provider review at entry {index}") from None
    # Groq limits each model by itself. A limit that covers all free models of an account together
    # cannot be expressed by separate quotas per route.
    for provider, name in SHARED_LIMIT.items():
        if sum(route.provider == provider for route in routes) > 1:
            raise ValueError(f"Configure at most one {name} route")
    browser_routes = [route for route in routes if isinstance(route.adapter, BrowserAdapter)]
    if (len({route.provider for route in browser_routes}) != len(browser_routes)
            or len({origin(route.adapter.config["url"]) for route in browser_routes}) != len(browser_routes)):
        raise ValueError("Configure only one browser route per service and origin")
    return routes
