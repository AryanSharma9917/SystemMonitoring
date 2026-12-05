# Changelog

## 2.1.0

### Self-hosted product completion

- Added periodic bounded database maintenance with failure metrics and graceful
  scheduler lifecycle handling.
- Improved asynchronous workspace loading feedback and documented the supported
  operator workflows.
- Aligned Compose and environment examples with retention and maintenance settings.
- Added production security assessment, recovery exercises and operational runbooks.
- Updated CI actions for the current GitHub Actions runner runtime.

This release remains scoped to one isolated self-hosted installation with one
administrator and one application process. It does not add high availability,
multi-tenancy, billing or formal SLA guarantees.

## 2.0.2

### Authentication and ingress security

- Added bounded, per-source authentication rate limiting with concurrency-safe
  admission and generic authentication failures.
- Removed the administrator-wide login lockout behavior and added credential-free
  authentication audit events.
- Added independent login and write-request body limits, enforced for streamed bodies
  by FastAPI and at the production Caddy boundary.
- Restricted forwarded-header trust to configured proxy network ranges.
- Expanded regression coverage for concurrent authentication, proxy trust, request
  limits, reservation cleanup and related failure paths.

## 2.0.1

### Security baseline

- Updated Starlette and OpenTelemetry API to patched dependency lines.
- Added regression coverage for malformed Host headers, origin validation and static
  interface security headers.
- Added a CI audit of the complete locked runtime dependency set.
- Corrected package and runtime version metadata after post-2.0.0 changes on `main`.

## 2.0.0

### Monitoring workspace

- Responsive service overview, details, charts, incident history and delivery activity.
- Administrator sign-in, revocable server-side sessions, CSRF protection, sign-in
  throttling and local account recovery.
- Service inventory, scheduled bounded HTTP checks, persistent observations, failure
  thresholds, incidents and recovery.
- Observed availability with explicit samples, coverage, retention limits and
  target-change epochs.
- Transactional webhook events, stable delivery IDs, bounded retries and recovery
  notifications.
- Prometheus metrics, a provisioned 13-panel Grafana dashboard and controlled outage
  demonstration.

### Operations and presentation

- Python 3.12, locked dependencies, versioned SQLite storage and structured logs.
- Non-root container, persistent volumes, readiness checks and automated validation.
- Consistent live database backup, validated restore, upgrade and rollback practice.
- Optional HTTPS reverse proxy for one isolated production installation.
- Public project website with actual product screenshots and a recorded walkthrough.
- Persistent light and dark modes across the workspace and public project website.
- Browser, container, stack, backup and responsive website validation in CI.

The supported initial production scope is one administrator and one application process
per isolated team or customer installation. Observed success is retained check data,
not continuous uptime or a contractual SLA. Multi-tenant accounts, billing, high
availability and distributed collectors are not included.
