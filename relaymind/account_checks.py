"""What each reviewed AI provider checks about an account, and how to keep collaborators separate.

Run:
    python3 -m relaymind.account_checks
    python3 -m relaymind.account_checks --provider munito
    python3 -m relaymind.account_checks --methods
    python3 -m relaymind.account_checks --json

The entries list only checks stated in the provider reviews in this repository
(README and the decision records) and the open provider PRs noted in ``status``.
Providers may also use undisclosed fraud or device signals; those are not listed.
"""
import argparse
import json

METHOD_ORDER = (
    "organization",
    "account-key",
    "github",
    "google",
    "phone",
    "card",
    "ip",
    "billing-state",
    "manual",
    "none",
)
METHODS = {
    "organization": "Reviewed organization or account ownership",
    "account-key": "Account API key / account ownership",
    "github": "GitHub sign-in or GitHub account age",
    "google": "Google account or project identity",
    "phone": "Phone number or SMS verification",
    "card": "Card verification or card-on-file check",
    "ip": "IP address (anonymous/keyless limit)",
    "billing-state": "Account billing state (no billing, no credit, paid add-ons off)",
    "manual": "Manual sign-in and displayed model/free indicators",
    "none": "No provider account identity check",
}

GENERAL_ADVICE = (
    "Use a separate OS user or separate Relay config directory per collaborator on a shared machine; "
    "keys.json and browser profiles are stored for one OS user.",
    "Never share API keys, saved keys.json files, browser profiles or login sessions between collaborators.",
    "Give each collaborator their own provider account and key. Do not reuse a phone number, card, "
    "GitHub account or Google account for two people.",
    "Same-building or shared-NAT machines can share a public IP. Providers that limit by IP (deRouter) "
    "will count those users together even with different Relay accounts.",
    "The checks below are what the reviewed provider docs state. Most providers may also use undisclosed "
    "fraud, device or behavioral signals, so same-machine users should still keep accounts separate.",
)

