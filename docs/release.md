# Publish version 2.1.0 after final review

Version 2.1.0 completes the first self-hosted product milestone. It adds periodic
maintenance, operator loading feedback, installation consistency, recovery guidance and
reviewed CI runtime updates while preserving the existing monitoring and security model.

## Validate the release candidate

Use the reviewed `main` commit after the security patch is merged. Recheck:

- Locked installation and runtime dependency audit.
- Backend tests, linting and formatting.
- Browser sign-in, service management, outage/recovery, alert delivery and mobile layout.
- Runtime image construction, non-root/read-only startup and restart persistence.
- Base, demonstration and production Compose configuration.
- Database backup/restore and upgrade behavior.

Read the outcomes: skipped, failed or unrun checks cannot be described as passed. Keep
credentials out of source, require secure production cookies and TLS, and keep
operational interfaces internal.

## Publish the patch release

Package metadata, runtime metadata, changelog, lockfile and
`docs/releases/v2.1.0.md` must agree before tagging. Do not modify or recreate the
existing `v2.0.2` or earlier tags.

After final validation and merge, create the annotated tag from the exact reviewed
`main` commit and push it only with the project owner's approval:

```bash
git switch main
git pull --ff-only
git tag -a v2.1.0 -m "System Monitoring 2.1.0"
git push origin v2.1.0
```

The tag workflow repeats backend and container validation, publishes semver and commit
tags to GitHub Container Registry, records the immutable digest, and creates the GitHub
release from the reviewed notes. Verify the workflow, container digest and release URL
after publication. If a release check fails, fix it on a reviewed branch and use a new
patch version rather than replacing a public tag.
