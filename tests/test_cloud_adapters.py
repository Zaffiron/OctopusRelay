import io
import json
import os
import subprocess
import tempfile
import unittest
from email.message import Message
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from relaymind.__main__ import main
from relaymind.cloud_adapters import RejectRedirects, retry_after
from relaymind.cloud_config import load_cloud_routes
from relaymind.controller import controller


def route_review(provider):
    entry = {
        "provider": provider, "account": "reviewed-test-account",
        "model": "example-groq" if provider == "groq" else "example/text:free",
        "pricing": {"reference": "test pricing evidence", "valid_until": 4_000_000_000,
                    "provider_enforced_free_only": True},
        "privacy": {"reference": "test privacy review", "valid_until": 4_000_000_000,
                    "no_sale": True, "automation_allowed": True, "approved_classification": "public"},
        "token_limits": {"prompt": 4096, "completion": 128},
        "quotas": {"requests": {"limit": 10, "window_seconds": 60},
                   "tokens": {"limit": 100_000, "window_seconds": 60}},
        "priority": 10 if provider == "groq" else 0,
    }
    if provider == "openrouter":
        entry["endpoint"] = "example/verified-endpoint"
    return entry


class FakeResponse(io.BytesIO):
    def __init__(self, body, headers=None):
        super().__init__(json.dumps(body).encode())
        self.headers = headers or Message()


class CloudAdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = tmp.name
        self.config = Path(tmp.name, "routes.json")
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "commit", "--allow-empty", "-qm", "base"], cwd=self.repo, check=True)
        credentials = patch.dict(os.environ, {"GROQ_API_KEY": "test-groq", "OPENROUTER_API_KEY": "test-or"})
        credentials.start()
        self.addCleanup(credentials.stop)
        self.groq = route_review("groq")
        self.openrouter = route_review("openrouter")

    def routes(self, *entries):
        self.config.write_text(json.dumps(entries), encoding="utf-8")
        return load_cloud_routes(self.config)

    def complete(self, model, *, cost=0):
        return FakeResponse({
            "model": model, "choices": [{"finish_reason": "stop", "message": {"content": "demo\n"}}],
            "usage": {"total_tokens": 12, "cost": cost},
        })

    def test_cli_failover_after_groq_429(self):
        groq, openrouter = self.routes(self.groq, self.openrouter)
        headers = Message()
        headers["Retry-After"] = "30"
        rate_limit = HTTPError(groq.adapter.url, 429, "Too Many Requests", headers, io.BytesIO(b"ignored"))
        expected = self.complete(openrouter.model)
        output = io.StringIO()
        with patch("urllib.request.OpenerDirector.open", side_effect=[rate_limit, expected]) as send, \
                patch("sys.stdout", output):
            with patch("sys.argv", ["relaymind", "--repo", self.repo, "plan", "demo", "--routing",
                                    "zero-cost", "--privacy", "public"]):
                main()
            output.seek(0)
            output.truncate()
            with patch("sys.argv", ["relaymind", "--repo", self.repo, "run", "1",
                                    "--provider-config", str(self.config)]):
                main()
        self.assertEqual(json.loads(output.getvalue())["tasks"][0]["state"], "COMMITTED")
        calls = [call.args[0] for call in send.call_args_list]
        self.assertEqual([call.full_url for call in calls], [
            "https://api.groq.com/openai/v1/chat/completions",
            "https://openrouter.ai/api/v1/chat/completions",
        ])
        for call, key, model in zip(calls, ("test-groq", "test-or"), (groq.model, openrouter.model)):
            payload = json.loads(call.data)
            self.assertEqual(call.get_header("Authorization"), f"Bearer {key}")
            self.assertEqual(payload["model"], model)
            self.assertFalse(payload["stream"])
            self.assertNotIn("models", payload)
            self.assertEqual(payload["max_completion_tokens"], 128)
        payload = json.loads(calls[1].data)
        self.assertEqual(payload["plugins"], [])
        self.assertEqual(payload["provider"], {
            "only": ["example/verified-endpoint"], "order": ["example/verified-endpoint"],
            "allow_fallbacks": False, "require_parameters": True,
            "data_collection": "deny", "zdr": True,
            "max_price": dict.fromkeys(("prompt", "completion", "request", "image", "audio"), "0"),
        })
        with controller(self.repo) as app:
            attempts = app.db.execute("SELECT provider,status FROM attempts ORDER BY id").fetchall()
            self.assertEqual([tuple(row) for row in attempts],
                             [(groq.key, "RATE_LIMITED"), (openrouter.key, "COMMITTED")])
            usage = app.db.execute(
                "SELECT used FROM quota_charges WHERE dimension='tokens' ORDER BY attempt"
            ).fetchall()
            self.assertEqual([row[0] for row in usage], [4224, 12])

    def test_dropped_connection_falls_back_to_next_route(self):
        for error in (ConnectionResetError("dropped"), IncompleteRead(b"partial")):
            with self.subTest(error=type(error).__name__):
                groq, openrouter = self.routes(self.groq, self.openrouter)
                with patch("urllib.request.OpenerDirector.open",
                           side_effect=[error, self.complete(openrouter.model)]), \
                        controller(self.repo, routes=(groq, openrouter)) as app:
                    pid = app.plan("demo", [], policy="zero-cost", privacy="public")
                    # Clear the cooldown left by the previous error type.
                    app.db.execute("DELETE FROM provider_state")
                    app.run(pid)
                    attempts = app.db.execute(
                        """SELECT attempts.provider, attempts.status FROM attempts
                           JOIN tasks ON tasks.id=attempts.task
                           WHERE tasks.project=? ORDER BY attempts.id""", (pid,)).fetchall()
                    self.assertEqual([tuple(row) for row in attempts],
                                     [(groq.key, "TRANSIENT_FAILURE"), (openrouter.key, "COMMITTED")])

    def test_openrouter_in_band_auth_failure_falls_back_to_groq(self):
        self.openrouter["priority"] = 20
        groq, openrouter = self.routes(self.groq, self.openrouter)
        error = FakeResponse({"error": {"code": 403, "message": "provider response contains sensitive data"}})
        with patch("urllib.request.OpenerDirector.open", side_effect=[error, self.complete(groq.model)]), \
                controller(self.repo, routes=(groq, openrouter)) as app:
            pid = app.plan("demo", [], policy="zero-cost", privacy="public")
            app.run(pid)
            self.assertEqual(app.db.execute("SELECT state FROM tasks").fetchone()[0], "COMMITTED")
            state = app.db.execute("SELECT disabled_reason FROM provider_state WHERE route=?",
                                   (openrouter.key,)).fetchone()
            self.assertEqual(state[0], "access_denied")
            self.assertFalse(any("sensitive data" in row[0] for row in app.db.execute("SELECT payload FROM events")))

    def test_openrouter_ignores_output_and_parks_route_on_cost_anomaly(self):
        route, = self.routes(self.openrouter)
        with patch("urllib.request.OpenerDirector.open", return_value=self.complete(route.model, cost=0.01)) as send, \
                controller(self.repo, routes=(route,)) as app:
            pid = app.plan("demo", [], policy="zero-cost", privacy="public")
            app.run(pid)
            app.run(pid)
            send.assert_called_once()
            self.assertEqual(app.db.execute("SELECT state FROM tasks").fetchone()[0], "BLOCKED")
            self.assertEqual(app.db.execute("SELECT disabled_reason FROM provider_state").fetchone()[0],
                             "route_safety_violation")
            self.assertEqual(app.db.execute("SELECT count(*) FROM checkpoints").fetchone()[0], 0)

    def test_cloud_policy_rejections_make_no_http_requests(self):
        self.openrouter["privacy"]["valid_until"] = 99
        routes = self.routes(self.groq, self.openrouter)
        with patch("urllib.request.OpenerDirector.open") as send, \
                controller(self.repo, routes=routes, clock=lambda: 100) as app:
            pid = app.plan("demo", [], policy="zero-cost", privacy="private")
            app.run(pid)
            self.assertEqual(app.db.execute("SELECT state FROM tasks").fetchone()[0], "BLOCKED")
            self.assertEqual(app.db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0)
            send.assert_not_called()

    def test_invalid_billing_and_unpinned_openrouter_models_are_rejected(self):
        self.groq["pricing"]["provider_enforced_free_only"] = False
        with self.assertRaisesRegex(ValueError, "free-only billing"):
            self.routes(self.groq)
        for model in ("example/text", "openrouter/free", "openrouter/auto", "openrouter/auto:free"):
            with self.subTest(model=model):
                self.openrouter["model"] = model
                with self.assertRaisesRegex(ValueError, "Unsupported"):
                    self.routes(self.openrouter)
        self.openrouter["model"] = "example/text:free"
        self.openrouter["endpoint"] = ""
        with self.assertRaisesRegex(ValueError, "downstream provider"):
            self.routes(self.openrouter)

    def test_missing_key_leaves_route_disabled(self):
        with patch.dict(os.environ, {"GROQ_API_KEY": ""}):
            route, = self.routes(self.groq)
        with patch("urllib.request.OpenerDirector.open") as send, \
                controller(self.repo, routes=(route,)) as app:
            pid = app.plan("demo", [], policy="zero-cost", privacy="public")
            app.run(pid)
            self.assertEqual(app.db.execute("SELECT state FROM tasks").fetchone()[0], "BLOCKED")
            send.assert_not_called()

    def test_retry_after_http_date_and_redirect_rejection(self):
        self.assertEqual(retry_after("Thu, 01 Jan 1970 00:01:00 GMT", 35), 25)
        self.assertIsNone(retry_after("unknown", 35))
        self.assertIsNone(RejectRedirects().redirect_request(
            None, None, 307, "", {}, "https://example.org",
        ))
