# Changelog

All notable changes to RemoteGear (evolved from OdyTor and Git Plus) are recorded in this file.

## [Unreleased]

### Consolidation

- Merged the autonomous full-stack engineering upgrade: server-side workspace clone, transfer and artifact application, incremental branch publication, repository-native `uv.lock` dependency preparation with approved source distributions and pinned build requirements, `ty`/`pyright`/`mypy` typechecking, disposable PostgreSQL and Redis, named browser application profiles and capability evidence provenance.
- Corrected documentation to the actual 33-tool, 18-profile inventory and documented owner-wide engineering defaults. The project is in maintenance mode: fixes for security defects, reproducible bugs, compatibility regressions, data preservation and operations only.

## [0.1.0] - 2026-12-06

First official release of **RemoteGear** (`Anvilary/RemoteGear`), consolidating OdyTor into an agent-oriented remote engineering platform under `AGPL-3.0-or-later`.

### Rebranding and Migration Compatibility (RG-01)

- Renamed active product identity from OdyTor (`Anvilary/Odytor`, `odytor`, `ODYTOR_*`) to **RemoteGear** (`Anvilary/RemoteGear`, `remotegear`, `remotegear-runner`, `REMOTEGEAR_*`, `anvi-remotegear-mcp`).
- Implemented deterministic three-tier configuration resolution (`REMOTEGEAR_*` -> `ODYTOR_*` -> `GIT_PLUS_*`) with fail-closed conflict detection (`EnvConflictError`) and automatic legacy state directory preservation.
- Retained compatibility entry points (`odytor`, `odytor-runner`, `git-plus`, `git-plus-runner`) and runner progress/container prefixes with a documented retirement policy in [docs/migration-from-odytor.md](docs/migration-from-odytor.md).
- Adopted `AGPL-3.0-or-later` consistently across packaging (`pyproject.toml`), runtime capability reports, `LICENSE`, `NOTICE`, and documentation.

### Correctness and Security Consolidation (RG-02)

- **Source Content Integrity (RG-201)**: Separated diagnostic evidence sanitization from workspace source reads. Preserved Markdown badges, benign URL query parameters, placeholders, and Unicode while keeping real credential redaction (including multi-line PEM private keys across partial line reads). Added explicit `blob_sha`, `content_sha256`, `representation_sha256`, `complete`, `truncated`, `redacted`, `redaction_count`, `lossless`, and `reconstruction_warning` metadata, protected structured protocol fields from sanitization corruption, and blocked unsafe round-trip overwrites introducing `[REDACTED]` markers unless explicitly opted in (`allow_lossy_markers=true`).
- **Six-State Capability Discovery (RG-202)**: Updated `remotegear_capabilities` (compact by default, `detailed=true` on request) to distinguish `implemented`, `configured`, `installed`, `operational`, `authorized`, and `qualified`. Runner probe v2 inspects actual executables (`ruff`, `mypy`, `python-build`, `npm`, `pnpm`, `eslint`, `tsc`, `ctest`, etc.) instead of inferring tool availability from Python/Node runtimes, and reports `unobserved_tools` when speaking to older runners.
- **Tool Discovery and Annotations (RG-203)**: Audited all 33 MCP tools into four clear categories (`observation`, `workspace_local`, `isolated_execution`, `external_mutation`) with strict boolean MCP annotations.
- **Authorization Model Consistency (RG-204)**: Centralized explicit authorization metadata across all external mutation tools, clearly disclosing that agent-supplied flags are policy gates rather than independently verifiable proof of human consent.
- **Self-Validation Policy (RG-205)**: Added maintainer policy and locked requirements for `Anvilary/RemoteGear` under `deploy/policies/remotegear-self.toml`.

### Remote Execution Architecture (RG-03)

