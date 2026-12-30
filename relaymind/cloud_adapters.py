"""Bounded, non-streaming chat adapters for explicitly reviewed routes."""

import json
import re
import time
from datetime import timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .changes import CODE_MESSAGE, CODE_SCHEMA
from .goal import GOAL_MESSAGE, GOAL_SCHEMA, LIST_MESSAGE, LIST_SCHEMA
from .local_server import LocalOpener
from .providers import ProviderError, Result, RouteSafetyError
from .review import REVIEW_MESSAGE, REVIEW_SCHEMA, model_name
from .supervisor import PLAN_MESSAGE, PLAN_SCHEMA
from .tryout import TRY_MESSAGE, TRY_SCHEMA

MAX_RESPONSE_BYTES = 1_048_576
BUSY_SECONDS = 30
SYSTEM_MESSAGE = (
    "Return the user's message verbatim followed by exactly one newline. "
    "Output the text only, with no markup or explanation."
)
# Requests that ask for JSON, by kind: the instructions and the shape of the answer.
STRUCTURED = {"plan": (PLAN_MESSAGE, PLAN_SCHEMA), "code": (CODE_MESSAGE, CODE_SCHEMA),
              "review": (REVIEW_MESSAGE, REVIEW_SCHEMA), "list": (LIST_MESSAGE, LIST_SCHEMA),
              "goal": (GOAL_MESSAGE, GOAL_SCHEMA), "try": (TRY_MESSAGE, TRY_SCHEMA)}


def response_format(kind, plan_format):
    if plan_format == "json_object":
        return {"type": "json_object"}
    return {"type": "json_schema",
            "json_schema": {"name": kind, "strict": True, "schema": STRUCTURED[kind][1]}}


# One token covers at least one byte, so this bounds what the longer instructions add to a
# reviewed prompt limit.
OVERHEAD = {kind: len(message.encode()) + len(json.dumps(response_format(kind, "json_schema")))
            for kind, (message, _) in STRUCTURED.items()}
# Writing and judging code takes longer than the short answers of other requests.
TIMEOUT_SECONDS = {"code": 180, "review": 180, "goal": 180, "try": 180}
FENCED = re.compile(r"\A\s*```(?:json)?\s*\n(\{.*\})\s*```\s*\Z", re.DOTALL)
# OpenRouter's longest limit is one day. A later reset time is not credible.
MAX_RESET_SECONDS = 2 * 86400


class RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def retry_after(value, now):
    if not value:
        return None
    try:
        if value.isascii() and value.isdecimal():
            return float(value)
        timestamp = parsedate_to_datetime(value)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        return max(0, timestamp.timestamp() - now)
    except (TypeError, ValueError, OverflowError):
        return None


