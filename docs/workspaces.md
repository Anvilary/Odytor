# Disposable engineering workspaces

A workspace lets an agent inspect, modify and test an exact revision of a repository **without a local checkout and
without changing GitHub**. It is the foundation for the browser tools and for guarded publication.

## The model

A workspace is a private Git object store plus a JSON state record, owned by the authenticated caller. Its working
state is a **tree object** and a **version number**. Nothing is ever checked out: paths exist only as tree entries, so
there is no directory to escape from, no symlink to follow and no file mode to abuse on the control plane. Reads
(`ls-tree`, `cat-file`, `grep <tree>`) and writes (`update-index --cacheinfo`, `write-tree`) go through the same
hardened Git configuration as the rest of RemoteGear: no inherited configuration, hooks, filters or credentials,
literal pathspecs, and no auto-gc.

Every result echoes `workspace_id`, `version` and `tree`, so the exact state an answer refers to is never ambiguous.

## Tools

| Tool | Purpose |
|---|---|
| `workspace_create` | Open at `pr_head`, `prospective_merge` (against a live target-branch tip) or an exact `branch` revision. Verified against what was actually fetched. |
| `workspace_read` | `tree` (directory listing), `file` (numbered line ranges, at most 400 lines or 64 KiB per call) or `symbols` (Python by parsing, JS/TS by pattern). |
| `workspace_search` | `git grep` over the exact tree; literal by default, extended regex on request; at most 100 matches. |
| `workspace_edit` | `write`, `replace`, `delete`, `rename`, `patch`, `checkpoint`, `reset`. Every call carries `expected_version`. |
| `workspace_diff` | Per-file status, line counts and the patch in pageable windows, plus the digest of the whole patch. |
| `workspace_run` | Run `python-pytest` or `node-test` on the exact current tree. Browser scenarios use `browser_run`. |
| `workspace_manage` | `list`, `status`, `extend`, `close`. |
| `test_result`, `test_cancel` | Poll or cancel a run. |

## Concurrency and consistency

* Every mutation holds an exclusive per-workspace file lock and must name the version it was based on. A stale
  caller receives `VersionConflictError` with the current version and tree and **nothing changes**. Two writers
  starting from one version can never both win (covered by a threaded test).
* An edit that produces an identical tree is not a new version.
* `workspace_run` exports the current tree while holding the lock and the job carries only that tar. A later edit
  cannot change what runs, and the result states the version and tree that was tested and whether it is still the
  workspace's current tree.
* `reset` returns to the source revision or a checkpoint. History is kept and the version still advances, so a reset
  is itself a visible, versioned change.

## Confinement

* Paths are plain repository-relative strings: no absolute paths, `..`, empty or `.` components, backslashes or control
  characters; nothing inside `.git`; `.gitmodules` cannot be written. They never reach a shell, and Git receives them
  after `--` with literal pathspecs.
* Only regular UTF-8 text files can be written. Binary content, symlinks and submodules are refused. Nothing can be
  created beneath a symlink or a regular file. Existing modes (including the executable bit) are preserved.
* Patches use the same strict parser as test overlays: exact hunk counts, regular files only, and every failure names
  its stage and line. Context must match the current content exactly.
* An unknown, foreign or expired `workspace_id` always returns the same error, so ids cannot be probed.

## Limits (all hard caps, configurable)

| Setting | Default |
|---|---|
| `REMOTEGEAR_WORKSPACE_TTL_HOURS` / `_MAX_TTL_HOURS` | 24 h, extendable to 72 h from creation |
| `REMOTEGEAR_WORKSPACE_MAX_PER_OWNER` | 5 |
| `REMOTEGEAR_WORKSPACE_MAX_MIB` / `_MAX_TOTAL_MIB` | 512 MiB each, 4096 MiB overall |
| `REMOTEGEAR_WORKSPACE_MAX_FILE_BYTES` | 1 MiB per edited file |
| `REMOTEGEAR_WORKSPACE_MAX_CHANGED_FILES` | 300 files differing from the source |
| `REMOTEGEAR_WORKSPACE_MAX_CHECKPOINTS` | 20 |
| `REMOTEGEAR_WORKSPACE_MAX_RUNS` | 40 test or browser runs per workspace |
| `REMOTEGEAR_WORKSPACE_DIR` | `$XDG_STATE_HOME/odytor/workspaces` (put it on a persistent volume in production) |
| `REMOTEGEAR_WORKSPACES=off` | disables the feature |

## Authorization scope