- **Standard Profiles and Classification (RG-301)**: Added `python-syntax`, `node-syntax`, and `docs-validate` profiles; hardened `classify_command` to classify exit 127 / missing modules as `setup_error`, zero matched targets as `no_tests_collected`, and `sandbox-exec` exit 0 as `completed`.
- **Repository-Defined Tasks (RG-302)**: Added maintainer-controlled `[repos."...".tasks.<name>]` (`repo-task` profile) with typed argv, cwd, bounded `extra_args`, and runner-side re-validation.
- **Policy-Enabled Sandbox Execution (RG-303)**: Added explicitly opt-in `[repos."...".sandbox-exec]` (`enabled = true`, `allowed_executables`, optional inline reproducer script) inside network-isolated rootless containers.
- **Python and Node Dependency Preparation (RG-304)**: Added `prep-node` locked `npm`/`pnpm` dependency preparation (`--ignore-scripts` by default) with isolated repo/ecosystem/manager cache keys and read-only `/opt/env/node_modules` mounts.
- **Submission Completion Waiting and Idempotency (RG-305)**: Added `wait_seconds`, `wait_mode` (`completion` vs `progress`), and scoped `idempotency_key` with request-digest replay and conflict detection on `test_run` and `workspace_run`.
- **Profile-Specific Resource Limits (RG-306)**: Enforced lightweight, standard, and heavy container CPU/memory/PID profiles bounded strictly by runner host ceilings.

### Complete Engineering Lifecycle and Efficiency (RG-04 & RG-05)

- **Atomic Batch Editing (RG-401)**: Added `workspace_edit(operation="batch")` for atomic heterogeneous multi-file edits under a single `expected_version` with zero partial writes and per-operation error diagnostics.
- **Bounded Repository History (RG-402)**: Added read-only `workspace_history` (`log`, `commit`, `blame`) using disposable Git fetches with explicit `shallow` and `history_complete` disclosure.
- **New-Branch and Draft PR Publication (RG-403)**: Extended `publish_plan` and `publish_apply` to publish `source="branch"` workspaces to a brand-new `target_branch` with optional `create_draft_pr=true`, durable multi-step checkpoints, and remote reconciliation preventing duplicate branches, commits, or PRs.
- **Policy-Controlled Publication Limits (RG-404)**: Added opt-in policy categories (`dependency_manifests`, `build_config`, `ci_workflows`, `deployment_scripts`, `executable_files`) and configurable `REMOTEGEAR_PUBLISH_MAX_*` limits while keeping `.git`, `.env`, keys/certs, and path traversal unconditionally forbidden.
- **Workspace Recovery and Multi-Repo Management (RG-405 & RG-502)**: Added workspace `label`, `purpose`, `protected` guards, filtered `workspace_list` with `quota`, `export_patch` artifact persistence, and `reconcile_preview` / `reconcile` creating a new candidate workspace on newer source revisions without mutating the original.
- **Batch PR Triage (RG-501)**: Added read-only `pr_triage` (GraphQL with REST fallback) for bounded high-volume PR inventory with explicit `live_base_verified=false` disclosure.
- **Deterministic Documentation Validation (RG-503)**: Added stdlib-only `docs-validate` checking code fences, relative links, local assets, GitHub heading anchors, Markdown alerts, and `<details>`/`<summary>` tags.

---

## Pre-Release Lineage (OdyTor 0.1.0-dev, 2026-11-23)

Historical precursor baseline developed as `Anvilary/Odytor` (originally `git-plus`):

- Core PR operations (`pr_evidence`, `ci_diagnose`, `pr_conflicts`, `quick_fix`, `pr_rebase`, `pr_rebase_preview`, `ci_control`).
- Checkout-free Git object workspaces, isolated forced-command SSH container runner, headless Chromium `browser_run`, owner-bound `artifact_get`, validation campaigns, and PR-head / draft PR body plan-then-apply publication.
- Subsequently relicensed from PolyForm Noncommercial 1.0.0 to `AGPL-3.0-or-later` prior to the RemoteGear consolidation.
