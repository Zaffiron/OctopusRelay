"""Bounded, non-streaming chat adapters for explicitly reviewed routes."""

import json
import time
from datetime import timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .providers import ProviderError, Result, RouteSafetyError

MAX_RESPONSE_BYTES = 1_048_576
SYSTEM_MESSAGE = (
    "Return the user's message verbatim followed by exactly one newline. "
    "Output the text only, with no markup or explanation."
)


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
    def __init__(self, *, credential, model, prompt_token_limit, completion_token_limit):
        self._credential = credential
        self._model = model
        self._prompt_token_limit = prompt_token_limit
        self._completion_token_limit = completion_token_limit
        self._opener = build_opener(RejectRedirects())

    def estimate_usage(self, request):
        # Reserve the reviewed model-specific input bound for the entire admitted
        # context, including the system prompt and chat framing.
        return {
            "requests": 1,
            "tokens": self._prompt_token_limit + self._completion_token_limit,
        }

    def _options(self):
        return {}

    def _check_response(self, payload):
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
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_MESSAGE},
                {"role": "user", "content": request.objective},
            ],
            "stream": False,
            "max_completion_tokens": self._completion_token_limit,
            **self._options(),
        }
        http_request = Request(
            self.url, data=json.dumps(payload).encode(), method="POST",
            headers={"Authorization": f"Bearer {credential}", "Content-Type": "application/json",
                     "Accept": "application/json"},
        )
        try:
            with self._opener.open(http_request, timeout=30) as response:
                delay = retry_after(response.headers.get("Retry-After"), time.time())
                body = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as error:
            try:
                delay = retry_after(error.headers.get("Retry-After"), time.time()) if error.headers else None
                raise ProviderError(error.code, retry_after=delay) from None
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
        self._check_response(payload)
        try:
            choice = payload["choices"][0]
            if choice["finish_reason"] not in ("stop", "length"):
                raise ValueError
            content = choice["message"]["content"]
            if not isinstance(content, str):
                raise ValueError
            output = content.encode()
        except (KeyError, IndexError, TypeError, ValueError):
            raise ProviderError(502) from None
        usage = payload.get("usage")
        tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
        return Result(output, {"tokens": tokens} if type(tokens) is int and tokens > 0 else {})


class GroqAdapter(ChatAdapter):
    url = "https://api.groq.com/openai/v1/chat/completions"


class OpenRouterAdapter(ChatAdapter):
    url = "https://openrouter.ai/api/v1/chat/completions"

    def __init__(self, *, endpoint, **kwargs):
        super().__init__(**kwargs)
        self._endpoint = endpoint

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

    def _check_response(self, payload):
        super()._check_response(payload)
        usage = payload.get("usage")
        cost = usage.get("cost") if isinstance(usage, dict) else None
        if cost is not None:
            try:
                if Decimal(str(cost)) == 0:
                    return
            except InvalidOperation:
                pass
        # Quarantine unexpected, unparseable or missing cost evidence.
        raise RouteSafetyError()
