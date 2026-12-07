# Migrating from OdyTor (or Git Plus) to RemoteGear

RemoteGear `0.1.0` (`Anvilary/RemoteGear`) is the direct successor to OdyTor (`Anvilary/Odytor`) and its earlier precursor Git Plus. This guide defines the deterministic migration path, compatibility guarantees, retirement policy, and rollback steps.

> [!IMPORTANT]
> Do not delete existing `~/.local/share/odytor` or `/var/lib/odytor` state directories or regenerate deployment secrets during an in-place upgrade. RemoteGear preserves compatible state directories, workspaces, run records, and publication plans automatically.

## 1. Naming Mapping

| Component | Previous (OdyTor / Git Plus) | New (RemoteGear) |
| --- | --- | --- |
| Product & MCP server | OdyTor / Git Plus | `RemoteGear` |
| GitHub repository | `Anvilary/Odytor` | `Anvilary/RemoteGear` |
| Python package & module | `odytor` / `git_plus` | `remotegear` |
| Server CLI | `odytor`, `git-plus` | `remotegear` |
| Runner CLI | `odytor-runner`, `git-plus-runner` | `remotegear-runner` |
| Local stdio launcher | `anvi-odytor-mcp` | `anvi-remotegear-mcp` |
| Environment prefix | `ODYTOR_*`, `GIT_PLUS_*` | `REMOTEGEAR_*` |
| Capabilities tool | `odytor_capabilities` | `remotegear_capabilities` |
| Project homepage | `anvilary.tools/odytor` | [Anvilary/RemoteGear](https://github.com/Anvilary/RemoteGear) |
| License | AGPL-3.0-or-later | `AGPL-3.0-or-later` |

All generic MCP tool names (`pr_evidence`, `ci_diagnose`, `pr_conflicts`, `quick_fix`, `pr_rebase`, `pr_rebase_preview`, `ci_control`, `test_run`, `test_result`, `test_run_list`, `test_cancel`, `workspace_*`, `browser_*`, `validation_campaign`, `campaign_*`, `artifact_get`, `publish_*`, `pr_body_*`) remain unchanged.

## 2. Environment Variable Precedence and Conflict Handling

RemoteGear resolves settings in strict three-tier precedence via `remotegear/envvars.py`:

1. `REMOTEGEAR_*` (canonical)
2. `ODYTOR_*` (legacy tier 1)
3. `GIT_PLUS_*` (legacy tier 2)

**Fail-closed conflict rule**: If two tiers set the same logical setting to **different** non-empty values (for example, `REMOTEGEAR_ALLOWED_REPOSITORIES=a/b` alongside `ODYTOR_ALLOWED_REPOSITORIES=c/d`), startup fails closed immediately with `EnvConflictError`. Setting the exact same value in both tiers is accepted during rolling upgrades.

In local `stdio` mode, startup prints a reminder to `stderr` whenever legacy `ODYTOR_*` or `GIT_PLUS_*` variables are active.

## 3. State Directory and Schema Compatibility

- **Automatic discovery**: When `REMOTEGEAR_TEST_DATA_DIR`, `REMOTEGEAR_WORKSPACE_DIR`, or `REMOTEGEAR_ARTIFACT_DIR` is unset, RemoteGear checks for an existing `remotegear` state directory first, then falls back to an existing `odytor` or `git-plus` state directory before creating a new `remotegear` directory.
- **SQLite / JSON records**: Existing run records, workspaces, artifacts, and publication plans remain readable. New metadata fields (`label`, `purpose`, `protected`, `idempotency_key`, `steps`) default safely when absent.
- **Runner wire protocol**: Schema version `1` remains backward-compatible. A RemoteGear control plane talking to an older OdyTor runner handles missing `probe_version=2` executable fields safely by reporting `unobserved_tools` instead of assuming tools are installed.

## 4. Step-by-Step Upgrade Procedure

For an existing checkout, update its Git remote before fetching:

```bash
git remote set-url origin https://github.com/Anvilary/RemoteGear.git
git fetch origin
```

In the deployed policy, use `Anvilary/RemoteGear` for the self-validation repository and its task and publication tables.
Keep the existing requirements pins, caller allowlist and PAT scope. If an exact allowlist or PAT scope names the former
repository, update that exact entry to the canonical slug.

### Local Stdio Installations

1. Install RemoteGear into your virtual environment from the canonical checkout:
   ```bash
   git switch feat/remotegear-v0.1.0
   .venv/bin/pip install --upgrade .
   .venv/bin/remotegear --version
   ```
2. Install the new local launcher from [deploy/local/anvi-remotegear-mcp](../deploy/local/anvi-remotegear-mcp):
   ```bash
   cp deploy/local/anvi-remotegear-mcp ~/.local/bin/anvi-remotegear-mcp
   chmod +x ~/.local/bin/anvi-remotegear-mcp
   ```
3. Update MCP client registrations (Claude Code, Codex, Antigravity) to point at `anvi-remotegear-mcp` and rename any `ODYTOR_*` overrides to `REMOTEGEAR_*`.
4. Verify with `remotegear_capabilities` over stdio before removing the legacy `anvi-odytor-mcp` launcher.

### Hosted Control Plane and Isolated Runner

1. **Drain active runs and snapshot persistent state** on the control plane:
   ```bash
   remotegear --drain start
   remotegear --drain status
   # Mandatory before upgrade: archive/snapshot the persistent data volume for rollback safety
   tar -C /var/lib/odytor -czf /var/backups/odytor-pre-remotegear-$(date +%Y%m%dT%H%M%SZ).tar.gz .
   ```
2. **Upgrade the runner VM first** (backward-compatible with existing control planes):
   - Install `remotegear` (`remotegear-runner`) and update `/etc/git-plus-runner/runner.env` (see `deploy/runner/runner.env.example`).
   - Rebuild the container image from `deploy/runner/image/Containerfile` so `probe_version=2` reports exact installed executables (including pinned `pnpm`).
   - Update the forced-command script (`deploy/runner/git-plus-runner-entry`) to prefer `remotegear-runner`.
   - Verify with a read-only probe over SSH (`{"schema": 1, "op": "probe"}`).
3. **Upgrade the control plane**:
   - Preserve existing OAuth secrets, signing keys, SSH runner keys, and persistent data volumes.
   - Migrate `.env` keys from `ODYTOR_*` to `REMOTEGEAR_*` (removing duplicate conflicting keys).
   - Deploy the updated container / systemd service and run `remotegear --drain resume`.
4. **Verify**:
   - Call `remotegear_capabilities(detailed=true)` and verify `license: "AGPL-3.0-or-later"`, `operational: true`, and accurate profile tool availability.
   - Re-register or refresh hosted MCP connectors (such as ChatGPT) so all 33 tools are discovered cleanly.

## 5. Compatibility Alias Retirement Policy

| Alias / Mechanism | Supported in `0.1.x` | Planned Deprecation Notice | Earliest Removal |
| --- | --- | --- | --- |
| `ODYTOR_*` environment variables | Yes (with stderr notice) | `0.1.0` | `0.3.0` |
| `odytor` / `odytor-runner` CLI scripts | Yes | `0.1.0` | `0.3.0` |
| `GIT_PLUS_*` environment variables | Yes (with stderr notice) | `0.1.0` | `0.2.0` |
| `git-plus` / `git-plus-runner` CLI scripts | Yes | `0.1.0` | `0.2.0` |
| Legacy `odytor` / `git-plus` state dir fallback | Yes | `0.1.0` | `0.3.0` |

## 6. Rollback Procedure (Requires Pre-Upgrade Snapshot)

> [!WARNING]
> Forward migration from OdyTor (`b4102b68`) to RemoteGear (`0.1.0`) is verified compatible, but **in-place rollback onto a volume modified by RemoteGear is NOT backward-compatible with OdyTor**. Specifically: (1) `sandbox-exec` runs persist `status="completed"`, which is absent from OdyTor `b4102b68`'s `TERMINAL` set and would be overwritten as `setup_error` on OdyTor startup reconciliation; (2) `new_branch` publication plans omit `target.number`, which OdyTor's `apply_publication` expects; and (3) `export_patch` artifacts use `kind="patch"`, unknown to OdyTor.

Always take a pre-upgrade state snapshot during drain (Step 1 above). To roll back cleanly:

1. Drain active runs (`remotegear --drain start`) and wait until `quiescent: true`.
2. Stop the RemoteGear control plane and move the RemoteGear-mutated state directory aside for post-mortem inspection (do not delete it until rollback is verified).
3. Restore the pre-upgrade OdyTor state snapshot taken in Step 1 (preserving original permissions and secrets).
4. Redeploy the previous OdyTor control-plane revision (`b2ec13dbe592b3033df4be5dbcb0f7705b28da59`) pointing at the restored state volume and unchanged OAuth/SSH secrets.
5. On the runner host, `remotegear-runner` remains schema-v1 compatible with OdyTor; optionally revert `deploy/runner/git-plus-runner-entry` to `odytor-runner`.
6. Run `odytor --drain resume` and verify health via capabilities probe.
