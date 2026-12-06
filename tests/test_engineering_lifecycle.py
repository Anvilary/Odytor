"""Tests for RG-04 engineering lifecycle (RG-401..RG-405) and multi-repo workspace management (RG-502)."""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from remotegear.artifacts import ArtifactLimits, ArtifactStore
from remotegear.config import WorkspaceSettings
from remotegear.errors import APIError, GitOperationError, RevisionMismatchError, SecurityError, ValidationError
from remotegear.publish import PlanStore, apply_publication, plan_publication
from remotegear.quick_fix import _validate_path
from remotegear.workspace import VersionConflictError, WorkspaceService


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Dev", "-c", "user.email=dev@example.com", *args],
        cwd=cwd,
    ).decode().strip()


def _init_repo(tmp_path: Path, name: str = "origin_repo") -> tuple[Path, list[str]]:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "--initial-branch=main")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\ndef greet():\n    return 'hi'\n", encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial commit")
    c1 = _git(repo, "rev-parse", "HEAD")

    (repo / "src" / "app.py").write_text("VALUE = 2\ndef greet():\n    return 'hello'\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "second commit")
    c2 = _git(repo, "rev-parse", "HEAD")

    (repo / "src" / "extra.py").write_text("EXTRA = True\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "third commit")
    c3 = _git(repo, "rev-parse", "HEAD")
    return repo, [c1, c2, c3]


def _make_ws(tmp_path: Path, origin: Path, sha: str, *, branch: str = "main", depth: int | None = 1,
             repo_name: str = "owner/repo", operations=None, label=None, purpose=None, protected=False):
    svc = WorkspaceService(WorkspaceSettings(data_dir=str(tmp_path / "ws"), min_free_bytes=16 * 1024 * 1024))

    def populate(r):
        opts = ["--depth", str(depth)] if depth else []
        _git(r.path, "-c", "protocol.file.allow=always", "fetch", "-q", *opts, str(origin), f"{branch}:refs/remotegear/head")
        return _git(r.path, "rev-parse", f"{sha}^{{tree}}")

    rec = svc.create(
        owner="alice", repo=repo_name,
        source={"kind": "branch", "branch": branch, "head_sha": sha, "head_repo": repo_name},
        populate=populate, pr=None, operations=operations, label=label, purpose=purpose, protected=protected,
    )
    return svc, rec["workspace_id"]


def test_rg401_atomic_heterogeneous_batch_edit_and_rollback_on_failure(tmp_path):
    origin, commits = _init_repo(tmp_path)
    svc, ws_id = _make_ws(tmp_path, origin, commits[-1])
    initial_tree = svc.get(ws_id, "alice", operation="read")["tree"]

    # 1. Heterogeneous atomic batch: create, replace, rename, delete, patch -> single version increment
    patch = (
        "diff --git a/README.md b/README.md\n"
        "--- a/README.md\n"
        "+++ b/README.md\n"
        "@@ -1 +1,2 @@\n"
        " # Demo\n"
        "+Updated in batch.\n"
    )
    res = svc.batch_edit(ws_id, "alice", expected_version=0, operations=[
        {"op": "write", "path": "src/new_mod.py", "content": "X = 10\n"},
        {"op": "replace", "path": "src/app.py", "old": "VALUE = 2", "new": "VALUE = 42"},
        {"op": "rename", "path": "src/extra.py", "destination": "src/moved.py"},
        {"op": "patch", "patch": patch},
        {"op": "delete", "path": "src/new_mod.py"},
    ])
    assert res["version"] == 1
    assert res["changed"] is True
    assert res["operations_applied"] == 5
    assert svc.read(ws_id, "alice", path="src/moved.py")["lines"][0]["text"] == "EXTRA = True"
    assert "VALUE = 42" in svc.read(ws_id, "alice", path="src/app.py")["lines"][0]["text"]

    # 2. Failure mid-batch leaves ZERO partial changes (version & tree untouched)
    before_tree = res["tree"]
    with pytest.raises(ValidationError, match="operation 1") as exc_info:
        svc.batch_edit(ws_id, "alice", expected_version=1, operations=[
            {"op": "write", "path": "src/should_not_exist.py", "content": "NOPE = 1\n"},
            {"op": "replace", "path": "src/app.py", "old": "NONEXISTENT_TEXT", "new": "X"},
        ])
    assert exc_info.value.diagnostic["batch_aborted"] is True
    assert exc_info.value.diagnostic["operation_index"] == 1
    current = svc.get(ws_id, "alice", operation="read")
    assert current["version"] == 1 and current["tree"] == before_tree
    with pytest.raises(ValidationError, match="No such file"):
        svc.read(ws_id, "alice", path="src/should_not_exist.py")

    # 3. Stale version rejected before mutating
    with pytest.raises(VersionConflictError):
        svc.batch_edit(ws_id, "alice", expected_version=0, operations=[{"op": "write", "path": "a.txt", "content": "a\n"}])

    # 4. Predictable no-op batch does not bump version
    noop = svc.batch_edit(ws_id, "alice", expected_version=1, operations=[
        {"op": "write", "path": "tmp.txt", "content": "temp\n"},
        {"op": "delete", "path": "tmp.txt"},
    ])
    assert noop["changed"] is False and noop["version"] == 1


def test_rg402_history_discloses_shallow_and_inspects_log_commit_and_blame(tmp_path):
    origin, commits = _init_repo(tmp_path)
    # Shallow workspace (depth=1) explicitly discloses shallow=True and history_complete=False
    svc_shallow, ws_shallow = _make_ws(tmp_path / "s", origin, commits[-1], depth=1)
    log_s = svc_shallow.history(ws_shallow, "alice", mode="log", limit=10)
    assert log_s["shallow"] is True
    assert log_s["history_complete"] is False
    assert "shallow_warning" in log_s
    assert log_s["count"] == 1 and log_s["commits"][0]["sha"] == commits[-1]

    # Full-depth workspace reports complete history for log, commit, and blame
    svc_full, ws_full = _make_ws(tmp_path / "f", origin, commits[-1], depth=None)
    log_f = svc_full.history(ws_full, "alice", mode="log", limit=10)
    assert log_f["shallow"] is False and log_f["history_complete"] is True
    assert [c["sha"] for c in log_f["commits"]] == [commits[2], commits[1], commits[0]]

    commit_view = svc_full.history(ws_full, "alice", mode="commit", sha=commits[1])
    assert commit_view["commit"]["subject"] == "second commit"
    assert any(f["path"] == "src/app.py" for f in commit_view["files"])
    assert "+VALUE = 2" in commit_view["patch"]

    blame_view = svc_full.history(ws_full, "alice", mode="blame", path="src/app.py", start_line=1, end_line=3)
    assert blame_view["history_complete"] is True
    assert len(blame_view["lines"]) == 3
    assert blame_view["lines"][0]["sha"] == commits[1]


def test_rg403_branch_publication_draft_pr_and_partial_failure_recovery(tmp_path):
    origin, commits = _init_repo(tmp_path)
    base_sha = commits[-1]
    svc, ws_id = _make_ws(
        tmp_path, origin, base_sha, branch="main",
        operations=("read", "edit", "diff", "manage", "publish"),
    )
    edited = svc.replace_text(ws_id, "alice", expected_version=0, path="src/app.py", old="VALUE = 2", new="VALUE = 99")
    planned_tree = edited["tree"]
    plans = PlanStore(tmp_path / "plans")

    # Fake GitHub remote with stateful refs, commits, and PRs
    remote_refs: dict[str, str] = {"main": base_sha}
    remote_commits: dict[str, dict] = {}
    remote_prs: list[dict] = []
    fail_pr_once = {"trigger": True}
    new_commit_sha = "f" * 40

    class FakeClient:
        def request(self, method: str, path: str, *, params=None, json_data=None, **kw):
            if method == "GET" and path == "repos/owner/repo":
                return SimpleNamespace(json=lambda: {"default_branch": "main"})
            if method == "GET" and path.startswith("repos/owner/repo/git/ref/heads/"):
                ref = path.removeprefix("repos/owner/repo/git/ref/heads/")
                if ref not in remote_refs:
                    raise APIError("Not Found", status_code=404)
                return SimpleNamespace(json=lambda: {"object": {"sha": remote_refs[ref]}})
            if method == "POST" and path == "repos/owner/repo/git/refs":
                ref = json_data["ref"].removeprefix("refs/heads/")
                if ref in remote_refs:
                    raise APIError("Reference already exists", status_code=422)
                remote_refs[ref] = json_data["sha"]
                return SimpleNamespace(json=lambda: {"ref": json_data["ref"], "object": {"sha": json_data["sha"]}})
            if method == "GET" and path.startswith("repos/owner/repo/git/commits/"):
                sha = path.removeprefix("repos/owner/repo/git/commits/")
                return SimpleNamespace(json=lambda: remote_commits[sha])
            if method == "GET" and path == "repos/owner/repo/pulls":
                return SimpleNamespace(json=lambda: list(remote_prs))
            if method == "POST" and path == "repos/owner/repo/pulls":
                if fail_pr_once["trigger"]:
                    fail_pr_once["trigger"] = False
                    # Simulate network timeout AFTER remote already created PR or before -> test recovery!
                    raise APIError("Simulated connection reset during PR creation")
                pr = {
                    "number": len(remote_prs) + 10,
                    "html_url": f"https://github.com/owner/repo/pull/{len(remote_prs) + 10}",
                    "draft": bool(json_data["draft"]),
                    "head": {"ref": json_data["head"], "sha": remote_refs[json_data["head"]]},
                    "base": {"ref": json_data["base"]},
                }
                remote_prs.append(pr)
                return SimpleNamespace(json=lambda: pr)
            raise AssertionError(f"Unexpected request: {method} {path}")

        def graphql(self, query: str, variables: dict):
            inp = variables["input"]
            branch = inp["branch"]["branchName"]
            assert remote_refs[branch] == inp["expectedHeadOid"]
            remote_refs[branch] = new_commit_sha
            remote_commits[new_commit_sha] = {
                "sha": new_commit_sha,
                "tree": {"sha": planned_tree},
                "parents": [{"sha": inp["expectedHeadOid"]}],
            }
            return {"createCommitOnBranch": {"commit": {
                "oid": new_commit_sha,
                "tree": {"oid": planned_tree},
                "parents": {"totalCount": 1, "nodes": [{"oid": inp["expectedHeadOid"]}]},
            }}}

    client = FakeClient()

    # Cannot publish directly to default branch 'main'
    with pytest.raises(SecurityError, match="forbidden"):
        plan_publication(client, "owner/repo", ws_id, 1, "fix value", workspaces=svc, plans=plans, jobs=None,
                         owner="alice", max_files=30, max_changed_lines=3000, max_patch_bytes=1048576,
                         target_branch="main")

    # Plan valid new branch + draft PR
    plan = plan_publication(
        client, "owner/repo", ws_id, 1, "fix value", workspaces=svc, plans=plans, jobs=None,
        owner="alice", max_files=30, max_changed_lines=3000, max_patch_bytes=1048576,
        target_branch="fix/value-99", create_draft_pr=True, pr_title="Fix VALUE constant", pr_body="Sets VALUE to 99.",
    )
    assert plan["target"]["kind"] == "new_branch"
    assert plan["target"]["target_branch"] == "fix/value-99"
    assert plan["target"]["create_draft_pr"] is True
    assert "branch fix/value-99" in plan["confirmation"]

    # First apply fails at Step 3 (PR creation) AFTER Step 1 (branch) and Step 2 (commit) landed!
    with pytest.raises(GitOperationError, match="reconcile completed steps") as exc_info:
        apply_publication(client, "owner/repo", plan["plan_id"], plan["confirmation"], True,
                          workspaces=svc, plans=plans, jobs=None, owner="alice")
    assert exc_info.value.diagnostic["plan_state"] == "unknown_outcome"
    assert set(exc_info.value.diagnostic["completed_steps"]) == {"branch_created", "commit_created"}
    assert remote_refs["fix/value-99"] == new_commit_sha

    # Retry apply reconciles Step 1 & Step 2 without duplicating branch/commit, and completes Step 3 (draft PR)!
    applied = apply_publication(client, "owner/repo", plan["plan_id"], plan["confirmation"], True,
                                workspaces=svc, plans=plans, jobs=None, owner="alice")
    assert applied["state"] == "applied"
    assert applied["result"]["new_sha"] == new_commit_sha
    assert applied["result"]["reconciled_from_uncertain_attempt"] is True
    assert applied["result"]["pull_request"]["draft"] is True
    assert applied["result"]["pull_request"]["number"] == 10
    assert len(remote_prs) == 1

    # Idempotent replay returns same result with zero extra writes
    replay = apply_publication(client, "owner/repo", plan["plan_id"], plan["confirmation"], True,
                               workspaces=svc, plans=plans, jobs=None, owner="alice")
    assert replay["idempotent_replay"] is True and len(remote_prs) == 1


def test_rg404_sensitive_categories_blocked_by_default_and_policy_opt_in():
    # Blocked by default
    with pytest.raises(SecurityError):
        _validate_path("pyproject.toml")
    with pytest.raises(SecurityError):
        _validate_path(".github/workflows/ci.yml")
    with pytest.raises(SecurityError):
        _validate_path("deploy/runner/provision.sh")

    # Permitted ONLY when explicitly opted-in via policy categories
    assert _validate_path("pyproject.toml", allowed_categories=("dependency_manifests",)) == "pyproject.toml"
    assert _validate_path(".github/workflows/ci.yml", allowed_categories=("ci_workflows",)) == ".github/workflows/ci.yml"
    assert _validate_path("deploy/runner/provision.sh", allowed_categories=("deployment_scripts",)) == "deploy/runner/provision.sh"

    # Keys, .env, .git, and traversal remain ALWAYS forbidden even with all categories enabled
    all_cats = ("dependency_manifests", "build_config", "ci_workflows", "deployment_scripts", "executable_files")
    for always_bad in (".git/config", ".env.production", "keys/server.pem", "../escape.py"):
        with pytest.raises(SecurityError):
            _validate_path(always_bad, allowed_categories=all_cats)


def test_rg405_and_rg502_labels_filtering_patch_export_and_reconciliation(tmp_path, monkeypatch):
    origin, commits = _init_repo(tmp_path)
    svc, ws1 = _make_ws(tmp_path, origin, commits[1], branch="main", depth=None,
                        repo_name="anvilary/alpha", label="docs-fix", purpose="Update README", protected=True)
    # Create second workspace on another repo
    def pop2(r):
        _git(r.path, "-c", "protocol.file.allow=always", "fetch", "-q", str(origin), "main:refs/remotegear/head")
        return _git(r.path, "rev-parse", f"{commits[2]}^{{tree}}")
    ws2 = svc.create(owner="alice", repo="anvilary/beta",
                     source={"kind": "branch", "branch": "main", "head_sha": commits[2], "head_repo": "anvilary/beta"},
                     populate=pop2, pr=None, label="bugfix", purpose="Fix crash")["workspace_id"]

    # Filtering by repo, wildcard, label, purpose, and quota reporting
    assert [r["workspace_id"] for r in svc.list_for("alice", repo="anvilary/alpha")] == [ws1]
    assert len(svc.list_for("alice", repo="anvilary/*")) == 2
    assert [r["workspace_id"] for r in svc.list_for("alice", label="bugfix")] == [ws2]
    assert [r["workspace_id"] for r in svc.list_for("alice", purpose="README")] == [ws1]
    quota = svc.owner_quota("alice")
    assert quota["open_workspaces"] == 2 and quota["protected_count"] == 1

    # Protected workspace refuses accidental close without force=True
    with pytest.raises(ValidationError, match="protected"):
        svc.close(ws1, "alice")

    # Export recoverable patch artifact
    svc.replace_text(ws1, "alice", expected_version=0, path="README.md", old="# Demo", new="# RemoteGear Demo")
    artifacts = ArtifactStore(tmp_path / "artifacts", ArtifactLimits())
    exported = svc.export_patch_artifact(ws1, "alice", artifacts=artifacts)
    assert exported["patch_bytes"] > 0 and exported["artifact"]["artifact_id"].startswith("ar-")

    # Reconcile preview + candidate creation when source branch advanced from commits[1] -> commits[2]
    from remotegear.git_workspace import GitWorkspace

    def fake_fetch_tip(self, target, ref, label, **kwargs):
        _git(self.path, "-c", "protocol.file.allow=always", "fetch", "-q", str(origin), f"{ref}:refs/remotegear/{label}")
        return _git(self.path, "rev-parse", f"refs/remotegear/{label}")

    def fake_fetch(self, target, ref, expected, label, **kwargs):
        actual = fake_fetch_tip(self, target, ref, label)
        return self.verify_fetched_revision(label, expected, actual)

    monkeypatch.setattr(GitWorkspace, "fetch_tip", fake_fetch_tip)
    monkeypatch.setattr(GitWorkspace, "fetch", fake_fetch)

    fake_client = MagicMock()
    fake_client.request.return_value.json.return_value = {"object": {"sha": commits[2]}}
    fake_client.base_url = "https://api.github.com"
    fake_client.token = None
    fake_client.restricted_repo = None

    preview = svc.reconcile_workspace(ws1, "alice", client=fake_client, preview=True)
    assert preview["source_advanced"] is True
    assert preview["conflicting"] is False
    assert preview["preview_only"] is True
    assert preview["original_workspace_preserved"] is True

    reconciled = svc.reconcile_workspace(ws1, "alice", client=fake_client, preview=False)
    cand = reconciled["candidate_workspace"]
    assert cand["workspace_id"] != ws1
    assert cand["source"]["head_sha"] == commits[2]
    assert cand["reconciled_from"]["workspace_id"] == ws1
    assert cand["runs_count"] == 0
    # Candidate has BOTH the newer commit's file (src/extra.py) AND our README edit!
    assert svc.read(cand["workspace_id"], "alice", path="src/extra.py")["lines"][0]["text"] == "EXTRA = True"
    assert svc.read(cand["workspace_id"], "alice", path="README.md")["lines"][0]["text"] == "# RemoteGear Demo"
    # Original workspace is untouched!
    assert svc.get(ws1, "alice", operation="read")["source"]["head_sha"] == commits[1]


def test_publish_crash_in_applying_state_concurrent_apply_prefix_ref_and_tampered_token(
    tmp_path: Path, monkeypatch
) -> None:
    """Regressions for audit findings P-1 (crash in applying + concurrent apply) and P-2 (prefix-array ref + tampered token)."""
    import threading
    from test_qualification_scenarios import _ScenarioGitHub, _SimpleResp, _create_git_repo, _install_local_git_fetch
    from remotegear.config import WorkspaceSettings
    from remotegear.errors import SecurityError
    from remotegear.publish import PlanStore, apply_publication, plan_publication
    from remotegear.workspace import WorkspaceService, open_workspace

    repo_dir = tmp_path / "repo_pub_hardening"
    _, head = _create_git_repo(repo_dir, {"app.py": "x = 1\n"})
    repos = {"acme/pub": (repo_dir, head)}
    gh = _ScenarioGitHub(repos)
    _install_local_git_fetch(monkeypatch, repos)

    # Simulate GitHub returning a prefix-matched array for GET git/ref/heads/fix when fix/other exists
    orig_request = gh.request

    def prefix_aware_request(method: str, endpoint: str, **kwargs):
        if method == "GET" and endpoint.lstrip("/") == "repos/acme/pub/git/ref/heads/fix" and ("acme/pub", "fix") not in gh.branches:
            return _SimpleResp([{"ref": "refs/heads/fix/other", "object": {"sha": head}}])
        return orig_request(method, endpoint, **kwargs)

    gh.request = prefix_aware_request  # type: ignore[method-assign]

    ws = WorkspaceService(WorkspaceSettings(data_dir=str(tmp_path / "ws"), min_free_bytes=1024 * 1024))
    opened = open_workspace(
        gh, "acme/pub", service=ws, owner="alice", source="branch", branch="main",
        expected_sha=head, operations=("read", "edit", "execute", "manage", "publish"),
    )
    ws_id = opened["workspace_id"]
    ws.replace_text(ws_id, "alice", expected_version=0, path="app.py", old="x = 1", new="x = 2")

    plans = PlanStore(tmp_path / "plans")
    plan = plan_publication(
        gh, "acme/pub", ws_id, 1, "fix: update x",
        workspaces=ws, plans=plans, jobs=None, owner="alice",
        max_files=20, max_changed_lines=2000, max_patch_bytes=200_000,
        target_branch="fix", create_draft_pr=True, pr_title="Fix x",
    )
    gh.expected_tree = plan["tree"]

    # Tampered approval_token must be rejected even when confirmation text matches
    with pytest.raises(SecurityError, match="approval_token"):
        apply_publication(
            gh, "acme/pub", plan["plan_id"], plan["confirmation"], True,
            workspaces=ws, plans=plans, jobs=None, owner="alice",
            approval_token="0" * 64,
        )

    # Simulate process crash mid-flight: branch & commit landed remotely, plan stuck in state="applying" on disk
    gh.create_ref("acme/pub", "refs/heads/fix", head)
    gh.graphql("createCommitOnBranch", {"input": {
        "branch": {"repositoryNameWithOwner": "acme/pub", "branchName": "fix"},
        "expectedHeadOid": head,
        "message": {"headline": "fix: update x"},
    }})
    raw_plan = plans.get(plan["plan_id"], "alice")
    raw_plan["state"] = "applying"
    plans.save(raw_plan)

    # 4 concurrent threads retry apply_publication after restart -> serialized via PlanStore.exclusive,
    # exactly 1 reconciles & creates the draft PR, 3 get idempotent_replay=True, zero duplicates!
    barrier = threading.Barrier(4)
    results: list[dict] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait(timeout=5.0)
        try:
            res = apply_publication(
                gh, "acme/pub", plan["plan_id"], plan["confirmation"], True,
                workspaces=ws, plans=plans, jobs=None, owner="alice",
                approval_token=plan["approval_token"],
            )
            with lock:
                results.append(res)
        except Exception as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10.0)
        assert not t.is_alive()

    assert errors == []
    assert len(results) == 4
    assert all(r["state"] == "applied" for r in results)
    assert sum(1 for r in results if r.get("idempotent_replay") is True) == 3
    assert len(gh.created_branches) == 1
    assert len(gh.created_commits) == 1
    assert len(gh.created_prs) == 1
