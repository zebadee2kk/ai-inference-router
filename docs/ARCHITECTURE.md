# Architecture

Request → deterministic policy filter/order → attempt admission/estimate reservation → adapter → result. Definite rejections may reach another eligible adapter; ambiguous failures stop. The breaker and BoundedDispatcher bound in-process admission; event sink is fixed-schema and separate from request content.

## Boundaries

- Python standard-library runtime with explicit inputs and interfaces; no operation against private systems.
- Synthetic examples and tests; no automatic integration discovery.
- Prefer explicit safe defaults, bounded resource use, deterministic behavior, and boring JSON/Python interfaces.
- Supported public capabilities and limits are defined in README; future work requires a separate reviewed change.
