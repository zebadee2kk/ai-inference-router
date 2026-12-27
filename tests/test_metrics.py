import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from ai_inference_router.adapters import FunctionAdapter
from ai_inference_router.core import (BoundedDispatcher, ChatRequest, ChatResult, NoRoute,
                                      ProviderFailure, QueueFull, Route, Router)


def ask(**options):
    return ChatRequest("chat", (("user", "MARK prompt"),), **options)


def route(name, work, **options):
    return Route(name, "chat", "MARK-model", FunctionAdapter(work, local=True), **options)


def busy(*_):
    raise ProviderFailure("rate_limited", definitely_rejected=True)


class MetricsTests(unittest.TestCase):
    def test_events_hold_time_reported_tokens_and_estimate(self):
        now = [100.0]
        seen = []

        def work(seconds, answer):
            def call(*_):
                now[0] += seconds
                if isinstance(answer, Exception):
                    raise answer
                return answer
            return call

        router = Router((
            route("MARK-a", work(0.25, ProviderFailure("rate_limited", definitely_rejected=True)),
                  input_per_million_usd="1", output_per_million_usd="2"),
            route("MARK-b", work(1.5, ChatResult("MARK answer", 7, 0)), priority=1),
        ), event_sink=seen.append, clock=lambda: now[0])
        router.dispatch(ask(input_tokens=100, max_output_tokens=50))
        self.assertEqual(seen, [
            {"event": "routing_attempt", "duration_ms": 250, "ordinal": 1, "outcome": "rate_limited",
             "reported_input_tokens": None, "reported_output_tokens": None, "estimated_cost_usd": "0.0002"},
            {"event": "routing_attempt", "duration_ms": 1500, "ordinal": 2, "outcome": "success",
             "reported_input_tokens": 7, "reported_output_tokens": 0, "estimated_cost_usd": None},
        ])
        self.assertNotIn("MARK", json.dumps(seen))

    def test_request_without_a_route_is_reported(self):
        seen = []
        router = Router((route("a", busy),), event_sink=seen.append, clock=lambda: 0.0)
        for request, attempts in ((ask(max_estimate_usd="1"), 0), (ask(), 1)):
            seen.clear()
            with self.assertRaises(NoRoute):
                router.dispatch(request)
            self.assertEqual(seen[-1], {"event": "no_route", "duration_ms": 0, "attempts": attempts})

    def test_unexpected_errors_are_reported_without_their_text(self):
        for error in (RuntimeError("MARK"), SystemExit("MARK")):
            seen = []

            def fail(*_):
                raise error
            with self.subTest(type(error).__name__), self.assertRaises((ProviderFailure, SystemExit)):
                Router((route("a", fail),), event_sink=seen.append).dispatch(ask())
            self.assertEqual([event["outcome"] for event in seen], ["uncertain"])
            self.assertNotIn("MARK", json.dumps(seen))


class LimitTests(unittest.TestCase):
    def test_route_recovers_after_a_trial_call_ends_in_system_exit(self):
        now = [0.0]
        failures = [ProviderFailure("rate_limited", definitely_rejected=True), SystemExit()]

        def work(*_):
            if failures:
                raise failures.pop(0)
            return ChatResult("ok")
        router = Router((route("a", work),), breaker_threshold=1, cooldown_s=5, clock=lambda: now[0])
        with self.assertRaises(NoRoute):
            router.dispatch(ask())
        now[0] = 5
        with self.assertRaises(SystemExit):
            router.dispatch(ask())
        now[0] = 9
        with self.assertRaises(NoRoute):
            router.dispatch(ask())
        now[0] = 10
        self.assertEqual(router.dispatch(ask()).result.text, "ok")

    def test_open_circuit_lets_through_one_trial_under_load(self):
        now = [0.0]
        healthy = threading.Event()
        release = threading.Event()
        entered = threading.Event()
        calls = []

        def work(*_):
            if not healthy.is_set():
                busy()
            calls.append(1)
            entered.set()
            release.wait(10)
            return ChatResult("ok")

        router = Router((route("a", work),), breaker_threshold=1, cooldown_s=5, clock=lambda: now[0])
        with self.assertRaises(NoRoute):
            router.dispatch(ask())
        now[0] = 5
        healthy.set()

        def attempt(_):
            try:
                return router.dispatch(ask()).result.text
            except NoRoute:
                return "skipped"
        with ThreadPoolExecutor(16) as pool:
            try:
                trial = pool.submit(attempt, 0)
                self.assertTrue(entered.wait(10))
                others = list(pool.map(attempt, range(200)))
            finally:
                release.set()
            self.assertEqual(trial.result(10), "ok")
        self.assertEqual(others, ["skipped"] * 200)
        self.assertEqual(len(calls), 1)
        self.assertEqual(attempt(0), "ok")

    def test_queue_limits_hold_under_load(self):
        lock = threading.Lock()
        running = [0]
        most = [0]

        def work(*_):
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
            time.sleep(0.001)
            with lock:
                running[0] -= 1
            return ChatResult("ok")

        accepted, refused = [], []
        with BoundedDispatcher(Router((route("a", work),)), workers=3, queue=5) as pool:
            def submit(_):
                try:
                    future = pool.submit(ask())
                except QueueFull:
                    refused.append(1)
                else:
                    accepted.append(future)
            with ThreadPoolExecutor(12) as callers:
                list(callers.map(submit, range(600)))
            answers = [future.result(10).result.text for future in accepted]
        self.assertEqual(len(accepted) + len(refused), 600)
        self.assertTrue(refused)
        self.assertEqual(answers, ["ok"] * len(accepted))
        self.assertLessEqual(most[0], 3)


if __name__ == "__main__":
    unittest.main()