Each workspace records `scope = {operations, policy_version}`. `operations` is a subset of `read`, `search`, `edit`,
`diff`, `execute`, `artifacts`, `manage`, `publish`; creating a workspace may only narrow it, and every operation checks
it. **`publish` is not in the default scope**: a workspace can never lead to a GitHub write unless its creator named
`publish` explicitly (see [publishing](publishing.md)). The scope is bound to the caller, repository, workspace and
lifetime; the repository allowlist is re-checked on every call.

## Lifecycle, cleanup and recovery

* State is one atomically replaced JSON file per workspace; the object store holds immutable objects. A restart loses
  nothing; a second RemoteGear process on the same directory is safe because mutations use cross-process file locks.
* Expired workspaces are removed lazily (at most once a minute) and on creation. A creation that crashed before its
  state file was written leaves a directory without state, which is removed after an hour.
* `workspace_manage(action="close")` deletes the workspace immediately and reports whether it held unpublished changes.
* Runs reference their workspace by id; after a workspace closes or expires the run stays readable and reports
  `workspace_state: closed_or_expired`.


## RemoteGear 0.1.0 Enhancements

### Source Content Integrity (`RG-201`)

- `workspace_read` returns `blob_sha`, `content_sha256`, `representation_sha256`, `complete`, `truncated`, `redacted`, `redaction_count`, `lossless`, and `reconstruction_warning` alongside numbered lines.
- Benign Markdown badges, non-sensitive URL query parameters, textbook placeholders, and Unicode are preserved losslessly; genuine credentials (including multi-line PEM private keys across partial line reads) remain redacted.
- `workspace_edit(operation="write")` refuses overwrites that introduce `[REDACTED]`, `[REDACTED PRIVATE KEY]`, or `[output truncated]` markers unless `allow_lossy_markers=true` is explicitly provided.

### Atomic Heterogeneous Batch Editing (`RG-401`)

- `workspace_edit(operation="batch", operations=[...])` applies an ordered list of `write`, `replace`, `delete`, `rename`, and `patch` operations under one `expected_version`.
- If any operation fails, nothing is committed and diagnostics report the failing `operation_index`, `operation`, and `stage`.

### Bounded History, Multi-Repo Management, and Reconciliation (`RG-402`, `RG-405`, `RG-502`)

- `workspace_history(workspace_id, mode="log" | "commit" | "blame", fetch_depth=...)` inspects bounded Git history without mutating the workspace and discloses `shallow` and `history_complete`.
- `workspace_create` and `workspace_manage(action="label")` support `label`, `purpose`, and `protected` guards (`close` requires `force=true` on protected workspaces). `workspace_list` supports filtering by `repo`, `label`, and `purpose`, and returns `quota`.
- `workspace_manage(action="export_patch", checkpoint=...)` persists the complete canonical patch (or a named checkpoint) into owner-bound artifact storage. Protected workspaces use `recovery_retention_hours` (default 168h / 7 days).
- `workspace_manage(action="clone", checkpoint=...)` forks a workspace or named checkpoint server-side without moving file contents through the model.
- `workspace_manage(action="transfer", source_workspace_id=..., checkpoint=..., from_ref=...)` and `workspace_edit(operation="apply_artifact", artifact_id=..., expected_sha256=...)` apply exact verified patches server-side with SHA-256 and redaction-integrity verification.
- `workspace_manage(action="reconcile_preview" | "reconcile")` previews upstream drift and creates a **new** candidate workspace on the newer source revision while leaving the original workspace untouched and clearing stale run evidence.

### Protected Lifecycle, Expiry Recovery, and Batch Inspection

- Per-repository `[repos."...".workspace]` policy tables can tune `ttl_hours`, `max_ttl_hours`, `protected_ttl_hours` (default 168h), `protected_max_ttl_hours` (default 720h), `max_workspace_mib`, `max_file_bytes` (up to 16 MiB), `max_changed_files` (up to 5,000), `max_checkpoints` (up to 500), `max_runs` (up to 2,000), `read_max_lines`, `read_max_bytes`, `search_max_results`, and `recovery_retention_hours`.
- When a `protected=true` workspace with unpublished changes expires, `purge()` automatically preserves its canonical patch as a 7-day recovery artifact and records a tombstone discoverable via `workspace_list(include_recovered=true)`.
- Reduced-overhead inspection tools: `workspace_read(file_ranges=[...])`, `workspace_read(mode="stat", paths=[...])`, `workspace_read(mode="tree", include_symbols=true)`, `workspace_search(patterns=[...], offset=..., max_results=...)`, `workspace_diff(against=..., target=...)`, `workspace_status(include_diff=true, include_runs=true, include_checkpoints=true)`, and `test_result(failures_only=true)`.