class ChatAdapter:
    completion_limit_field = "max_completion_tokens"
    # The HTTP status and error code by which a service says that the model's JSON was wrong or cut off.
    invalid_answer = None
    # The seconds to wait after a 429 without a time. With None, the route stops until someone looks at it.
    unnamed_wait = None
    busy = b""
    timeouts = {"work": 30, "plan": 30, "list": 60, **TIMEOUT_SECONDS}

    def __init__(self, *, credential, model, prompt_token_limit, completion_token_limit,
                 plan_format="json_object"):
        self._credential = credential
        self._model = model
        self._prompt_token_limit = prompt_token_limit
        self._completion_token_limit = completion_token_limit
        self._plan_format = plan_format
        self._opener = build_opener(RejectRedirects())

    def estimate_usage(self, request):
        # Reserve the reviewed model-specific input bound for the entire admitted
        # context, including the system prompt and chat framing.
        return {
            "requests": 1,
            "tokens": self._prompt_token_limit + self._completion_token_limit
            + OVERHEAD.get(request.kind, 0),
        }

    def _retry_delay(self, headers, now):
        delay = retry_after(headers.get("Retry-After"), now) if headers else None
        return self.unnamed_wait if delay is None else delay

    def _is_invalid_answer(self, error):
        if not self.invalid_answer or error.code != self.invalid_answer[0]:
            return False
        try:
            return json.loads(error.read(MAX_RESPONSE_BYTES))["error"]["code"] == self.invalid_answer[1]
        except (OSError, HTTPException, ValueError, RecursionError, KeyError, TypeError):
            return False

    def _is_busy(self, error):
        """Whether a 429 only means that another request of the same account is still being answered."""
        if not self.busy or error.code != 429:
            return False
        try:
            return self.busy in error.read(MAX_RESPONSE_BYTES)
        except (OSError, HTTPException):
            return False

    def _refusal(self, error):
        """The ProviderError for an answer with an HTTP error."""
        delay = BUSY_SECONDS if self._is_busy(error) else self._retry_delay(error.headers, time.time())
        return ProviderError(error.code, retry_after=delay)

    def _options(self):
        return {}

    def _check_response(self, payload, headers):
        if payload.get("model") != self._model:
            raise RouteSafetyError()

    def invoke(self, model, request):
        if model != self._model:
            raise RouteSafetyError()
        credential = self._credential()
        if not credential or credential.strip() != credential or not credential.isascii() or any(
            not 33 <= ord(char) <= 126 for char in credential
        ):
            raise ProviderError(401)
        structured = STRUCTURED.get(request.kind)
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": structured[0] if structured else SYSTEM_MESSAGE},
                {"role": "user", "content": request.text},
            ],
            "stream": False,
            self.completion_limit_field: self._completion_token_limit,
            **self._options(),
        }
        if structured:
            payload["response_format"] = response_format(request.kind, self._plan_format)
        http_request = Request(
            self.url, data=json.dumps(payload).encode(), method="POST",
            headers={"Authorization": f"Bearer {credential}", "Content-Type": "application/json",
                     "Accept": "application/json",
                     # Cloudflare, in front of Groq, refuses urllib's default agent with a 403.
                     "User-Agent": "relaymind/0.1"},
        )
        try:
            with self._opener.open(http_request, timeout=self.timeouts[request.kind]) as response:
                delay = self._retry_delay(response.headers, time.time())
                headers, body = response.headers, response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            try:
                if structured and self._is_invalid_answer(error):
                    # The model's fault, not the request's: count it as an answer, so retries end.
                    return Result(b"")
                raise self._refusal(error) from None
            finally:
                error.close()
        except (OSError, HTTPException):
            # This includes URLError, TLS errors surfaced by urllib, and timeouts.
            raise ProviderError() from None

        if len(body) > MAX_RESPONSE_BYTES:
            raise ProviderError(502)
        try:
            payload = json.loads(body, parse_float=Decimal)
        except (ValueError, RecursionError):
            raise ProviderError(502) from None
        if not isinstance(payload, dict):
            raise ProviderError(502)

        # OpenRouter can return an API error inside an HTTP 200 response.
        if "error" in payload:
            error = payload["error"]
            code = error.get("code") if isinstance(error, dict) else None
            raise ProviderError(code if type(code) is int and 400 <= code < 600 else 502,
                                retry_after=delay)
        self._check_response(payload, headers)
        try:
            choice = payload["choices"][0]
            if choice["finish_reason"] not in ("stop", "length"):
                raise ValueError
            content = choice["message"].get("content")
            if content is None and choice["finish_reason"] == "length" and structured:
                content = ""  # It thought until the end. That is a useless answer and no fault of the connection.
            if not isinstance(content, str):
                raise ValueError
            # Chat models usually drop the final newline. Every other byte must still match.
            if structured:
                # Without an enforced form, some models put their JSON into a Markdown block.
                content = FENCED.sub(r"\1", content)
            elif not content.endswith("\n"):
                content += "\n"
            output = content.encode()
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise ProviderError(502) from None
        usage = payload.get("usage")
        tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        return Result(output, {"tokens": tokens} if type(tokens) is int and tokens > 0 else {})


class GroqAdapter(ChatAdapter):
    url = "https://api.groq.com/openai/v1/chat/completions"
    invalid_answer = (400, "json_validate_failed")

    def _options(self):
        # Without being told to think, Qwen approved every planted fault. More than a little does not fit
        # into the 1,000 tokens a minute that it may answer on the free plan. The GPT models think by themselves.
        return {"reasoning_effort": "low", "reasoning_format": "hidden"} if self._model.startswith("qwen/") else {}


def require_zero_cost(payload):
    """Quarantine unexpected, unparseable or missing cost evidence."""
    usage = payload.get("usage")
    cost = usage.get("cost") if isinstance(usage, dict) else None
    if cost is not None:
        try:
            if Decimal(str(cost)) == 0:
                return
        except InvalidOperation:
            pass
    raise RouteSafetyError()


def require_same_model(payload, model):
    """For a service that does not document under which name it reports a model: only the model itself has to match."""
    name = payload.get("model")
    if not isinstance(name, str) or model_name(name) != model_name(model):
        raise RouteSafetyError()


class OpenRouterAdapter(ChatAdapter):
    url = "https://openrouter.ai/api/v1/chat/completions"
    # Endpoints list max_tokens as supported, and require_parameters filters on that list.
    completion_limit_field = "max_tokens"

    def __init__(self, *, endpoint, **kwargs):
        super().__init__(**kwargs)
        self._endpoint = endpoint

    def _retry_delay(self, headers, now):
        delay = super()._retry_delay(headers, now)
        # Free-model limits report only this header, a Unix time in milliseconds.
        reset = headers.get("X-RateLimit-Reset") if headers else None
        if delay is None and reset and reset.isascii() and reset.isdecimal():
            seconds = int(reset) / 1000 - now
            if seconds <= MAX_RESET_SECONDS:
                delay = max(0, seconds)
        return delay

    def _options(self):
        return {
            "plugins": [],
            "provider": {
                "only": [self._endpoint],
                "order": [self._endpoint],
                "allow_fallbacks": False,
                "data_collection": "deny",
                "zdr": True,
                "require_parameters": True,
                "max_price": dict.fromkeys(("prompt", "completion", "request", "image", "audio"), "0"),
            },
        }

    def _check_response(self, payload, headers):
        super()._check_response(payload, headers)
        require_zero_cost(payload)


