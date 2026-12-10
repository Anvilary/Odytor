# Guarded publication

Publication turns a validated workspace change into **one additive commit on the PR's head branch**, and only after
explicit authorization. It is deliberately two separate acts.

## Plan (`publish_plan`) - local plan only (no GitHub writes)

Requires a workspace opened with `source="pr_head"` **and** with `publish` in its scope (the default scope does not
include it). It writes nothing to GitHub. The plan binds:

* the repository, the PR and the target branch, with the **expected remote head**;
* the exact workspace version and tree, and the base tree;
* the **complete patch**, identified by `patch_sha256` and `patch_bytes` (inline when small, otherwise pageable through
  `workspace_diff`, whose digest is identical);
* the commit message;
* the validation runs recorded **for that very tree** (runs on other trees are counted, never mixed in);
* the known limitations, for example that no test run exists for this tree;
* the required authorization: `user_authorized=true` and a `confirm` text that names the plan, the tree and the patch
  digest.

Workspace publication (`publish_plan` / `publish_apply`) permits legitimate repository source, security/authentication/secret-management code, tests, fixtures, documentation, dependency manifests/lockfiles, Dockerfiles, and repository-owned scripts (`scripts/`, `bin/`) by default, and runs content-based secret scanning on all added patch lines and publication metadata (`commit_message`, `pr_title`, `pr_body`) to block real private keys, live tokens, and hardcoded non-test secrets while permitting clearly marked synthetic test fixtures. Actual key/cert files (`.pem`, `.key`, `id_rsa*`), live `.env` files (`.env.example` / `.env.sample` / `.env.template` remain allowed), runtime databases (`.sqlite3`, `.db`), compiled binaries, `.git/` metadata, CI workflows (`.github/` without `ci_workflows`), and deployment infrastructure (`deploy/`, `k8s/`, `terraform/`, `docker-compose*.yml` without `deployment_scripts`) remain blocked. Only regular text files can be added, modified, renamed, or deleted; mode changes, symlinks, submodules, and binaries are refused. A plan expires after an hour. (Direct single-shot `quick_fix` retains its stricter path policy.)

## Apply (`publish_apply`) - the only workspace commit write

Requires the server flag `REMOTEGEAR_WORKSPACE_ALLOW_PUBLISH_APPLY=on` (disabled by default; `publish_plan` remains usable for review when apply is disabled). That flag gates `publish_apply` and `pr_body_apply` only; direct PR maintenance tools (`quick_fix`, `pr_rebase`, `ci_control`) have their own allowlist, revision-pinning, and confirmation guards. `publish_apply` refuses unless **all** of these hold, each re-checked against live state:

1. `user_authorized` is exactly `true` and `confirm` equals the plan's text. This is the server's contract: the user's
   approval is the caller's to obtain, and the confirmation ties it to the immutable inputs they approved.
2. The workspace still holds the planned version and tree.
3. The recomputed patch digest and changed-file list equal the plan's.
4. The PR is still open, still targets the planned head repository and branch, and its head is still the expected head.
5. The path policy still passes.

Then one commit is appended: for a same-repository branch through GitHub's atomic `expectedHeadOid` check (the commit
is created by GitHub); for a contributor fork through a leased fast-forward push with the authenticated user's
attribution and GitHub-confirmed maintainer access (`workspace_publish` is an allowed fork-write operation next to
`quick_fix`, and nothing broader). The response is verified: one parent equal to the expected head and a tree equal to
the planned tree.

It never force-pushes, rewrites history, merges, approves, comments or dispatches workflows, and tests passing never
triggers it.

## Retries and uncertain outcomes

A plan applies **at most once**. Intent is recorded durably before the write. A repeated call returns the earlier
result (`idempotent_replay`). If a write's outcome is uncertain (lost response, timeout, mismatched verification) the plan
becomes `unknown_outcome`; calling `publish_apply` again **reconciles against the real remote first**:

* head is a single child of the expected head with the planned tree: reported as applied, nothing written again;
* head is still the expected head: the write did not land and may be retried;
* anything else: refused with a revision mismatch, nothing written.

A definitive rejection from GitHub leaves the plan pending.

## Draft PR body updates (`pr_body_plan` / `pr_body_apply`)

RemoteGear also provides a two-phase flow for updating the description of an **open draft pull request** (`draft=true`):

