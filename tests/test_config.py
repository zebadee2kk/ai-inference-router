import contextlib
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_inference_router.adapters import HTTPChatAdapter
from ai_inference_router.cli import main
from ai_inference_router.config import load_router, router_from_mapping
from ai_inference_router.core import ChatRequest, ChatResult, NoRoute, ProviderFailure


def config():
    return {"schema_version": 1, "routes": [
        {"name": "one", "alias": "chat", "model": "first", "endpoint": "http://127.0.0.1:8000/v1/chat/completions"},
        {"name": "two", "alias": "chat", "model": "second", "endpoint": "https://example.invalid/v1/chat/completions", "priority": 1}]}


class ConfigurationTests(unittest.TestCase):
    def test_private_default_does_not_fallback_to_remote(self):
        router = router_from_mapping(config())
        with patch.object(HTTPChatAdapter, "complete", side_effect=ProviderFailure("rate_limited", definitely_rejected=True)) as call:
            with self.assertRaises(NoRoute):
                router.dispatch(ChatRequest("chat", (("user", "fixture"),)))
            self.assertEqual(call.call_count, 1)

    def test_opt_in_rejected_first_route_fallback(self):
        router = router_from_mapping(config())
        with patch.object(HTTPChatAdapter, "complete", side_effect=[ProviderFailure("rate_limited", definitely_rejected=True), ChatResult("fixture success")]) as call:
            result = router.dispatch(ChatRequest("chat", (("user", "fixture"),), private=False))
            self.assertEqual(result.result.text, "fixture success")
            self.assertEqual(call.call_count, 2)

    def test_unknown_effect_never_fallback(self):
        router = router_from_mapping(config())
        with patch.object(HTTPChatAdapter, "complete", side_effect=ProviderFailure("uncertain")) as call:
            with self.assertRaises(ProviderFailure):
                router.dispatch(ChatRequest("chat", (("user", "fixture"),), private=False))
            self.assertEqual(call.call_count, 1)

    def test_bad_schema_and_fields(self):
        for key, value in [("schema_version", True), ("max_attempts", 0), ("extra", "fixture")]:
            with self.subTest(key=key):
                data = config()
                data[key] = value
                with self.assertRaises(ValueError):
                    router_from_mapping(data)
        for key, value in [("api_key", "fixture"), ("capabilities", ["chat", "chat"]), ("endpoint", "http://example.invalid/v1/chat/completions"), ("key_env", "PATH")]:
            with self.subTest(key=key):
                data = config()
                data["routes"][0][key] = value
                with self.assertRaises(ValueError):
                    router_from_mapping(data)

    def test_duplicate_route_name_and_key(self):
        data = config()
        data["routes"][1]["name"] = "one"
        with self.assertRaises(ValueError):
            router_from_mapping(data)
        with TemporaryDirectory() as d:
            p = Path(d) / "routes.json"
            p.write_text('{"schema_version":1,"schema_version":1,"routes":[]}')
            with self.assertRaises(ValueError):
                load_router(p)

    def test_unknown_price_never_satisfies_estimate_cap(self):
        router = router_from_mapping(config())
        with patch.object(HTTPChatAdapter, "complete") as call:
            with self.assertRaises(NoRoute):
                router.dispatch(ChatRequest("chat", (("user", "fixture"),), input_tokens=10, max_estimate_usd="1"))
            call.assert_not_called()

    def test_loopback_http_fallback_end_to_end(self):
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass
            def do_POST(self):
                seen.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.startswith("/first/"):
                    self.send_response(429)
                    self.end_headers()
                    return
                body = json.dumps({"choices":[{"message":{"content":"loopback fixture"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            data = config()
            for index, prefix in enumerate(("first", "second")):
                data["routes"][index]["endpoint"] = f"http://127.0.0.1:{server.server_port}/{prefix}/chat/completions"
            result = router_from_mapping(data).dispatch(ChatRequest("chat", (("user", "fixture"),)))
            self.assertEqual(result.result.text, "loopback fixture")
            self.assertEqual(seen, ["/first/chat/completions", "/second/chat/completions"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_cli_stdin_and_safe_error(self):
        with TemporaryDirectory() as d:
            p = Path(d) / "routes.json"
            p.write_text(json.dumps(config()))
            with patch("sys.stdin", io.StringIO("fixture")), patch.object(HTTPChatAdapter, "complete", return_value=ChatResult("answer")), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["route", "--config", str(p), "--alias", "chat"]), 0)
                self.assertEqual(out.getvalue(), "answer\n")
            p.write_text('{"secret_field":"fixture-marker"}')
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(main(["route", "--config", str(p), "--alias", "chat"]), 2)
                self.assertNotIn("fixture-marker", err.getvalue())
