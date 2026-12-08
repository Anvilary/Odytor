# Capability Matrix

RemoteGear `0.1.0` distinguishes **six independent capability states** in `remotegear_capabilities`:

1. **Implemented**: Code exists in this build of RemoteGear.
2. **Configured**: Deployment settings and repository policies (`REMOTEGEAR_TEST_POLICIES`) enable the capability.
3. **Installed**: Required executables are present in the runner container image (observed directly via runner probe v2, never assumed from Python or Node alone).
4. **Operational**: Live runner probe succeeded with rootless container execution and cgroup limits healthy.
5. **Authorized**: The calling principal and requested repository are permitted by allowlists and repository policy.
6. **Qualified**: End-to-end readiness for the requested repository (combining operational, installed, and authorized).

When speaking to an older runner that lacks `probe_version=2` executable probing, `remotegear_capabilities` reports `unobserved_tools` and `installed: null` rather than falsely reporting `installed: true`.

## RemoteGear 0.1.0 Capability Status

Status terms match qualification evidence: **VERIFIED** (exercised by automated tests), **NOT TESTED** (not directly tested against live third-party services or containers in this environment), **DEFERRED** (intentionally out of scope for `0.1.0`).

| Capability | Status | Evidence / Notes |
| --- | --- | --- |
| Rebranding & 3-tier env compatibility (`REMOTEGEAR_*` > `ODYTOR_*` > `GIT_PLUS_*`) | VERIFIED | `tests/test_rebrand_compat.py` (fail-closed conflict detection, state dir preservation, CLI aliases) |
| PR evidence (`pr_evidence`) with windowed diffs & files-API fallback | VERIFIED | `tests/test_pr_evidence*.py` |
| Batch PR triage (`pr_triage`) with GraphQL + REST fallback & `live_base_verified=false` | VERIFIED | `tests/test_pr_triage.py`, `tests/test_qualification_scenarios.py` |
| Correlated CI diagnosis (`ci_diagnose`) | VERIFIED | `tests/test_ci_diagnose.py` |
| Exact live-tip conflict inspection (`pr_conflicts(merge_target="live_tip")`) | VERIFIED | `tests/test_pr_conflicts.py` |
| Disposable Git-object workspaces (`workspace_*`) | VERIFIED | `tests/test_workspace*.py` (including 8-thread optimistic locking concurrency) |
| Source content integrity (`RG-201`: badge/URL/Unicode preservation, PEM redaction, lossy round-trip guard) | VERIFIED | `tests/test_source_integrity_and_capabilities.py`, `tests/test_qualification_scenarios.py` |
| Atomic heterogeneous batch editing (`workspace_edit(operation="batch")`) | VERIFIED | `tests/test_engineering_lifecycle.py`, `tests/test_qualification_scenarios.py` |
| Bounded repository history (`workspace_history`: `log`, `commit`, `blame`) | VERIFIED | `tests/test_engineering_lifecycle.py` |
| Workspace recovery (`export_patch`, `reconcile_preview`, `reconcile`) & multi-repo metadata (`label`, `purpose`, `protected`, `quota`) | VERIFIED | `tests/test_engineering_lifecycle.py`, `tests/test_qualification_scenarios.py` |
| Six-state `remotegear_capabilities` (compact default + `detailed=true`) & probe v2 executable inspection | VERIFIED | `tests/test_source_integrity_and_capabilities.py`, `tests/test_capabilities.py` |
| Standard profiles (`python-syntax`, `node-syntax`, `docs-validate`, `python-pytest`, `python-lint`, `python-typecheck`, `python-build`, `node-test`, `node-lint`, `node-typecheck`, `node-build`, `c-build`, `c-test`) | VERIFIED (unit/mock runner) | `tests/test_execution_architecture.py`, `tests/test_profile*.py`; live container execution depends on rebuilt runner image |
| Maintainer-defined `repo-task` & policy-gated `sandbox-exec` | VERIFIED (unit/protocol) | `tests/test_execution_architecture.py` |
| Locked Python & Node (`npm`/`pnpm`) dependency preparation (`prep-node`) | VERIFIED (unit/cache/harness) | `tests/test_dep_cache.py`, `tests/test_execution_architecture.py` |
| Submission completion waiting (`wait_seconds`, `wait_mode="completion"`) & scoped `idempotency_key` | VERIFIED | `tests/test_execution_architecture.py`, `tests/test_qualification_scenarios.py` |
| Profile-specific container resource limits (lightweight / standard / heavy bounded by host ceilings) | VERIFIED (unit) | `tests/test_execution_architecture.py` |
| Guarded publication to PR head, new branch, and draft PR (`publish_plan`, `publish_apply`) with partial-failure reconciliation | VERIFIED (mock GitHub + real local Git) | `tests/test_publish.py`, `tests/test_engineering_lifecycle.py`, `tests/test_qualification_scenarios.py`; no live GitHub mutation executed |
| Policy-controlled publication categories & `REMOTEGEAR_PUBLISH_MAX_*` limits | VERIFIED | `tests/test_engineering_lifecycle.py`, `tests/test_quick_fix.py` |
| Browser runs (`browser_run`, `browser_close`) & owner-bound artifacts (`artifact_get`) | VERIFIED (unit/spec/artifacts) | `tests/test_browser_*.py`, `tests/test_artifacts.py`; live Chromium container run skipped without local image |
| Live production SSH runner probe (read-only) | VERIFIED | Probed live runner VM (`podman`, rootless, cgroup v2 delegated, `1787 MiB`, `2.0 CPUs`, `512 PIDs`, `operational: true`) |
| Live third-party hosted client UI rendering (ChatGPT, Perplexity, Claude Code UI, Codex UI) | NOT TESTED | Requires live third-party client sessions after release cutover; see [docs/client-compatibility.md](client-compatibility.md) |
| PR merge, branch deletion, review approval, generalized text publishing | DEFERRED | Intentionally excluded from `0.1.0` |
