"""Explicit local/cloud-compatible HTTP adapters. No automatic discovery or network calls."""
from __future__ import annotations

import json
import http.client
import os
import re
import socket
import time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, ProxyHandler, build_opener

from .core import ChatRequest, ChatResult, ProviderFailure, _load_json_object


class FunctionAdapter:
    """Inject a trusted function, useful for deterministic synthetic tests."""
    def __init__(self, fn: Callable[[ChatRequest, str], ChatResult], *, local: bool):
        if type(local) is not bool:
            raise ValueError("local must be boolean")
        self._fn, self._local = fn, local

    @property
    def is_local(self) -> bool:
        return self._local

    def complete(self, request: ChatRequest, model: str) -> ChatResult:
        return self._fn(request, model)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class HTTPChatAdapter:
    """Explicit OpenAI-compatible chat-completions endpoint (HTTP only on IP loopback)."""

    def __init__(self, endpoint: str, *, key_env: str | None = None, timeout: float = 20,
                 max_response_bytes: int = 2_000_000):
        if not isinstance(endpoint, str) or len(endpoint) > 1024 or any(ch.isspace() for ch in endpoint):
            raise ValueError("invalid endpoint")
        try:
            parts = urlsplit(endpoint)
            port = parts.port
        except ValueError:
            raise ValueError("invalid endpoint") from None
        local = parts.hostname in {"127.0.0.1", "::1"}
        if parts.scheme not in {"http", "https"} or (parts.scheme == "http" and not local) or not parts.hostname or parts.username is not None or parts.password is not None or parts.query or parts.fragment or not parts.path.endswith("/chat/completions"):
            raise ValueError("endpoint must be HTTPS or numeric loopback HTTP chat-completions")
        if key_env is not None and (not isinstance(key_env, str) or not re.fullmatch(r"AI_ROUTER_API_KEY_[A-Z0-9_]{1,48}", key_env)):
            raise ValueError("invalid credential reference")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= 120 or type(max_response_bytes) is not int or not 1024 <= max_response_bytes <= 8_000_000:
            raise ValueError("invalid network bounds")
        self._endpoint, self._local, self._key_env, self._timeout, self._max = endpoint, local, key_env, timeout, max_response_bytes
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    @property
    def is_local(self) -> bool:
        return self._local

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self._key_env:
            key = os.environ.get(self._key_env)
            if not key or len(key) > 8192 or any(ch in key for ch in "\r\n"):
                raise ProviderFailure("misconfigured")
            headers["Authorization"] = "Bearer " + key
        return headers

    def _fetch(self, outgoing: Request) -> bytes:
        """Read one bounded response. Network and HTTP errors are left to the caller."""
        deadline = time.monotonic() + self._timeout
        chunks = bytearray()
        with self._opener.open(outgoing, timeout=self._timeout) as response:
            if response.length is not None and response.length > self._max:
                raise ProviderFailure("invalid_response")
            while len(chunks) <= self._max:
                if time.monotonic() >= deadline:
                    raise ProviderFailure("uncertain")
                chunk = response.read1(min(65536, self._max + 1 - len(chunks)))
                if not chunk:
                    if response.length not in (None, 0):
                        raise ProviderFailure("invalid_response")
                    break
                chunks.extend(chunk)
        if len(chunks) > self._max:
            raise ProviderFailure("invalid_response")
        return bytes(chunks)

    def probe(self, model: str) -> str:
        """Ask the server for its model list and return a fixed status word.

        Sends no prompt. The list is read from `/models`, next to `/chat/completions`.
        """
        url = self._endpoint.removesuffix("/chat/completions") + "/models"
        try:
            raw = self._fetch(Request(url, headers=self._headers(), method="GET"))
        except ProviderFailure as exc:
            return "unavailable" if exc.reason == "uncertain" else exc.reason
        except HTTPError as exc:
            code = exc.code
            exc.close()
            return {401: "unauthorized", 403: "unauthorized", 404: "no_model_list",
                    405: "no_model_list", 429: "rate_limited"}.get(code, "unavailable")
        except (OSError, http.client.HTTPException):
            return "unavailable"
        try:
            listed = {entry["id"] for entry in _load_json_object(raw)["data"]}
        except (ValueError, KeyError, TypeError, RecursionError):
            return "invalid_response"
        return "ok" if model in listed else "model_not_listed"

    def complete(self, request: ChatRequest, model: str) -> ChatResult:
        if request.private and not self._local:
            raise ProviderFailure("misconfigured")
        headers = {"Content-Type": "application/json"} | self._headers()
        data = {"model": model, "messages": [{"role": role,"content": text} for role,text in request.messages],
                "max_tokens": request.max_output_tokens, "stream": False}
        if "json" in request.capabilities:
            data["response_format"] = {"type": "json_object"}
        outgoing = Request(self._endpoint, data=json.dumps(data).encode("utf-8"), headers=headers, method="POST")
        try:
            raw = self._fetch(outgoing)
        except HTTPError as exc:
            code = exc.code
            exc.close()
            if code == 429:
                raise ProviderFailure("rate_limited", definitely_rejected=True) from None
            # Other HTTP errors and timeouts might have incurred work. No automatic retry.
            raise ProviderFailure("uncertain") from None
        except (URLError, OSError, socket.timeout, http.client.HTTPException):
            raise ProviderFailure("uncertain") from None
        try:
            payload = _load_json_object(raw)
            text = payload["choices"][0]["message"]["content"]
            usage = payload.get("usage")
            if usage is None:
                usage = {}
            if not isinstance(usage, dict):
                raise ValueError("invalid usage")
            if "json" in request.capabilities:
                _load_json_object(text)
            return ChatResult(text, usage.get("prompt_tokens"), usage.get("completion_tokens"))
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, RecursionError):
            raise ProviderFailure("invalid_response") from None
