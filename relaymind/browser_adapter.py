"""A reviewed browser route uses the ordinary Relay adapter contract.

The browser process is optional. On Windows Relay runs in WSL, but the worker
runs with Windows Python on the Windows desktop; prompts travel over stdin.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from .browser_worker import BROWSERS, MAX_OUTPUT, origin
from .cloud_adapters import FENCED, STRUCTURED, SYSTEM_MESSAGE
from .providers import ProviderError, Result, RouteSafetyError
from .repository import inside_windows

SELECTORS = frozenset({"composer", "send", "answer", "complete", "busy", "quota",
                       "blocked", "paid", "free", "model"})
BROWSER_NAMES = frozenset(BROWSERS) | {"auto", "chromium", "firefox", "webkit", "custom"}
SENSITIVE_ENV_PARTS = frozenset({
    "KEY", "KEYS", "TOKEN", "TOKENS", "SECRET", "SECRETS", "PASSWORD", "PASSWD",
    "CREDENTIAL", "CREDENTIALS", "PAT", "AUTH",
})


def worker_environment(environ=None):
    """Keep secrets out of the browser process, including names ending in _KEY."""
    environ = os.environ if environ is None else environ
    kept = {}
    for name, value in environ.items():
        parts = {part for part in re.split(r"[^A-Z0-9]+", name.upper()) if part}
        if parts & SENSITIVE_ENV_PARTS:
            continue
        kept[name] = value
    return kept


def browser_config(config):
    if not isinstance(config, dict) or set(config) - {
            "browser", "hardware_acceleration", "url", "model_label", "selectors", "timeout_seconds"}:
        raise ValueError("Invalid browser worker settings")
    url = urlsplit(config["url"])
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.query or url.fragment or url.port not in (None, 443)
            or not re.fullmatch(r"[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", url.hostname)):
        raise ValueError("A browser worker requires a reviewed HTTPS chat URL without query parameters")
    if config.get("browser", "auto") not in BROWSER_NAMES:
        raise ValueError("Unknown browser choice")
    if type(config.get("hardware_acceleration", False)) is not bool:
        raise ValueError("Hardware acceleration must be true or false")
    timeout = config.get("timeout_seconds", 900)
    if type(timeout) is not int or not 10 <= timeout <= 1800:
        raise ValueError("Browser answer timeout must be 10–1800 seconds")
    if not isinstance(config["model_label"], str) or not config["model_label"].strip():
        raise ValueError("Browser worker needs the exact displayed model label")
    selectors = config["selectors"]
    if not isinstance(selectors, dict) or set(selectors) != SELECTORS or any(
            not isinstance(value, str) or not value.strip() or len(value) > 500
            for value in selectors.values()):
        raise ValueError("Browser worker needs reviewed selectors for every UI state")
    return config


def worker_command():
    script = Path(__file__).with_name("browser_worker.py").resolve()
    if inside_windows():
        launcher = shutil.which("py.exe")
        if not launcher:
            raise ProviderError(403)
        try:
            windows_script = subprocess.check_output(["wslpath", "-w", str(script)], text=True).strip()
        except (OSError, subprocess.CalledProcessError):
            raise ProviderError(403) from None
        return [launcher, "-3", windows_script]
    return [sys.executable, str(script)]


def call_worker(config, *, prompt=None, login=False):
    job = {"config": config, "login": login}
    if prompt is not None:
        job["prompt"] = prompt
    # No API key or prompt on the command line. No shell. No browser-driver output in logs.
    env = worker_environment()
    try:
        process = subprocess.run(worker_command(), input=json.dumps(job).encode(), capture_output=True,
                                 timeout=None if login else config.get("timeout_seconds", 900) + 120,
                                 env=env)
        if process.returncode or len(process.stdout) > 6 * MAX_OUTPUT:
            raise ProviderError(502)
        response = json.loads(process.stdout)
        if not isinstance(response, dict):
            raise ProviderError(502)
    except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError):
        raise ProviderError() from None
    if response.get("safety") is True:
        why = response.get("reason")
        # Only a short local code from the worker may be shown; never a page text or URL.
        safe = why if isinstance(why, str) and re.fullmatch(r"[a-z][a-z_]{1,39}", why) else None
        raise RouteSafetyError(reason=safe)
    if "status" in response:
        status = response["status"]
        raise ProviderError(status if type(status) is int and 400 <= status <= 599 else 502)
    return response


class BrowserAdapter:
    def __init__(self, *, config, model, prompt_token_limit, completion_token_limit, **unused):
        self.config = browser_config(config)
        self.model = model
        self.prompt_limit = prompt_token_limit
        self.completion_limit = completion_token_limit

    def estimate_usage(self, request):
        return {"requests": 1}

    def invoke(self, model, request):
        if model != self.model:
            raise RouteSafetyError()
        structured = STRUCTURED.get(request.kind)
        instructions = structured[0] if structured else SYSTEM_MESSAGE
        if structured:
            instructions += "\nReturn only one JSON object matching this schema:\n" + json.dumps(structured[1])
        prompt = instructions + "\n\n=== Task ===\n" + request.text
        if len(request.text.encode()) > self.prompt_limit:
            raise ProviderError(400)
        response = call_worker(self.config, prompt=prompt)
        content = response.get("output")
        if not isinstance(content, str) or not content.strip() or len(content.encode()) > min(MAX_OUTPUT, self.completion_limit * 4):
            raise ProviderError(502)
        if structured:
            content = FENCED.sub(r"\1", content)
        elif not content.endswith("\n"):
            content += "\n"
        return Result(content.encode())

    def login(self):
        if call_worker(self.config, login=True).get("ok") is not True:
            raise ProviderError(403)


def main():
    from .settings import Settings
    parser = argparse.ArgumentParser(description="Sign into a reviewed browser worker's separate profile")
    parser.add_argument("provider", help="Configured browser-<service> provider")
    parser.add_argument("--provider-config", help="Reviewed services JSON file, if not the default")
    args = parser.parse_args()
    try:
        routes = Settings(services=args.provider_config).routes()
        matches = [r for r in routes if r.provider == args.provider and r.provider.startswith("browser-")]
        if len(matches) != 1:
            parser.error("Configure the browser service first")
        matches[0].adapter.login()
    except (ValueError, ProviderError, OSError):
        parser.error("Unable to open the login window. Check the browser installation and Playwright setup.")


if __name__ == "__main__":
    main()
