# Metrics and limits

## Events

Pass `event_sink` to `Router` to receive one dictionary for each attempt, and one more if no route completed the request. Nothing is sent or stored unless you do. An error in your sink is ignored, so it cannot cause a retry.

`routing_attempt`:

| Field | Meaning |
| --- | --- |
| `ordinal` | 1 for the first attempt at this request, 2 for the next |
| `outcome` | `success`, `rate_limited`, `rejected`, `unavailable`, `uncertain`, `invalid_response` or `misconfigured` |
| `duration_ms` | Time spent on this attempt |
| `reported_input_tokens`, `reported_output_tokens` | What the server said it used. `None` if it did not say, or if the attempt failed |
| `estimated_cost_usd` | The estimate reserved for this attempt, as a decimal string. `None` if the route has no prices or the caller gave no input count |

`no_route`: `attempts` made, and `duration_ms` for the whole request.

`None` always means unknown. It never means zero.

Events hold no prompt, answer, key, address, route name, model name or error text. Token counts and times can still hint at how a service is used, so treat them as internal.

## What a cost estimate is

It is worked out before the call, from the input count you give, the largest output you allow, and the prices in your configuration. The real cost is usually lower, but the router does not check it against a bill. Reported tokens come from the server and are not verified.

## Limits that are enforced

- **Cost, for each request:** `max_estimate_usd` caps the sum of the estimates for all attempts. A route with an unknown estimate is not used when a cap is set. There is no limit across requests.
- **Attempts:** `max_attempts`, 3 by default.
- **Circuit breaker, for each route:** after `breaker_threshold` failures in a row (3 by default) the route is skipped for `cooldown_s` seconds (30 by default). Then one trial call is allowed. If it works the route is used again, and if it fails the wait starts again.
- **Queue:** `BoundedDispatcher` runs at most `workers` requests and holds at most `queue` more. Further requests are refused with `QueueFull`.

The state is kept in memory, so it is not shared between processes and is lost on restart.
