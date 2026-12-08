# Autonomous Engineering Capabilities

RemoteGear supports full-stack remote software engineering inside rootless, network-isolated sandboxes while preserving explicit policy governance and guarded publication controls.

## 1. Key Capabilities

1. **Bounded General-Purpose Execution (`sandbox-exec` and `repo-task`)**:
   - Curated `command_families` (`python`, `node`, `build`, `db`) plus explicit `allowed_executables`.
   - Multi-step execution via `steps=[{name, command, cwd, env, continue_on_error}]` sharing one isolated sandbox and disposable service lifecycle.
   - Bounded environment variable injection (`env` and `allowed_env_keys` with strict loader, shell, cache, and credential blocks).
   - Simultaneous Python (`/opt/env`) and Node (`/opt/node_env`, with `node-deps.subdir` linking) dependency mounts.
   - Disposable per-run PostgreSQL 16 + `pgvector` and Redis instances started on ephemeral localhost ports inside `--network=none` containers with deterministic teardown.
   - Policy-declared `service_env_aliases` to expose disposable service variables (such as `REMOTEGEAR_DISPOSABLE_PG_CLUSTER_ID`) under repository-specific names without hardcoding repository conventions in RemoteGear.
   - Workspace-scoped build caches (`/tmp/build-cache`, mounted `nosuid,nodev,noexec`, bounded by LRU disk budget, isolated per `(owner, repo, workspace_id)`, resettable via `reset_build_cache=true`).
   - Separate `stdout` and `stderr` capture (bounded by `max_log_bytes`), live heartbeat progress events, and OOM / `resource_exhausted` classification.

2. **Per-Repository Source, Workspace, and Publication Governance**:
   - `source_exclude_prefixes` lets maintainers exclude large non-code binary/media directories from runner source exports while transparently reporting excluded prefixes and counts in artifact metadata (never permitting exclusion of configured `test_dirs`).
   - `[repos."owner/repo".workspace]` configures per-repository workspace limits (`ttl_hours`, `protected_ttl_hours`, `protected_max_ttl_hours`, `max_workspace_mib`, `max_file_bytes`, `max_changed_files`, `max_checkpoints`, `max_runs`, `read_max_lines`, `read_max_bytes`, `search_max_results`, `recovery_retention_hours`).
   - Protected workspaces default to a 7-day TTL (extendable up to 30 days) and automatically preserve a recoverable patch artifact in `ArtifactStore` on expiry (discoverable via `workspace_list(include_recovered=true)`).
   - `[repos."owner/repo".publish]` configures per-repository publication limits (`max_files` up to 500, `max_changed_lines` up to 100,000, `max_patch_bytes` up to 16 MiB), `allow_existing_branch_publish`, `allowed_branch_prefixes`, `protected_branches`, and `require_green_validation`.

3. **Incremental Feature-Branch Publication and Continuation**:
   - `publish_plan(..., branch_mode="append")` appends one additive commit onto an authorized existing non-protected feature branch using `expectedHeadOid` (never force-pushing or touching default/protected branches).
   - `publish_plan(..., checkpoint="<name>")` publishes a named checkpoint without resetting active workspace edits; `advance_workspace=true` advances the workspace baseline after `publish_apply` while preserving later unpublished work and checkpoints.
   - Server-side `workspace_manage(action="clone")`, `workspace_edit(operation="transfer")`, and `workspace_edit(operation="apply_artifact")` move work losslessly on the server with SHA-256 verification and intact redaction-marker protection.

4. **Context-Efficient Inspection and Readiness Diagnostics**:
   - `workspace_read(file_ranges=[...])`, `workspace_read(file_kind="stat", paths=[...])`, `workspace_tree(include_symbols=true)`, multi-pattern paginated `workspace_search(patterns=[...], offset=...)`, checkpoint-to-checkpoint `workspace_diff(against=..., target=...)`, combined `workspace_status`, and `test_result(failures_only=true)`.
   - `remotegear_capabilities(repo="owner/repo", probe_runner=true)` returns an `engineering_readiness` summary covering `code_inspection`, `editing`, `dependency_preparation`, `unit_testing`, `integration_testing`, `building`, `application_launch`, `browser_testing`, and `incremental_publication`, along with `available_pythons` and `verification_summary` separating policy/runner readiness from verified dependency environments and workflows.
   - `python-deps` supports both policy-approved `requirements` files and deterministic `pyproject.toml` + `uv.lock` workflows (`groups`, `extras`, `manager = "auto"|"uv"|"pip"`, wheel-only default with opt-in `allow_source_distributions` + optional `allowed_sdist_packages`, `python_version`, and `requires-python` enforcement), plus policy-pinned `[python-build].build_requirements` and full sanitized setup logs (`prep.log`) on setup failures.
   - `python-pytest` accepts bounded safe `extra_args` (such as `--no-cov`, `-q`, `-x`, `-k`, `-m`), `python-typecheck` supports `tool = "ty" | "pyright" | "mypy"` and `needs_env = true`, and `browser_run(..., app_profile=...)` selects named application launchers configured with custom `cwd`, `env`, and disposable `services`.

## 2. Deployment Configuration

### Full-Stack Runner Image

Build and pin `deploy/runner/image/Containerfile.fullstack`:

```bash
podman build -t remotegear-runner:fullstack \
  -f deploy/runner/image/Containerfile.fullstack \
  deploy/runner/image
podman image inspect remotegear-runner:fullstack --format '{{.Id}}'
```

Pin the resulting image ID or digest in `REMOTEGEAR_RUNNER_IMAGE` (for example in `/etc/git-plus-runner/runner.env`) and verify with `remotegear-runner check`.

### Private Repository Policy

Adapt `deploy/policies/fullstack-example.toml` and `deploy/policies/fullstack-example.requirements.txt` inside your private `REMOTEGEAR_TEST_POLICIES` directory. To enable cached Node dependencies for a monorepo subdirectory (for example `apps/web`), place approved copies of `package.json` and `package-lock.json` (or `pnpm-lock.yaml`) beside `policy.toml`:

```toml
[repos."example-org/fullstack-app".node-deps]
manager = "npm"
package_json = "fullstack-web.package.json"
lockfile = "fullstack-web.package-lock.json"
subdir = "apps/web"
```

### Backwards Compatibility

- Default limits remain conservative (`30` files / `3,000` lines / `1 MiB` patch, `allow_existing_branch_publish = false`, `sandbox-exec` disabled) unless explicitly raised in a repository's policy.
- All new tool parameters are optional and additive, preserving existing MCP client compatibility.
