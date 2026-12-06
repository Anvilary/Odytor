"""Migration from OdyTor/Git Plus to RemoteGear and snapshot-based rollback verification (Section 9)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from remotegear.artifacts import ArtifactLimits, ArtifactStore
from remotegear.campaign import CampaignStore
from remotegear.config import Settings, WorkspaceSettings
from remotegear.envvars import EnvConflictError, default_state_dir, lookup
from remotegear.jobs import DRAIN_MARKER, RunStore, execution_drain
from remotegear.publish import PlanStore
from remotegear.workspace import WorkspaceService


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    return subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True, check=True).stdout.strip()


def _create_legacy_odytor_workspace(ws_root: Path, ws_id: str, owner: str) -> tuple[str, str]:
    """Create a realistic OdyTor b4102b68 workspace directory (refs/odytor/*, no label/purpose/protected)."""
    ws_dir = ws_root / ws_id
    repo_dir = ws_dir / "repo"
    repo_dir.mkdir(parents=True)
    _git(repo_dir, "init")
    # Build a tree object directly in the bare repo
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=str(repo_dir), input=b"hello from odytor\n", capture_output=True, check=True,
    ).stdout.decode().strip()
    _git(repo_dir, "update-index", "--add", "--cacheinfo", f"100644,{blob},README.md")
    tree = _git(repo_dir, "write-tree")
    _git(repo_dir, "update-ref", "refs/odytor/source", tree)
    _git(repo_dir, "update-ref", "refs/odytor/current", tree)
    now = time.time()
    state = {
        "schema": 1,
        "workspace_id": ws_id,
        "owner": owner,
        "repo": "Anvilary/Odytor",
        "pr": 42,
        "source": {"kind": "pr_head", "head_repo": "Anvilary/Odytor", "head_ref": "feat/old", "head_sha": "a" * 40},
        "source_tree": tree,
        "tree": tree,
        "version": 0,
        "checkpoints": {},
        "history": [],
        "runs": ["test-" + "1" * 32],
        "artifacts": [],
        "scope": {"operations": ["read", "search", "edit", "diff", "execute", "artifacts", "manage", "publish"], "policy_version": 1},
        "limits": {"max_runs": 40, "max_workspace_bytes": 536870912, "max_changed_files": 300},
        "created_at": now - 60,
        "updated_at": now - 60,
        "expires_at": now + 3600,
        "bytes": 4096,
    }
    (ws_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    return tree, blob


def test_forward_migration_preserves_all_legacy_odytor_state(tmp_path: Path) -> None:
    """RemoteGear reads, edits, and preserves workspaces, runs, campaigns, artifacts, plans, and drain state from OdyTor."""
    state_root = tmp_path / "state"
    odytor_ws = state_root / "odytor" / "workspaces"
    odytor_runs = state_root / "odytor" / "tests"
    odytor_artifacts = state_root / "odytor" / "artifacts"
    odytor_campaigns = state_root / "odytor" / "campaigns"
    odytor_plans = state_root / "odytor" / "plans"
    # Also create an older git-plus directory to test multi-legacy precedence (odytor beats git-plus)
    (state_root / "git-plus" / "workspaces").mkdir(parents=True)
    (state_root / "git-plus" / "tests").mkdir(parents=True)

    ws_id = "ws-" + "a" * 32
    tree, _ = _create_legacy_odytor_workspace(odytor_ws, ws_id, "alice")

    # Legacy OdyTor run record (no idempotency_key)
    (odytor_runs / "results").mkdir(parents=True, exist_ok=True)
    run_store = RunStore(odytor_runs / "results")
    run_id = "test-" + "1" * 32
    now = time.time()
    run_store.save({
        "schema": 1, "kind": "pr", "run_id": run_id, "owner": "alice", "repo": "Anvilary/Odytor",
        "status": "passed", "profile": "python-pytest", "profile_version": "1",
        "timestamps": {"created_at": now - 10, "started_at": now - 9, "finished_at": now - 5},
        "expires_at": now + 3600,
    })

    # Legacy OdyTor drain marker file (same DRAIN_MARKER constant in b4102b68 and 0.1.0)
    odytor_runs.mkdir(parents=True, exist_ok=True)
    (odytor_runs / DRAIN_MARKER).touch(mode=0o600)

    # Legacy OdyTor campaign record (raw JSON on disk as written by OdyTor)
    odytor_campaigns.mkdir(parents=True, exist_ok=True)
    camp_store = CampaignStore(odytor_campaigns)
    camp_id = "cmp-" + "2" * 32
    (odytor_campaigns / f"{camp_id}.json").write_text(json.dumps({
        "campaign_id": camp_id, "owner": "alice", "repo": "Anvilary/Odytor", "number": 42,
        "requested_head": "a" * 40, "requested_base": None, "mode": "pr_head",
        "status": "passed", "green": True, "created_at": now - 30, "updated_at": now - 10,
        "finished_at": now - 10, "steps": [], "results": {}, "artifacts": [],
    }), encoding="utf-8")

    # Legacy OdyTor artifact
    art_store = ArtifactStore(odytor_artifacts, ArtifactLimits())
    art = art_store.put(owner="alice", repo="Anvilary/Odytor", kind="log", name="old.log", data=b"legacy log\n", context={"run_id": run_id})

    # Legacy OdyTor PR-head publication plan (no 'steps' field)
    plan_store = PlanStore(odytor_plans)
    plan_id = "pp-" + "3" * 32
    plan_store.save({
        "schema": 1, "plan_id": plan_id, "owner": "alice", "repo": "Anvilary/Odytor", "state": "pending",
        "workspace_id": ws_id, "workspace_version": 0, "tree": tree, "base_tree": tree,
        "patch_sha256": hashlib.sha256(b"").hexdigest(), "patch_bytes": 0, "files": [],
        "commit_message": "old commit",
        "target": {"number": 42, "head_repo": "Anvilary/Odytor", "head_ref": "feat/old", "head_sha": "a" * 40, "is_fork": False},
        "validation": {"runs_on_this_tree": [], "runs_on_other_trees": 0, "any_green_on_this_tree": False, "all_finished_runs_green": False, "runs_not_green": 0},
        "limitations": [], "created_at": now - 10, "expires_at": now + 3600, "confirmation": "publish legacy",
    })

    # Multi-legacy state dir selection picks odytor over git-plus, and remotegear over both once created
    assert default_state_dir(str(state_root), "remotegear", ("odytor", "git-plus"), "workspaces") == str(odytor_ws)
    assert default_state_dir(str(state_root), "remotegear", ("odytor", "git-plus"), "tests") == str(odytor_runs)

    # RemoteGear WorkspaceService reads and edits legacy OdyTor workspace seamlessly
    ws_svc = WorkspaceService(WorkspaceSettings(data_dir=str(odytor_ws), min_free_bytes=1024 * 1024))
    rd = ws_svc.read(ws_id, "alice", path="README.md")
    assert rd["lossless"] is True
    assert rd["lines"][0]["text"] == "hello from odytor"
    edited = ws_svc.replace_text(ws_id, "alice", expected_version=0, path="README.md", old="odytor", new="remotegear")
    assert edited["version"] == 1

    # RemoteGear reads legacy run, drain state, campaign, artifact, and publication plan
    assert run_store.load(run_id)["status"] == "passed"
    assert execution_drain(odytor_runs, "status")["draining"] is True
    assert camp_store.load(camp_id, "alice").status == "passed"
    assert art_store.content(art["artifact_id"], "alice", mode="text")["text"] == "legacy log\n"
    assert plan_store.get(plan_id, "alice")["state"] == "pending"

    # Once remotegear/workspaces exists, it takes precedence over legacy dirs
    rg_ws = state_root / "remotegear" / "workspaces"
    rg_ws.mkdir(parents=True)
    assert default_state_dir(str(state_root), "remotegear", ("odytor", "git-plus"), "workspaces") == str(rg_ws)


def test_three_tier_env_matrix_and_auth_compat() -> None:
    """Exercise REMOTEGEAR_*, ODYTOR_*, and GIT_PLUS_* precedence, equality, conflicts, and auth config."""
    # Single tier resolution
    assert lookup("ALLOWED_REPOSITORIES", {"REMOTEGEAR_ALLOWED_REPOSITORIES": "a/b"}) == "a/b"
    assert lookup("ALLOWED_REPOSITORIES", {"ODYTOR_ALLOWED_REPOSITORIES": "a/b"}) == "a/b"
    assert lookup("ALLOWED_REPOSITORIES", {"GIT_PLUS_ALLOWED_REPOSITORIES": "a/b"}) == "a/b"

    # Identical values across all 3 tiers accepted cleanly
    same_env = {
        "REMOTEGEAR_AUTH_TOKEN": "tok-123",
        "ODYTOR_AUTH_TOKEN": "tok-123",
        "GIT_PLUS_AUTH_TOKEN": "tok-123",
    }
    assert lookup("AUTH_TOKEN", same_env) == "tok-123"

    # Any pair disagreeing fails closed with EnvConflictError
    for bad_env in (
        {"REMOTEGEAR_AUTH_TOKEN": "a", "ODYTOR_AUTH_TOKEN": "b"},
        {"REMOTEGEAR_AUTH_TOKEN": "a", "GIT_PLUS_AUTH_TOKEN": "b"},
        {"ODYTOR_AUTH_TOKEN": "a", "GIT_PLUS_AUTH_TOKEN": "b"},
    ):
        with pytest.raises(EnvConflictError):
            lookup("AUTH_TOKEN", bad_env)


def test_rollback_incompatibility_and_snapshot_restoration(tmp_path: Path) -> None:
    """Prove unchanged RemoteGear-mutated volumes are NOT safely readable by OdyTor b4102b68, and snapshot rollback succeeds."""
    live = tmp_path / "live_state"
    snapshot = tmp_path / "pre_upgrade_snapshot"

    # 1. Establish pre-upgrade OdyTor b4102b68 state
    ws_id = "ws-" + "c" * 32
    _create_legacy_odytor_workspace(live / "workspaces", ws_id, "alice")
    (live / "tests" / "results").mkdir(parents=True, exist_ok=True)
    run_store = RunStore(live / "tests" / "results")
    run_store.save({"schema": 1, "run_id": "test-" + "1" * 32, "owner": "alice", "repo": "a/b", "status": "passed"})
    plan_store = PlanStore(live / "plans")
    plan_store.save({
        "schema": 1, "plan_id": "pp-" + "1" * 32, "owner": "alice", "repo": "a/b", "state": "pending",
        "target": {"number": 1, "head_sha": "a" * 40}, "created_at": time.time(), "expires_at": time.time() + 3600,
    })

    # 2. Take mandatory pre-upgrade snapshot during drain
    shutil.copytree(live, snapshot)

    # 3. Simulate RemoteGear 0.1.0 mutations that introduce non-backward-compatible state
    run_store.save({
        "schema": 1, "run_id": "test-" + "9" * 32, "owner": "alice", "repo": "a/b",
        "status": "completed",  # new sandbox-exec terminal state absent from OdyTor b4102b68 TERMINAL
        "profile": "sandbox-exec",
    })
    plan_store.save({
        "schema": 1, "plan_id": "pp-" + "9" * 32, "owner": "alice", "repo": "a/b", "state": "pending",
        "target": {"kind": "new_branch", "target_branch": "feat/new", "source_branch": "main", "source_sha": "a" * 40},
        "created_at": time.time(), "expires_at": time.time() + 3600,
    })

    # Prove concrete incompatibility against OdyTor b4102b68 invariants
    odytor_b4102b68_terminal = frozenset({"passed", "failed", "no_tests_collected", "no_tests_executed", "setup_error", "timeout", "canceled"})
    rg_run = run_store.load("test-" + "9" * 32)
    assert rg_run["status"] not in odytor_b4102b68_terminal  # OdyTor _reconcile() would overwrite this as setup_error!
    rg_plan = plan_store.get("pp-" + "9" * 32, "alice")
    assert "number" not in rg_plan["target"]  # OdyTor apply_publication expects target["number"]!

    # 4. Snapshot-based rollback restores 100% OdyTor-compatible state
    rollback_target = tmp_path / "rolled_back"
    shutil.copytree(snapshot, rollback_target)
    restored_runs = RunStore(rollback_target / "tests" / "results")
    assert restored_runs.load("test-" + "1" * 32)["status"] in odytor_b4102b68_terminal
    assert restored_runs.load("test-" + "9" * 32) is None
    restored_plans = PlanStore(rollback_target / "plans")
    assert "number" in restored_plans.get("pp-" + "1" * 32, "alice")["target"]
    assert not (rollback_target / "plans" / ("pp-" + "9" * 32 + ".json")).exists()
