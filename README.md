![Anvilary Tools, practical software forged with care](https://raw.githubusercontent.com/Anvilary/.github/main/profile/assets/anvilary-readme-banner-1920x640.png)

# RemoteGear

**Remote engineering infrastructure for AI agents.**

Develop, debug, build, test, and validate software in isolated remote environments, independently of where your agent runs. RemoteGear enables both web-based MCP agents (such as ChatGPT and Perplexity) and local coding agents (such as Codex, Claude Code, and Antigravity) to perform complete software engineering workflows without executing untrusted repository code, dependencies, builds, or test suites on the agent's host machine.

An open-source project from [Anvilary Tools](https://anvilary.tools/), maintained in [Anvilary/RemoteGear](https://github.com/Anvilary/RemoteGear).

<p>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11+-3776AB.svg?style=flat&logo=python&logoColor=white" alt="Python 3.11+" /></a>
  <a href="https://modelcontextprotocol.io"><img src="https://img.shields.io/badge/MCP-compatible-4B5563.svg?style=flat" alt="MCP Compatible" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0--or--later-blue.svg?style=flat" alt="License: AGPL-3.0-or-later" /></a>
  <a href="https://github.com/Anvilary/RemoteGear"><img src="https://img.shields.io/badge/Anvilary-RemoteGear-000000.svg?style=flat" alt="Anvilary RemoteGear" /></a>
</p>

---

## Why RemoteGear?

AI coding assistants often hit sharp operational and security walls when working directly against GitHub APIs or local developer checkouts: web agents have no runtime environment at all, local agents risk exposing host credentials when running untrusted repositories, large PR diffs overflow context budgets, broad log redaction corrupts source files during edits, and concurrent branch updates cause silent race conditions.

RemoteGear consolidates these concerns into a cohesive, security-first engineering platform:

- **Exact-Revision Disposable Workspaces**: Open checkout-free Git object workspaces (`workspace_create`) pinned to exact commit SHAs, inspect files with lossless integrity metadata (`workspace_read`), query bounded repository history (`workspace_history`), apply atomic multi-file heterogeneous edits (`workspace_edit(operation="batch")`), export recoverable patch artifacts, and reconcile against newer upstream commits (`workspace_manage`).
- **Source Content Integrity**: Separates evidence log sanitization from source editing. Workspace file reads preserve Markdown badges, benign URL query parameters, placeholders, and Unicode while reporting `blob_sha`, `content_sha256`, `representation_sha256`, `complete`, `truncated`, `redacted`, and `lossless`, and refusing blind round-trip overwrites that introduce `[REDACTED]` markers.
- **Isolated Remote Execution**: Run 18 execution profiles including syntax checks (`python-syntax`, `node-syntax`), deterministic Markdown validation (`docs-validate`), unit tests, linters, typecheckers, builds, maintainer-defined repository tasks (`repo-task`), policy-gated reproducer commands (`sandbox-exec`), locked Python and Node (`npm`/`pnpm`) dependency preparation, and headless Chromium browser checks (`browser_run`) inside rootless, network-isolated containers.
- **Bounded Maintenance and Batch Triage**: Triage high-volume PR queues in one bounded call (`pr_triage` with explicit `live_base_verified=false` disclosure), inspect large PRs in windowed snapshots (`pr_evidence`), diagnose CI failures (`ci_diagnose`), and verify exact live-base merge conflicts (`pr_conflicts`).
- **Six-State Capability Discovery**: `remotegear_capabilities` returns a compact summary by default (48.7% smaller than `detailed=true`) and distinguishes `implemented`, `configured`, `installed`, `operational`, `authorized`, and `qualified` states by probing real executables on the runner rather than inferring tool presence from language runtimes.
- **Guarded Plan-Then-Apply Publication**: Prepare immutable publication plans (`publish_plan`, `pr_body_plan`) bound to exact workspace tree and patch digests for either PR heads or brand-new branches with optional draft pull requests. Apply operations (`publish_apply`, `pr_body_apply`) are disabled by default (`REMOTEGEAR_WORKSPACE_ALLOW_PUBLISH_APPLY=off`), require explicit confirmation plus `user_authorized=true`, and reconcile partial multi-step failures deterministically without duplicating branches, commits, or PRs.

> [!NOTE]
> RemoteGear is the official consolidation and successor to OdyTor (formerly Git Plus). Existing `ODYTOR_*` and `GIT_PLUS_*` environment variables, CLI aliases (`odytor`, `odytor-runner`, `git-plus`, `git-plus-runner`), and state directories remain supported during the transition. See [docs/migration-from-odytor.md](docs/migration-from-odytor.md).

---

## Architecture

```mermaid
flowchart LR
    Agent["Web or Local AI Agent (MCP Client)"]
    CP["RemoteGear MCP Server (Control Plane)"]
    GH["GitHub REST & GraphQL API"]
    WS["Git-Object Workspaces & Plan Store"]
    SSH["Forced-Command SSH"]
    Runner["remotegear-runner (Rootless Podman / --network=none)"]

    Agent -->|"Streamable HTTP (OAuth/Bearer) or stdio"| CP
    CP -->|"Scoped Tokens / Revision-Pinned API"| GH
    CP -->|"Zero Host Checkouts / Optimistic Locking"| WS
    CP -->|"Framed Source Archive (No Credentials)"| SSH
    SSH --> Runner
```

> [!IMPORTANT]
> The MCP control plane never executes untrusted repository code, tests, builds, or Git hooks. All repository execution happens inside rootless containers on `remotegear-runner` with `--network=none`, `--read-only`, `--cap-drop=ALL`, `no-new-privileges`, unprivileged UID `65534`, and zero GitHub credentials.

---

## Quick Start

### Prerequisites

- **Python**: 3.11 or newer
- **Git**: 2.38 or newer (required for `git merge-tree` and object-store operations)
- **GitHub Credentials**: GitHub CLI (`gh`) authenticated with `repo` and `workflow` scopes, or `GITHUB_TOKEN` / `GH_TOKEN`

### 1. Install and Verify Locally

```bash
git clone https://github.com/Anvilary/RemoteGear.git
cd RemoteGear
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'

# Verify CLI and offline unit test suite
.venv/bin/remotegear --version
.venv/bin/pytest -q
```

### 2. Local Stdio Setup (Codex, Claude Code, Antigravity)

**Direct stdio launch:**

```bash
export GITHUB_TOKEN="ghp_your_personal_access_token"
export REMOTEGEAR_ALLOWED_REPOSITORIES="owner/repo,owner/another-repo"
.venv/bin/remotegear --transport stdio
```

**Local launcher (`deploy/local/anvi-remotegear-mcp`):**

RemoteGear includes a hardened local stdio launcher in [deploy/local/anvi-remotegear-mcp](deploy/local/anvi-remotegear-mcp) that resolves your active `gh` CLI token in memory without writing credentials to disk and enforces a fixed repository allowlist:

```bash
cp deploy/local/anvi-remotegear-mcp ~/.local/bin/anvi-remotegear-mcp
chmod +x ~/.local/bin/anvi-remotegear-mcp
```

<details>
<summary>Client configuration examples (Claude Code, Codex, Antigravity, Web MCP)</summary>

**Claude Code / Antigravity (`mcpServers` JSON):**

```json
{
  "mcpServers": {
    "remotegear": {
      "command": "/path/to/your/.local/bin/anvi-remotegear-mcp"
    }
  }
}
```

**Codex (`~/.codex/config.toml`):**

```toml
[mcp_servers.remotegear]
command = "/path/to/your/.local/bin/anvi-remotegear-mcp"
```

**Remote Web MCP Clients (ChatGPT, Perplexity, Streamable HTTP):**

Connect to your HTTPS endpoint (`https://remotegear.example.com/mcp`) using GitHub OAuth or a static bearer token configured via `REMOTEGEAR_AUTH_TOKEN`. See [docs/deployment.md](docs/deployment.md) and [docs/client-compatibility.md](docs/client-compatibility.md).

</details>

> [!TIP]
> In local stdio mode, leaving `REMOTEGEAR_ALLOWED_REPOSITORIES` unset permits every repository visible to your GitHub credential and prints a warning to `stderr`. Always set an explicit allowlist in shared, automated, or hosted deployments.

### 3. Remote HTTP Server and Isolated Runner Provisioning

For web agents or remote workload offloading, deploy the Streamable HTTP control plane (`deploy/app/`) and a dedicated isolated runner VM (`deploy/runner/`) connected over forced-command SSH:

- **Control plane setup**: [docs/deployment.md](docs/deployment.md) (`deploy/app/compose.yaml.template`, `deploy/app/Dockerfile`)
- **Runner VM installation**: [docs/test-runner.md](docs/test-runner.md) (`deploy/runner/provision.sh`, `deploy/runner/image/Containerfile`, `deploy/runner/runner.env.example`)
- **Self-validation policy example**: [deploy/policies/remotegear-self.toml](deploy/policies/remotegear-self.toml)

---

## Tool Surface (33 MCP Tools)

RemoteGear organizes its 33 MCP tools into four explicit behavioral categories, reflected in `remotegear_capabilities(detailed=true)` and strict MCP tool annotations:

| Category | Tools | Safety Boundary |
| --- | --- | --- |
| **Observation (Read-Only)** | `remotegear_capabilities`, `pr_evidence`, `pr_triage`, `ci_diagnose`, `pr_conflicts`, `pr_rebase_preview`, `test_result`, `test_run_list`, `workspace_read`, `workspace_search`, `workspace_diff`, `workspace_history`, `workspace_list`, `workspace_status`, `campaign_status`, `artifact_get` | No GitHub writes, no container execution, bounded responses |
| **Workspace-Local Preparation** | `workspace_create`, `workspace_edit`, `workspace_manage`, `publish_plan`, `pr_body_plan` | Disposable owner-bound Git object store; optimistic `expected_version` locking; zero GitHub writes |
| **Isolated Execution** | `test_run`, `test_cancel`, `workspace_run`, `browser_run`, `browser_close`, `validation_campaign`, `campaign_cancel` | Rootless network-isolated containers on `remotegear-runner`; policy-gated profiles and resource ceilings |
| **External Mutation** | `quick_fix`, `pr_rebase`, `ci_control`, `publish_apply`, `pr_body_apply` | Allowlist, exact revision pinning, branch leases, explicit confirmation gates (`publish_apply` and `pr_body_apply` off by default) |

See [docs/tools.md](docs/tools.md) for full parameter contracts, [docs/workspaces.md](docs/workspaces.md) for workspace workflows, and [docs/publishing.md](docs/publishing.md) for guarded publication.

---

## Execution Profiles

RemoteGear defines 18 execution profiles in [remotegear/profile.py](remotegear/profile.py). Profile availability is verified against actual executables installed in the runner image (never assumed from the presence of Python or Node alone) and governed per repository by maintainer policies (`REMOTEGEAR_TEST_POLICIES`):

<details>
<summary>View all 18 execution profiles and resource tiers</summary>

| Profile | Kind | Resource Tier | Description |
| --- | --- | --- | --- |
| `python-syntax` | Syntax check | Lightweight | `py_compile` / AST syntax check across Python files (no third-party deps) |
| `node-syntax` | Syntax check | Lightweight | `node --check` syntax check across JS/MJS/CJS files |
| `docs-validate` | Docs check | Lightweight | Deterministic stdlib Markdown validator (fences, links, assets, anchors, alerts, `<details>`) |
| `python-pytest` | Test | Standard | Isolated `pytest` execution with optional approved locked Python dependency cache |
| `python-lint` | Lint | Standard | `ruff` lint diagnostics (requires `ruff` executable) |
| `python-typecheck` | Typecheck | Standard | Python type checking with `ty`, `pyright` or `mypy` (policy `tool`; optional repository environment via `needs_env`) |
| `python-build` | Build | Heavy | PEP 517 build (`python -m build --no-isolation`) with pinned build requirements and wheel/sdist verification |
| `node-test` | Test | Standard | Node test runner with optional locked `npm`/`pnpm` dependency cache |
| `node-lint` | Lint | Standard | ESLint diagnostics (requires `eslint` executable) |
| `node-typecheck` | Typecheck | Standard | TypeScript compiler check (`tsc --noEmit`, requires `tsc` executable) |
| `node-build` | Build | Heavy | Node project build |
| `cmake-build` | Build | Heavy | CMake configure and build |
| `make-build` | Build | Heavy | `make` build |
| `c-test` | Test | Standard | CTest / compiled test execution |
| `browser-playwright` | Browser | Heavy | Headless Chromium verification with screenshot and trace artifacts |
| `playwright-spec` | Browser | Heavy | Existing Playwright specification execution (discovered or explicitly selected specs) |
| `repo-task` | Repo task | Standard | Maintainer-defined typed argv tasks under `[repos."...".tasks.<name>]` |
| `sandbox-exec` | Policy exec | Standard | Explicitly enabled (`enabled = true`) bounded reproducer execution with executable allowlist |

</details>

---

## Health, Capabilities, and Diagnostics

Call `remotegear_capabilities` (optionally with `repo="owner/repo"` and `detailed=true`) to inspect deployment readiness before planning work:

- **Compact default**: Reports server identity, version, license (`AGPL-3.0-or-later`), active transport, 6-state capability summaries (`implemented`, `configured`, `installed`, `operational`, `authorized`, `qualified`), concise profile readiness, active limits, and queue depth.
- **Detailed mode (`detailed=true`)**: Adds full profile metadata, 4-category tool breakdown, artifact format contracts, and the explicit authorization model (`agent_flag_is_independent_human_proof: false`).

---

## Project Status

RemoteGear `0.1.0` is in **maintenance mode** on `main`. It is deployed for private daily use and has been qualified offline, in rootless containers, over forced-command SSH and against real repositories, but it has not had an external security audit and no official release or PyPI package has been published. Further work is limited to security defects, reproducible bugs, compatibility regressions, data preservation, operational reliability and documentation corrections.

Python dependency preparation supports pinned requirements files and repository-native `pyproject.toml` / `uv.lock` workflows, explicitly approved source distributions with pinned build requirements, and `npm` / `pnpm` lockfiles. Dependency preparation is the only phase with controlled network egress; test execution always runs with `--network=none`.

---

## Security Model and Honest Limitations

> [!WARNING]
> Agent-supplied confirmation flags (`user_authorized=true`, `confirm`, `apply=true`) are server-enforced workflow gates, not independently verifiable cryptographic proof of human consent. Clients and operators must rely on MCP client confirmation prompts, `REMOTEGEAR_ALLOWED_REPOSITORIES`, `REMOTEGEAR_ALLOWED_GITHUB_USERS`, and `REMOTEGEAR_WORKSPACE_ALLOW_PUBLISH_APPLY=off` (default) for hard authorization boundaries.

Key security invariants are detailed in [SECURITY.md](SECURITY.md), [docs/security.md](docs/security.md), and [docs/security-review.md](docs/security-review.md).

**Current v0.1.0 limitations:**

- **No PR merge or branch deletion**: RemoteGear intentionally omits PR merge, review approval, issue commenting, and branch deletion tools.
- **Isolated execution requires a runner**: Running code, tests, builds, or browser checks requires `REMOTEGEAR_TEST_RUNNER_COMMAND` and a maintainer policy file (`REMOTEGEAR_TEST_POLICIES`).
- **Offline docs validation boundaries**: `docs-validate` performs deterministic structural checks only; it counts external URLs and Mermaid blocks without making network requests or rendering diagrams.
- **Batch PR triage mergeability**: `pr_triage` reports GitHub's cached mergeability state with `live_base_verified=false`; use `pr_conflicts(merge_target="live_tip")` for exact live-base merge verification.
- **Runner image parity**: Installing new tools (such as `ruff`, `mypy`, `eslint`, `tsc`, or `pnpm`) requires rebuilding the runner container image; older runner images report `unobserved_tools` accurately instead of guessing.

---

## Upgrading from OdyTor or Git Plus

RemoteGear preserves backward compatibility with existing OdyTor (`ODYTOR_*`) and Git Plus (`GIT_PLUS_*`) deployments:

- **Precedence**: `REMOTEGEAR_*` -> `ODYTOR_*` -> `GIT_PLUS_*`. Conflicting values between tiers fail closed at startup with an explicit `EnvConflictError`.
- **State preservation**: Existing `~/.local/share/odytor` or `~/.local/share/git-plus` state directories are discovered automatically when `REMOTEGEAR_DATA_DIR` is not explicitly overridden.
- **CLI aliases**: `odytor`, `odytor-runner`, `git-plus`, and `git-plus-runner` remain installed as compatibility entry points in `v0.1.0`.

Follow the full migration, cutover, and rollback checklist in [docs/migration-from-odytor.md](docs/migration-from-odytor.md).

---

## Documentation Map

- [docs/tools.md](docs/tools.md): Complete MCP tool reference
- [docs/workspaces.md](docs/workspaces.md): Checkout-free workspaces, atomic batch edits, history, and reconciliation
- [docs/test-runner.md](docs/test-runner.md): Isolated runner architecture, profiles, dependency caching, and repo tasks
- [docs/publishing.md](docs/publishing.md): Guarded plan-then-apply publication (PR head, new branch, draft PR)
- [docs/browser.md](docs/browser.md): Sandboxed headless Chromium runs and sessions
- [docs/artifacts.md](docs/artifacts.md): Owner-bound screenshots, traces, videos, and patch exports
- [docs/capability-matrix.md](docs/capability-matrix.md): Six-state capability model and profile readiness
- [docs/client-compatibility.md](docs/client-compatibility.md): Transport and MCP client compatibility matrix
- [docs/deployment.md](docs/deployment.md): Hosted Streamable HTTP and runner deployment guide
- [docs/migration-from-odytor.md](docs/migration-from-odytor.md): Migration from OdyTor and Git Plus
- [docs/security.md](docs/security.md) & [SECURITY.md](SECURITY.md): Threat model and security boundaries

---

## License

RemoteGear is licensed under the **GNU Affero General Public License v3.0 or later** (`AGPL-3.0-or-later`). See [LICENSE](LICENSE) and [NOTICE](NOTICE).
