# AI Inference Router

Local and cloud-compatible chat routing without an infrastructure dependency.

**Release candidate 1.0.0rc1; not a stable v1.0 release.** This is a minimal portable implementation; existing private infrastructure, data, accounts and configurations are not bundled.

## Tested environments

The [public RC CI](https://github.com/zebadee2kk/ai-inference-router/actions/runs/50516174718) passed Ubuntu Python 3.11/3.12/3.13, macOS Python 3.12 and Windows Python 3.12. Other runtime/OS combinations are not qualified.

## Quickstart
Use Python 3.11+; local verification passed on Python 3.12 and 3.13 on Linux. The public RC also passed the documented CI matrix.
```bash
python -m pip install .
ai-inference-router demo
```
The demo routes a fabricated message through a synthetic rejection and a second fake backend. It needs no accounts, services or network.

### Use as a library
```python
from ai_inference_router.core import ChatRequest, ChatResult, Route, Router
from ai_inference_router.adapters import FunctionAdapter

local = FunctionAdapter(lambda request, model: ChatResult("synthetic result"), local=True)
router = Router((Route("local-demo", "chat", "sample-model", local),))
answer = router.dispatch(ChatRequest("chat", (("user", "synthetic text"),)))
print(answer.result.text)
```

A deliberately configured compatible server can be used with `chat`, e.g. a numeric loopback endpoint, provided it supports the OpenAI-style non-streaming chat-completions shape:
```bash
printf 'synthetic question' | ai-inference-router chat --endpoint http://127.0.0.1:8000/v1/chat/completions --model sample-model
```
This illustration requires **your own** compatible server; none is started automatically. A remote HTTPS endpoint also requires explicit `--allow-cloud`. When needed, set a dedicated environment variable with a name matching `AI_ROUTER_API_KEY_*` and pass its name (never its value) as `--key-env`. Use only trusted endpoint configuration. No real external provider was contacted in local qualification.

## Function and limitations
- Typed, validated Python request and result objects. They have no version of their own and follow the package version; the routing configuration and the `check` output each carry a `schema_version`. Deterministic candidate sorting by priority, estimate and name. Explicit capabilities are chat and optional JSON response format. Unknown prices do not satisfy an estimate cap.
- Private requests default to numeric-loopback HTTP/HTTPS adapter transport; this cannot attest downstream forwarding or a backend's retention policies. Use only a trusted local backend. Function adapters are trusted code supplied by the caller.
- Opt-in compatible endpoint adapter: HTTPS remote; numeric loopback only for HTTP; proxy and redirects disabled, bounded response and socket/time checks. This is not a general egress sandbox or hard wall-clock/DNS deadline.
- Retry/fallback only on a provider failure explicitly marked definitely rejected, such as HTTP 429; uncertain outcomes terminate. Estimated cost reservation is per request across attempts, not a billing or global spend guarantee.
- Circuit state and queue are in-process; bounded threads, admission/backpressure, queued cancellation, close; no durable jobs. Active calls cannot be forcibly cancelled by the worker.
- An optional event sink receives the attempt number, a fixed outcome, the time taken, token counts and the cost estimate, never route labels, payloads, credentials or exception bodies. See [metrics and limits](docs/METRICS.md). No logs, credential management or paid provisioning included.
- No tool execution, streaming, automatic model discovery, raw trace export or provider-specific certification. Live integration and external provider terms remain operator responsibilities.

- Queue capacity includes cancelled jobs until they are physically dequeued. Cancelled work is never dispatched; pending cancellation does not guarantee immediate capacity reuse. Circuit state ignores stale pre-open settlements. JSON capability requires a JSON object. The router rejects duplicate member names at any depth and the nonstandard literals `NaN`, `Infinity` and `-Infinity`. The same checks apply to the HTTP response envelope. Invalid responses stop routing with `invalid_response`. Cost arithmetic uses a private fixed decimal context.

### Route across more than one configured backend

Copy and edit the synthetic [routes example](examples/routes.json) to use your own compatible servers. No server is bundled or started.

```sh
printf 'synthetic question' | ai-inference-router route --config examples/routes.json --alias chat
```

Schema v1 requires a bounded list of routes (name, alias, model, endpoint); optional priority, capabilities (chat and/or JSON, with chat required), key_env, timeout, per-million input/output USD decimal strings, and top-level max_attempts. Use only a configuration file you control. Unknown fields, duplicate keys/names, inline credential fields and invalid endpoint URLs are rejected. Constructing a router does not contact the network. For a remote HTTPS route explicitly pass `--allow-cloud` for that request; no automatic cloud fallback for private requests. The command supports `--json`, `--max-output-tokens`, `--input-tokens` and `--max-estimate-usd`; input counts and estimates are supplied by the caller, not a billing guarantee. Only a definite rejection may trigger fallback. This CLI is one request per invocation, not a persistent gateway. No live provider has been verified.

### Check the configured backends

```sh
ai-inference-router check --config examples/routes.json
```

This asks each server for its model list, at `/models` next to `/chat/completions`. It sends no prompt. Remote routes are skipped unless you pass `--allow-cloud`. The output numbers the routes in file order, and shows no names, addresses or server replies. The exit code is 0 if every route is `ok`, 1 if any is not, and 2 if the configuration is invalid.

| Status | Meaning |
| --- | --- |
| `ok` | The server answered and lists the configured model |
| `model_not_listed` | The server answered but does not list that exact name. Some servers accept short names that they list in full |
| `no_model_list` | The server has no model list at that address. Chat may still work |
| `unauthorized` | The server refused the key, or needs one |
| `misconfigured` | The environment variable named in `key_env` is missing or unusable |
| `rate_limited`, `unavailable`, `invalid_response` | The server answered with 429, did not answer properly, or sent something that is not a model list |
| `skipped_remote` | A remote route, checked only with `--allow-cloud` |
| `not_supported` | Library use only: the adapter has no check |

The check is advice for the operator. It never changes routing, and a model list does not say whether a model supports JSON output, so for v1.0 you configure `capabilities` by hand. The router does not detect them.

## Development and release

Run the standard-library test suite: `PYTHONPATH=src python -m unittest discover -s tests -v` on POSIX shells, or install the package then run `python -m unittest discover -s tests -v`. See [architecture](docs/ARCHITECTURE.md), [threat model](docs/THREAT-MODEL.md), [validation](docs/VALIDATION.md), [roadmap](ROADMAP.md), [security](SECURITY.md), [contributing](CONTRIBUTING.md) and [release checklist](docs/RELEASE-CHECKLIST.md). Stable release, supported environments and publication of package artifacts require final qualification.

## Licence

[MIT](LICENSE), copyright Richard Ham.