* `pr_body_plan(repo, number, expected_head, body)` (local plan only, no GitHub writes): verifies that the PR is open and still a draft at `expected_head`, records `current_body_digest` and `replacement_body_digest`, and returns a `pb-*` plan and confirmation phrase.
* `pr_body_apply(plan_id, confirm, user_authorized=false)` (mutating): requires `REMOTEGEAR_WORKSPACE_ALLOW_PUBLISH_APPLY=on`, `user_authorized=true`, and the exact confirmation text. Before writing, it re-verifies that the PR is open, still a draft, at `expected_head`, and unchanged from `current_body_digest`. Immediately after the `PATCH`, it re-reads the PR to confirm that title, base ref, base SHA, head SHA, draft status, and body all match invariants.

## Not covered

* Branch workspaces and prospective-merge workspaces cannot be published (a merged tree would add merge content to the PR head; a branch has no review gate). There is no signing of fork-pushed commits.
* `pr_body_plan` and `pr_body_apply` refuse non-draft (ready-for-review) pull requests.
* RemoteGear v1 does not include PR merge tools, thread reading (`thread_read`), or generalized comment, review verdict, reply, or issue/PR closure tools (`text_plan`, `text_apply`, `text_recover`).


## New-Branch and Draft Pull Request Publication (`RG-403`)

Workspaces opened from a branch (`source="branch"`) with `"publish"` in `operations` can be planned and published onto a **brand-new branch** with an optional draft pull request:

1. Call `publish_plan(workspace_id, expected_version, commit_message, target_branch="feat/my-fix", create_draft_pr=true, pr_title=..., pr_body=...)`. Direct writes to the source branch, default branch, or any already-existing branch are unconditionally rejected.
2. Show the immutable plan (patch digest, target branch, draft PR metadata, validation evidence) to the user and obtain explicit approval.
3. Call `publish_apply(plan_id, confirm=..., approval_token=..., user_authorized=true)` (requires `REMOTEGEAR_WORKSPACE_ALLOW_PUBLISH_APPLY=on`).
4. Multi-step progress (`steps.branch_created`, `steps.commit_created`, `steps.pr_created`) is persisted durably. If an API call fails mid-flight, re-running `publish_apply` with the same `plan_id` reconciles remote state against GitHub before continuing, preventing duplicate branches, commits, or PRs.

## Policy-Controlled Limits and Opt-In Path Categories (`RG-404`)

- Publication limits can be tuned per deployment via `REMOTEGEAR_PUBLISH_MAX_FILES` (up to 500), `REMOTEGEAR_PUBLISH_MAX_CHANGED_LINES` (up to 100,000), and `REMOTEGEAR_PUBLISH_MAX_PATCH_BYTES` (up to 16 MiB), or per repository under `[repos."...".publish]`.
- Maintainer repository policies can opt specific sensitive categories into publication via `[repos."...".publish] allow_sensitive_categories = [...]` (`dependency_manifests`, `build_config`, `ci_workflows`, `deployment_scripts`, `executable_files`). All five remain blocked by default, and `.git`, `.env`, private keys/certificates, and path traversal are unconditionally forbidden.
- Authorization metadata explicitly records `agent_flag_is_independent_human_proof: false` to keep policy boundaries honest.

## Incremental Feature-Branch Publication and Checkpoint Continuation

- **Additive branch appends (`branch_mode="append"`)**: When `[repos."...".publish]` sets `allow_existing_branch_publish = true` (and optional `allowed_branch_prefixes` / `protected_branches`), a `source="branch"` workspace can append additive commits directly onto an existing authorized feature branch without opening a pull request first. `main`, `master`, the live GitHub `default_branch`, and any `protected_branches` pattern remain unconditionally blocked. Concurrent remote branch advancement fails closed with `RevisionMismatchError` (never force-pushed).
- **Checkpoint-aware publication (`checkpoint="..."`)**: Pass `checkpoint` to `publish_plan` to plan and publish an earlier named checkpoint without resetting the active workspace. Pass `advance_workspace=false` to keep the workspace baseline (`source_tree`) unchanged after `publish_apply` (for example when publishing independent or stacked checkpoints); otherwise `advance_workspace` defaults to `true` for checkpoint and `append` publications.
- **Workspace continuation (`advance_workspace=true`)**: Enabled by default for `checkpoint` and `branch_mode="append"` plans. After `publish_apply` verifies the remote commit, RemoteGear advances `source_tree` and `source.head_sha` to the published revision while keeping the workspace open, preserving remaining unpublished edits and subsequent checkpoints.
- **Validation gate (`require_green_validation = true`)**: Optional per-repo publish policy requiring at least one passing run (and zero failing runs) on the exact planned tree before `publish_plan` succeeds.
