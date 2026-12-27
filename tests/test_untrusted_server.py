"""A server that misbehaves, and settings that must not leak a request or a key."""
import contextlib
import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from ai_inference_router.adapters import HTTPChatAdapter
from ai_inference_router.core import ChatRequest, ProviderFailure

KEY_ENV = "AI_ROUTER_API_KEY_THREAT_TEST"
REQUEST = ChatRequest("chat", (("user", "synthetic"),))


def answer(**extra):
    return json.dumps({"choices": [{"message": {"content": "ok"}}], **extra}).encode()


@contextlib.contextmanager
def server(respond):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(self.path)
            with contextlib.suppress(OSError):  # the client may hang up first
                respond(self)

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{http.server_port}/chat/completions", seen
    finally:
        http.shutdown()
        http.server_close()
        thread.join()


def reply(body, length=None, pause=0.0):
    """Send `body`, with a stated length, or with none if `length` is 0."""
    def respond(handler):
        handler.send_response(200)
        if length != 0:
            handler.send_header("Content-Length", str(length or len(body)))
        handler.end_headers()
        for start in range(0, len(body), len(body) if not pause else 1):
            handler.wfile.write(body[start:] if not pause else body[start:start + 1])
            handler.wfile.flush()
            time.sleep(pause)
    return respond


class UntrustedServerTests(unittest.TestCase):
    def outcome(self, url, **options):
        with self.assertRaises(ProviderFailure) as caught:
            HTTPChatAdapter(url, **options).complete(REQUEST, "model")
        self.assertFalse(caught.exception.definitely_rejected)
        return caught.exception.reason

    def test_only_a_429_allows_another_attempt(self):
        # Any other error may follow work that was already done and charged for.
        for status, retry in ((400, False), (401, False), (403, False), (429, True), (500, False), (503, False)):
            def respond(handler, status=status):
                handler.send_response(status)
                handler.send_header("Content-Length", "0")
                handler.end_headers()
            with self.subTest(status), server(respond) as (url, _), self.assertRaises(ProviderFailure) as caught:
                HTTPChatAdapter(url).complete(REQUEST, "model")
            self.assertEqual(caught.exception.definitely_rejected, retry)

    def test_large_answers_are_refused(self):
        for name, respond in (("stated", reply(b"{}", length=5000)), ("not stated", reply(answer() + b" " * 5000, length=0))):
            with self.subTest(name), server(respond) as (url, _):
                self.assertEqual(self.outcome(url, max_response_bytes=1024), "invalid_response")

    def test_answer_that_trickles_in_is_cut_off(self):
        # Each byte arrives well inside the socket timeout; only the overall limit stops it.
        with server(reply(answer() + b" " * 200, pause=0.02)) as (url, _):
            started = time.monotonic()
            self.assertEqual(self.outcome(url, timeout=0.5), "uncertain")
            self.assertLess(time.monotonic() - started, 3)

    def test_impossible_usage_is_refused_and_missing_usage_is_unknown(self):
        for usage in ({"prompt_tokens": -1}, {"prompt_tokens": True}, {"completion_tokens": 10**9},
                      {"completion_tokens": "5"}, [], "5"):
            with self.subTest(usage=usage), server(reply(answer(usage=usage))) as (url, _):
                self.assertEqual(self.outcome(url), "invalid_response")
        with server(reply(answer())) as (url, _):
            result = HTTPChatAdapter(url).complete(REQUEST, "model")
            self.assertEqual((result.input_tokens, result.output_tokens), (None, None))

    def test_proxy_settings_are_ignored(self):
        with server(reply(answer())) as (url, seen), server(reply(b"proxy")) as (proxy, proxied):
            settings = {"http_proxy": proxy, "HTTP_PROXY": proxy, "no_proxy": "", "NO_PROXY": ""}
            with patch.dict(os.environ, settings):
                self.assertEqual(HTTPChatAdapter(url).complete(REQUEST, "model").text, "ok")
        self.assertEqual((len(seen), proxied), (1, []))

    def test_unusable_key_stops_before_the_request(self):
        with server(reply(answer())) as (url, seen):
            for key in ("", "synthetic\nX-Extra: 1", "synthetic\r", "x" * 8193):
                with self.subTest(length=len(key)), patch.dict(os.environ, {KEY_ENV: key}):
                    self.assertEqual(self.outcome(url, key_env=KEY_ENV), "misconfigured")
            self.assertEqual(seen, [])

    def test_adapter_itself_refuses_to_send_a_private_request_away(self):
        adapter = HTTPChatAdapter("https://example.invalid/chat/completions")
        with patch.object(adapter, "_fetch") as fetch, self.assertRaises(ProviderFailure) as caught:
            adapter.complete(REQUEST, "model")
        self.assertEqual(caught.exception.reason, "misconfigured")
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
