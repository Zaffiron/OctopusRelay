import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from email.message import Message
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError

from relaymind.__main__ import main
from relaymind.changes import CODE_MESSAGE, CODE_SCHEMA
from relaymind.cloud_adapters import OVERHEAD, RejectRedirects, retry_after
from relaymind.cloud_config import load_cloud_routes
from relaymind.controller import controller
from relaymind.providers import ProviderError, Request, RouteSafetyError
from relaymind.goal import GOAL_MESSAGE, GOAL_SCHEMA, LIST_MESSAGE, LIST_SCHEMA
from relaymind.review import REVIEW_MESSAGE, REVIEW_SCHEMA
from relaymind.supervisor import PLAN_SCHEMA


def route_review(provider):
    entry = {
        "provider": provider, "account": "reviewed-test-account",
        "model": {"groq": "example-groq", "requesty": "google/gemma-4-31b-it", "zai": "glm-4.7-flash", "gemini": "gemini-helium",
                  "munito": "deepseek-ai/deepseek-v4.1-flash-1214", "zro": "deepseek-v4.1-flash",
                  "dlnew": "deepseek/deepseek-v4.1-flash-1214",
                  "cloudflare": "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
                  "orcarouter": "deepseek/deepseek-v4.1-flash-1214-free",
                  "opentyphoon": "typhoon-v2.5-30b-a3b-instruct",
                  "runcrate": "deepseek-ai/DeepSeek-V4.1-Flash",
                  "flopmesh": "qwen/qwen3-14b",
                  "derouter": "coder3101/gemma-4-31B-it-heretic-TEE",
                  "axforge": "qwen3.8-27b",
                  "aionlabs": "aion-labs/aion-3.5",
                  "gonkabroker": "MiniMaxAI/MiniMax-M2.7"}.get(provider, "example/text:free"),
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
    if provider in {"zai", "kilo", "zro", "runcrate", "flopmesh", "derouter", "cloudflare", "gonkabroker"}:
        entry["privacy"]["approved_classification"] = "open"
    if provider == "cloudflare":
        entry["quotas"].pop("tokens")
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
        credentials = patch.dict(os.environ, {"GROQ_API_KEY": "test-groq", "OPENROUTER_API_KEY": "test-or",
                                              "REQUESTY_API_KEY": "test-rq", "VAAYA_API_KEY": "test-va", "ZAI_API_KEY": "test-zai", "GEMINI_API_KEY": "test-gem",
                                              "MUNITO_API_KEY": "test-mu", "KILO_API_KEY": "test-ki", "ZRO_API_KEY": "test-zro",
                                              "DL_API_KEY": "test-dl", "CLOUDFLARE_API_TOKEN": "test-cf",
                                              "ORCAROUTER_API_KEY": "test-orca", "OPENTYPHOON_API_KEY": "test-ty",
                                              "RUNCRATE_API_KEY": "test-rc", "FLOPMESH_KEY": "test-flop",
                                              "AXFORGE_API_KEY": "test-ax", "AIONLABS_API_KEY": "test-aion",
                                              "GONKABROKER_API_KEY": "test-gonka"})
        credentials.start()
        self.addCleanup(credentials.stop)
        self.groq = route_review("groq")
        self.openrouter = route_review("openrouter")

    def routes(self, *entries):
        self.config.write_text(json.dumps(entries), encoding="utf-8")
        return load_cloud_routes(self.config)

    def complete(self, model, *, cost=0, content="demo\n"):
        return FakeResponse({
            "model": model, "choices": [{"finish_reason": "stop", "message": {"content": content}}],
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
            with patch("sys.argv", ["relaymind", "--repo", self.repo, "plan", "demo", "--step", "demo", "--routing",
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
            self.assertNotIn("response_format", payload)
            self.assertNotIn("urllib", call.get_header("User-agent").lower())
        self.assertEqual(json.loads(calls[0].data)["max_completion_tokens"], 128)
        payload = json.loads(calls[1].data)
        self.assertEqual(payload["max_tokens"], 128)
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
            self.assertEqual([row[0] for row in usage], [0, 12])

    def test_supervisor_replaced_after_429_then_plan_runs(self):
        self.openrouter["plan_format"] = "json_schema"
        groq, openrouter = self.routes(self.groq, self.openrouter)
        headers = Message()
        headers["Retry-After"] = "3600"
        rate_limit = HTTPError(groq.adapter.url, 429, "Too Many Requests", headers, io.BytesIO(b""))
        plan = self.complete(openrouter.model, content=json.dumps({
            "plan_version": 1, "rationale": "Two parts", "risks": [],
            "tasks": [{"objective": "first", "depends_on": [], "independent_of": [], "acceptance": "a"},
                      {"objective": "second", "depends_on": [], "independent_of": [], "acceptance": "b"}]}))
        # The second answer lacks the final newline, as chat models usually send it.
        replies = [rate_limit, plan, self.complete(openrouter.model, content="first\n"),
                   self.complete(openrouter.model, content="second")]
        with patch("urllib.request.OpenerDirector.open", side_effect=replies) as send, \
                controller(self.repo, routes=(groq, openrouter)) as app:
            pid = app.plan("demo", [], policy="zero-cost", privacy="public", supervise=True)
            app.run(pid)
            states = [r[0] for r in app.db.execute("SELECT state FROM tasks ORDER BY id")]
            self.assertEqual(states, ["ACCEPTED", "COMMITTED", "COMMITTED"])
            reserved = [r[0] for r in app.db.execute(
                "SELECT used FROM quota_charges WHERE dimension='tokens' AND route=?", (groq.key,))]
            self.assertEqual(reserved, [0])
        payloads = [json.loads(call.args[0].data) for call in send.call_args_list]
        self.assertEqual(payloads[0]["response_format"], {"type": "json_object"})
        self.assertEqual(payloads[1]["response_format"]["json_schema"]["schema"], PLAN_SCHEMA)
        self.assertEqual(payloads[1]["messages"][1]["content"], "demo")
        self.assertNotIn("response_format", payloads[2])

    def test_groq_reports_a_cut_off_answer_as_a_bad_request(self):
        route, = self.routes(self.groq)
        cut_off = {"error": {"code": "json_validate_failed", "failed_generation": "max completion tokens reached"}}
        for body, expected in ((cut_off, b""), ({"error": {"code": "other"}}, None), ([], None)):
            for kind in ("code", "work"):
                error = HTTPError(route.adapter.url, 400, "Bad Request", Message(),
                                  io.BytesIO(json.dumps(body).encode()))
                with self.subTest(body=body, kind=kind), \
                        patch("urllib.request.OpenerDirector.open", side_effect=error):
                    if expected is not None and kind == "code":
                        self.assertEqual(route.adapter.invoke(route.model, Request("x", "public", kind)).output, b"")
                    else:
                        with self.assertRaises(ProviderError) as caught:
                            route.adapter.invoke(route.model, Request("x", "public", kind))
                        self.assertEqual(caught.exception.status, 400)

    def test_code_and_review_requests_carry_instructions_context_and_shape(self):
        self.openrouter["plan_format"] = "json_schema"
        route, = self.routes(self.openrouter)
        for kind, message, schema, seconds in (("code", CODE_MESSAGE, CODE_SCHEMA, 180), ("review", REVIEW_MESSAGE, REVIEW_SCHEMA, 180),
                                               ("list", LIST_MESSAGE, LIST_SCHEMA, 60), ("goal", GOAL_MESSAGE, GOAL_SCHEMA, 180)):
            with self.subTest(kind), patch("urllib.request.OpenerDirector.open",
                                           return_value=self.complete(route.model, content="{}")) as send:
                request = Request("task", "public", kind, "repository")
                self.assertEqual(route.adapter.invoke(route.model, request).output, b"{}")
                self.assertEqual(route.adapter.estimate_usage(request)["tokens"], 4224 + OVERHEAD[kind])
                payload = json.loads(send.call_args.args[0].data)
                self.assertEqual([m["content"] for m in payload["messages"]], [message, "task\n\nrepository"])
                self.assertEqual(payload["response_format"]["json_schema"]["schema"], schema)
                self.assertEqual(send.call_args.kwargs["timeout"], seconds)

    def local(self, **changes):
        return {**route_review("groq"), "provider": "local", "model": "coder:7b", "port": 8080, **changes}

    def test_local_model_is_reached_directly_and_without_a_key(self):
        seen = []

        class Server(BaseHTTPRequestHandler):
            def do_POST(handler):
                body = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
                seen.append((handler.path, handler.headers["Authorization"], body))
                reply = self.complete(body["model"], content="{}").read()
                handler.send_response(200)
                handler.end_headers()
                handler.wfile.write(reply)

            def log_message(handler, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Server)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        # A proxy that does not exist: the request only arrives if it is not used.
        with patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9", "no_proxy": ""}):
            os.environ.pop("GROQ_API_KEY")
            route, = self.routes(self.local(port=server.server_port))
            self.assertTrue(route.enabled)
            for kind in ("code", "list", "goal"):
                self.assertEqual(route.adapter.invoke(route.model, Request("task", "public", kind)).output, b"{}")
        self.assertEqual(len(seen), 3)
        path, key, body = seen[0]
        self.assertEqual((path, key, body["max_tokens"]), ("/v1/chat/completions", "Bearer none", 128))

    def test_polystrata_reports_a_wrong_answer_as_a_bad_gateway(self):
        route, = self.routes(self.local())
        for code, expected in (("structured_output_failed", b""), ("other", None)):
            error = HTTPError(route.adapter.url, 502, "", Message(), io.BytesIO(json.dumps({"error": {"code": code}}).encode()))
            with self.subTest(code), patch("relaymind.local_server.LocalOpener.open", side_effect=error):
                if expected is None:
                    with self.assertRaises(ProviderError):
                        route.adapter.invoke(route.model, Request("x", "public", "code"))
                else:
                    self.assertEqual(route.adapter.invoke(route.model, Request("x", "public", "code")).output, expected)

    def test_local_configuration_is_strict(self):
        for changes in ({"port": "8080"}, {"port": 0}, {"port": True}, {"port": None},
                        {"model": "big:120b-cloud"}, {"model": "http://example.org"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.routes(self.local(**changes))

    def answer(self, route, model=None, left="38200", **changes):
        """An answer as Requesty and Vaaya describe it: the first names the cost, the second what is left for free."""
        headers = Message()
        if left:
            headers["x-vaaya-free-tokens-left"] = left
        reply = self.complete(model or route.model, content="{}", **changes)
        return FakeResponse(json.loads(reply.read()), headers)

    def test_requesty_and_vaaya_requests(self):
        for provider, url, key in (("requesty", "https://router.requesty.ai/v1/chat/completions", "test-rq"),
                                   ("vaaya", "https://vaaya.ai/api/llm/v1/chat/completions", "test-va")):
            route, = self.routes(route_review(provider))
            with self.subTest(provider), patch("urllib.request.OpenerDirector.open", return_value=self.answer(route)) as send:
                self.assertEqual(route.adapter.invoke(route.model, Request("task", "public", "code")).output, b"{}")
                sent = send.call_args.args[0]
                payload = json.loads(sent.data)
                self.assertEqual((sent.full_url, sent.get_header("Authorization")), (url, f"Bearer {key}"))
                self.assertEqual((payload["model"], payload["max_tokens"]), (route.model, 128))
                self.assertEqual(payload["response_format"], {"type": "json_object"})
                self.assertNotIn("max_completion_tokens", payload)

    def test_requesty_and_vaaya_answers_need_proof_that_they_were_free(self):
        requesty, vaaya = self.routes(route_review("requesty"), route_review("vaaya"))
        for route, changes in ((requesty, {"cost": .01}), (requesty, {"cost": None}), (requesty, {"model": "google/other"}),
                               (vaaya, {"left": None}), (vaaya, {"model": "example/other:free"}), (vaaya, {"model": 5})):
            with self.subTest(route.provider, **changes), \
                    patch("urllib.request.OpenerDirector.open", return_value=self.answer(route, **changes)), \
                    self.assertRaises(RouteSafetyError):
                route.adapter.invoke(route.model, Request("task", "public", "code"))
        # Vaaya may name a free model as the company behind it does.
        with patch("urllib.request.OpenerDirector.open", return_value=self.answer(vaaya, model="maker/Text")):
            self.assertEqual(vaaya.adapter.invoke(vaaya.model, Request("task", "public", "code")).output, b"{}")

    def test_requesty_and_vaaya_accept_free_models_only_and_one_route_each(self):
        for provider, models in (("requesty", ("openai/gpt-4o-mini", "policy/free", "nvidia/nemotron-3-ultra-550b-a55b")),
                                 ("vaaya", ("vaaya/free", "vaaya/best", "vaaya/x:free", "deepseek/deepseek-v4.1-flash"))):
            for model in models:
                with self.subTest(model), self.assertRaisesRegex(ValueError, "Unsupported"):
                    self.routes({**route_review(provider), "model": model})
        vaaya = route_review("vaaya")
        with self.assertRaisesRegex(ValueError, "one Vaaya route"):
            self.routes(vaaya, {**vaaya, "model": "example/other:free"})

    def test_a_daily_limit_without_a_time_does_not_stop_requesty_or_vaaya_for_good(self):
        for provider in ("requesty", "vaaya"):
            route, = self.routes(route_review(provider))
            for wait, expected in ((None, 120 if provider == "requesty" else 600), ("60", 60)):
                headers = Message()
                if wait:
                    headers["Retry-After"] = wait
                error = HTTPError(route.adapter.url, 429, "", headers, io.BytesIO(b""))
                with self.subTest(provider, wait=wait), patch("urllib.request.OpenerDirector.open", side_effect=error), \
                        self.assertRaises(ProviderError) as caught:
                    route.adapter.invoke(route.model, Request("task", "public", "code"))
                self.assertEqual((caught.exception.status, caught.exception.retry_after), (429, expected))
        groq, = self.routes(self.groq)
        self.assertIsNone(groq.adapter._retry_delay(Message(), 100))

    def test_json_in_a_markdown_block_is_unwrapped(self):
        route, = self.routes(route_review("requesty"))
        plain = '{"changes": [], "text": "```json\\n{}\\n```"}'
        for content, expected in ((f"```json\n{plain}\n```", plain), (f"\n```\n{plain}```\n", plain), (plain, plain),
                                  (f"```json\n{plain}", f"```json\n{plain}"), ("```json\nno\n```", "```json\nno\n```")):
            with patch("urllib.request.OpenerDirector.open", return_value=self.complete(route.model, content=content)):
                self.assertEqual(route.adapter.invoke(route.model, Request("task", "public", "code")).output.decode(), expected)

    def test_an_answer_of_nothing_but_thinking_is_a_useless_answer(self):
        route, = self.routes(route_review("requesty"))
        for reason, kind, useless in (("length", "code", True), ("stop", "code", False), ("length", "work", False)):
            answer = FakeResponse({"model": route.model, "choices": [{"finish_reason": reason, "message": {"reasoning_content": "Hm"}}],
                                   "usage": {"total_tokens": 12, "cost": 0}})
            with self.subTest(reason, kind=kind), patch("urllib.request.OpenerDirector.open", return_value=answer):
                if useless:
                    self.assertEqual(route.adapter.invoke(route.model, Request("task", "public", kind)).output, b"")
                else:
                    with self.assertRaises(ProviderError):
                        route.adapter.invoke(route.model, Request("task", "public", kind))

    def test_requesty_gets_time_to_think(self):
        route, = self.routes(route_review("requesty"))
        answer = self.complete(route.model)
        with patch("urllib.request.OpenerDirector.open", return_value=answer) as send:
            route.adapter.invoke(route.model, Request("task", "public", "work"))
        self.assertEqual(send.call_args.kwargs["timeout"], 900)

    def test_requesty_is_asked_again_soon_if_it_is_only_busy(self):
        route, = self.routes(route_review("requesty"))
        body = b'{"error":{"origin":"router","message":"Your organization reached its limit of concurrent requests."}}'  # Seen live.
        error = HTTPError(route.adapter.url, 429, "", Message(), io.BytesIO(body))
        with patch("urllib.request.OpenerDirector.open", side_effect=error), self.assertRaises(ProviderError) as caught:
            route.adapter.invoke(route.model, Request("task", "public", "code"))
        self.assertEqual((caught.exception.status, caught.exception.retry_after), (429, 30))

    def test_qwen_thinks_a_little_and_a_route_can_be_kept_for_reviews(self):
        qwen, other = self.routes({**self.groq, "model": "qwen/qwen3.8-27b", "only_reviews": True}, self.groq)
        self.assertEqual((qwen.only_reviews, other.only_reviews), (True, False))
        for route, expected in ((qwen, ("low", "hidden")), (other, (None, None))):
            with patch("urllib.request.OpenerDirector.open", return_value=self.complete(route.model, content="{}")) as send:
                route.adapter.invoke(route.model, Request("task", "public", "review"))
            payload = json.loads(send.call_args.args[0].data)
            self.assertEqual((payload.get("reasoning_effort"), payload.get("reasoning_format")), expected)
        with self.assertRaisesRegex(ValueError, "only_reviews"):
            self.routes({**self.groq, "only_reviews": "yes"})

    def test_gemini(self):
        entry = route_review("gemini")
        route, _ = self.routes(entry, {**entry, "model": "gemini-3.5-flash-lite"})  # Google limits each model by itself.
        for name in ("gemini-helium", "models/gemini-helium"):
            with patch("urllib.request.OpenerDirector.open", return_value=self.complete(name, content="{}")) as send:
                self.assertEqual(route.adapter.invoke(route.model, Request("task", "public", "code")).output, b"{}")
        sent = send.call_args.args[0]
        payload = json.loads(sent.data)
        self.assertEqual((sent.full_url, sent.get_header("Authorization")),
                         ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "Bearer test-gem"))
        self.assertEqual((payload["model"], payload["max_tokens"]), ("gemini-helium", 128))
        with patch("urllib.request.OpenerDirector.open", return_value=self.complete("gemini-4-carbon", content="{}")), \
                self.assertRaises(RouteSafetyError):
            route.adapter.invoke(route.model, Request("task", "public", "code"))
        # Shortened from real refusals, except for the daily one.
        quota = '[{"error": {"code": 429, "details": [{"violations": [{"quotaId": "GenerateRequests%s-FreeTier"}]}, {"retryDelay": "29s"}]}}]'
        for code, text, expected in ((429, "[]", (429, 600)), (429, quota % "PerMinutePerProjectPerModel", (429, 30)),
                                     (429, quota % "PerDayPerProjectPerModel", (429, 600)),
                                     (400, '[{"error": {"code": 400, "message": "Please pass a valid API key"}}]', (401, None)),
                                     (400, '[{"error": {"code": 400, "message": "Something else"}}]', (400, 600))):
            error = HTTPError(route.adapter.url, code, "", Message(), io.BytesIO(text.encode()))
            with self.subTest(text), patch("urllib.request.OpenerDirector.open", side_effect=error), \
                    self.assertRaises(ProviderError) as caught:
                route.adapter.invoke(route.model, Request("task", "public", "code"))
            self.assertEqual((caught.exception.status, caught.exception.retry_after), expected)
        for model in ("gemini-4-carbon", "gemini-4-neon", "gemini-3.1-pro-preview", "gemini-flash-latest"):
            with self.subTest(model), self.assertRaisesRegex(ValueError, "Unsupported"):
                self.routes({**entry, "model": model})

    def test_zai(self):
        entry = route_review("zai")
        entry["privacy"] = {**entry["privacy"], "no_sale": False, "approved_classification": "open"}
        route, = self.routes(entry)
        with patch("urllib.request.OpenerDirector.open", return_value=self.complete(route.model, content="{}")) as send:
            self.assertEqual(route.adapter.invoke(route.model, Request("task", "open", "code")).output, b"{}")
        sent = send.call_args.args[0]
        payload = json.loads(sent.data)
        self.assertEqual((sent.full_url, sent.get_header("Authorization")), ("https://api.z.ai/api/paas/v4/chat/completions", "Bearer test-zai"))
        self.assertEqual((payload["model"], payload["max_tokens"], payload["response_format"]), ("glm-4.7-flash", 128, {"type": "json_object"}))
        error = HTTPError(route.adapter.url, 429, "", Message(), io.BytesIO(b'{"error":{"code":"1302"}}'))
        with patch("urllib.request.OpenerDirector.open", side_effect=error), self.assertRaises(ProviderError) as caught:
            route.adapter.invoke(route.model, Request("task", "open", "code"))
        self.assertEqual(caught.exception.retry_after, 60)
        for model in ("glm-4.7", "glm-5.4", "glm-4.7-flashx", "glm-5.3-flash"):
            with self.subTest(model), self.assertRaisesRegex(ValueError, "Unsupported"):
                self.routes({**entry, "model": model})
        with self.assertRaisesRegex(ValueError, "one Z.ai route"):
            self.routes(entry, {**entry, "model": "glm-4.5-flash"})

    def test_munito_kilo_and_zro(self):
        for provider, url, key, wait, wrong in (
                ("munito", "https://api.eu.munito.ai/inference/v1/chat/completions", "test-mu", 60,
                 ("deepseek-ai/deepseek-v4.1-flash-1017", "munito/deepseek-v4.1-flash-1017-abliterated")),
                ("kilo", "https://ai-gateway.kilo.ai/api/v1/chat/completions", "test-ki", 600,
                 ("kilo-auto/free", "openrouter/free", "nvidia/nemotron-3.5-super-vl:free", "~recursive/flint-latest:free", "openai/gpt-5.4")),
                ("zro", "https://zro.moonmath.ai/v1/chat/completions", "test-zro", 60, ("glm-5.3", "deepseek-v4.1-flash-1214"))):
            entry = route_review(provider)
            route, = self.routes(entry)

            def ask(**answer):
                with patch("urllib.request.OpenerDirector.open", **answer) as send:
                    return route.adapter.invoke(route.model, Request("task", "public", "code")), send.call_args.args[0]

            with self.subTest(provider):
                result, sent = ask(return_value=self.complete(route.model, content="{}"))
                payload = json.loads(sent.data)
                self.assertEqual((result.output, sent.full_url, sent.get_header("Authorization")), (b"{}", url, f"Bearer {key}"))
                self.assertEqual((payload["model"], payload["max_tokens"]), (route.model, 128))
                self.assertEqual(payload.get("reasoning_effort"), "low" if provider == "munito" else None)
                with self.assertRaises(RouteSafetyError):
                    ask(return_value=self.complete("maker/other", content="{}"))
                named = Message()
                named["Retry-After"] = "7"
                # Zro says 402 when the free use of the day is over. Elsewhere it means that something costs money.
                for code, headers, expected in ((429, Message(), (429, wait)), (429, named, (429, 7)),
                                                (402, Message(), (429, 3600) if provider == "zro" else (402, wait))):
                    with self.assertRaises(ProviderError) as caught:
                        ask(side_effect=HTTPError(url, code, "", headers, io.BytesIO(b"")))
                    self.assertEqual((caught.exception.status, caught.exception.retry_after), expected)
                for model in wrong:
                    with self.assertRaisesRegex(ValueError, "Unsupported"):
                        self.routes({**entry, "model": model})
        kilo = route_review("kilo")
        with self.assertRaisesRegex(ValueError, "one Kilo route"):
            self.routes(kilo, {**kilo, "model": "example/other:free"})

    def test_two_groq_models_but_one_openrouter_model(self):
        self.assertEqual(len(self.routes(self.groq, {**self.groq, "model": "another-groq"}, self.openrouter)), 3)
        with self.assertRaisesRegex(ValueError, "one OpenRouter route"):
            self.routes(self.openrouter, {**self.openrouter, "model": "example/other:free"})
        self.assertEqual(len(self.routes(self.openrouter, {**self.openrouter, "account": "second"})), 2)

    def test_worker_text_must_match_apart_from_final_newline(self):
        route, = self.routes(self.groq)
        with patch("urllib.request.OpenerDirector.open",
                   return_value=self.complete(route.model, content="demo ")), \
                controller(self.repo, routes=(route,)) as app:
            app.run(app.plan("demo", [], policy="zero-cost", privacy="public"))
            self.assertEqual(app.db.execute("SELECT state FROM tasks").fetchone()[0], "NEEDS_REVIEW")

    def test_openrouter_daily_limit_waits_for_its_reset_header(self):
        route, = self.routes(self.openrouter)
        for reset, expected in (("160000", 60), ("1000", 0), ("99999999999999", None), ("soon", None)):
            with self.subTest(reset=reset):
                headers = Message()
                headers["X-RateLimit-Reset"] = reset
                self.assertEqual(route.adapter._retry_delay(headers, 100), expected)
        headers["Retry-After"] = "5"
        self.assertEqual(route.adapter._retry_delay(headers, 100), 5)
        self.assertIsNone(route.adapter._retry_delay(None, 100))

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
        self.groq["pricing"]["provider_enforced_free_only"] = True
        self.groq["plan_format"] = "text"
        with self.assertRaisesRegex(ValueError, "plan_format"):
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

    def test_new_keyed_providers_requests(self):
        expected = {
            "dlnew": ("https://api.dl.new/v1/chat/completions", "test-dl"),
            "cloudflare": ("https://api.cloudflare.com/client/v4/accounts/reviewed-test-account/ai/v1/chat/completions", "test-cf"),
            "orcarouter": ("https://api.orcarouter.ai/v1/chat/completions", "test-orca"),
            "opentyphoon": ("https://api.opentyphoon.ai/v1/chat/completions", "test-ty"),
            "runcrate": ("https://api.runcrate.ai/v1/chat/completions", "test-rc"),
            "flopmesh": ("https://flopmesh.com/v1/chat/completions", "test-flop"),
        }
        for provider, (url, key) in expected.items():
            route, = self.routes(route_review(provider))
            with self.subTest(provider), patch("urllib.request.OpenerDirector.open",
                                               return_value=self.complete(route.model, content="{}")) as send:
                result = route.adapter.invoke(route.model, Request("task", "public", "code"))
                sent = send.call_args.args[0]
                payload = json.loads(sent.data)
                self.assertEqual((result.output, sent.full_url, sent.get_header("Authorization")),
                                 (b"{}", url, f"Bearer {key}"))
                self.assertEqual((payload["model"], payload["max_tokens"], payload["response_format"]),
                                 (route.model, 128, {"type": "json_object"}))
                self.assertNotIn("max_completion_tokens", payload)
                if provider == "orcarouter":
                    self.assertEqual(sent.get_header("X-orcarouter-include-cost"), "true")

    def test_derouter_free_messages_need_no_key(self):
        route, = self.routes(route_review("derouter"))
        self.assertTrue(route.enabled)
        with patch("urllib.request.OpenerDirector.open",
                   return_value=self.complete(route.model, content="{}")) as send:
            self.assertEqual(route.adapter.invoke(route.model, Request("task", "public", "code")).output, b"{}")
            sent = send.call_args.args[0]
            payload = json.loads(sent.data)
            self.assertIsNone(sent.get_header("Authorization"))
            self.assertEqual(sent.full_url, "https://api.derouter.app/v1/chat/completions")
            self.assertEqual((payload["model"], payload["max_tokens"]), (route.model, 128))

    def test_new_providers_check_model_identity_and_zero_cost(self):
        aliases = {
            "dlnew": "deepseek-ai/deepseek-v4.1-flash-1214",
            "cloudflare": "meta/llama-3.3-70b-instruct-fp8-fast",
            "orcarouter": "deepseek/deepseek-v4.1-flash-1214-free",
            "opentyphoon": "typhoon-v2.5-30b-a3b-instruct",
            "runcrate": "deepseek-ai/deepseek-v4.1-flash",
            "flopmesh": "Qwen/Qwen3-14B",
            "derouter": "gemma-4-31b-it-heretic-tee",
        }
        for provider, alias in aliases.items():
            route, = self.routes(route_review(provider))
            with self.subTest(provider):
                with patch("urllib.request.OpenerDirector.open",
                           return_value=self.complete(alias, content="{}")):
                    self.assertEqual(route.adapter.invoke(route.model, Request("task", "public", "code")).output, b"{}")
                with patch("urllib.request.OpenerDirector.open",
                           return_value=self.complete("maker/other", content="{}")), self.assertRaises(RouteSafetyError):
                    route.adapter.invoke(route.model, Request("task", "public", "code"))
        for provider in ("dlnew", "cloudflare", "opentyphoon", "flopmesh"):
            route, = self.routes(route_review(provider))
            with self.subTest(provider, cost=0.01), \
                    patch("urllib.request.OpenerDirector.open",
                          return_value=self.complete(route.model, cost=0.01, content="{}")), \
                    self.assertRaises(RouteSafetyError):
                route.adapter.invoke(route.model, Request("task", "public", "code"))
        orca, = self.routes(route_review("orcarouter"))
        for usage in ({"total_tokens": 12, "cost": 0, "cost_usd": 0.01},
                      {"total_tokens": 12}):
            response = FakeResponse({"model": orca.model,
                                     "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                                     "usage": usage})
            with self.subTest(provider="orcarouter", usage=usage), \
                    patch("urllib.request.OpenerDirector.open", return_value=response), \
                    self.assertRaises(RouteSafetyError):
                orca.adapter.invoke(orca.model, Request("task", "public", "code"))

    def test_runcrate_requires_zero_cost_and_derouter_accepts_anonymous_shadow_cost(self):
        runcrate, = self.routes(route_review("runcrate"))
        paid_headers = Message()
        paid_headers["X-LLM-Cost"] = "0.01"
        for response in (
                FakeResponse({"model": runcrate.model, "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                              "usage": {"total_tokens": 12, "cost": 0}}, paid_headers),
                FakeResponse({"model": runcrate.model, "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                              "usage": {"total_tokens": 12}})):
            with self.subTest("runcrate"), patch("urllib.request.OpenerDirector.open", return_value=response), \
                    self.assertRaises(RouteSafetyError):
                runcrate.adapter.invoke(runcrate.model, Request("task", "public", "code"))
        derouter, = self.routes(route_review("derouter"))
        bad_model_headers = Message()
        bad_model_headers["x-derouter-model"] = "other/model"
        with patch("urllib.request.OpenerDirector.open",
                   return_value=FakeResponse({"model": derouter.model,
                                              "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                                              "usage": {"total_tokens": 12, "cost": 0}}, bad_model_headers)), \
                self.assertRaises(RouteSafetyError):
            derouter.adapter.invoke(derouter.model, Request("task", "public", "code"))
        for usage in ({"total_tokens": 12, "cost": 0.00003361}, {"total_tokens": 12}):
            with self.subTest("derouter", usage=usage), \
                    patch("urllib.request.OpenerDirector.open",
                          return_value=FakeResponse({"model": derouter.model,
                                                     "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                                                     "usage": usage})):
                self.assertEqual(derouter.adapter.invoke(
                    derouter.model, Request("task", "public", "code")).output, b"{}")
        with patch("urllib.request.OpenerDirector.open",
                   return_value=FakeResponse({"model": "other/model",
                                              "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
                                              "usage": {"total_tokens": 12}})), \
                self.assertRaises(RouteSafetyError):
            derouter.adapter.invoke(derouter.model, Request("task", "public", "code"))

    def test_new_providers_accept_free_models_only_and_one_shared_route_each(self):
        wrong = {
            "dlnew": ("moonshotai/kimi-k3.1-pro", "tencent/hy4.1-flash", "z-ai/glm-5.3-flash"),
            "cloudflare": ("@cf/deepseek-ai/deepseek-v4.1-flash-1214", "@cf/zai-org/glm-5.3-flash",
                           "@cf/moonshotai/kimi-k2.6", "@cf/baai/bge-large-en-v1.5", "not-a-model"),
            "orcarouter": ("deepseek/deepseek-v4.1-flash-1214", "orcarouter/free", "example/model:free"),
            "opentyphoon": ("typhoon-ocr", "typhoon-asr-realtime", "typhoon-unknown"),
            "runcrate": ("deepseek-ai/DeepSeek-V3.2", "openai/gpt-oss-20b", "qwen/qwen3-14b"),
            "flopmesh": ("deepseek/deepseek-v4.1-flash-1017", "qwen/qwen3-999b"),
            "derouter": ("derouter/uncensored-coder", "coder3101/gemma-4-31B-it-heretic-TEE-2"),
        }
        for provider, models in wrong.items():
            entry = route_review(provider)
            for model in models:
                with self.subTest(provider=provider, model=model), self.assertRaisesRegex(ValueError, "Unsupported"):
                    self.routes({**entry, "model": model})
        for provider, model, message in (
                ("cloudflare", "@cf/google/gemma-4-26b-a4b-it", "one Cloudflare route"),
                ("orcarouter", "z-ai/glm-5.3-flash-free", "one OrcaRouter route"),
                ("runcrate", "zai-org/GLM-5.3", "one Runcrate route"),
                ("flopmesh", "qwen/qwen3-32b-fp8", "one FLOPMesh route"),
                ("derouter", "coder3101/gemma-4-31B-it-heretic-TEE", "one deRouter route")):
            entry = route_review(provider)
            with self.subTest(provider=provider), self.assertRaisesRegex(ValueError, message):
                self.routes(entry, {**entry, "model": model})
        typhoon = route_review("opentyphoon")
        routes = self.routes(typhoon, {**typhoon, "model": "typhoon-v2.1-12b-instruct"})
        self.assertEqual(len(routes), 2)

    def test_cloudflare_has_no_private_routing_until_terms_are_verified(self):
        entry = route_review("cloudflare")
        for classification in ("public", "private", "confidential"):
            with self.subTest(classification=classification), self.assertRaisesRegex(ValueError, "not verified above open"):
                self.routes({**entry, "privacy": {**entry["privacy"], "approved_classification": classification}})
        route, = self.routes(entry)
        self.assertTrue(route.enabled)

    def test_provider_privacy_ceilings_and_quota_units(self):
        for provider, ceiling, bad in (("zai", "open", "public"), ("gemini", "public", "private"),
                                       ("groq", "private", "confidential")):
            entry = route_review(provider)
            with self.subTest(provider=provider), self.assertRaisesRegex(ValueError, f"not verified above {ceiling}"):
                self.routes({**entry, "privacy": {**entry["privacy"], "approved_classification": bad}})
        cloudflare = route_review("cloudflare")
        with self.assertRaisesRegex(ValueError, "supports only requests"):
            self.routes({**cloudflare, "quotas": {**cloudflare["quotas"], "tokens": {"limit": 100, "window_seconds": 60}}})
        derouter = route_review("derouter")
        route, = self.routes({**derouter, "quotas": {
            **derouter["quotas"], "requests@60": {"limit": 6, "window_seconds": 60}}})
        self.assertEqual(set(route.quotas), {"requests", "tokens", "requests@60"})
        with self.assertRaisesRegex(ValueError, "Windowed quota name"):
            self.routes({**derouter, "quotas": {
                **derouter["quotas"], "requests@60": {"limit": 6, "window_seconds": 61}}})
        aion = route_review("aionlabs")
        route, = self.routes({**aion, "quotas": {
            **aion["quotas"], "tokens@60": {"limit": 20000, "window_seconds": 60}}})
        self.assertIn("tokens@60", route.quotas)

    def test_cloudflare_uses_account_and_accepts_token_alias(self):
        with patch.dict(os.environ, {"CLOUDFLARE_API_TOKEN": "", "CLOUDFLARE_API_KEY": "alias-key"}):
            route, = self.routes(route_review("cloudflare"))
            self.assertTrue(route.enabled)
            self.assertIn("/accounts/reviewed-test-account/ai/v1/chat/completions", route.adapter.url)
            with patch("urllib.request.OpenerDirector.open",
                       return_value=self.complete(route.model, content="{}")) as send:
                route.adapter.invoke(route.model, Request("task", "public", "code"))
        self.assertEqual(send.call_args.args[0].get_header("Authorization"), "Bearer alias-key")

    def test_new_providers_refusals(self):
        for provider, code, header, body, expected in (
                ("dlnew", 429, None, b"", (429, 600)),
                ("cloudflare", 429, None, b'{"errors":[{"code":3036}]}', (429, 600)),
                ("orcarouter", 429, "37", b"", (429, 37)),
                ("orcarouter", 429, None, b"", (429, 30)),
                ("opentyphoon", 429, "7", b"", (429, 7)),
                ("opentyphoon", 429, None, b'{"error":{"message":"Rate limit exceeded"}}', (429, 60)),
                ("runcrate", 429, None, b'{"error":{"code":"free_allowance_used"}}', (429, 600)),
                ("flopmesh", 429, None, b"", (429, 60)),
                ("derouter", 429, "12", b"", (429, 12)),
                ("derouter", 429, None, b'{"error":{"code":"anonymous_quota_reached"}}', (429, 600))):
            route, = self.routes(route_review(provider))
            headers = Message()
            if header:
                headers["Retry-After"] = header
            error = HTTPError(route.adapter.url, code, "", headers, io.BytesIO(body))
            with self.subTest(provider=provider, header=header, body=body), \
                    patch("urllib.request.OpenerDirector.open", side_effect=error), \
                    self.assertRaises(ProviderError) as caught:
                route.adapter.invoke(route.model, Request("task", "public", "code"))
            self.assertEqual((caught.exception.status, caught.exception.retry_after), expected)
        runcrate, = self.routes(route_review("runcrate"))
        headers = Message()
        headers["Retry-After"] = "5"
        error = HTTPError(runcrate.adapter.url, 529, "", headers, io.BytesIO(b""))
        with patch("urllib.request.OpenerDirector.open", side_effect=error), \
                self.assertRaises(ProviderError) as caught:
            runcrate.adapter.invoke(runcrate.model, Request("task", "public", "code"))
        self.assertEqual((caught.exception.status, caught.exception.retry_after), (529, 5))
        typhoon, = self.routes(route_review("opentyphoon"))
        when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 40))
        waits = HTTPError(typhoon.adapter.url, 429, "", Message(), io.BytesIO(
            json.dumps({"error": {"message": f"Rate limit exceeded. Please retry after {when}"}}).encode()))
        with patch("urllib.request.OpenerDirector.open", side_effect=waits), \
                self.assertRaises(ProviderError) as caught:
            typhoon.adapter.invoke(typhoon.model, Request("task", "public", "code"))
        self.assertGreater(caught.exception.retry_after, 30)
        self.assertLessEqual(caught.exception.retry_after, 41)
        orca, = self.routes(route_review("orcarouter"))
        prompt_cap = HTTPError(orca.adapter.url, 400, "", Message(), io.BytesIO(
            b'{"error":{"code":"free_rate_limited","metadata":{"reason":"err_free_prompt_cap"}}}'))
        with patch("urllib.request.OpenerDirector.open", side_effect=prompt_cap), \
                self.assertRaises(ProviderError) as caught:
            orca.adapter.invoke(orca.model, Request("task", "public", "code"))
        self.assertEqual(caught.exception.status, 400)

    def test_second_group_keyed_providers_requests(self):
        expected = {
            "axforge": ("https://api.axforge.ai/v1/chat/completions", "test-ax"),
            "aionlabs": ("https://api.aionlabs.ai/v1/chat/completions", "test-aion"),
            "gonkabroker": ("https://proxy.gonkabroker.com/v1/chat/completions", "test-gonka"),
        }
        for provider, (url, key) in expected.items():
            route, = self.routes(route_review(provider))
            with self.subTest(provider), patch("urllib.request.OpenerDirector.open",
                                               return_value=self.complete(route.model, content="{}")) as send:
                result = route.adapter.invoke(route.model, Request("task", "public", "code"))
                sent = send.call_args.args[0]
                payload = json.loads(sent.data)
                self.assertEqual((result.output, sent.full_url, sent.get_header("Authorization")),
                                 (b"{}", url, f"Bearer {key}"))
                self.assertEqual((payload["model"], payload["max_tokens"]), (route.model, 128))
                self.assertNotIn("max_completion_tokens", payload)
                if provider in ("axforge", "gonkabroker"):
                    self.assertEqual(payload["response_format"], {"type": "json_object"})
                else:
                    self.assertNotIn("response_format", payload)
                if provider == "aionlabs":
                    self.assertEqual(payload.get("reasoning_effort"), "low")

    def test_aionlabs_rp_model_and_gonka_glm_options(self):
        aion, = self.routes({**route_review("aionlabs"), "model": "aion-labs/aion-rp-llama-3.1-8b"})
        with patch("urllib.request.OpenerDirector.open",
                   return_value=self.complete(aion.model, content="{}")) as send:
            aion.adapter.invoke(aion.model, Request("task", "public", "code"))
        self.assertNotIn("reasoning_effort", json.loads(send.call_args.args[0].data))
        gonka, = self.routes({**route_review("gonkabroker"), "model": "zai-org/GLM-5.3-Flash"})
        with patch("urllib.request.OpenerDirector.open",
                   return_value=self.complete(gonka.model, content="{}")) as send:
            gonka.adapter.invoke(gonka.model, Request("task", "public", "code"))
        self.assertEqual(json.loads(send.call_args.args[0].data).get("reasoning_effort"), "low")

    def test_second_group_checks_model_identity_and_zero_cost(self):
        aliases = {
            "axforge": "Qwen/Qwen3.8-27B",
            "aionlabs": "Aion-Labs/Aion-3.5",
            "gonkabroker": "minimaxai/minimax-m2.7",
        }
        for provider, alias in aliases.items():
            route, = self.routes(route_review(provider))
            with self.subTest(provider):
                with patch("urllib.request.OpenerDirector.open",
                           return_value=self.complete(alias, content="{}")):
                    self.assertEqual(route.adapter.invoke(route.model, Request("task", "public", "code")).output, b"{}")
                with patch("urllib.request.OpenerDirector.open",
                           return_value=self.complete("maker/other", content="{}")), self.assertRaises(RouteSafetyError):
                    route.adapter.invoke(route.model, Request("task", "public", "code"))
        for provider in aliases:
            route, = self.routes(route_review(provider))
            with self.subTest(provider, cost=0.01), \
                    patch("urllib.request.OpenerDirector.open",
                          return_value=self.complete(route.model, cost=0.01, content="{}")), \
                    self.assertRaises(RouteSafetyError):
                route.adapter.invoke(route.model, Request("task", "public", "code"))

    def test_second_group_accepts_free_models_only_and_one_shared_route_each(self):
        wrong = {
            "axforge": ("ace-step-1.5-xl", "qwen3-embedding-0.6b", "xev", "Qwen/Qwen3.8-27B"),
            "aionlabs": ("aion-labs/aion-4.0", "aion-3.5", "google/gemini-4-neon"),
            "gonkabroker": ("BAAI/bge-m3", "MiniMaxAI/MiniMax-M2.6", "claude-sonnet-5"),
        }
        for provider, models in wrong.items():
            entry = route_review(provider)
            for model in models:
                with self.subTest(provider=provider, model=model), self.assertRaisesRegex(ValueError, "Unsupported"):
                    self.routes({**entry, "model": model})
        for provider, model, message in (
                ("axforge", "deepseek-v4.1-flash", "one AxForge route"),
                ("aionlabs", "aion-labs/aion-3.5-mini", "one Aion Labs route"),
                ("gonkabroker", "zai-org/GLM-5.3-Flash", "one Gonka Broker route")):
            entry = route_review(provider)
            with self.subTest(provider=provider), self.assertRaisesRegex(ValueError, message):
                self.routes(entry, {**entry, "model": model})

    def test_second_group_refusals(self):
        for provider, code, header, body, expected in (
                ("axforge", 429, None, b"", (429, 60)),
                ("axforge", 429, "7", b"", (429, 7)),
                ("aionlabs", 429, None, b"", (429, 600)),
                ("aionlabs", 429, "20", b"", (429, 20)),
                ("gonkabroker", 429, "12", b"", (429, 12)),
                ("gonkabroker", 429, None, b'{"error":{"type":"rate_limit_error","message":"slow down"}}', (429, 60)),
                ):
            route, = self.routes(route_review(provider))
            headers = Message()
            if header:
                headers["Retry-After"] = header
            error = HTTPError(route.adapter.url, code, "", headers, io.BytesIO(body))
            with self.subTest(provider=provider, header=header, body=body), \
                    patch("urllib.request.OpenerDirector.open", side_effect=error), \
                    self.assertRaises(ProviderError) as caught:
                route.adapter.invoke(route.model, Request("task", "public", "code"))
            self.assertEqual((caught.exception.status, caught.exception.retry_after), expected)
        axforge, = self.routes(route_review("axforge"))
        quota = HTTPError(axforge.adapter.url, 402, "", Message(),
                          io.BytesIO(b'{"error":{"code":"insufficient_quota"}}'))
        with patch("urllib.request.OpenerDirector.open", side_effect=quota), \
                self.assertRaises(ProviderError) as caught:
            axforge.adapter.invoke(axforge.model, Request("task", "public", "code"))
        self.assertEqual((caught.exception.status, caught.exception.retry_after), (429, 30 * 86400))
        gonka, = self.routes(route_review("gonkabroker"))
        fixed = datetime(2026, 12, 15, 12, tzinfo=timezone.utc).timestamp()
        exhausted = HTTPError(gonka.adapter.url, 429, "", Message(), io.BytesIO(
            b'{"error":{"type":"insufficient_quota","code":"insufficient_quota",'
            b'"message":"Balance exhausted. Top up to continue"}}'))
        with patch("relaymind.cloud_adapters.time.time", return_value=fixed), \
                patch("urllib.request.OpenerDirector.open", side_effect=exhausted), \
                self.assertRaises(ProviderError) as caught:
            gonka.adapter.invoke(gonka.model, Request("task", "public", "code"))
        self.assertEqual((caught.exception.status, caught.exception.retry_after), (429, 17 * 86400 - 12 * 3600))
        spending = HTTPError(gonka.adapter.url, 429, "", Message(), io.BytesIO(
            b'{"error":{"type":"insufficient_quota","code":"insufficient_quota",'
            b'"message":"API key spending limit reached. Resets 2026-12-17 00:00 UTC."}}'))
        with patch("relaymind.cloud_adapters.time.time", return_value=fixed), \
                patch("urllib.request.OpenerDirector.open", side_effect=spending), \
                self.assertRaises(ProviderError) as caught:
            gonka.adapter.invoke(gonka.model, Request("task", "public", "code"))
        self.assertEqual((caught.exception.status, caught.exception.retry_after), (429, 129600))
