import json
import threading
import unittest
from decimal import Decimal, localcontext, Inexact
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ai_inference_router.core import (ChatRequest,ChatResult,Route,Router,ProviderFailure,NoRoute,BoundedDispatcher,QueueFull)
from ai_inference_router.adapters import FunctionAdapter,HTTPChatAdapter


def req(**kw):
    return ChatRequest("chat",(("user","SYNTHETIC_PRIVATE_TEXT"),),**kw)


def route(name,*,local=True,priority=0,fn=None,price="1",caps=frozenset({"chat"})):
    fn=fn or (lambda r,m:ChatResult(name,1,1))
    return Route(name,"chat","model",FunctionAdapter(fn,local=local),priority,caps,price,price)


class RouterTests(unittest.TestCase):
    def test_private_default(self):
        cloud=route("cloud",local=False)
        with self.assertRaises(NoRoute):
            Router((cloud,)).dispatch(req())
        self.assertEqual(Router((cloud,)).dispatch(req(private=False)).result.text,"cloud")

    def test_priority_tie_and_caps(self):
        engine=Router((route("b"),route("a"),route("json",priority=2,caps=frozenset({"chat","json"}),fn=lambda *_:ChatResult('{"ok":true}'))))
        self.assertEqual(engine.dispatch(req()).result.text,"a")
        self.assertEqual(engine.dispatch(req(capabilities=frozenset({"chat","json"}))).result.text,'{"ok":true}')

    def test_priority_then_price_come_before_name(self):
        self.assertEqual(Router((route("a",priority=1),route("b"))).dispatch(req()).result.text,"b")
        routes=(route("a",price=None),route("b",price="2"),route("c",price="1"))
        ordered=Router(routes).eligible(req(input_tokens=100))
        self.assertEqual([r.name for r in ordered],["c","b","a"])

    def test_eligibility_cost_unknown(self):
        engine=Router((route("unknown",price=None),route("known",price="2")))
        r=req(input_tokens=100,max_output_tokens=100,max_estimate_usd="0.0004")
        self.assertEqual(engine.dispatch(r).result.text,"known")
        with self.assertRaises(NoRoute):
            engine.dispatch(req(input_tokens=100,max_output_tokens=100,max_estimate_usd="0.0001"))
        with self.assertRaises(NoRoute):
            engine.dispatch(req(max_estimate_usd="1"))

    def test_reserve_attempts_and_no_budget_bypass(self):
        def reject(*_):raise ProviderFailure("rate_limited",definitely_rejected=True)
        engine=Router((route("a",fn=reject),route("b")))
        with self.assertRaises(NoRoute):
            engine.dispatch(req(input_tokens=100,max_output_tokens=100,max_estimate_usd="0.0003"))
        r=engine.dispatch(req(input_tokens=100,max_output_tokens=100,max_estimate_usd="0.0004"))
        self.assertEqual(r.attempts,2)
        self.assertEqual(r.reserved_estimate_usd,Decimal("0.0004"))

    def test_uncertain_never_falls_back(self):
        calls=[]
        def bad(*_):raise ProviderFailure("uncertain",definitely_rejected=True)
        def other(*_):calls.append(1);return ChatResult("x")
        with self.assertRaises(ProviderFailure):
            Router((route("a",fn=bad),route("b",fn=other))).dispatch(req())
        self.assertEqual(calls,[])

    def test_privacy_cannot_escape_fallback(self):
        def reject(*_):raise ProviderFailure("rate_limited",definitely_rejected=True)
        with self.assertRaises(NoRoute):
            Router((route("a",fn=reject),route("b",local=False))).dispatch(req())

    def test_breaker_and_half_open(self):
        now=[0.0];count=[0]
        def flaky(*_):
            count[0]+=1
            if count[0]==1:raise ProviderFailure("rate_limited",definitely_rejected=True)
            return ChatResult("recovered")
        engine=Router((route("a",fn=flaky),route("b")),breaker_threshold=1,cooldown_s=5,clock=lambda:now[0])
        self.assertEqual(engine.dispatch(req()).result.text,"b")
        self.assertEqual(engine.dispatch(req()).result.text,"b")
        self.assertEqual(count[0],1)
        now[0]=5
        self.assertEqual(engine.dispatch(req()).result.text,"recovered")

    def test_attempt_bound(self):
        def reject(*_):raise ProviderFailure("rate_limited",definitely_rejected=True)
        seen=[]
        with self.assertRaises(NoRoute):
            Router((route("a",fn=reject),route("b",fn=reject),route("c")),max_attempts=2,event_sink=seen.append).dispatch(req())
        self.assertEqual([e["event"] for e in seen],["routing_attempt","routing_attempt","no_route"])

    def test_safe_telemetry(self):
        seen=[]
        Router((route("synthetic-untrusted-label"),),event_sink=seen.append).dispatch(req())
        self.assertEqual([(e["event"],e["ordinal"],e["outcome"]) for e in seen],[("routing_attempt",1,"success")])
        self.assertNotIn("SYNTHETIC_PRIVATE_TEXT",json.dumps(seen))
        self.assertNotIn("synthetic-untrusted-label",json.dumps(seen))

    def test_sink_failure_does_not_retry(self):
        def fail(_):raise RuntimeError("synthetic")
        self.assertEqual(Router((route("a"),),event_sink=fail).dispatch(req()).attempts,1)

    def test_bad_inputs(self):
        for kwargs in ({"private":1},{"max_output_tokens":True},{"input_tokens":-1},{"max_estimate_usd":"NaN"},{"capabilities":frozenset({"unknown"})}):
            with self.subTest(kwargs=kwargs),self.assertRaises(ValueError):
                req(**kwargs)
        with self.assertRaises(ValueError):
            ChatRequest("chat",(("unknown","text"),))

    def test_worker_bounded_cancel_and_shutdown(self):
        entered=threading.Event();release=threading.Event()
        def wait(*_):
            entered.set();release.wait(3);return ChatResult("ok")
        pool=BoundedDispatcher(Router((route("a",fn=wait),)),workers=1,queue=1)
        try:
            busy=pool.submit(req())
            self.assertTrue(entered.wait(1))
            pending=pool.submit(req())
            with self.assertRaises(QueueFull):
                pool.submit(req())
            self.assertTrue(pending.cancel())
            for _ in range(100):
                with self.assertRaises(QueueFull):
                    pool.submit(req())
            release.set()
            self.assertEqual(busy.result(2).result.text,"ok")
        finally:
            release.set();pool.close()
        with self.assertRaises(RuntimeError):
            pool.submit(req())

    def test_failing_requests_do_not_affect_other_requests_or_leak_slots(self):
        def work(_request,model):
            if model=="bad":
                raise RuntimeError("SYNTHETIC_PRIVATE_TEXT")
            return ChatResult("ok")
        adapter=FunctionAdapter(work,local=True)
        router=Router((Route("bad","bad","bad",adapter),Route("good","good","good",adapter)))
        def ask(alias):
            return ChatRequest(alias,(("user","text"),))
        with BoundedDispatcher(router,workers=2,queue=2) as pool:
            # More rounds than there are slots, so a slot lost on failure would show as QueueFull.
            for _ in range(10):
                bad,good=pool.submit(ask("bad")),pool.submit(ask("good"))
                error=bad.exception(2)
                # NoRoute once the failing route's breaker has opened.
                self.assertIsInstance(error,(ProviderFailure,NoRoute))
                self.assertNotIn("SYNTHETIC_PRIVATE_TEXT",str(error))
                self.assertEqual(good.result(2).result.text,"ok")

    def test_worker_survives_system_exit_from_an_adapter(self):
        def work(_request,model):
            if model=="exit":
                raise SystemExit("synthetic")
            return ChatResult("ok")
        adapter=FunctionAdapter(work,local=True)
        router=Router((Route("exit","exit","exit",adapter),Route("good","good","good",adapter)))
        with BoundedDispatcher(router,workers=1,queue=0) as pool:
            for _ in range(3):
                self.assertIsInstance(pool.submit(ChatRequest("exit",(("user","text"),))).exception(2),SystemExit)
                self.assertEqual(pool.submit(ChatRequest("good",(("user","text"),))).result(2).result.text,"ok")

    def test_close_accounts_for_every_accepted_request(self):
        for cancel in (False,True):
            with self.subTest(cancel=cancel):
                entered=threading.Event();release=threading.Event();calls=[]
                def work(*_):
                    calls.append(1);entered.set();release.wait(3);return ChatResult("ok")
                pool=BoundedDispatcher(Router((route("a",fn=work),)),workers=1,queue=3)
                try:
                    futures=[pool.submit(req()) for _ in range(4)]
                    self.assertTrue(entered.wait(1))
                    pool.close(wait=False,cancel_pending=cancel)
                finally:
                    release.set();pool.close(cancel_pending=False)
                self.assertTrue(all(f.done() for f in futures))
                self.assertEqual([f.cancelled() for f in futures],[False]+[cancel]*3)
                self.assertEqual(len(calls),1 if cancel else 4)

    def test_endpoint_restrictions(self):
        for endpoint in ("http://example.com/v1/chat/completions","https://u:p@example.com/v1/chat/completions","https://example.com/v1/chat/completions?q=secret","file:///chat/completions","http://localhost/v1/chat/completions"):
            with self.subTest(endpoint=endpoint),self.assertRaises(ValueError):
                HTTPChatAdapter(endpoint)
        with self.assertRaises(ValueError):
            HTTPChatAdapter("https://example.com/chat/completions",key_env="PATH")
        self.assertTrue(HTTPChatAdapter("http://127.0.0.1:11434/v1/chat/completions").is_local)

    def test_explicit_loopback_http_contract_and_redirect(self):
        calls=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                calls.append(self.path)
                body=self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.startswith("/redirect"):
                    self.send_response(307);self.send_header("Location","/v1/chat/completions");self.end_headers();return
                data=json.loads(body)
                if data["messages"][0]["role"]!="user":
                    self.send_response(400);self.end_headers();return
                raw=json.dumps({"choices":[{"message":{"content":"synthetic response"}}],"usage":{"prompt_tokens":2,"completion_tokens":3}}).encode()
                self.send_response(200);self.send_header("Content-Length",str(len(raw)));self.end_headers();self.wfile.write(raw)
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            endpoint=f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
            adapter=HTTPChatAdapter(endpoint)
            result=Router((Route("a","chat","model",adapter),)).dispatch(req())
            self.assertEqual(result.result.text,"synthetic response")
            self.assertEqual(result.result.output_tokens,3)
            with self.assertRaises(ProviderFailure):
                HTTPChatAdapter(f"http://127.0.0.1:{server.server_port}/redirect/chat/completions").complete(req(),"model")
            self.assertEqual(calls,["/v1/chat/completions","/redirect/chat/completions"])
        finally:
            server.shutdown();server.server_close();thread.join()

    def test_empty_userinfo_and_large_decimal_exponent_rejected(self):
        with self.assertRaises(ValueError):
            HTTPChatAdapter("https://@example.com/v1/chat/completions")
        with self.assertRaises(ValueError):
            req(max_estimate_usd="0e999999")
        # Slash-qualified compatible model ids are supported.
        r=Route("a","chat","vendor/model",FunctionAdapter(lambda *_:ChatResult("ok"),local=True))
        self.assertEqual(Router((r,)).dispatch(req()).result.text,"ok")


    def test_cost_context_isolation(self):
        engine=Router((route("a",price="1.000000000001"),))
        r=req(input_tokens=1000000,max_output_tokens=1,max_estimate_usd="1.000001")
        with localcontext() as ctx:
            ctx.prec=6
            ctx.traps[Inexact]=True
            with self.assertRaises(NoRoute):
                engine.dispatch(r)

    def test_stale_settlement_cannot_release_half_open_trial(self):
        now=[0]; first=threading.Event(); trial=threading.Event()
        release_first=threading.Event(); release_trial=threading.Event()
        count=[0]; lock=threading.Lock()
        def backend(*_):
            with lock:
                count[0]+=1; n=count[0]
            if n==1:
                first.set();release_first.wait(3)
            elif n==2:
                raise ProviderFailure("rate_limited",definitely_rejected=True)
            elif n==3:
                trial.set();release_trial.wait(3)
            return ChatResult("ok")
        engine=Router((route("a",fn=backend),),breaker_threshold=1,cooldown_s=5,clock=lambda:now[0])
        pool=BoundedDispatcher(engine,workers=2,queue=0)
        try:
            a=pool.submit(req());self.assertTrue(first.wait(1))
            with self.assertRaises(NoRoute):engine.dispatch(req())
            now[0]=5
            c=pool.submit(req());self.assertTrue(trial.wait(1))
            with self.assertRaises(NoRoute):engine.dispatch(req())
            release_first.set();self.assertEqual(a.result(2).result.text,"ok")
            with self.assertRaises(NoRoute):engine.dispatch(req())
            release_trial.set();self.assertEqual(c.result(2).result.text,"ok")
            self.assertEqual(engine.dispatch(req()).result.text,"ok")
        finally:
            release_first.set();release_trial.set();pool.close()

    def test_invalid_json_response_fails_closed(self):
        capabilities = frozenset({"chat", "json"})
        events = []
        fallback_calls = []

        def fallback(*_args):
            fallback_calls.append(True)
            return ChatResult("{}")

        for response in ("not JSON", "[]", '{"nested":{"x":1,"x":2}}',
                         '{"x":[NaN]}', '{"x":Infinity}', '{"x":-Infinity}'):
            with self.subTest(response=response):
                engine = Router(
                    (route("a", caps=capabilities, fn=lambda *_: ChatResult(response)),
                     route("b", caps=capabilities, fn=fallback)),
                    event_sink=events.append,
                )
                with self.assertRaises(ProviderFailure) as ctx:
                    engine.dispatch(req(capabilities=capabilities))
                self.assertEqual(ctx.exception.reason, "invalid_response")
                self.assertFalse(ctx.exception.definitely_rejected)
                self.assertEqual(events[-1]["outcome"], "invalid_response")
        self.assertEqual(fallback_calls, [])

    def test_http_failure_and_truncated_framing(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                # Closing with the request unread makes Windows reset the connection.
                self.rfile.read(int(self.headers["Content-Length"]))
                status=429 if self.path.startswith("/rate") else 503 if self.path.startswith("/outage") else 200
                self.send_response(status)
                raw=b'{"choices":[{"message":{"content":"ok"}}]}'
                if self.path.startswith("/malformed"): raw=b'not json'
                if self.path.startswith("/duplicate"):
                    raw = b'{"choices":[],"choices":[{"message":{"content":"ok"}}]}'
                if self.path.startswith("/constant"):
                    raw = b'{"choices":[{"message":{"content":"ok"}}],"extra":NaN}'
                if self.path.startswith("/inner"):
                    raw = json.dumps({"choices": [{"message": {"content": '{"x":1,"x":2}'}}]}).encode()
                self.send_header("Content-Length",str(len(raw)+(100 if self.path.startswith("/truncated") else 0)))
                self.end_headers();self.wfile.write(raw)
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            for path,retryable in (("rate",True),("outage",False),("truncated",False),("malformed",False),
                                    ("duplicate",False),("constant",False),("inner",False)):
                a=HTTPChatAdapter(f"http://127.0.0.1:{server.server_port}/{path}/chat/completions")
                capabilities = frozenset({"chat", "json"}) if path == "inner" else frozenset({"chat"})
                with self.assertRaises(ProviderFailure) as ctx:
                    a.complete(req(capabilities=capabilities), "model")
                self.assertEqual(ctx.exception.definitely_rejected, retryable)
                if path in {"duplicate", "constant", "inner"}:
                    self.assertEqual(ctx.exception.reason, "invalid_response")
        finally:
            server.shutdown();server.server_close();t.join()


    def test_timeout_and_explicit_credentials(self):
        import os
        from unittest.mock import patch
        calls=[]; release=threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                # Closing with the request unread makes Windows reset the connection.
                self.rfile.read(int(self.headers["Content-Length"]))
                calls.append(self.headers.get("Authorization"))
                if self.path.startswith("/slow"):
                    release.wait(1);return
                raw=b'{"choices":[{"message":{"content":"ok"}}]}'
                self.send_response(200);self.send_header("Content-Length",str(len(raw)))
                self.end_headers();self.wfile.write(raw)
        server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            url=f"http://127.0.0.1:{server.server_port}"
            a=HTTPChatAdapter(url+"/chat/completions",key_env="AI_ROUTER_API_KEY_TEST")
            with patch.dict(os.environ,{"AI_ROUTER_API_KEY_TEST":""}):
                with self.assertRaises(ProviderFailure):a.complete(req(),"model")
                self.assertEqual(calls,[])
            with patch.dict(os.environ,{"AI_ROUTER_API_KEY_TEST":"fictional-test-key"}):
                self.assertEqual(a.complete(req(),"model").text,"ok")
                self.assertEqual(calls,["Bearer fictional-test-key"])
            with self.assertRaises(ProviderFailure) as ctx:
                HTTPChatAdapter(url+"/slow/chat/completions",timeout=0.05).complete(req(),"model")
            self.assertFalse(ctx.exception.definitely_rejected)
        finally:
            release.set();server.shutdown();server.server_close();t.join()
