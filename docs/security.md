# Production security assessment

This review covers the supported single-process deployment: one FastAPI process,
SQLite, the in-process scheduler, optional webhook delivery, Docker Compose and the
optional Caddy reverse proxy. It is an engineering review, not a penetration test or
security certification.

## Controls verified

- Administrator passwords are hashed; sessions are expiring, HTTP-only and revoked
  on restore; state-changing requests require CSRF validation and approved origins.
- Login admission is bounded per normalized client source, and request bodies are
  limited before authentication or mutation handlers run.
- Monitored targets and webhook destinations use DNS/address validation, redirect
  refusal and private-address allowlists. Public HTTP webhooks require HTTPS.
- Production Compose keeps the application behind Caddy, exposes observability ports
  on loopback, runs the application as a non-root user, uses a read-only root
  filesystem, drops capabilities and enables `no-new-privileges`.
- Structured logs avoid passwords, tokens, webhook payloads and complete destination
  URLs. Dependency checks use the locked runtime export and hash verification.

## Findings

No confirmed P0 or P1 issue was found in this review. P2 operational risks remain:

1. SQLite and the scheduler are intentionally single-process; deploying multiple
   application replicas is unsupported.
2. Backups require an operator to copy a verified snapshot to separate storage; the
   repository does not provide off-host replication.
3. The benchmark and local failure drills do not establish production RTO/RPO or
   penetration-test coverage.

The supported deployment should keep the direct FastAPI port restricted to loopback,
keep `.env` and backup files outside source control, use HTTPS for external webhooks,
and review readiness, notification backlog and maintenance-failure metrics.
