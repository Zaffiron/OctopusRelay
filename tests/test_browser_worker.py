"""No live chat service is contacted; a UI shim simulates generation and refusal."""
import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from relaymind.browser_adapter import BrowserAdapter, browser_config, call_worker, worker_environment
from relaymind import browser_worker
from relaymind.browser_worker import Refused, ask, browser_options, profile_lock
from relaymind.cloud_config import routes_from
from relaymind.providers import ProviderError, Request, RouteSafetyError, policy_rejection


def route_review(provider):
    return {
        "provider": provider, "account": "reviewed-test-account", "model": "example/text:free",
        "pricing": {"reference": "test pricing evidence", "valid_until": 4_000_000_000,
                    "provider_enforced_free_only": True},
        "privacy": {"reference": "test privacy review", "valid_until": 4_000_000_000,
                    "no_sale": True, "automation_allowed": True, "approved_classification": "public"},
        "token_limits": {"prompt": 4096, "completion": 128},
        "quotas": {"requests": {"limit": 10, "window_seconds": 60},
                   "tokens": {"limit": 100_000, "window_seconds": 60}},
    }


def config():
    return {"url": "https://example.com/new-chat", "model_label": "Example Free",
            "selectors": {key: key for key in ("composer", "send", "answer", "complete", "busy",
                                               "quota", "blocked", "free", "paid", "model")},
            "timeout_seconds": 10}


def entry():
    result = route_review("browser-example")
    result["browser"] = config()
    result["quotas"].pop("tokens")
    return result


class Page:
    def __init__(self, *, quota=False, paid=False, stale=False, never_done=False, wrong_model=False,
                 blocked=False, redirect_to=None, redirect_after_click=None, paid_after=None,
                 blocked_after=None, wrong_model_after=None, alert_after=None, popup_after=None,
                 hidden_models=False, hidden_answers=False):
        self.url = config()["url"]
        self.now = 0
        self.sent = 0
        self.prompt = None
        self.alerts = {"dialog": False, "popup": False}
        self.quota, self.paid, self.stale = quota, paid, stale
        self.never_done, self.wrong_model, self.blocked = never_done, wrong_model, blocked
        self.hidden_models, self.hidden_answers = hidden_models, hidden_answers
        self.redirect_to, self.redirect_after_click = redirect_to, redirect_after_click
        self.paid_after, self.blocked_after = paid_after, blocked_after
        self.wrong_model_after, self.alert_after, self.popup_after = wrong_model_after, alert_after, popup_after

    def goto(self, url, **kwargs):
        self.url = self.redirect_to or url

    def locator(self, selector):
        return Locator(self, selector)

    def sleep(self, seconds):
        self.now += seconds
        if self.alert_after is not None and self.now >= self.alert_after:
            self.alerts["dialog"] = True
        if self.popup_after is not None and self.now >= self.popup_after:
            self.alerts["popup"] = True


class Hidden:
    def is_visible(self):
        return False


class Locator:
    def __init__(self, page, selector):
        self.page, self.selector = page, selector
        self.first = self

    def count(self):
        if self.selector == "answer":
            return int(bool(self.page.sent or self.page.stale))
        return 1

    def all(self):
        items = [self] * self.count()
        if self.selector == "model" and self.page.hidden_models:
            items.append(Hidden())
        if self.selector == "answer" and self.page.hidden_answers and self.page.sent:
            items.append(Hidden())
        return items

    def is_visible(self):
        p = self.page
        paid = p.paid or (p.paid_after is not None and p.now >= p.paid_after)
        blocked = p.blocked or (p.blocked_after is not None and p.now >= p.blocked_after)
        return {"quota": p.quota, "paid": paid, "blocked": blocked,
                "free": True, "model": True, "composer": True, "send": True,
                "busy": bool(p.sent and (p.now < 5 or p.never_done)),
                "complete": bool(p.sent and p.now >= 5 and not p.never_done),
                "answer": bool(p.sent or p.stale)}[self.selector]

    def inner_text(self):
        if self.selector == "model":
            wrong = self.page.wrong_model or (self.page.wrong_model_after is not None
                                              and self.page.now >= self.page.wrong_model_after)
            return "Different Model" if wrong else "Example Free"
        # Long pause while reasoning, then finish. The partial answer must not be accepted.
        return "partial" if self.page.now < 5 else "full response"

    def wait_for(self, **kwargs):
        return None

    def fill(self, text, **kwargs):
        self.page.prompt = text

    def click(self, **kwargs):
        self.page.sent += 1
        if self.page.redirect_after_click:
            self.page.url = self.page.redirect_after_click


class BrowserWorkerTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("OCTOPUS_RELAY_TEST_CHROMIUM"),
                         "Set OCTOPUS_RELAY_TEST_CHROMIUM to test in a real browser")
    def test_real_browser_fixture(self):
        from playwright.sync_api import sync_playwright
        html = """<!doctype html><div id="free">Free</div><div id="model">Example Free</div>
        <textarea id="composer"></textarea><button id="send">Send</button><div id="replies"></div>
        <script>
        document.querySelector("#send").onclick = () => {
          document.querySelector("#replies").innerHTML =
            '<div id="busy">Thinking</div><div id="answer">partial</div>';
          setTimeout(() => {
            document.querySelector("#answer").textContent = "the full answer";
            document.querySelector("#busy").remove();
            document.querySelector("#replies").insertAdjacentHTML("beforeend", '<div id="complete">Finished</div>');
          }, 1200);
        };
        </script>"""
        recipe = config()
        recipe["selectors"] = {key: "#" + key for key in recipe["selectors"]}
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=os.environ["OCTOPUS_RELAY_TEST_CHROMIUM"])
            try:
                page = browser.new_page()
                # Serve synthetic HTML through Playwright, never through a live provider.
                page.route("**/*", lambda route: route.fulfill(
                    status=200, content_type="text/html", body=html))
                self.assertEqual(ask(page, recipe, "test prompt"), "the full answer")
            finally:
                browser.close()


    @unittest.skipUnless(os.environ.get("OCTOPUS_RELAY_TEST_CHROMIUM"),
                         "Set OCTOPUS_RELAY_TEST_CHROMIUM to test in a real browser")
    def test_real_browser_streaming_refusals_and_events(self):
        from playwright.sync_api import sync_playwright

        def html(body):
            return f"""<!doctype html><div id="free">Free</div>
            <div id="model">Example Free</div><textarea id="composer"></textarea>
            <button id="send">Send</button><div id="replies"></div><script>{body}</script>"""

        stream = html("""
          let chunk = 0, timer;
          document.querySelector('#send').onclick = () => {
            document.querySelector('#replies').innerHTML =
              '<div id="busy">Thinking</div><div id="answer">chunk 0</div>';
            timer = setInterval(() => {
              chunk += 1;
              document.querySelector('#answer').textContent = 'chunk ' + chunk;
              if (chunk === 5) {
                clearInterval(timer);
                document.querySelector('#busy').remove();
                document.querySelector('#replies').insertAdjacentHTML('beforeend', '<div id="complete">Finished</div>');
              }
            }, 250);
          };""")
        paid_later = html("""
          document.querySelector('#send').onclick = () => {
            document.querySelector('#replies').innerHTML =
              '<div id="busy">Thinking</div><div id="answer">partial</div>';
            setTimeout(() => document.querySelector('#replies').insertAdjacentHTML('beforeend', '<div id="paid">Upgrade</div>'), 300);
          };""")
        expired_later = html("""
          document.querySelector('#send').onclick = () => {
            document.querySelector('#replies').innerHTML =
              '<div id="busy">Thinking</div><div id="answer">partial</div>';
            setTimeout(() => document.querySelector('#replies').insertAdjacentHTML('beforeend', '<div id="blocked">Sign in</div>'), 300);
          };""")
        wrong_model = html("""document.querySelector('#model').textContent = 'Paid Model';""")
        quota_wall = html("""document.querySelector('#replies').insertAdjacentHTML('afterbegin', '<div id="quota">Quota reached</div>');""")
        alert_page = html("""document.querySelector('#send').onclick = () => alert('unexpected');""")
        popup_page = html("""document.querySelector('#send').onclick = () => window.open('about:blank', '_blank');""")
        recipe = config()
        recipe["selectors"] = {key: "#" + key for key in recipe["selectors"]}

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.environ["OCTOPUS_RELAY_TEST_CHROMIUM"])
            try:
                def make(body):
                    context = browser.new_context()
                    page = context.new_page()
                    context.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html", body=body))
                    return context, page

                context, page = make(stream)
                self.assertEqual(ask(page, recipe, "test prompt"), "chunk 5")
                context.close()

                for body, status, safety in ((paid_later, 402, True), (expired_later, 403, False),
                                             (wrong_model, 403, True), (quota_wall, 429, False)):
                    with self.subTest(body=body):
                        context, page = make(body)
                        with self.assertRaises(Refused) as raised:
                            ask(page, recipe, "test prompt")
                        self.assertEqual((raised.exception.status, raised.exception.safety), (status, safety))
                        context.close()

                context, page = make(alert_page)
                alerts = {"dialog": False, "popup": False}
                page.on("dialog", lambda dialog: (alerts.__setitem__("dialog", True), dialog.dismiss()))
                with self.assertRaises(Refused) as raised:
                    ask(page, recipe, "test prompt", alerts=alerts)
                self.assertEqual((raised.exception.status, raised.exception.safety), (403, True))
                context.close()

                context, page = make(popup_page)
                alerts = {"dialog": False, "popup": False}

                def on_page(new_page):
                    if new_page is not page:
                        alerts["popup"] = True
                        new_page.close()

                context.on("page", on_page)
                with self.assertRaises(Refused) as raised:
                    ask(page, recipe, "test prompt", alerts=alerts, context=context)
                self.assertEqual((raised.exception.status, raised.exception.safety), (403, True))
                context.close()
            finally:
                browser.close()

    def invoke_page(self, page):
        return ask(page, config(), "test prompt", clock=lambda: page.now, sleep=page.sleep, alerts=page.alerts)

    def test_auto_prefers_brave_and_disables_gpu(self):
        with patch("relaymind.browser_worker.find_browser", side_effect=lambda name: "/path/" + name):
            name, engine, options = browser_options({})
        self.assertEqual((name, engine), ("brave", "chromium"))
        self.assertEqual(options["args"], ["--disable-blink-features=AutomationControlled", "--disable-gpu"])
        self.assertIn("--enable-automation", options["ignore_default_args"])
        self.assertTrue(options["chromium_sandbox"])

    def test_edge_fallback_and_explicit_hardware_setting(self):
        with patch("relaymind.browser_worker.find_browser", side_effect=lambda name: "/edge" if name == "edge" else None):
            name, engine, options = browser_options({"hardware_acceleration": True})
        self.assertEqual(name, "edge")
        self.assertEqual(options["args"], ["--disable-blink-features=AutomationControlled"])
        self.assertEqual(browser_options({"browser": "firefox"})[1], "firefox")

    def test_login_opens_installed_browser_without_playwright(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "profile"
            options = {"executable_path": "/browser/brave"}
            process = SimpleNamespace(wait=lambda: 0)
            with patch("relaymind.browser_worker.browser_options", return_value=("brave", "chromium", options)), \
                    patch("relaymind.browser_worker.profile_path", return_value=profile), \
                    patch("relaymind.browser_worker.subprocess.Popen", return_value=process) as start:
                self.assertEqual(browser_worker.run({"config": config(), "login": True}), {"ok": True})
            self.assertEqual(start.call_args.args[0], ["/browser/brave", f"--user-data-dir={profile}",
                                                      "--no-first-run", config()["url"]])
            self.assertEqual(start.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(start.call_args.kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(start.call_args.kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(start.call_args.kwargs["cwd"], str(Path("/browser/brave").parent))

    def test_complete_response_not_early_pause(self):
        page = Page()
        self.assertEqual(self.invoke_page(page), "full response")
        self.assertGreaterEqual(page.now, 8)
        self.assertEqual(page.sent, 1)
        self.assertEqual(page.prompt, "test prompt")

    def test_never_done_fails_without_partial_response_or_second_send(self):
        page = Page(never_done=True)
        with self.assertRaises(Refused) as raised:
            self.invoke_page(page)
        self.assertEqual(raised.exception.status, 504)
        self.assertEqual(page.sent, 1)

    def test_refuses_quota_paid_stale_wrong_model_and_login_before_submission(self):
        for kwargs, status, why in [({"quota": True}, 429, "quota_indicator"), ({"paid": True}, 402, "paid_indicator"),
                                    ({"stale": True}, 403, "stale_answer"), ({"wrong_model": True}, 403, "model_label_mismatch"),
                                    ({"blocked": True}, 403, "blocked_indicator")]:
            with self.subTest(kwargs=kwargs):
                page = Page(**kwargs)
                with self.assertRaises(Refused) as raised:
                    self.invoke_page(page)
                self.assertEqual((raised.exception.status, raised.exception.reason), (status, why))
                self.assertEqual(page.sent, 0)
                self.assertIsNone(page.prompt)

    def test_hidden_copies_do_not_count_as_a_second_model_or_answer(self):
        page = Page(hidden_models=True, hidden_answers=True)
        self.assertEqual(self.invoke_page(page), "full response")
        self.assertEqual(page.sent, 1)

    def test_safety_refusals_name_the_check_that_failed(self):
        for kwargs, why in [({"alert_after": 1}, "dialog"), ({"popup_after": 1}, "popup"),
                            ({"wrong_model_after": 1}, "model_label_mismatch")]:
            page = Page(**kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(Refused) as raised:
                self.invoke_page(page)
            self.assertEqual((raised.exception.status, raised.exception.safety, raised.exception.reason),
                             (403, True, why))
        page = Page()
        context = SimpleNamespace(pages=[page, SimpleNamespace(close=lambda: None)])
        with self.assertRaises(Refused) as raised:
            ask(page, config(), "test prompt", clock=lambda: page.now, sleep=page.sleep,
                alerts=page.alerts, context=context)
        self.assertEqual(raised.exception.reason, "extra_window")

    def test_cross_origin_redirect_and_query_urls_are_refused(self):
        page = Page(redirect_to="https://evil.example/chat")
        with self.assertRaises(Refused) as raised:
            self.invoke_page(page)
        self.assertEqual((raised.exception.status, raised.exception.safety), (403, True))
        self.assertEqual(page.sent, 0)
        for url in ("https://example.com/new-chat?token=secret", "https://example.com/new-chat?x=1",
                    "https://example.com/new-chat#x"):
            raw = entry()
            raw["browser"]["url"] = url
            with self.subTest(url=url), self.assertRaises(ValueError):
                routes_from([raw], lambda _: None)

    def test_dialog_popup_redirect_and_session_changes_are_refused(self):
        for kwargs in ({"alert_after": 1}, {"popup_after": 1}):
            page = Page(**kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(Refused) as raised:
                self.invoke_page(page)
            self.assertEqual((raised.exception.status, raised.exception.safety), (403, True))
            self.assertEqual(page.sent, 1)
        page = Page(redirect_after_click="https://evil.example/chat")
        with self.assertRaises(Refused) as raised:
            self.invoke_page(page)
        self.assertEqual((raised.exception.status, raised.exception.safety), (403, True))
        self.assertEqual(page.sent, 1)
        page = Page()
        extra = SimpleNamespace(closed=False, close=lambda: None)
        closed = []
        extra.close = lambda: closed.append(True)
        context = SimpleNamespace(pages=[page, extra])
        with self.assertRaises(Refused) as raised:
            ask(page, config(), "test prompt", clock=lambda: page.now, sleep=page.sleep,
                alerts=page.alerts, context=context)
        self.assertEqual((raised.exception.status, raised.exception.safety), (403, True))
        self.assertEqual((page.sent, closed), (0, [True]))

    def test_session_expiry_and_paid_or_model_change_during_generation(self):
        for kwargs, status, safety in (({"blocked_after": 1}, 403, False),
                                       ({"paid_after": 1}, 402, True),
                                       ({"wrong_model_after": 1}, 403, True)):
            page = Page(**kwargs)
            with self.subTest(kwargs=kwargs), self.assertRaises(Refused) as raised:
                self.invoke_page(page)
            self.assertEqual((raised.exception.status, raised.exception.safety), (status, safety))
            self.assertEqual(page.sent, 1)

    def test_review_integration_and_no_paid_or_unreviewed_route(self):
        raw = entry()
        route, = routes_from([raw], lambda _: None)
        self.assertIsInstance(route.adapter, BrowserAdapter)
        self.assertEqual(policy_rejection(route, Request("a", "public"), 1), None)
        self.assertEqual(policy_rejection(route, Request("a", "private"), 1), "classification_not_approved")
        for mutate in (
            lambda r: r["pricing"].update(provider_enforced_free_only=False),
            lambda r: r["browser"].update(url="http://example.com"),
            lambda r: r["quotas"].update(tokens={"limit": 100, "window_seconds": 60}),
            lambda r: r["browser"]["selectors"].pop("complete"),
            lambda r: r.update(plan_format="json_schema"),
        ):
            with self.subTest(mutate=mutate):
                invalid = copy.deepcopy(raw)
                mutate(invalid)
                with self.assertRaises(ValueError):
                    routes_from([invalid], lambda _: None)
        without_permission = copy.deepcopy(raw)
        without_permission["privacy"]["automation_allowed"] = False
        allowed, = routes_from([without_permission], lambda _: None)
        self.assertEqual(policy_rejection(allowed, Request("a", "public"), 1), None)
        other = copy.deepcopy(raw)
        other["provider"] = "browser-alias"
        with self.assertRaises(ValueError):
            routes_from([raw, other], lambda _: None)

    def test_adapter_normalizes_structured_response_and_errors(self):
        route, = routes_from([entry()], lambda _: None)
        with patch("relaymind.browser_adapter.call_worker", return_value={"output": '```json\n{"changes": []}\n```'}) as call:
            result = route.adapter.invoke(route.model, Request("work", "public", "code"))
        self.assertEqual(json.loads(result.output), {"changes": []})
        self.assertIn("Return only one JSON object", call.call_args.kwargs["prompt"])
        self.assertIn("work", call.call_args.kwargs["prompt"])
        with self.assertRaises(RouteSafetyError):
            route.adapter.invoke("unreviewed model", Request("work", "public"))

    def test_worker_prompt_is_not_command_line_argument_and_env_is_scrubbed(self):
        worker = SimpleNamespace(returncode=0, stdout=b'{"output":"answer"}')
        environment = {"PATH": os.environ.get("PATH", ""), "FLOPMESH_KEY": "leak", "DL_API_KEY": "leak2",
                       "CLOUDFLARE_AUTH_TOKEN": "leak3", "GITHUB_PAT": "leak4", "SSH_AUTH_SOCK": "sock",
                       "OCTOPUS_RELAY_BROWSER_EXECUTABLE": "/browser"}
        self.assertEqual(set(worker_environment(environment)), {"PATH", "OCTOPUS_RELAY_BROWSER_EXECUTABLE"})
        with patch.dict(os.environ, environment, clear=True), \
                patch("relaymind.browser_adapter.worker_command", return_value=["python", "worker.py"]), \
                patch("relaymind.browser_adapter.subprocess.run", return_value=worker) as run:
            self.assertEqual(call_worker(config(), prompt="private prompt"), {"output": "answer"})
            passed = run.call_args.kwargs["env"]
        self.assertEqual(set(passed), {"PATH", "OCTOPUS_RELAY_BROWSER_EXECUTABLE"})
        self.assertEqual(run.call_args.args[0], ["python", "worker.py"])
        self.assertEqual(json.loads(run.call_args.kwargs["input"])["prompt"], "private prompt")
        worker.stdout = b'{"status":429}'
        with patch("relaymind.browser_adapter.worker_command", return_value=["python", "worker.py"]), \
                patch("relaymind.browser_adapter.subprocess.run", return_value=worker):
            with self.assertRaises(ProviderError) as raised:
                call_worker(config(), prompt="test")
        self.assertEqual(raised.exception.status, 429)
        self.assertIsNone(raised.exception.retry_after)
        for raw, why in ((b'{"status":403,"safety":true,"reason":"model_label_mismatch"}', "model_label_mismatch"),
                         (b'{"status":403,"safety":true,"reason":"page text with spaces"}', None)):
            worker.stdout = raw
            with patch("relaymind.browser_adapter.worker_command", return_value=["python", "worker.py"]), \
                    patch("relaymind.browser_adapter.subprocess.run", return_value=worker):
                with self.assertRaises(RouteSafetyError) as raised:
                    call_worker(config(), prompt="test")
            self.assertEqual(raised.exception.reason, why)
        with patch("relaymind.browser_adapter.worker_command", return_value=["python", "worker.py"]), \
                patch("relaymind.browser_adapter.subprocess.run",
                      side_effect=subprocess.TimeoutExpired(["python", "worker.py"], 1)):
            with self.assertRaises(ProviderError) as raised:
                call_worker(config(), prompt="test")
        self.assertIsNone(raised.exception.status)
        worker = SimpleNamespace(returncode=1, stdout=b"")
        with patch("relaymind.browser_adapter.worker_command", return_value=["python", "worker.py"]), \
                patch("relaymind.browser_adapter.subprocess.run", return_value=worker):
            with self.assertRaises(ProviderError) as raised:
                call_worker(config(), prompt="test")
        self.assertEqual(raised.exception.status, 502)

    @unittest.skipUnless(os.environ.get("OCTOPUS_RELAY_TEST_WINDOWS_WORKER"),
                         "Set OCTOPUS_RELAY_TEST_WINDOWS_WORKER to test the WSL to Windows worker pipe")
    def test_windows_worker_pipe_round_trip(self):
        raw = config()
        raw["browser"] = "not-a-browser"
        with self.assertRaises(ProviderError) as raised:
            call_worker(raw, prompt="x")
        self.assertEqual(raised.exception.status, 403)

    def test_restored_tabs_are_closed_before_asking(self):
        closed = []
        extra = SimpleNamespace(close=lambda: closed.append("extra"))
        page = SimpleNamespace(close=lambda: closed.append("page"))
        context = SimpleNamespace(pages=[page, extra])
        self.assertIs(browser_worker.prepare_page(context), page)
        self.assertEqual(closed, ["extra"])

    def test_profile_lock_blocks_concurrent_access_and_releases(self):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "browser-profile"
            with profile_lock(profile):
                with self.assertRaises(Refused) as raised:
                    with profile_lock(profile):
                        pass
                self.assertEqual(raised.exception.status, 503)
            with profile_lock(profile):
                pass


if __name__ == "__main__":
    unittest.main()
