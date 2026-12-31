"""Central metadata for reviewed providers: privacy ceilings, quota units/windows and model rules.

The model matchers and quota rules here are the single source for cloud_config.py and for
the dashboard form defaults. Providers without a reviewed billing-state API have
billing_check=None; their no-balance rule stays a manual review condition.
"""
import re

GROQ_MODEL = re.compile(r"(?!.*compound)[a-z0-9_.-]+(?:/[a-z0-9_.-]+)*", re.IGNORECASE)
OPENROUTER_FREE_MODEL = re.compile(r"(?!openrouter/)[a-z0-9_.-]+/[a-z0-9_.-]+:free", re.IGNORECASE)
REQUESTY_FREE_MODELS = {"google/gemma-4-31b-it"}
GEMINI_FREE_MODELS = {"gemini-helium", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite",
                      "gemini-3.1-flash-lite", "gemini-3-flash-preview", "gemini-2.5-flash-lite"}
ZAI_FREE_MODELS = {"glm-4.7-flash", "glm-4.5-flash"}
MUNITO_FREE_MODELS = {"deepseek-ai/deepseek-v4.1-flash-1214"}
KILO_FREE_MODEL = re.compile(r"(?!(?:nvidia|openrouter|kilo-auto)/)[a-z0-9_.-]+/[a-z0-9_.-]+:free", re.IGNORECASE)
ZRO_FREE_MODELS = {"deepseek-v4.1-flash"}
VAAYA_FREE_MODEL = re.compile(r"(?!vaaya/)[a-z0-9_.-]+/[a-z0-9_.-]+:free", re.IGNORECASE)
DLNEW_FREE_MODELS = {"deepseek/deepseek-v4.1-flash-1214"}
CLOUDFLARE_FREE_MODELS = frozenset({
    "@cf/aisingapore/gemma-sea-lion-v4-27b-it", "@cf/daily-co/phonellm-mini-alpha-2",
    "@cf/deepseek-ai/deepseek-r1-distill-qwen-32b", "@cf/google/gemma-3-12b-it", "@cf/google/gemma-4-26b-a4b-it",
    "@cf/ibm-granite/granite-4.0-h-micro", "@cf/meta/llama-2-7b-chat-fp16", "@cf/meta/llama-3-8b-instruct",
    "@cf/meta/llama-3-8b-instruct-awq", "@cf/meta/llama-3.1-8b-instruct", "@cf/meta/llama-3.1-8b-instruct-awq",
    "@cf/meta/llama-3.1-8b-instruct-fp8", "@cf/meta/llama-3.1-8b-instruct-fp8-fast",
    "@cf/meta/llama-3.1-70b-instruct-fp8-fast", "@cf/meta/llama-3.2-1b-instruct", "@cf/meta/llama-3.2-3b-instruct",
    "@cf/meta/llama-3.2-11b-vision-instruct", "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    "@cf/meta/llama-4-scout-17b-16e-instruct", "@cf/meta/llama-guard-3-8b",
    "@cf/mistral/mistral-7b-instruct-v0.1", "@cf/mistral/mistral-7b-instruct-v0.2-lora",
    "@cf/mistralai/mistral-small-3.1-24b-instruct", "@cf/moonshotai/kimi-k2.5",
    "@cf/nvidia/nemotron-3-120b-a12b", "@cf/openai/gpt-oss-20b", "@cf/openai/gpt-oss-120b",
    "@cf/qwen/qwq-32b", "@cf/qwen/qwen2.5-coder-32b-instruct", "@cf/qwen/qwen3-30b-a3b-fp8",
    "@cf/qwen/qwen3.8-27b", "@cf/swiss-ai/apertus-v1.5-8b", "@cf/utter-project/eurollm-9b-it",
    "@cf/zai-org/glm-4.7-flash",
})
ORCAROUTER_FREE_MODEL = re.compile(r"(?!orcarouter/)[a-z0-9_.-]+/[a-z0-9_.-]+-free", re.IGNORECASE)
OPENTYPHOON_FREE_MODELS = {"typhoon-v2.5-30b-a3b-instruct", "typhoon-v2.1-12b-instruct"}
RUNCRATE_FREE_MODELS = {"deepseek-ai/DeepSeek-V4.1-Flash", "zai-org/GLM-5.3-Flash", "zai-org/GLM-5.3",
                        "openai/gpt-oss-120b", "Qwen/Qwen3.8-Flash"}
FLOPMESH_FREE_MODELS = {"qwen/qwen2.5-14b-instruct", "qwen/qwen3-14b", "qwen/qwen3-32b-fp8",
                        "qwen/qwen3-4b", "qwen/qwen3-8b"}
DEROUTER_FREE_MODELS = {"coder3101/gemma-4-31B-it-heretic-TEE"}
AXFORGE_FREE_MODELS = {"qwen3.8-27b", "deepseek-v4.1-flash", "glm-5.3-flash", "mimo-v2.6-flash",
                       "qwen3.8-flash-next", "qwen4-35b-a3b", "gemma-4-26b-a4b", "inkling-2-mini",
                       "nemotron-3.5-lightning", "phi-4"}
AIONLABS_FREE_MODELS = {"aion-labs/aion-3.5", "aion-labs/aion-3.5-mini", "aion-labs/aion-3.0",
                        "aion-labs/aion-3.0-mini", "aion-labs/aion-2.0", "aion-labs/aion-rp-llama-3.1-8b"}
GONKABROKER_FREE_MODELS = {"MiniMaxAI/MiniMax-M2.7", "deepseek-ai/DeepSeek-V4-Flash-0731",
                           "zai-org/GLM-5.3-Flash"}