class RequestyAdapter(ChatAdapter):
    url = "https://router.requesty.ai/v1/chat/completions"
    completion_limit_field = "max_tokens"
    # Its daily limit does not say when it ends. It also refuses now and then for other reasons, and was free again after 2 minutes.
    unnamed_wait = 120
    # Its free model thinks before each answer, and goes on after a caller has hung up. Until then the account is busy.
    timeouts = dict.fromkeys(ChatAdapter.timeouts, 900)
    busy = b"limit of concurrent requests"  # A free account gets one answer at a time, also from two projects.

    def _check_response(self, payload, headers):
        super()._check_response(payload, headers)
        require_zero_cost(payload)


class VaayaAdapter(ChatAdapter):
    url = "https://vaaya.ai/api/llm/v1/chat/completions"
    completion_limit_field = "max_tokens"
    unnamed_wait = 600  # Its daily limit says when it ends only in a sentence for people.

    def _check_response(self, payload, headers):
        require_same_model(payload, self._model)
        # An account can be set to go on with bought credit under the same model name. Only free answers have this header.
        if not headers.get("x-vaaya-free-tokens-left"):
            raise RouteSafetyError()


class GeminiAdapter(ChatAdapter):
    url = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    completion_limit_field = "max_tokens"
    unnamed_wait = 600  # For the daily limit, which is small.
    timeouts = dict.fromkeys(ChatAdapter.timeouts, 600)  # Its models think before each answer.

    def _refusal(self, error):
        try:
            text = error.read(MAX_RESPONSE_BYTES)
        except (OSError, HTTPException):
            text = b""
        if error.code == 400 and b"valid API key" in text:
            return ProviderError(401)  # Otherwise a wrong key would look like a fault of the request.
        # The time is in the text and not in a header. It is rounded down.
        wait = re.search(rb'"retryDelay":\s*"(\d{1,6})(?:\.\d+)?s"', text)
        if error.code == 429 and wait and b"PerDay" not in text:
            return ProviderError(429, retry_after=int(wait[1]) + 1)
        return super()._refusal(error)

    def _check_response(self, payload, headers):
        require_same_model(payload, self._model)


class ZaiAdapter(ChatAdapter):
    url = "https://api.z.ai/api/paas/v4/chat/completions"
    completion_limit_field = "max_tokens"
    unnamed_wait = 60  # Its documentation names no time for a refusal, and no number for the limit of its free models.
    timeouts = dict.fromkeys(ChatAdapter.timeouts, 900)  # Its models think before each answer.


class MunitoAdapter(ChatAdapter):
    url = "https://api.eu.munito.ai/inference/v1/chat/completions"  # Its address for requests that stay in Europe.
    completion_limit_field = "max_tokens"
    unnamed_wait = 60
    timeouts = dict.fromkeys(ChatAdapter.timeouts, 900)  # Free requests come after those of paying customers.

    def _options(self):
        # It promises free accounts only 2,000 tokens of answers a minute, and thinking counts as part of the answer.
        return {"reasoning_effort": "low"}

    def _check_response(self, payload, headers):
        require_same_model(payload, self._model)


class KiloAdapter(ChatAdapter):
    url = "https://ai-gateway.kilo.ai/api/v1/chat/completions"
    completion_limit_field = "max_tokens"
    unnamed_wait = 600  # It publishes neither the number of free requests nor when there are more.
    timeouts = dict.fromkeys(ChatAdapter.timeouts, 600)

    def _check_response(self, payload, headers):
        require_same_model(payload, self._model)


class ZroAdapter(ChatAdapter):
    url = "https://zro.moonmath.ai/v1/chat/completions"
    completion_limit_field = "max_tokens"
    unnamed_wait = 60
    timeouts = dict.fromkeys(ChatAdapter.timeouts, 600)

    def _refusal(self, error):
        # "Payment required" is how it says that the budget is used up. The free one comes back every day.
        return ProviderError(429, retry_after=3600) if error.code == 402 else super()._refusal(error)

    def _check_response(self, payload, headers):
        require_same_model(payload, self._model)


class LocalAdapter(ChatAdapter):
    """A model server on this computer that speaks the same protocol, such as PolyStrata, llama.cpp or Ollama."""

    completion_limit_field = "max_tokens"
    invalid_answer = (502, "structured_output_failed")  # PolyStrata's.
    # Without a graphics card, a long answer takes many minutes.
    timeouts = dict.fromkeys(ChatAdapter.timeouts, 1800)

    def __init__(self, *, port, **kwargs):
        super().__init__(**kwargs)
        self.url = f"http://127.0.0.1:{port}/v1/chat/completions"
        # Never through a proxy: that would send the request to another computer.
        self._opener = LocalOpener(build_opener(ProxyHandler({}), RejectRedirects()))
        self.port, self.wake = port, None

    def invoke(self, model, request):
        if self.wake:
            self.wake(self.port)  # Starts the server if it is off, and waits until the model is loaded.
        return super().invoke(model, request)
