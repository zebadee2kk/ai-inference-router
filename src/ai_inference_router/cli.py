"""Synthetic local demo and explicitly configured HTTP invocation."""
import argparse
import json
import sys

from . import __version__
from .core import ChatRequest, ChatResult, NoRoute, ProviderFailure, Route, Router
from .adapters import FunctionAdapter, HTTPChatAdapter
from .config import load_router


class _SafeParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid command arguments; use --help.\n")


def main(argv=None):
    parser = _SafeParser(description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("demo")
    chat = sub.add_parser("chat", help="Read message text from stdin; only sends to explicit endpoint")
    chat.add_argument("--endpoint", required=True)
    chat.add_argument("--model", required=True)
    chat.add_argument("--key-env")
    chat.add_argument("--allow-cloud", action="store_true")
    routed = sub.add_parser("route", help="Route stdin through an explicit JSON configuration")
    routed.add_argument("--config", required=True)
    routed.add_argument("--alias", required=True)
    routed.add_argument("--allow-cloud", action="store_true")
    routed.add_argument("--json", action="store_true")
    routed.add_argument("--max-output-tokens", type=int, default=256)
    routed.add_argument("--input-tokens", type=int)
    routed.add_argument("--max-estimate-usd")
    check = sub.add_parser("check", help="Ask each configured route for its model list; sends no prompt")
    check.add_argument("--config", required=True)
    check.add_argument("--allow-cloud", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.mode == "demo":
            events = []
            def reject(*_):
                raise ProviderFailure("rate_limited", definitely_rejected=True)
            router = Router((Route("first","demo","demo-model",FunctionAdapter(reject,local=True)),
                             Route("second","demo","demo-model",FunctionAdapter(lambda *_: ChatResult("synthetic success"),local=True),priority=1)),event_sink=events.append)
            answer = router.dispatch(ChatRequest("demo", (("user","synthetic message"),)))
            print(json.dumps({"answer": answer.result.text, "attempts": answer.attempts, "safe_events": events}, indent=2))
        elif args.mode == "check":
            statuses = load_router(args.config).check(allow_remote=args.allow_cloud)
            print(json.dumps({"schema_version": 1, "routes": [
                {"route": number, "status": status} for number, status in enumerate(statuses, 1)]}, indent=2))
            return 0 if all(status == "ok" for status in statuses) else 1
        elif args.mode == "route":
            router = load_router(args.config)
            request = ChatRequest(args.alias, (("user", sys.stdin.read(1_000_001)),),
                                  private=not args.allow_cloud,
                                  capabilities=frozenset({"chat", "json"}) if args.json else frozenset({"chat"}),
                                  max_output_tokens=args.max_output_tokens, input_tokens=args.input_tokens,
                                  max_estimate_usd=args.max_estimate_usd)
            print(router.dispatch(request).result.text)
        else:
            text = sys.stdin.read(1_000_001)
            adapter = HTTPChatAdapter(args.endpoint,key_env=args.key_env)
            router = Router((Route("configured","chat",args.model,adapter),),max_attempts=1)
            answer = router.dispatch(ChatRequest("chat",(("user",text),),private=not args.allow_cloud))
            print(answer.result.text)
        return 0
    except (ValueError, OSError, RecursionError, NoRoute, ProviderFailure):
        print("Request rejected or failed; no raw provider response logged.",file=sys.stderr)
        return 2