LOCAL_MODEL = re.compile(r"(?!.*cloud)[a-z0-9_.-]+(?:/[a-z0-9_.-]+)*(?::[a-z0-9_.-]+)?", re.IGNORECASE)
OPENROUTER_ENDPOINT = re.compile(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)?")


def _provider(privacy_ceiling, models, quota_units=("requests", "tokens"), quota_windows=None,
              extra_quotas=(), pricing_mode="provider-enforced free-only", reviewed="2026-12-30",
              billing_check=None):
    return {
        "privacy_ceiling": privacy_ceiling, "models": models, "quota_units": tuple(quota_units),
        "quota_windows": dict(quota_windows or {"requests": 60, "tokens": 86400}),
        "extra_quotas": tuple(dict(extra) for extra in extra_quotas),
        "pricing_mode": pricing_mode, "reviewed": reviewed, "billing_check": billing_check,
    }


PROVIDERS = {
    "groq": _provider("private", GROQ_MODEL, pricing_mode="organization provider-enforced free-only",
                      reviewed="2026-12-30"),
    "openrouter": _provider("private", OPENROUTER_FREE_MODEL,
                            pricing_mode="provider-enforced free-only with reviewed endpoint", reviewed="2026-12-30"),
    "requesty": _provider("private", REQUESTY_FREE_MODELS, pricing_mode="free model with zero-cost response",
                          reviewed="2026-12-30"),
    "vaaya": _provider("private", VAAYA_FREE_MODEL, pricing_mode="exact :free model with free-token header",
                       reviewed="2026-12-30"),
    "gemini": _provider("public", GEMINI_FREE_MODELS, pricing_mode="free tier without billing", reviewed="2026-12-30"),
    "zai": _provider("open", ZAI_FREE_MODELS, pricing_mode="free models, account kept unfunded", reviewed="2026-12-30"),
    "munito": _provider("private", MUNITO_FREE_MODELS, pricing_mode="free daily allowance, no credit", reviewed="2026-12-30"),
    "kilo": _provider("open", KILO_FREE_MODEL, pricing_mode="exact :free models, account kept unfunded", reviewed="2026-12-30"),
    "zro": _provider("open", ZRO_FREE_MODELS, pricing_mode="free daily use, no plan or pack", reviewed="2026-12-30"),
    "dlnew": _provider("private", DLNEW_FREE_MODELS, pricing_mode="GitHub free plan, no card or overage", reviewed="2026-12-30"),
    "cloudflare": _provider("open", CLOUDFLARE_FREE_MODELS, quota_units=("requests",),
                            quota_windows={"requests": 60}, pricing_mode="Workers Free neurons, no paid billing",
                            reviewed="2026-12-30"),
    "orcarouter": _provider("private", ORCAROUTER_FREE_MODEL, pricing_mode="free -free models, zero-cost response",
                            reviewed="2026-12-30"),
    "opentyphoon": _provider("public", OPENTYPHOON_FREE_MODELS, pricing_mode="free tier, usage data collected",
                             reviewed="2026-12-30"),
    "runcrate": _provider("open", RUNCRATE_FREE_MODELS, pricing_mode="weekly free allowance, no balance", reviewed="2026-12-30"),
    "flopmesh": _provider("open", FLOPMESH_FREE_MODELS, pricing_mode="zero-priced testnet models", reviewed="2026-12-30"),
    "derouter": _provider("open", DEROUTER_FREE_MODELS, quota_windows={"requests": 86400, "tokens": 86400},
                          extra_quotas=({"name": "requests@60", "limit": 6, "window_seconds": 60},),
                          pricing_mode="anonymous free per IP, no payment information; reported shadow cost accepted",
                          reviewed="2026-12-30"),
    "axforge": _provider("private", AXFORGE_FREE_MODELS, pricing_mode="prepaid free allowance, no balance",
                         reviewed="2026-12-31"),
    "aionlabs": _provider("private", AIONLABS_FREE_MODELS,
                          quota_windows={"requests": 60, "tokens": 86400},
                          extra_quotas=({"name": "tokens@60", "limit": 20000, "window_seconds": 60},),
                          pricing_mode="free daily allowance, no credit", reviewed="2026-12-31"),
    "gonkabroker": _provider("open", GONKABROKER_FREE_MODELS,
                             quota_windows={"requests": 60, "tokens": 31 * 86400},
                             pricing_mode="monthly free grant, no balance or auto top-up", reviewed="2026-12-31"),
    "local": _provider("confidential", LOCAL_MODEL, pricing_mode="local computer", reviewed="2026-12-29"),
}
BROWSER_PROVIDER = _provider("confidential", None, quota_units=("requests",), quota_windows={"requests": 60},
                             pricing_mode="reviewed browser UI", reviewed="2026-12-31")
# Cloudflare bills in neurons, which the local ledger cannot measure; requests are the
# enforceable local unit and neurons remain a provider-enforced limit.
PROVIDERS["cloudflare"]["unenforced_units"] = ("neurons",)


def provider_metadata(provider):
    if isinstance(provider, str) and provider.startswith("browser-"):
        return BROWSER_PROVIDER
    return PROVIDERS.get(provider)


def quota_base(name):
    return name.partition("@")[0]


def public_metadata():
    """Safe provider metadata for the dashboard form (no secrets or model regexes)."""
    result = {}
    for name, info in {**PROVIDERS, "browser": BROWSER_PROVIDER}.items():
        result[name] = {
            "privacy_ceiling": info["privacy_ceiling"],
            "quota_units": list(info["quota_units"]),
            "quota_windows": dict(info["quota_windows"]),
            "extra_quotas": [dict(extra) for extra in info["extra_quotas"]],
            "pricing_mode": info["pricing_mode"],
            "reviewed": info["reviewed"],
            "billing_check": info["billing_check"],
        }
    return result
