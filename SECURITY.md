# Security Policy

## Supported versions

RemoteGear `0.1.0` (`Anvilary/RemoteGear`) is open-source software licensed under `AGPL-3.0-or-later`. Security fixes are applied to the current release line on `main`. There are no LTS releases, legacy patch branches, or backport commitments.

## Reporting a vulnerability

**Do not open a public GitHub issue for security vulnerabilities.** Public issues expose exploit details before a fix is available.

Use **GitHub Security Advisories / private vulnerability reporting** on the repository (`Security -> Report a vulnerability`) if private reporting is enabled. If private reporting is unavailable or not yet enabled on the repository, open a minimal public issue requesting a private contact channel without disclosing exploit details or target infrastructure.

Please include:

- Affected component (MCP server/tool, Git workspace handling, source redaction layer, `remotegear-runner` container sandbox, SSH forced-command setup, authentication/allowlist layer, or deployment configuration).
- Steps to reproduce, including the deployment mode (`stdio` or `streamable-http`), configuration settings, and minimal inputs.
- Security boundary impacted and potential impact under those conditions.
- A suggested mitigation or patch, if available (optional).

## Response expectations

Reports are reviewed on a best-effort basis by the maintainer. No guaranteed response SLA is committed at this stage of the project. Reports with clear reproduction steps and boundary analysis are triaged fastest.

## No bug bounty

RemoteGear does not operate a bug bounty program.

## Security boundaries in scope

RemoteGear's architecture relies on explicit isolation and authorization boundaries documented in [docs/security.md](docs/security.md) and reviewed in [docs/security-review.md](docs/security-review.md):

- **No in-process repository execution**: The MCP control plane never executes untrusted repository code, tests, build scripts, or Git hooks.
- **Isolated runner boundary**: `remotegear-runner` executes repository code, tests, builds, repo tasks, policy-gated `sandbox-exec`, and headless Chromium inside rootless containers with `--network=none`, `--read-only`, `--cap-drop=ALL`, `no-new-privileges`, unprivileged UID `65534`, profile-scoped cgroup limits, and no GitHub credentials.
- **Source integrity vs. secret isolation**: Genuine credentials (including multi-line PEM private keys across partial line reads) are redacted from workspace reads and stripped from runner environments and logs without corrupting benign Markdown badges, non-sensitive URL query parameters, or structured protocol fields. Blind round-trip writes introducing `[REDACTED]` markers are rejected by default.
- **Strict revision pinning and leases**: Mutating GitHub operations pin exact `expected_head`, `expected_base`, or `expected_sha` commits, forbid direct writes to default or existing branches in new-branch publication mode, and use `--force-with-lease` on fork pushes.
- **Allowlists and caller binding**: `REMOTEGEAR_ALLOWED_REPOSITORIES` and `REMOTEGEAR_ALLOWED_GITHUB_USERS` constrain repository and OAuth access; workspaces, artifacts, test runs, and publication plans are strictly bound to the owning caller principal with indistinguishable unknown/foreign ID errors.
- **Guarded publication gates and authorization honesty**: `publish_apply` and `pr_body_apply` are disabled by default (`REMOTEGEAR_WORKSPACE_ALLOW_PUBLISH_APPLY=off`) and require explicit plan confirmation plus `user_authorized=true`. Direct PR mutations (`quick_fix`, `pr_rebase`, `ci_control`) are governed separately by repository allowlists, revision pinning, branch leases, and per-call confirmation flags. Agent-supplied authorization flags are workflow gates, not independently verifiable proof of human consent.

Vulnerabilities that break any of these boundaries, allow path/workspace escape, bypass allowlists or principal isolation, leak tokens or cross-caller artifacts, or bypass container/network isolation on the runner are in scope.
