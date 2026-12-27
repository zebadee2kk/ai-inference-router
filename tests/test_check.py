import contextlib
import io
import json
import os
import socket
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

from ai_inference_router.adapters import FunctionAdapter, HTTPChatAdapter
from ai_inference_router.cli import main
from ai_inference_router.core import ChatRequest, ChatResult, Route, Router

MODELS = {"object": "list", "data": [{"id": "other"}, {"id": "wanted"}]}
KEY_ENV = "AI_ROUTER_API_KEY_CHECK_TEST"


@contextlib.contextmanager
def server(replies):
    """Serves `replies[first path segment] = (status, body)` and records each request."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            seen.append((self.command, self.path, self.headers.get("Authorization")))
            status, body = replies[self.path.split("/")[1]]
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/good/models")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_POST = do_GET

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{http.server_port}", seen
    finally:
        http.shutdown()
        http.server_close()
        thread.join()


class CheckTests(unittest.TestCase):
    def test_each_answer_has_a_fixed_status(self):
        cases = {
            "good": (200, MODELS, "ok"),
            "other": (200, {"data": [{"id": "other"}]}, "model_not_listed"),
            "empty": (200, {"data": []}, "model_not_listed"),
            "denied": (401, b"MARK", "unauthorized"),
            "forbidden": (403, b"MARK", "unauthorized"),
            "missing": (404, b"MARK", "no_model_list"),
            "method": (405, b"MARK", "no_model_list"),
            "busy": (429, b"MARK", "rate_limited"),
            "broken": (500, b"MARK", "unavailable"),
            "moved": (302, b"", "unavailable"),
            "text": (200, b"MARK", "invalid_response"),
            "array": (200, [], "invalid_response"),
            "shape": (200, {"data": ["MARK"]}, "invalid_response"),
            "null": (200, {"data": None}, "invalid_response"),
            "unhashable": (200, {"data": [{"id": []}]}, "invalid_response"),
            "duplicate": (200, b'{"data":[],"data":[{"id":"wanted"}]}', "invalid_response"),
            "large": (200, b" " * 3000, "invalid_response"),
        }
        with server({name: case[:2] for name, case in cases.items()}) as (base, seen):
            for name, (_, _, expected) in cases.items():
                with self.subTest(name):
                    adapter = HTTPChatAdapter(f"{base}/{name}/chat/completions", max_response_bytes=2048)
                    self.assertEqual(adapter.probe("wanted"), expected)
        # One GET for each route. No prompt, no retry, and the redirect is not followed.
        self.assertEqual(seen, [("GET", f"/{name}/models", None) for name in cases])

    def test_server_that_is_down(self):
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            port = unused.getsockname()[1]
            adapter = HTTPChatAdapter(f"http://127.0.0.1:{port}/chat/completions", timeout=2)
            self.assertEqual(adapter.probe("wanted"), "unavailable")

    def test_key_is_sent_only_from_its_variable(self):
        with server({"good": (200, MODELS)}) as (base, seen):
            adapter = HTTPChatAdapter(f"{base}/good/chat/completions", key_env=KEY_ENV)
            with patch.dict(os.environ):
                os.environ.pop(KEY_ENV, None)
                self.assertEqual(adapter.probe("wanted"), "misconfigured")
                self.assertEqual(seen, [])
                os.environ[KEY_ENV] = "synthetic-key"
                self.assertEqual(adapter.probe("wanted"), "ok")
        self.assertEqual(seen, [("GET", "/good/models", "Bearer synthetic-key")])

    def test_remote_routes_need_permission(self):
        remote = HTTPChatAdapter("https://example.invalid/v1/chat/completions")
        function = FunctionAdapter(lambda *_: ChatResult("x"), local=True)
        router = Router((Route("remote", "chat", "m", remote), Route("function", "chat", "m", function)))
        with patch.object(HTTPChatAdapter, "probe", return_value="ok") as probe:
            self.assertEqual(router.check(), ("skipped_remote", "not_supported"))
            probe.assert_not_called()
            self.assertEqual(router.check(allow_remote=True), ("ok", "not_supported"))

    def test_check_does_not_change_routing(self):
        class Adapter(FunctionAdapter):
            def probe(self, model):
                return "unavailable"

        first = Adapter(lambda *_: ChatResult("first"), local=True)
        router = Router((Route("first", "chat", "m", first),), breaker_threshold=1)
        for _ in range(3):
            self.assertEqual(router.check(), ("unavailable",))
        self.assertEqual(router.dispatch(ChatRequest("chat", (("user", "x"),))).result.text, "first")

    def test_command_line(self):
        with server({"good": (200, MODELS), "denied": (401, b"MARK")}) as (base, _), TemporaryDirectory() as folder:
            def run(*names):
                path = Path(folder) / "MARK-routes.json"
                path.write_text(json.dumps({"schema_version": 1, "routes": [
                    {"name": f"MARK-{name}", "alias": "chat", "model": "wanted",
                     "endpoint": f"{base}/{name}/chat/completions"} for name in names]}))
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    code = main(["check", "--config", str(path)])
                self.assertNotIn("MARK", out.getvalue())
                self.assertNotIn("127.0.0.1", out.getvalue())
                return code, [row["status"] for row in json.loads(out.getvalue())["routes"]]

            self.assertEqual(run("good"), (0, ["ok"]))
            self.assertEqual(run("denied", "good"), (1, ["unauthorized", "ok"]))


if __name__ == "__main__":
    unittest.main()
