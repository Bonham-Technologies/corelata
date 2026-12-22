# Autopilot: local rules for this repository

This file belongs to this repository. `bin/vendor-claude-setup` in bonham-ops created it
once and never changes it, so rules here survive every refresh of the vendored policy.
It loads in every session, like `.claude/rules/autopilot.md`.

Where this file conflicts with the autopilot policy (`.claude/rules/autopilot.md` and the
role files in `.claude/autopilot/`), this file wins, except for the hard rules
(**Always**) and the `ap-owner-merge` criteria, which it can only make stricter.

Put each rule under a heading that names the policy section it changes, such as
`## Ticket classes`, `## Steward` or `## Builder, step 2`, and say whether it adds to
that section or replaces part of it. A rule that applies only to one role is still read
by every role, so name the role.

## Shipped files (adds, every role)

Adds to the policy's infrastructure-config line under **Ticket classes** and to the builder's
**Shipped files** (CRL-304). These paths ship in the release bundle for the customer to run,
so they are product files, not our hosting's config:

- `deploy/compose.yaml`, `deploy/compose.demo.yaml`
- `deploy/install.sh`, `deploy/backup.sh`, `deploy/restore.sh`, `deploy/engine.sh`, `deploy/podman/`
- `deploy/config/` (the example and demo config; a config our own hosting reads belongs under
  `deploy/hosted/`)
- `deploy/bundle.sh`, `deploy/keel_wheel.py`, `deploy/docker/app.Dockerfile`, `.dockerignore`

This lifts only the infrastructure-config reason, and only once the `reviewer` and the `qc`
subagent both pass (**Formerly owner-merge**). Every other `ap-owner-merge` line still applies to
these files: a secret, a removal, a breaking change (a renamed compose or config variable, the
backup, restore or bundle layout), and a change whose merge itself publishes a release.

Our own hosting and releases are not shipped files and still wait for the owner:
`deploy/hosted/`, `site/vercel.json`, `.github/workflows/hosted.yml`,
`.github/workflows/release.yml` and `deploy/check-release-tag.sh`. An infrastructure-config path
this section doesn't name counts as hosting, and so does a named one that our hosting starts to
use. `deploy/tests/` and `deploy/compose.dev.yaml` are not shipped files: this section lifts nothing
for them.
