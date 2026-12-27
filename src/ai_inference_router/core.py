"""Deterministic, bounded routing. No request contents enter the event sink."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, Context, localcontext
import re
import json
import time
from threading import BoundedSemaphore, Lock
from typing import Callable, Protocol

_MONEY_CONTEXT = Context(prec=48)

_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,79}\Z")
_CAPS = frozenset({"chat", "json"})
_REASONS = frozenset({"rate_limited", "rejected", "unavailable", "uncertain", "invalid_response", "misconfigured"})


def _load_json_object(source: str | bytes) -> dict:
    def unique_members(pairs: list[tuple[str, object]]) -> dict:
        members = {}
        for name, value in pairs:
            if name in members:
                raise ValueError("duplicate JSON member")
            members[name] = value
        return members

    def reject_constant(_value: str) -> None:
        raise ValueError("invalid JSON constant")

    decoded = json.loads(source, object_pairs_hook=unique_members, parse_constant=reject_constant)
    if not isinstance(decoded, dict):
        raise ValueError("expected JSON object")
    return decoded


def _id(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("invalid identifier")
    return value


def _model(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}\Z", value):
        raise ValueError("invalid model identifier")
    return value


def _count(value: int, *, maximum: int = 1_000_000) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("invalid token count")
    return value


def _money(value: Decimal | str | None) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, (Decimal, str)) or len(str(value)) > 80:
        raise ValueError("money must be a bounded decimal string")
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise ValueError("invalid money") from None
    if not result.is_finite() or result < 0 or result > Decimal("100000000") or not -12 <= result.as_tuple().exponent <= 12:
        raise ValueError("invalid money")
    return result


@dataclass(frozen=True)
class ChatRequest:
    alias: str
    messages: tuple[tuple[str, str], ...]
    max_output_tokens: int = 256
    input_tokens: int | None = None
    private: bool = True
    capabilities: frozenset[str] = frozenset({"chat"})
    max_estimate_usd: Decimal | str | None = None

    def __post_init__(self):
        _id(self.alias)
        if not isinstance(self.messages, tuple) or not 1 <= len(self.messages) <= 128:
            raise ValueError("messages must be a bounded tuple")
        for message in self.messages:
            if not isinstance(message, tuple) or len(message) != 2 or message[0] not in ("system", "user", "assistant") or not isinstance(message[1], str):
                raise ValueError("invalid message")
        if sum(len(m[1].encode("utf-8")) for m in self.messages) > 1_000_000:
            raise ValueError("message body too large")
        if not 1 <= _count(self.max_output_tokens) <= 32768:
            raise ValueError("invalid output limit")
        if self.input_tokens is not None:
            _count(self.input_tokens)
        if type(self.private) is not bool or not isinstance(self.capabilities, frozenset) or "chat" not in self.capabilities or not self.capabilities <= _CAPS:
            raise ValueError("invalid privacy or capability selection")
        object.__setattr__(self, "max_estimate_usd", _money(self.max_estimate_usd))


@dataclass(frozen=True)
class ChatResult:
    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None

    def __post_init__(self):
        if not isinstance(self.text, str) or len(self.text.encode("utf-8")) > 2_000_000:
            raise ValueError("invalid result")
        for value in (self.input_tokens, self.output_tokens):
            if value is not None:
                _count(value)


class ProviderFailure(Exception):
    """Only definite rejection may be retried; ambiguous completion is terminal."""

    def __init__(self, reason: str, *, definitely_rejected: bool = False):
        self.reason = reason if isinstance(reason, str) and reason in _REASONS else "uncertain"
        self.definitely_rejected = definitely_rejected is True and self.reason in {"rate_limited", "rejected", "unavailable"}
        super().__init__(self.reason)


class Adapter(Protocol):
    @property
    def is_local(self) -> bool: ...
    def complete(self, request: ChatRequest, model: str) -> ChatResult: ...


@dataclass(frozen=True)
class Route:
    name: str
    alias: str
    model: str
    adapter: Adapter
    priority: int = 0
    capabilities: frozenset[str] = frozenset({"chat"})
    input_per_million_usd: Decimal | str | None = None
    output_per_million_usd: Decimal | str | None = None

    def __post_init__(self):
        _id(self.name); _id(self.alias); _model(self.model)
        if type(self.priority) is not int or not 0 <= self.priority <= 10000:
            raise ValueError("invalid priority")
        if type(self.adapter.is_local) is not bool or not isinstance(self.capabilities, frozenset) or "chat" not in self.capabilities or not self.capabilities <= _CAPS:
            raise ValueError("invalid route")
        object.__setattr__(self, "input_per_million_usd", _money(self.input_per_million_usd))
        object.__setattr__(self, "output_per_million_usd", _money(self.output_per_million_usd))

    def estimate(self, r: ChatRequest) -> Decimal | None:
        if r.input_tokens is None or self.input_per_million_usd is None or self.output_per_million_usd is None:
            return None
        with localcontext(_MONEY_CONTEXT):
            return (self.input_per_million_usd * r.input_tokens + self.output_per_million_usd * r.max_output_tokens) / Decimal(1_000_000)


class NoRoute(RuntimeError):
    """No eligible route remains within policy and attempt limits."""


@dataclass
class _Breaker:
    consecutive: int = 0
    open_until: float = 0
    trial: bool = False
    generation: int = 0


@dataclass(frozen=True)
class Dispatch:
    result: ChatResult
    attempts: int
    reserved_estimate_usd: Decimal | None


class Router:
    def __init__(self, routes: tuple[Route, ...], *, max_attempts: int = 3,
                 breaker_threshold: int = 3, cooldown_s: float = 30,
                 clock: Callable[[], float] = time.monotonic,
                 event_sink: Callable[[dict], None] | None = None):
        if not routes or len(routes) > 128 or len({r.name for r in routes}) != len(routes):
            raise ValueError("route registry must be bounded and unique")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 10 or type(breaker_threshold) is not int or not 1 <= breaker_threshold <= 20 or not isinstance(cooldown_s, (int, float)) or isinstance(cooldown_s, bool) or not 1 <= cooldown_s <= 3600:
            raise ValueError("invalid retry or breaker bounds")
        self._routes = tuple(routes)
        self._max = max_attempts
        self._threshold = breaker_threshold
        self._cooldown = cooldown_s
        self._clock = clock
        self._sink = event_sink
        self._lock = Lock()
        self._breakers = {r.name: _Breaker() for r in routes}

    def eligible(self, request: ChatRequest) -> tuple[Route, ...]:
        """Return only policy-eligible candidates, in stable order."""
        available = []
        for route in self._routes:
            if route.alias != request.alias or (request.private and route.adapter.is_local is not True) or not request.capabilities <= route.capabilities:
                continue
            estimate = route.estimate(request)
            if request.max_estimate_usd is not None and (estimate is None or estimate > request.max_estimate_usd):
                continue
            available.append(route)
        return tuple(sorted(available, key=lambda r: (r.priority, r.estimate(request) is None, r.estimate(request) or Decimal(0), r.name)))

    def check(self, *, allow_remote: bool = False) -> tuple[str, ...]:
        """Probe each route once, in configured order, and return a fixed status word for each.

        This is advice for the operator. It sends no prompt, and changes neither
        circuit state nor later routing.
        """
        statuses = []
        for route in self._routes:
            probe = getattr(route.adapter, "probe", None)
            if probe is None:
                statuses.append("not_supported")
            elif route.adapter.is_local is not True and allow_remote is not True:
                statuses.append("skipped_remote")
            else:
                statuses.append(probe(route.model))
        return tuple(statuses)

    def _admit(self, route: Route) -> int | None:
        with self._lock:
            b = self._breakers[route.name]
            if b.open_until:
                if self._clock() < b.open_until or b.trial:
                    return None
                b.trial = True
                b.generation += 1
            return b.generation

    def _settle(self, route: Route, generation: int, success: bool) -> None:
        with self._lock:
            b = self._breakers[route.name]
            if generation != b.generation:
                return
            if success:
                if b.trial:
                    b.generation += 1
                b.consecutive, b.open_until, b.trial = 0, 0, False
            else:
                b.consecutive += 1
                if b.trial or b.consecutive >= self._threshold:
                    b.open_until = self._clock() + self._cooldown
                    b.generation += 1
                b.trial = False

    def _emit(self, event: str, started: float, **fields) -> None:
        if self._sink is not None:
            # No user/config-defined identifiers or raw exceptions are emitted.
            try:
                duration_ms = max(0, round((self._clock() - started) * 1000))
                self._sink({"event": event, "duration_ms": duration_ms, **fields})
            except Exception:
                # Telemetry failure must not retry an already-completed request.
                pass

    def _emit_attempt(self, ordinal: int, outcome: str, started: float,
                      estimate: Decimal | None, result: ChatResult | None = None) -> None:
        # None means unknown, which is different from zero.
        self._emit("routing_attempt", started, ordinal=ordinal, outcome=outcome,
                   reported_input_tokens=result.input_tokens if result else None,
                   reported_output_tokens=result.output_tokens if result else None,
                   estimated_cost_usd=None if estimate is None else format(estimate, "f"))

    def dispatch(self, request: ChatRequest) -> Dispatch:
        dispatch_started = self._clock()
        reserved = Decimal(0)
        known = True
        attempts = 0
        for route in self.eligible(request):
            if attempts >= self._max:
                break
            estimate = route.estimate(request)
            with localcontext(_MONEY_CONTEXT):
                if request.max_estimate_usd is not None and (estimate is None or reserved + estimate > request.max_estimate_usd):
                    continue
            generation = self._admit(route)
            if generation is None:
                continue
            attempts += 1
            if estimate is None:
                known = False
            else:
                with localcontext(_MONEY_CONTEXT):
                    reserved += estimate  # conservative per-attempt estimate, not a billing guarantee
            started = self._clock()
            try:
                result = route.adapter.complete(request, route.model)
                if not isinstance(result, ChatResult):
                    raise ProviderFailure("invalid_response")
                if "json" in request.capabilities:
                    try:
                        _load_json_object(result.text)
                    except (ValueError, RecursionError):
                        raise ProviderFailure("invalid_response") from None
            except ProviderFailure as exc:
                self._settle(route, generation, False)
                self._emit_attempt(attempts, exc.reason, started, estimate)
                if not exc.definitely_rejected:
                    raise ProviderFailure(exc.reason) from None
                continue
            except Exception:
                self._settle(route, generation, False)
                self._emit_attempt(attempts, "uncertain", started, estimate)
                raise ProviderFailure("uncertain") from None
            except BaseException:
                # For example SystemExit. Settle it, or a trial call would block the route for good.
                self._settle(route, generation, False)
                self._emit_attempt(attempts, "uncertain", started, estimate)
                raise
            self._settle(route, generation, True)
            self._emit_attempt(attempts, "success", started, estimate, result)
            return Dispatch(result, attempts, reserved if known else None)
        self._emit("no_route", dispatch_started, attempts=attempts)
        raise NoRoute("no eligible route completed")


class QueueFull(RuntimeError):
    """All worker and queue slots are occupied."""


class BoundedDispatcher:
    """In-process bounded executor. Cancellation is best-effort for queued work."""

    def __init__(self, router: Router, *, workers: int = 2, queue: int = 4):
        if type(workers) is not int or not 1 <= workers <= 32 or type(queue) is not int or not 0 <= queue <= 256:
            raise ValueError("invalid worker bounds")
        self._router = router
        self._semaphore = BoundedSemaphore(workers + queue)
        self._executor = ThreadPoolExecutor(max_workers=workers)
        self._lock = Lock()
        self._closed = False
        self._pending: set[Future[Dispatch]] = set()

    def submit(self, request: ChatRequest) -> Future[Dispatch]:
        with self._lock:
            if self._closed:
                raise RuntimeError("dispatcher closed")
            if not self._semaphore.acquire(blocking=False):
                raise QueueFull("worker capacity exhausted")
            future: Future[Dispatch] = Future()
            self._pending.add(future)
            try:
                self._executor.submit(self._run, future, request)
            except Exception:
                self._pending.discard(future)
                self._semaphore.release()
                raise
        return future

    def _run(self, future: Future[Dispatch], request: ChatRequest):
        # A cancelled item retains its slot until the executor physically drains it.
        # This prevents unbounded cancelled work and request retention.
        active = future.set_running_or_notify_cancel()
        if active:
            try:
                result = self._router.dispatch(request)
                error = None
            except BaseException as exc:
                error = exc
        with self._lock:
            self._pending.discard(future)
            self._semaphore.release()
        if active:
            if error is None:
                future.set_result(result)
            else:
                future.set_exception(error)

    def close(self, *, wait: bool = True, cancel_pending: bool = True) -> None:
        with self._lock:
            self._closed = True
            pending = tuple(self._pending)
        if cancel_pending:
            for future in pending:
                future.cancel()
        self._executor.shutdown(wait=wait, cancel_futures=False)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