PROVIDERS = (
    {
        "id": "groq",
        "name": "Groq",
        "status": "current",
        "tier": "private",
        "account": "Organization/account API key; the key must belong to the reviewed organization.",
        "methods": ("organization", "account-key", "billing-state"),
        "checks": (
            "API key belongs to the reviewed organization.",
            "Organization must have provider-enforced free-only access; remove the route if billing changes.",
            "No request-level zero-price setting; compound models excluded.",
        ),
        "shared_machine": "Use a separate reviewed Groq organization and key for each collaborator. Do not reuse a key.",
        "sources": ("https://console.groq.com/docs",),
        "reviewed": "2026-12-29/30",
    },
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "status": "current",
        "tier": "private",
        "account": "OpenRouter account API key; exact reviewed downstream endpoint slug.",
        "methods": ("account-key", "billing-state"),
        "checks": (
            "Reviewed account must have paid add-ons disabled.",
            "Exact :free model, one reviewed downstream provider/endpoint slug, collection denied and zero data retention.",
            "Unexpected model or cost response parks the route and discards output.",
        ),
        "shared_machine": "Use a separate OpenRouter account/key per collaborator; keep paid add-ons disabled.",
        "sources": ("https://openrouter.ai/docs",),
        "reviewed": "2026-12-29/30",
    },
    {
        "id": "requesty",
        "name": "Requesty",
        "status": "current",
        "tier": "private",
        "account": "Account API key; no card required for the free model.",
        "methods": ("account-key", "billing-state"),
        "checks": (
            "Needs an account; no card is required.",
            "Only google/gemma-4-31b-it accepted; answer must report zero cost.",
            "Terms read: 200 free requests a day, 20 a minute; no sale and no training for this model.",
        ),
        "shared_machine": "Use a separate Requesty account/key per collaborator. Do not share the key or its saved auth.",
        "sources": ("https://docs.requesty.ai/features/free-models.md",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "vaaya",
        "name": "Vaaya",
        "status": "current",
        "tier": "private",
        "account": "Account API key tied to a GitHub account at least 90 days old.",
        "methods": ("github", "account-key", "billing-state"),
        "checks": (
            "Needs a GitHub account at least 90 days old; no card.",
            "Use an exact :free model; leave 'Keep going on credit' off.",
            "Response must report free tokens left.",
        ),
        "shared_machine": "Each collaborator needs their own GitHub account (90+ days old), Vaaya account and key.",
        "sources": ("https://vaaya.ai/free-llm-api",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "munito",
        "name": "Munito",
        "status": "current",
        "tier": "private",
        "account": "Account verified with a phone number; API key; no card.",
        "methods": ("phone", "account-key", "billing-state"),
        "checks": (
            "Needs an account with a phone number; no card.",
            "Only deepseek-ai/deepseek-v4.1-flash-1214 accepted.",
            "Buy no credit; bought credit ends the free use.",
        ),
        "shared_machine": "Give each collaborator their own phone-verified Munito account and key; do not share a phone.",
        "sources": ("https://munito.ai",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "gemini",
        "name": "Google Gemini",
        "status": "current",
        "tier": "public",
        "account": "Google account and Google Cloud project; API key; no billing attached.",
        "methods": ("google", "phone", "billing-state"),
        "checks": (
            "Needs a Google account and no billing linked to the project.",
            "Must be 18 and use it as a developer, not as a consumer.",
            "Some projects must first be verified with a phone before the key works.",
            "Free-tier requests may be used to improve Google products and read by people outside some regions.",
        ),
        "shared_machine": "Use a separate Google account, project and key per collaborator; never attach billing to the project.",
        "sources": ("https://aistudio.google.com/docs/pricing", "https://aistudio.google.com/docs/terms"),
        "reviewed": "2026-12-30",
    },
    {
        "id": "zai",
        "name": "Z.ai",
        "status": "current",
        "tier": "open",
        "account": "Account API key; no credit on the account.",
        "methods": ("account-key", "billing-state"),
        "checks": (
            "Only glm-4.7-flash and glm-4.5-flash accepted.",
            "No signup identity check documented in the reviewed notes.",
            "Put no credit on the account; service reports no cost and publishes no free limits.",
        ),
        "shared_machine": "Use a separate Z.ai account/key per collaborator; keep the account unfunded.",
        "sources": ("https://docs.z.ai/guides/overview/pricing",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "kilo",
        "name": "Kilo",
        "status": "current",
        "tier": "open",
        "account": "Account API key; 18+; no credit.",
        "methods": ("account-key", "billing-state"),
        "checks": (
            "Needs an account; must be 18.",
            "Use an exact :free model such as prime-intellect/intellect-4:free; Nvidia models refused.",
            "Free models may train on requests and data sharing may be deemed a sale.",
            "Buy no credit; no published shared free limit.",
        ),
        "shared_machine": "Use a separate Kilo account/key per collaborator and keep both accounts unfunded.",
        "sources": ("https://kilo.ai/docs/gateway/models-and-providers",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "zro",
        "name": "Zro",
        "status": "current",
        "tier": "open",
        "account": "Account API key; no plan or usage pack.",
        "methods": ("account-key", "billing-state"),
        "checks": (
            "Only deepseek-v4.1-flash accepted.",
            "Nothing is charged without a plan or usage pack; error 402 means budget used for the day.",
            "No signup identity check documented in the reviewed notes.",
        ),
        "shared_machine": "Use a separate Zro account/key per collaborator; buy no plan or usage pack.",
        "sources": ("https://zro.moonmath.ai/docs",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "local",
        "name": "A model on this computer",
        "status": "current",
        "tier": "local",
        "account": "No provider account or key; loopback model server on this computer.",
        "methods": ("none",),
        "checks": (
            "Requests go only to 127.0.0.1 and never through a proxy.",
            "Ollama models with 'cloud' in the tag are refused.",
        ),
        "shared_machine": "This is the shared computer's model server, not a provider account. Keep each collaborator's Relay config separate if they should not share projects or quotas.",
        "sources": ("docs/decisions/2026-12-29-local-model.md",),
        "reviewed": "2026-12-29",
    },
    {
        "id": "dlnew",
        "name": "dl.new",
        "status": "current",
        "tier": "private",
        "account": "GitHub sign-in and dl_sk_ key; one Free account per person.",
        "methods": ("github", "account-key", "billing-state"),
        "checks": (
            "Sign in with GitHub; terms reviewed say one Free account per person.",
            "No card and no overage; 10M DeepSeek tokens a week, reset Monday 00:00 UTC.",
            "Only deepseek/deepseek-v4.1-flash-1214 accepted.",
        ),
        "shared_machine": "Each collaborator should use their own GitHub account and dl.new key. Do not share one Free account.",
        "sources": ("https://dl.new/free",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "cloudflare",
        "name": "Cloudflare Workers AI",
        "status": "current",
        "tier": "open",
        "account": "Cloudflare account ID and API token; Workers Free account with no paid billing method.",
        "methods": ("account-key", "billing-state"),
        "checks": (
            "Account ID goes in the route's account field; token is CLOUDFLARE_API_TOKEN or an accepted alias.",
            "Use a Workers Free account with no paid billing method; 10,000 neurons a day reset at 00:00 UTC.",
            "Paid-plan-only models are excluded; one route per Cloudflare account for shared neurons.",
            "Privacy is rated open only: advertising-sharing exceptions remain in Cloudflare's general policy, so private routing is rejected.",
        ),
        "shared_machine": "Use a separate Cloudflare account and token per collaborator; never share the account ID/token.",
        "sources": ("https://developers.cloudflare.com/workers-ai/platform/pricing/",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "orcarouter",
        "name": "OrcaRouter",
        "status": "current",
        "tier": "private",
        "account": "Account API key; free models end in -free and never fall back to a paid model.",
        "methods": ("account-key", "billing-state"),
        "checks": (
            "No prompt/output storage or training per reviewed terms; usage metadata is kept.",
            "Free tier: 50 requests a day; account that never topped up has an undocumented prompt cap.",
            "Relay requires reported zero cost; only one OrcaRouter route per account.",
        ),
        "shared_machine": "Use a separate OrcaRouter account/key per collaborator; do not share a topped-up account.",
        "sources": ("https://www.orcarouter.ai",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "opentyphoon",
        "name": "OpenTyphoon",
        "status": "current",
        "tier": "public",
        "account": "Playground API key; no signup identity check documented.",
        "methods": ("account-key",),
        "checks": (
            "Accepted free text models: typhoon-v2.5-30b-a3b-instruct and typhoon-v2.1-12b-instruct.",
            "Terms reviewed: API is free and collects usage data to improve the model/API, never shared with third parties.",
            "Free limits: 200 requests a minute and 5 a second per model; reports tokens but no cost.",
        ),
        "shared_machine": "Use a separate OpenTyphoon key per collaborator; data is collected and may be used to improve the service.",
        "sources": ("https://docs.opentyphoon.ai/en/",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "runcrate",
        "name": "Runcrate",
        "status": "current",
        "tier": "open",
        "account": "API key; needs a GitHub account at least 30 days old.",
        "methods": ("github", "account-key", "billing-state"),
        "checks": (
            "Terms reviewed: needs a GitHub account at least 30 days old; weekly free allowance resets Monday 00:00 UTC.",
            "Free requests go to third-party providers under their own terms; no upstream zero-retention guarantee.",
            "Turn Extra usage off and keep no balance; Relay requires zero cost from X-LLM-Cost or usage.cost.",
        ),
        "shared_machine": "Each collaborator needs their own 30-day GitHub account and Runcrate key; keep Extra usage off.",
        "sources": ("https://www.runcrate.ai/inference/free",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "flopmesh",
        "name": "FLOPMesh",
        "status": "current",
        "tier": "open",
        "account": "Free key from the FLOPMesh index (FLOPMESH_KEY).",
        "methods": ("account-key",),
        "checks": (
            "Free key from its index; no signup identity check documented.",
            "Testnet sessions leave public traces: turn times, work amounts and fingerprints of prompts/replies.",
            "Accepted zero-priced Qwen models only; 30 requests a minute; one route per account.",
        ),
        "shared_machine": "Use a separate FLOPMesh key per collaborator; prompts/replies leave public traces.",
        "sources": ("https://flopmesh.com/broker",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "derouter",
        "name": "deRouter",
        "status": "current",
        "tier": "open",
        "account": "No key for anonymous free messages; limited per IP address.",
        "methods": ("ip",),
        "checks": (
            "Anonymous free messages need no Authorization header and no key.",
            "10 messages a day per IP address and 6 a minute, sharing a daily budget that resets 00:00 UTC.",
            "Only default model coder3101/gemma-4-31B-it-heretic-TEE; Relay checks x-derouter-model and zero cost.",
        ),
        "shared_machine": "Same-building/shared-NAT collaborators share the same outbound IP and therefore the 10-a-day anonymous budget. There is no per-person key to separate them.",
        "sources": ("https://derouter.app/docs",),
        "reviewed": "2026-12-30",
    },
    {
        "id": "axforge",
        "name": "AxForge",
        "status": "proposed (PR #35)",
        "tier": "private",
        "account": "AXFORGE_API_KEY; card check that charges nothing; one card unlocks the allowance once in 12 months.",
        "methods": ("card", "account-key", "billing-state"),
        "checks": (
            "Every new account gets 3M serverless tokens every 30 days after a card check that charges nothing.",
            "One card unlocks the allowance once in 12 months; prepaid with no automatic top-up.",
            "No sale/no training per reviewed terms; 402 insufficient_quota reported as a 30-day wait.",
        ),
        "shared_machine": "Give each collaborator their own card-verified AxForge account and key; do not reuse the same card within 12 months or share keys.",
        "sources": ("https://axforge.ai/free-llm-api/",),
        "reviewed": "2026-12-31",
    },
    {
        "id": "aionlabs",
        "name": "Aion Labs",
        "status": "proposed (PR #35)",
        "tier": "private",
        "account": "AIONLABS_API_KEY; card verification that never charges; one card per account.",
        "methods": ("card", "account-key", "billing-state"),
        "checks": (
            "Free tier activated with a card verification that never charges; one card per account.",
            "20,000 tokens a day and a minute, 15 requests a minute, shared by six models.",
            "Any top-up removes the daily token cap and switches to prepaid billing.",
        ),
        "shared_machine": "Each collaborator needs their own card-verified Aion Labs account and key; do not share a card or top up.",
        "sources": ("https://www.aionlabs.ai/pricing/",),
        "reviewed": "2026-12-31",
    },
    {
        "id": "gonkabroker",
        "name": "Gonka Broker",
        "status": "proposed (PR #35)",
        "tier": "open",
        "account": "GONKABROKER_API_KEY from an account with a verified mobile phone number and SMS code; one free tier per number; no card.",
        "methods": ("phone", "account-key", "billing-state"),
        "checks": (
            "Needs a verified mobile phone number with an SMS code; one free tier per number; no card.",
            "At least 1M free tokens a month, renewed 00:00 UTC on the 1st; free tokens spent before any paid balance.",
            "Three accepted chat models; embedding model excluded; broker forwards to decentralized Gonka nodes and disclaims control.",
        ),
        "shared_machine": "Each collaborator needs their own phone-verified Gonka account and key; do not share a phone number or leave a paid balance.",
        "sources": ("https://gonkabroker.com/free-llm-api/",),
        "reviewed": "2026-12-31",
    },
    {
        "id": "tryflama",
        "name": "TryFlama",
        "status": "proposed (PR #35)",
        "tier": "open",
        "account": "TRYFLAMA_API_KEY from /token; site and API were down during review, so terms and identity checks are unread.",
        "methods": ("account-key",),
        "checks": (
            "Advertised unlimited free access to 140 models; site returned Cloudflare 1033 and API returned 503 Service Suspended on 2026-12-31.",
            "Current terms, model list and limits could not be read; no identity check confirmed.",
            "Relay accepts any advertised model-ID pattern and omits response_format as a conservative fallback.",
        ),
        "shared_machine": "Do not rely on a separate TryFlama account for isolation until its terms and account checks are re-read.",
        "sources": ("https://ai.tryflama.com/",),
        "reviewed": "2026-12-31",
    },
    {
        "id": "browser",
        "name": "Browser workers (browser-*)",
        "status": "current",
        "tier": "varies",
        "account": "Manual sign-in on the reviewed website in a separate persistent browser profile; Relay does not automate login.",
        "methods": ("manual",),
        "checks": (
            "Worker uses the site's visible UI with reviewed selectors and exact model label.",
            "Checks free indicator, paid indicator, quota/login/challenge indicators before submitting and during generation.",
            "Profiles are separated by origin and browser, not by Relay account name; one route per service and origin.",
            "The owner verifies that the account cannot be charged.",
        ),
        "shared_machine": "On one OS user, browser profiles are shared for the same origin/browser. Give each collaborator a separate OS user or separate XDG_CONFIG_HOME/LOCALAPPDATA so they do not share a signed-in profile.",
        "sources": ("PR #36 README", "docs/decisions/2026-12-31-browser-workers.md"),
        "reviewed": "2026-12-31",
    },
)

PROVIDER_BY_ID = {provider["id"]: provider for provider in PROVIDERS}


def selected(status=None, provider_id=None):
    if provider_id is not None:
        if provider_id not in PROVIDER_BY_ID:
            raise ValueError(f"Unknown provider {provider_id!r}. Choose one of: {', '.join(PROVIDER_BY_ID)}")
        return [PROVIDER_BY_ID[provider_id]]
    if status == "current":
        return [provider for provider in PROVIDERS if provider["status"] == "current"]
    if status == "proposed":
        return [provider for provider in PROVIDERS if provider["status"].startswith("proposed")]
    return list(PROVIDERS)


def method_groups(providers):
    groups = {key: [] for key in METHOD_ORDER}
    for provider in providers:
        for method in provider["methods"]:
            if method not in METHODS:
                raise ValueError(f"Unknown method {method!r} in provider {provider['id']}")
            groups[method].append(provider["id"])
    return [(METHODS[key], groups[key]) for key in METHOD_ORDER if groups[key]]


def stats(providers=None):
    providers = list(PROVIDERS) if providers is None else list(providers)
    methods = []
    for key in METHOD_ORDER:
        ids = [provider["id"] for provider in providers if key in provider["methods"]]
        if ids:
            methods.append({"key": key, "label": METHODS[key], "count": len(ids), "providers": ids})
    return {
        "total": len(providers),
        "current": sum(provider["status"] == "current" for provider in providers),
        "proposed": sum(provider["status"].startswith("proposed") for provider in providers),
        "methods": methods,
    }


def payload(providers=None):
    providers = list(PROVIDERS) if providers is None else list(providers)
    return {"stats": stats(providers), "advice": list(GENERAL_ADVICE),
            "providers": [dict(provider) for provider in providers]}


def render_provider(provider):
    lines = [f"{provider['id']} - {provider['name']} [{provider['status']}, {provider['tier']}]"]
    lines.append(f"  Account: {provider['account']}")
    lines.append("  Confirmed checks:")
    lines.extend(f"    - {check}" for check in provider["checks"])
    lines.append(f"  Shared machines: {provider['shared_machine']}")
    lines.append(f"  Sources: {', '.join(provider['sources'])} (reviewed {provider['reviewed']})")
    return "\n".join(lines)


def render_list(providers):
    lines = []
    for provider in providers:
        methods = list(provider["methods"])
        labels = "; ".join(m.split("(")[0].strip() for m in (METHODS[key] for key in methods))
        lines.append(f"{provider['id']} ({provider['name']}) [{provider['status']}]: {labels}")
    lines.append("")
    lines.append("Run --provider ID for checks and shared-machine notes, --methods to group by method, --json for all data.")
    return "\n".join(lines)


def render_methods(providers):
    lines = []
    for label, ids in method_groups(providers):
        lines.append(f"{label}: {', '.join(ids)}")
    lines.append("")
    lines.append("Providers may also use undisclosed fraud, device or behavioral signals.")
    return "\n".join(lines)


def render_advice():
    lines = ["Shared machine/building rules:"]
    lines.extend(f"- {item}" for item in GENERAL_ADVICE)
    return "\n".join(lines)


def markdown(providers=None):
    providers = list(PROVIDERS) if providers is None else list(providers)
    lines = [
        "# Provider account checks",
        "",
        "Generated by `python3 -m relaymind.account_checks --markdown`. Do not edit by hand.",
        "",
        "Only checks stated in the provider reviews in this repository or the open provider PRs are listed. "
        "Providers may also use undisclosed fraud, device or behavioral signals.",
        "",
        "## Shared machine and building rules",
        "",
    ]
    lines.extend(f"- {item}" for item in GENERAL_ADVICE)
    lines.append("")
    lines.append("## Confirmed methods")
    lines.append("")
    for label, ids in method_groups(providers):
        lines.append(f"- **{label}** ({len(ids)}): {', '.join(ids)}")
    lines.append("")
    for status, title in (("current", "Current providers"), ("proposed", "Proposed providers (open PRs)")):
        group = [provider for provider in providers if provider["status"] == status or
                 (status == "proposed" and provider["status"].startswith("proposed"))]
        if not group:
            continue
        lines.append(f"## {title}")
        lines.append("")
        for provider in group:
            lines.append(f"### {provider['name']} (`{provider['id']}`)")
            lines.append("")
            lines.append(f"- Status: {provider['status']}; tier: {provider['tier']}")
            lines.append(f"- Account: {provider['account']}")
            lines.append("- Confirmed checks:")
            lines.extend(f"  - {check}" for check in provider["checks"])
            lines.append(f"- Shared machines: {provider['shared_machine']}")
            lines.append(f"- Sources: {', '.join(provider['sources'])} (reviewed {provider['reviewed']})")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description="List confirmed provider account checks and shared-machine notes")
    parser.add_argument("--provider", help="Show one provider by id")
    parser.add_argument("--methods", action="store_true", help="Group providers by confirmed method")
    parser.add_argument("--json", action="store_true", help="Print the selected providers as JSON")
    parser.add_argument("--markdown", action="store_true", help="Print the generated reference document")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--current", action="store_true", help="Only providers in the current release")
    group.add_argument("--proposed", action="store_true", help="Only providers in open PRs")
    args = parser.parse_args(argv)
    if args.methods and (args.provider or args.markdown):
        parser.error("--methods cannot be combined with --provider or --markdown")
    status = "current" if args.current else "proposed" if args.proposed else None
    try:
        providers = selected(status, args.provider)
    except ValueError as error:
        parser.error(str(error))
    if args.json:
        data = payload(providers)
        data["methods"] = {key: METHODS[key] for key in METHOD_ORDER}
        print(json.dumps(data, indent=2))
        return 0
    if args.markdown:
        print(markdown(providers), end="")
        return 0
    if args.methods:
        print(render_methods(providers))
        return 0
    if args.provider:
        print(render_provider(providers[0]))
        return 0
    print(render_list(providers))
    print()
    print(render_advice())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
