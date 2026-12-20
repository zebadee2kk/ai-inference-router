# Candidate threat model

## Trust boundary
This standalone library/CLI trusts its local operator and explicitly supplied configuration. Input contents and external outputs are untrusted data. No credentials, private infrastructure or account data are included.

## Threats
Request data crossing into an ineligible adapter; untrusted provider response; secret-bearing endpoint/auth data; uncertain completion and duplicate billed work; unbounded dispatch; unsafe telemetry.

## Implemented controls
Policy filters precede adapter call; default private requests use configured local transport only; no redirects or proxies, exact endpoint validation, bounded non-streaming body; stop after uncertain failure; cap attempts and estimated per-request reservation; bounded in-process pool; fixed outcome schema.

## Residual limitations
Trusted endpoint configuration and injected adapters. Local transport does not prove provider retention/no downstream forwarding. Socket timeout is not a hard DNS or wall-clock deadline. No global spend guarantee, durable queue, authenticated gateway or provider certification.

Prior to stable release, review controls against the exact candidate, dependency provenance, operating environment and remaining findings. No security certification is claimed.

## Portable integration refinement

Versioned operator-controlled multi-route JSON and a route CLI; retain existing strict HTTP adapter, per-request privacy/capability and conservative estimate policy. Tests cover loopback 429 fallback, no remote fallback by default, no retry of uncertain failures and invalid configuration. No live provider, service or global budget control. Only explicit operator-controlled inputs are accepted; fixtures are synthetic. This change does not expand the trust boundary or qualify a live deployment.
