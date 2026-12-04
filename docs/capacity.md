# Capacity validation

SystemMonitoring is designed for one application process and one SQLite database.
The supported reference workload for this milestone is 30 monitored HTTP APIs and
one administrator operating the dashboard; it is not a multi-user dashboard stress
target.

## Reproducible local benchmark

The benchmark uses only loopback HTTP targets and a loopback webhook receiver. It
creates 30 services, exercises healthy, slow, timeout and intermittent-failure
responses, runs the scheduler and bounded maintenance concurrently, reads the
service dashboard, and records checks, notification states, scheduler heartbeat,
latency, resource and database-size measurements.

```bash
uv run --locked python scripts/benchmark-monitoring.py \
  --services 30 --duration 35 --interval 10 --concurrency 5 \
  --output /tmp/systemmonitoring-capacity.json
```

The JSON output is the measurement record for that invocation. It includes host
platform and process RSS, but it is not a production soak test and does not predict
capacity on different hardware, networks or target distributions. Run it on the
deployment class being evaluated and retain the output with the test date.

This benchmark workstream depends on the bounded `Database.maintain` API from the
database-retention-maintenance workstream (PR #15). Review and merge that
workstream before merging this one; the benchmark branch is intentionally based on
it so the capacity measurements exercise the reviewed maintenance implementation.

## Storage behavior

Observations are bounded per service by `MONITOR_HISTORY_PER_SERVICE`. Startup
maintenance removes expired sessions, old resolved incidents and old terminal
notifications in bounded batches. Active incidents and pending or retryable
deliveries are preserved. WAL size and database size should be monitored during a
long-running installation; retention is not an archival substitute.
