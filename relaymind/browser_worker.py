"""Local, optional Playwright worker. Reads one JSON job from stdin; replies on stdout.

Run on the machine that has the browser, not in WSL. It acts only on a reviewed
site's UI, never on arbitrary instructions from the page or on private APIs.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

MAX_OUTPUT = 1_048_576
BROWSERS = {
    "brave": ("BraveSoftware/Brave-Browser/Application/brave.exe", "brave-browser", "Brave Browser.app"),
    "edge": ("Microsoft/Edge/Application/msedge.exe", "microsoft-edge", "Microsoft Edge.app"),
    "chrome": ("Google/Chrome/Application/chrome.exe", "google-chrome", "Google Chrome.app"),
}


class Refused(Exception):
    def __init__(self, status, *, safety=False, reason=None):
        self.status, self.safety, self.reason = status, safety, reason


def origin(url):
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or 443


def find_browser(name):
    """Find an installed desktop Chromium browser without changing its ordinary profile."""
    windows, linux, mac = BROWSERS[name]
    if os.name == "nt":
        for key in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
            if os.environ.get(key):
                path = Path(os.environ[key]) / windows
                if path.is_file():
                    return str(path)
    elif sys.platform == "darwin":
        path = Path("/Applications") / mac / "Contents/MacOS" / mac.removesuffix(".app")
        if path.is_file():
            return str(path)
    else:
        return shutil.which(linux) or (shutil.which("brave") if name == "brave" else None)
    return None


def browser_options(config):
    name = config.get("browser", "auto")
    options = {"headless": False, "accept_downloads": False}
    engine = "chromium"
    if name == "auto":
        for candidate in ("brave", "edge", "chrome"):
            if path := find_browser(candidate):
                name, options["executable_path"] = candidate, path
                break
        else:
            raise Refused(403, reason="browser_missing")
    elif name in BROWSERS:
        path = find_browser(name)
        if not path:
            raise Refused(403, reason="browser_missing")
        options["executable_path"] = path
    elif name == "custom":
        path = os.environ.get("OCTOPUS_RELAY_BROWSER_EXECUTABLE")
        if not path or not Path(path).is_file():
            raise Refused(403, reason="browser_missing")
        options["executable_path"] = path
    elif name in ("firefox", "webkit"):
        engine = name  # Playwright's own installed browser, not an everyday profile.
    elif name != "chromium":
        raise Refused(403, reason="browser_unknown")
    if engine == "chromium":
        options["chromium_sandbox"] = True
        # Keep the installed browser's ordinary credential storage and safety features.
        options["ignore_default_args"] = ["--enable-automation", "--password-store=basic", "--use-mock-keychain",
                                          "--disable-client-side-phishing-detection",
                                          "--unsafely-disable-devtools-self-xss-warnings"]
        args = ["--disable-blink-features=AutomationControlled"]
        if not config.get("hardware_acceleration", False):
            args.append("--disable-gpu")
        options["args"] = args
    elif engine == "firefox" and not config.get("hardware_acceleration", False):
        options["firefox_user_prefs"] = {"layers.acceleration.disabled": True}
    return name, engine, options


def profile_path(name, config):
    root = Path((os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") if os.name == "nt" else
                os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    # Browser sessions are separated by origin and browser; never reuse the person's own profile.
    key = hashlib.sha256(repr(origin(config["url"])).encode()).hexdigest()[:24]
    return root / "octopus-relay" / "browser-profiles" / name / key


@contextmanager
def profile_lock(profile):
    """Hold an OS lock for one persistent profile so two workers cannot corrupt it."""
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = profile.with_name(profile.name + ".lock")
    handle = open(lock, "a+b")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError:
                raise Refused(503, reason="profile_busy") from None
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError:
                raise Refused(503, reason="profile_busy") from None
        yield
    finally:
        try:
            if locked:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def shown(locator):
    """Only elements a person can see count; hidden or offscreen copies are ignored."""
    return [item for item in locator.all() if item.is_visible()]


def visible(page, selector):
    return bool(shown(page.locator(selector)))


def assert_route(page, config):
    if origin(page.url) != origin(config["url"]):
        raise Refused(403, safety=True, reason="origin_changed")
    selectors = config["selectors"]
    if visible(page, selectors["paid"]):
        raise Refused(402, safety=True, reason="paid_indicator")
    if visible(page, selectors["quota"]):
        raise Refused(429, reason="quota_indicator")
    if visible(page, selectors["blocked"]):
        raise Refused(403, reason="blocked_indicator")
    if not visible(page, selectors["free"]):
        raise Refused(403, safety=True, reason="free_indicator_missing")
    models = shown(page.locator(selectors["model"]))
    if not models:
        raise Refused(403, safety=True, reason="model_label_missing")
    if len(models) != 1:
        raise Refused(403, safety=True, reason="model_label_not_unique")
    if models[0].inner_text().strip() != config["model_label"]:
        raise Refused(403, safety=True, reason="model_label_mismatch")


def check_unexpected(alerts, context):
    if alerts and alerts.get("dialog"):
        raise Refused(403, safety=True, reason="dialog")
    if alerts and alerts.get("popup"):
        raise Refused(403, safety=True, reason="popup")
    if context is not None and len(context.pages) > 1:
        for extra in context.pages[1:]:
            try:
                extra.close()
            except Exception:
                pass
        raise Refused(403, safety=True, reason="extra_window")


def ask(page, config, prompt, *, clock=time.monotonic, sleep=time.sleep, alerts=None, context=None):
    """Use a fresh conversation. Require explicit completion evidence, not merely quiet text."""
    selectors = config["selectors"]
    check_unexpected(alerts, context)
    page.goto(config["url"], wait_until="domcontentloaded", timeout=30_000)
    check_unexpected(alerts, context)
    if origin(page.url) != origin(config["url"]):
        raise Refused(403, safety=True, reason="origin_changed")
    try:
        page.locator(selectors["composer"]).wait_for(state="visible", timeout=30_000)
    except Exception:
        # Missing composer may be a login, a changed UI, or a quota wall. No prompt has left.
        assert_route(page, config)
        raise Refused(403, reason="composer_missing") from None
    assert_route(page, config)
    check_unexpected(alerts, context)
    answers = page.locator(selectors["answer"])
    if shown(answers) or visible(page, selectors["busy"]) or visible(page, selectors["complete"]):
        # Avoid stale answers and sharing context between unrelated projects.
        reason = "stale_answer" if shown(answers) else "stale_completion"
        raise Refused(403, safety=True, reason=reason)
    page.locator(selectors["composer"]).fill(prompt, timeout=10_000)
    check_unexpected(alerts, context)
    assert_route(page, config)
    page.locator(selectors["send"]).click(timeout=10_000)
    check_unexpected(alerts, context)

    deadline = clock() + config.get("timeout_seconds", 900)
    previous, stable_since = None, None
    while clock() < deadline:
        check_unexpected(alerts, context)
        if origin(page.url) != origin(config["url"]):
            raise Refused(403, safety=True, reason="origin_changed")
        assert_route(page, config)
        present = shown(answers)
        if len(present) == 1:
            answer = present[0]
            complete = visible(page, selectors["complete"])
            busy = visible(page, selectors["busy"])
            content = answer.inner_text()
            if len(content.encode()) > MAX_OUTPUT:
                raise Refused(502, reason="answer_too_large")
            if content.strip() and complete and not busy:
                if content != previous or stable_since is None:
                    previous, stable_since = content, clock()
                elif clock() - stable_since >= 3:
                    check_unexpected(alerts, context)
                    assert_route(page, config)
                    return content
            else:
                stable_since = None
        elif len(present) > 1:
            raise Refused(403, safety=True, reason="multiple_answers")
        sleep(0.5)
    # Do not mistake a paused/thinking or truncated response for finished output.
    raise Refused(504, reason="answer_timeout")


def prepare_page(context):
    """Use one page and close tabs restored from a previous manual browser session."""
    pages = list(context.pages)
    page = pages[0] if pages else context.new_page()
    for extra in pages[1:]:
        try:
            extra.close()
        except Exception:
            pass
    return page


def run(job):
    config = job["config"]
    name, engine, options = browser_options(config)
    profile = profile_path(name, config)
    if job.get("login") and options.get("executable_path"):
        # Open the installed browser normally for manual sign-up/sign-in. Playwright's
        # automation flags and fresh context can make account providers stall their
        # login page; the normal browser uses the same isolated persistent profile.
        with profile_lock(profile):
            try:
                process = subprocess.Popen(
                    [options["executable_path"], f"--user-data-dir={profile}", "--no-first-run", config["url"]],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    cwd=str(Path(options["executable_path"]).parent),
                )
                process.wait()
            except OSError:
                raise Refused(403, reason="browser_start_failed") from None
        return {"ok": True}
    from playwright.sync_api import sync_playwright
    with profile_lock(profile), sync_playwright() as playwright:
        context = getattr(playwright, engine).launch_persistent_context(str(profile), **options)
        try:
            page = prepare_page(context)
            alerts = {"dialog": False, "popup": False}

            def on_dialog(dialog):
                alerts["dialog"] = True
                try:
                    dialog.dismiss()
                except Exception:
                    pass

            def on_page(new_page):
                if new_page is not page:
                    alerts["popup"] = True
                    try:
                        new_page.close()
                    except Exception:
                        pass

            page.on("dialog", on_dialog)
            context.on("page", on_page)
            if job.get("login"):
                # Only a person signs in. Closing the window saves the separate session.
                page.goto(config["url"], wait_until="domcontentloaded")
                while context.pages:
                    time.sleep(0.5)
                return {"ok": True}
            return {"output": ask(page, config, job["prompt"], alerts=alerts, context=context)}
        finally:
            try:
                context.close()
            except Exception:
                pass


def main():
    try:
        job = json.load(sys.stdin)
        response = run(job)
    except Refused as error:
        response = {"status": error.status, "safety": error.safety}
        if error.reason:
            response["reason"] = error.reason
    except ImportError:
        response = {"status": 403}
    except Exception:
        # Playwright exceptions can contain prompts or URL tokens. Never return/log them.
        response = {"status": 502}
    print(json.dumps(response, ensure_ascii=True))


if __name__ == "__main__":
    main()
