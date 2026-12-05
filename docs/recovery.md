# Recovery exercise runbook

Use a disposable Compose project and a copied volume for recovery practice. Never
replace the only production database or test failure handling against production
credentials.

## Recovery checklist

1. Record the application image digest, Git commit and current readiness response.
2. Create an online backup with `python -m system_monitoring.backup backup` and restore
   it into a new path.
3. Validate the restored schema, integrity, service inventory, active incidents and
   notification rows before switching an application to it.
4. Start the matching image, sign in again, confirm `/ready`, and perform one
   controlled check. Restored sessions are intentionally revoked.
5. Stop a disposable webhook receiver. Pending events should remain pending, then
   resume with the same event ID after recovery. Receivers must dedupe IDs because
   delivery is at least once.
6. Restart the application during monitoring and confirm scheduler, maintenance and
   notification readiness without changing history.

## Failure boundaries

The backup command refuses to overwrite an existing destination, validates schema and
foreign keys, and publishes snapshots atomically. A failed or timed-out backup leaves
the destination unpublished. Restore clears worker leases and sessions in the copy;
it does not modify the source.

The project does not provide off-host replication, automatic failover, or formal RTO
or RPO guarantees. Operators must copy verified backups to encrypted separate storage
and measure recovery time on the deployment class they operate.
