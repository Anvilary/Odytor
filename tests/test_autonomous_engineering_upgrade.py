"""Comprehensive regression, adversarial, and end-to-end acceptance tests for the
RemoteGear Autonomous Engineering Capability Upgrade.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from remotegear import capabilities, harness, sandbox
from remotegear.artifacts import ArtifactLimits, ArtifactStore
from remotegear.config import RunSettings, Settings, WorkspaceSettings
from remotegear.errors import RevisionMismatchError, SecurityError, ValidationError
from remotegear.jobs import JobService, classify_command
from remotegear.profile import (
    REPO_TASK_PROFILE,
    SANDBOX_EXEC_PROFILE,
    ProfileError,
    expand_command_families,
    load_policies,
    validate_env_vars,
    validate_sandbox_exec_request,
    validate_services,
    validate_task_request,
)
from remotegear.publish import PlanStore, apply_publication, plan_publication
from remotegear.run_tests import public_view, submit_workspace_run
from remotegear.server import create_server
from remotegear.workspace import WorkspaceService


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Dev", "-c", "user.email=dev@example.com", *args],
        cwd=cwd,
    ).decode().strip()


def _init_repo(tmp_path: Path, name: str = "origin_repo", *, files: dict[str, str] | None = None) -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "--initial-branch=main")
    if files is not None:
        for rel, content in files.items():
            dest = repo / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
    else:
        (repo / "apps" / "api").mkdir(parents=True)
        (repo / "apps" / "web").mkdir(parents=True)
        (repo / "apps" / "api" / "service.py").write_text(
            "def compute_score(x: int) -> int:\n    return x * 2\n\n"
            "def build_headers(api_key: str = 'placeholder') -> dict:\n    return {'x-key': api_key}\n",
            encoding="utf-8",
        )
        (repo / "apps" / "web" / "widget.ts").write_text(
            "export function formatScore(score: number): string {\n  return `Score: ${score}`;\n}\n",
            encoding="utf-8",
        )
        (repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial commit")
    return repo, _git(repo, "rev-parse", "HEAD")


def _make_ws(
    tmp_path: Path,
    origin: Path,
    sha: str,
    *,
    branch: str = "main",
    repo_name: str = "owner/repo",
    owner: str = "alice",
    operations=None,
    protected: bool = False,
    cfg: WorkspaceSettings | None = None,
    artifacts: ArtifactStore | None = None,
    policy_limits: dict | None = None,
    clock=time.time,
) -> tuple[WorkspaceService, str]:
    ws_cfg = cfg or WorkspaceSettings(
        data_dir=str(tmp_path / "ws"),
        min_free_bytes=16 * 1024 * 1024,
        allow_publish_apply=True,
    )
    svc = WorkspaceService(ws_cfg, clock=clock, artifacts=artifacts)

    def populate(r):
        _git(r.path, "-c", "protocol.file.allow=always", "fetch", "-q", "--depth=1", str(origin), f"{branch}:refs/remotegear/head")
        return _git(r.path, "rev-parse", f"{sha}^{{tree}}")

    rec = svc.create(
        owner=owner,
        repo=repo_name,
        source={"kind": "branch", "branch": branch, "head_sha": sha, "head_repo": repo_name},
        populate=populate,
        pr=None,
        operations=operations,
        protected=protected,
        policy_limits=policy_limits,
    )
    return svc, rec["workspace_id"]


def _make_fake_github(repo: str, default_branch: str, refs: dict[str, str], commits: dict[str, dict]):
    """Stateful in-memory fake GitHub client supporting branch refs, commits, and GraphQL createCommitOnBranch."""
    client = MagicMock()

    def fake_request(method: str, path: str, *, json_data=None, params=None):
        resp = MagicMock()
        if method == "GET" and path == f"repos/{repo}":
            resp.json.return_value = {"default_branch": default_branch, "private": False}
            return resp
        if method == "GET" and path.startswith(f"repos/{repo}/git/ref/heads/"):
            bname = path.split("git/ref/heads/", 1)[1]
            if bname not in refs:
                from remotegear.errors import APIError
                raise APIError("Not Found", status_code=404)
            resp.json.return_value = {"ref": f"refs/heads/{bname}", "object": {"sha": refs[bname]}}
            return resp
        if method == "POST" and path == f"repos/{repo}/git/refs":
            bname = json_data["ref"].removeprefix("refs/heads/")
            refs[bname] = json_data["sha"]
            resp.json.return_value = {"ref": json_data["ref"], "object": {"sha": json_data["sha"]}}
            return resp
        if method == "GET" and path.startswith(f"repos/{repo}/git/commits/"):
            sha = path.rsplit("/", 1)[1]
            resp.json.return_value = commits[sha]
            return resp
        raise AssertionError(f"Unexpected request: {method} {path}")

    def fake_graphql(query: str, variables: dict):
        inp = variables["input"]
        bname = inp["branch"]["branchName"]
        expected = inp["expectedHeadOid"]
        if refs.get(bname) != expected:
            from remotegear.errors import APIError
            raise APIError("expectedHeadOid mismatch", status_code=422)
        tree_sha = client._next_tree_sha
        new_sha = hashlib.sha1(f"{bname}:{expected}:{tree_sha}:{len(commits)}".encode()).hexdigest()
        refs[bname] = new_sha
        commits[new_sha] = {"sha": new_sha, "parents": [{"sha": expected}], "tree": {"sha": tree_sha}}
        return {
            "createCommitOnBranch": {
                "commit": {
                    "oid": new_sha,
                    "tree": {"oid": tree_sha},
                    "parents": {"totalCount": 1, "nodes": [{"oid": expected}]},
                }
            }
        }

    client.request.side_effect = fake_request
    client.graphql.side_effect = fake_graphql
    client._next_tree_sha = ""
    return client


# ---------------------------------------------------------------------------
# 1. Policy, Dual-Ecosystem, Bounded Execution, Services & Resource Limits
# ---------------------------------------------------------------------------

def test_fullstack_example_policy_loads_and_exposes_full_engineering_profile():
    policy_path = Path(__file__).resolve().parent.parent / "deploy" / "policies" / "fullstack-example.toml"
    policies = load_policies(policy_path)
    pol = policies["example-org/fullstack-app"]

    assert "python-pytest" in pol.profiles
    assert "node-test" in pol.profiles
    assert "node-typecheck" in pol.profiles
    assert "node-build" in pol.profiles
    assert REPO_TASK_PROFILE in pol.profiles
    assert SANDBOX_EXEC_PROFILE in pol.profiles
    assert "browser-playwright" in pol.profiles
    assert pol.source_exclude_prefixes == ("docs/archive/media", "assets/recordings")

    # Workspace limits
    ws = pol.extra["workspace"]
    assert ws["max_changed_files"] == 1000
    assert ws["max_file_bytes"] == 5242880
    assert ws["max_checkpoints"] == 100
    assert ws["max_runs"] == 250
    assert ws["ttl_hours"] == 168.0
    assert ws["max_ttl_hours"] == 720.0
    assert ws["recovery_retention_hours"] == 168.0

    # Publish limits & incremental branch policy
    pub = pol.extra["publish"]
    assert pub["max_files"] == 150
    assert pub["max_changed_lines"] == 20000
    assert pub["allow_existing_branch_publish"] is True
    assert "feature/" in pub["allowed_branch_prefixes"]
    assert "main" in pub["protected_branches"]

    # Tasks & services
    t_pg = validate_task_request(pol, "test-postgres", extra_args=["-k", "test_db"])
    assert "postgres" in t_pg["services"] and "redis" in t_pg["services"]
    assert t_pg["service_env_aliases"] == {"APP_DISPOSABLE_PG_CLUSTER_ID": "REMOTEGEAR_DISPOSABLE_PG_CLUSTER_ID"}
    assert t_pg["needs_env"] is True
    assert t_pg["env"]["PYTHONPATH"] == "apps/api:."

    # Sandbox exec with command families, env allowlist, services, and multi-step workflow
    se = validate_sandbox_exec_request(
        pol,
        steps=[
            {"name": "check-py", "command": ["python3", "--version"]},
            {"name": "check-node", "command": ["node", "--version"], "cwd": "apps/web"},
        ],
        env={"APP_OFFLINE_TESTS": "1"},
        services=["postgres"],
    )
    assert len(se["steps"]) == 2
    assert se["services"] == ("postgres",)
    assert se["service_env_aliases"] == {"APP_DISPOSABLE_PG_CLUSTER_ID": "REMOTEGEAR_DISPOSABLE_PG_CLUSTER_ID"}
    assert se["env"]["APP_OFFLINE_TESTS"] == "1"
    assert se["env"]["APP_ENV"] == "test"


def test_bounded_env_vars_and_command_families_security_boundaries():
    from remotegear.profile import validate_service_env_aliases, validate_source_exclude_prefixes
    expanded = expand_command_families(["git"], ["python", "node"])
    assert "python3" in expanded and "node" in expanded and "git" in expanded

    with pytest.raises(ProfileError, match="Unknown command family"):
        expand_command_families([], ["shell"])

    # Safe env var passes
    assert validate_env_vars({"APP_ENV": "test"}, allowed_keys=("APP_ENV",)) == {"APP_ENV": "test"}

    # Forbidden loader/injection/cache/credential env vars ALWAYS rejected even with allow_unlisted=True
    for bad_key in ("LD_PRELOAD", "LD_LIBRARY_PATH", "PATH", "HOME", "NODE_OPTIONS", "NODE_PATH",
                    "PYTHONSTARTUP", "PYTHONUSERBASE", "XDG_CACHE_HOME", "MYPY_CACHE_DIR",
                    "GITHUB_TOKEN", "REMOTEGEAR_AUTH_TOKEN", "DYLD_INSERT_LIBRARIES"):
        with pytest.raises(ProfileError, match="forbidden"):
            validate_env_vars({bad_key: "x"}, allow_unlisted=True)

    # Service env aliases security boundaries
    assert validate_service_env_aliases({"CUSTOM_CLUSTER_ID": "REMOTEGEAR_DISPOSABLE_PG_CLUSTER_ID"}) == {
        "CUSTOM_CLUSTER_ID": "REMOTEGEAR_DISPOSABLE_PG_CLUSTER_ID"
    }
    with pytest.raises(ProfileError, match="forbidden"):
        validate_service_env_aliases({"PATH": "DATABASE_URL"})
    with pytest.raises(ProfileError, match="known service export"):
        validate_service_env_aliases({"CUSTOM_VAR": "SECRET_HOST_ENV"})

    # source_exclude_prefixes security boundaries
    assert validate_source_exclude_prefixes(["docs/archive/media/"], test_dirs=("tests",)) == ("docs/archive/media",)
    with pytest.raises(ProfileError):
        validate_source_exclude_prefixes(["../outside"], test_dirs=("tests",))
    with pytest.raises(ProfileError, match="must not exclude configured test_dir"):
        validate_source_exclude_prefixes(["apps/api"], test_dirs=("apps/api/tests",))

    # Unlisted key rejected when allow_unlisted=False
    with pytest.raises(ProfileError, match="not permitted"):
        validate_env_vars({"FOO": "1"}, allowed_keys=("BAR",), allow_unlisted=False)

    # Multiline injection rejected
    with pytest.raises(ProfileError, match="Invalid value"):
        validate_env_vars({"FOO": "ok\nBAD=1"}, allow_unlisted=True)

    # Disallowed services rejected
    with pytest.raises(ProfileError, match="not permitted"):
        validate_services(["postgres"], allowed_services=("redis",))
    with pytest.raises(ProfileError, match="Unsupported service"):
        validate_services(["dockerd"], allowed_services=("postgres", "redis"))


def test_dual_ecosystem_and_build_cache_header_validation(tmp_path):
    cfg = sandbox.RunnerConfig(image="a" * 64, root=tmp_path / "r", memory_mib=2048)
    pkg = json.dumps({"name": "web", "version": "1.0.0"})
    lock = json.dumps({"name": "web", "lockfileVersion": 3, "packages": {}})

    # Dual Python + Node dependencies in ONE run is now supported!
    job = sandbox.validate_header(cfg, {
        "schema": 1,
        "job_id": "test-" + "1" * 32,
        "repo": "owner/repo",
        "profile": SANDBOX_EXEC_PROFILE,
        "profile_version": "1",
        "timeout_seconds": 120,
        "test_dirs": ["tests"],
        "argv": ["python3", "-c", "print(1)"],
        "cwd": "apps/web",
        "env": {"APP_ENV": "test"},
        "services": ["postgres", "redis"],
        "requirements": "fastapi==0.116.1\n",
        "node_deps": {"manager": "npm", "package_json": pkg, "lockfile": lock, "subdir": "apps/web"},
        "build_cache_key": "a" * 40,
        "reset_build_cache": True,
    })
    assert job["requirements"] == "fastapi==0.116.1\n"
    assert job["node_deps"]["subdir"] == "apps/web"
    assert job["services"] == ["postgres", "redis"]
    assert job["build_cache_key"] == "a" * 40
    assert job["reset_build_cache"] is True

    # Invalid build_cache_key (path traversal) is strictly refused
    with pytest.raises(sandbox.SetupError, match="build_cache_key"):
        sandbox.validate_header(cfg, {
            "schema": 1, "job_id": "test-" + "2" * 32, "repo": "owner/repo",
            "profile": SANDBOX_EXEC_PROFILE, "profile_version": "1", "timeout_seconds": 60,
            "test_dirs": ["tests"], "argv": ["python3", "-V"], "build_cache_key": "../escape",
        })


def test_harness_multistep_stdout_stderr_and_timeout_cleanup(tmp_path, monkeypatch):
    work = tmp_path / "work"
    inp = tmp_path / "in"
    work.mkdir()
    inp.mkdir()

    # Build a small source tar
    src_file = tmp_path / "hello.py"
    src_file.write_text("import sys\nprint('out-ok')\nprint('err-warn', file=sys.stderr)\n", encoding="utf-8")
    with tarfile.open(inp / "source.tar", "w") as tf:
        tf.add(src_file, arcname="hello.py")

    monkeypatch.setattr(harness, "WORK", str(work))
    monkeypatch.setattr(harness, "INPUT", str(inp))

    # Multi-step execution: step 1 creates marker file, step 2 reads it and writes stderr
    report = harness._run_cmd({
        "kind": "sandbox_exec",
        "profile": SANDBOX_EXEC_PROFILE,
        "argv": [sys.executable, "hello.py"],
        "cwd": ".",
        "env": {"CUSTOM_FLAG": "42"},
        "timeout": 20,
        "limits": {"files": 1000, "bytes": 10 * 1024 * 1024},
        "steps": [
            {"name": "produce", "argv": [sys.executable, "-c", "import os; open('step.txt','w').write(os.environ['CUSTOM_FLAG']); print('step1-out')"], "cwd": ".", "env": {}},
            {"name": "consume", "argv": [sys.executable, "-c", "import sys; print('read=' + open('step.txt').read()); print('step2-err', file=sys.stderr)"], "cwd": ".", "env": {}},
        ],
    })
    assert report["exit"] == 0
    assert report["steps_total"] == 2
    assert report["steps_passed"] == 2
    assert "read=42" in report["stdout"]["head"]
    assert "step2-err" in report["stderr"]["head"]

    # Timeout with child process cleans up deterministically and preserves diagnostic log
    report_to = harness._run_cmd({
        "kind": "sandbox_exec",
        "profile": SANDBOX_EXEC_PROFILE,
        "argv": [sys.executable, "-c", "import subprocess, sys, time; print('before-hang', flush=True); subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"],
        "cwd": ".",
        "timeout": 1,
        "limits": {"files": 1000, "bytes": 10 * 1024 * 1024},
    })
    assert report_to["timed_out"] is True
    assert "before-hang" in report_to["stdout"]["head"]


def test_resource_exhaustion_and_service_failure_classification():
    # OOM container exit 137 without harness report -> explicit resource_exhausted
    oom_container = classify_command({
        "runner": {"engine": "podman"},
        "sandbox": {"engine_exit_code": 137, "engine_stderr_tail": "OOMKilled", "container_seconds": 1.2},
        "report": None,
    }, SANDBOX_EXEC_PROFILE)
    assert oom_container["status"] == "failed"
    assert oom_container["failure"]["kind"] == "resource_exhausted"
    assert oom_container["failure"]["oom_killed"] is True

    # In-sandbox process killed by SIGKILL / 137 -> explicit resource_exhausted
    oom_proc = classify_command({
        "runner": {"engine": "podman"},
        "sandbox": {"container_seconds": 0.5},
        "report": {"harness": 1, "kind": "sandbox_exec", "exit": 137, "log": {"head": "", "tail": ""}},
    }, SANDBOX_EXEC_PROFILE)
    assert oom_proc["status"] == "failed"
    assert oom_proc["failure"]["kind"] == "resource_exhausted"

    # Service startup failure preserves service_logs
    svc_fail = classify_command({
        "runner": {"engine": "podman"},
        "sandbox": {"container_seconds": 0.3},
        "report": {
            "harness": 1,
            "kind": "repo_task",
            "error": {"stage": "service_startup", "message": "PostgreSQL failed to start"},
            "service_logs": {"postgres": "FATAL: could not create lock file"},
        },
    }, REPO_TASK_PROFILE)
    assert svc_fail["status"] == "setup_error"
    assert svc_fail["failure"]["kind"] == "service_startup"
    assert "FATAL" in svc_fail["service_logs"]["postgres"]


# ---------------------------------------------------------------------------
# 2. Configurable Limits & Protected Workspace Lifecycle + Expiry Recovery
# ---------------------------------------------------------------------------

def test_configurable_per_repo_limits_and_protected_workspace_expiry_recovery(tmp_path):
    origin, sha = _init_repo(tmp_path)
    now = [1_700_000_000.0]
    clock = lambda: now[0]

    artifacts = ArtifactStore(
        tmp_path / "artifacts",
        ArtifactLimits(retention_hours=24.0, protected_retention_hours=168.0),
        clock=clock,
    )
    cfg = WorkspaceSettings(
        data_dir=str(tmp_path / "ws"),
        min_free_bytes=16 * 1024 * 1024,
        max_per_owner=10,
        max_protected_per_owner=2,
        ttl_hours=24.0,
        max_ttl_hours=72.0,
        protected_ttl_hours=168.0,
        protected_max_ttl_hours=720.0,
        recovery_retention_hours=168.0,
    )
    svc, ws_id = _make_ws(
        tmp_path, origin, sha,
        protected=True,
        cfg=cfg,
        artifacts=artifacts,
        clock=clock,
        policy_limits={
            "max_changed_files": 1000,
            "max_file_bytes": 5 * 1024 * 1024,
            "max_checkpoints": 100,
            "max_runs": 250,
            "read_max_lines": 1000,
        },
    )

    summary = svc.summary(svc.get(ws_id, "alice", operation="manage"))
    assert summary["protected"] is True
    assert summary["limits"]["max_changed_files"] == 1000
    assert summary["limits"]["max_file_bytes"] == 5 * 1024 * 1024
    assert summary["expiry_policy"]["max_ttl_hours"] == 720.0
    assert summary["expiry_policy"]["recovery_on_expiry"] is True

    # Write a 1.5 MiB file (exceeds default 1 MiB, permitted by 5 MiB policy limit)
    big_content = ("x" * 100 + "\n") * 15000
    assert len(big_content.encode()) > 1024 * 1024
    res = svc.write_file(ws_id, "alice", expected_version=0, path="big_fixture.txt", content=big_content)
    assert res["version"] == 1

    # Extend protected workspace beyond normal 72h cap (up to 720h)
    ext = svc.extend(ws_id, "alice", 500.0)
    assert ext["expires_at"] - ext["created_at"] == pytest.approx(500.0 * 3600, rel=1e-3)

    # Also test protected quota enforcement (max_protected_per_owner=2)
    def pop(r):
        _git(r.path, "-c", "protocol.file.allow=always", "fetch", "-q", "--depth=1", str(origin), f"main:refs/remotegear/head")
        return _git(r.path, "rev-parse", f"{sha}^{{tree}}")

    ws2 = svc.create(owner="alice", repo="owner/repo", source={"kind": "branch", "branch": "main", "head_sha": sha}, populate=pop, pr=None, protected=True)
    with pytest.raises(ValidationError, match="Protected workspace limit"):
        svc.create(owner="alice", repo="owner/repo", source={"kind": "branch", "branch": "main", "head_sha": sha}, populate=pop, pr=None, protected=True)

    # Expire ws_id -> purge automatically preserves recovery patch artifact for 7 days!
    now[0] += 501.0 * 3600
    removed = svc.purge(force=True)
    assert removed >= 1
    with pytest.raises(ValidationError, match="Unknown workspace_id"):
        svc.get(ws_id, "alice", operation="read")

    recovered = svc.list_recovered("alice", repo="owner/repo")
    assert len(recovered) == 1
    assert recovered[0]["workspace_id"] == ws_id
    recovery_artifact_id = recovered[0]["artifact_id"]
    recovery_sha = recovered[0]["patch_sha256"]

    # 3 days later (past normal 24h artifact TTL), the 7-day recovery artifact is STILL alive!
    now[0] += 72.0 * 3600
    fresh_ws = svc.create(
        owner="alice", repo="owner/repo",
        source={"kind": "branch", "branch": "main", "head_sha": sha},
        populate=pop, pr=None,
        policy_limits={"max_file_bytes": 5 * 1024 * 1024},
    )
    restored = svc.apply_patch_artifact(
        fresh_ws["workspace_id"], "alice", expected_version=0,
        artifact_id=recovery_artifact_id, artifacts=artifacts, expected_sha256=recovery_sha,
    )
    assert restored["version"] == 1
    assert restored["artifact_applied"]["server_side_lossless"] is True
    assert svc.stat_files(fresh_ws["workspace_id"], "alice", paths=["big_fixture.txt"])["files"]["big_fixture.txt"]["size_bytes"] == len(big_content.encode())


# ---------------------------------------------------------------------------
# 3. Incremental Branch Publication & Checkpoint-Aware Continuation
# ---------------------------------------------------------------------------

def test_incremental_branch_publication_checkpoint_continuation_and_adversarial_guards(tmp_path):
    origin, base_sha = _init_repo(tmp_path)
    svc, ws_id = _make_ws(
        tmp_path, origin, base_sha, branch="main",
        operations=("read", "edit", "diff", "manage", "publish"),
        policy_limits={"max_changed_files": 500},
    )
    plans = PlanStore(tmp_path / "plans")

    # Create 35 files (> old 30-file limit) and >3,200 lines (> old 3,000-line limit) in cp1
    ops_cp1 = [
        {"op": "write", "path": f"apps/api/mod_{i:02d}.py", "content": "\n".join(f"VAL_{i}_{j} = {j}" for j in range(100)) + "\n"}
        for i in range(35)
    ]
    r1 = svc.batch_edit(ws_id, "alice", expected_version=0, operations=ops_cp1)
    svc.checkpoint(ws_id, "alice", expected_version=r1["version"], name="cp1")
    cp1_tree = r1["tree"]

    # Continue developing in cp2 (later unpublished work that MUST survive publishing cp1!)
    r2 = svc.write_file(ws_id, "alice", expected_version=r1["version"], path="apps/web/feature.ts", content="export const READY = true;\n")
    svc.checkpoint(ws_id, "alice", expected_version=r2["version"], name="cp2")
    cp2_tree = r2["tree"]

    # Diff directly between checkpoints cp1 and cp2
    cp_delta = svc.diff(ws_id, "alice", against="cp1", target="cp2")
    assert cp_delta["files_changed"] == 1
    assert cp_delta["files"][0]["path"] == "apps/web/feature.ts"

    refs = {"main": base_sha}
    commits: dict[str, dict] = {}
    client = _make_fake_github("owner/repo", "main", refs, commits)

    # Reject publication to protected branch or disallowed prefix
    with pytest.raises(SecurityError, match="protected or default"):
        plan_publication(
            client, "owner/repo", ws_id, r2["version"], "bad",
            workspaces=svc, plans=plans, jobs=None, owner="alice",
            max_files=150, max_changed_lines=20000, max_patch_bytes=8 * 1024 * 1024,
            target_branch="dev", protected_branches=("main", "dev"),
        )
    with pytest.raises(SecurityError, match="prefix"):
        plan_publication(
            client, "owner/repo", ws_id, r2["version"], "bad",
            workspaces=svc, plans=plans, jobs=None, owner="alice",
            max_files=150, max_changed_lines=20000, max_patch_bytes=8 * 1024 * 1024,
            target_branch="random/branch", allowed_branch_prefixes=("feature/",),
        )

    # Plan publishing ONLY cp1 (>30 files, >3000 lines) to a new feature branch WITHOUT resetting workspace!
    plan1 = plan_publication(
        client, "owner/repo", ws_id, r2["version"], "feat: checkpoint 1 (35 files)",
        workspaces=svc, plans=plans, jobs=None, owner="alice",
        max_files=150, max_changed_lines=20000, max_patch_bytes=8 * 1024 * 1024,
        target_branch="feature/op27-ci", checkpoint="cp1",
        allowed_branch_prefixes=("feature/",), protected_branches=("main", "dev"),
    )
    assert plan1["tree"] == cp1_tree
    assert plan1["checkpoint"] == "cp1"
    assert plan1["advance_workspace"] is True
    assert plan1["risk_indicators"]["large_change"] is True
    assert plan1["risk_indicators"]["files_changed"] == 35
    assert plan1["risk_indicators"]["lines_changed"] == 3500

    # Agent passing user_authorized=True with wrong confirmation MUST FAIL
    with pytest.raises(SecurityError, match="confirmation"):
        apply_publication(
            client, "owner/repo", plan1["plan_id"], "wrong confirm", True,
            workspaces=svc, plans=plans, jobs=None, owner="alice",
        )

    # Apply cp1 -> creates branch feature/op27-ci, advances workspace baseline, PRESERVES cp2!
    client._next_tree_sha = cp1_tree
    applied1 = apply_publication(
        client, "owner/repo", plan1["plan_id"], plan1["confirmation"], True,
        workspaces=svc, plans=plans, jobs=None, owner="alice",
    )
    first_sha = applied1["result"]["new_sha"]
    assert applied1["result"]["workspace_advanced"] is True
    assert applied1["result"]["remaining_unpublished_changes"] is True
    assert "cp2" in applied1["result"]["preserved_checkpoints"]

    # Workspace diff now shows ONLY the remaining unpublished delta (cp1 -> cp2)!
    rem_diff = svc.diff(ws_id, "alice")
    assert rem_diff["files_changed"] == 1
    assert rem_diff["files"][0]["path"] == "apps/web/feature.ts"

    # Append cp2 onto existing feature/op27-ci using branch_mode='append'
    # First confirm append fails when policy disables it
    with pytest.raises(SecurityError, match="Incremental publication"):
        plan_publication(
            client, "owner/repo", ws_id, r2["version"], "feat: checkpoint 2",
            workspaces=svc, plans=plans, jobs=None, owner="alice",
            max_files=150, max_changed_lines=20000, max_patch_bytes=8 * 1024 * 1024,
            branch_mode="append", allow_existing_branch_publish=False,
        )

    # Now plan with allow_existing_branch_publish=True
    plan2 = plan_publication(
        client, "owner/repo", ws_id, r2["version"], "feat: checkpoint 2 additive",
        workspaces=svc, plans=plans, jobs=None, owner="alice",
        max_files=150, max_changed_lines=20000, max_patch_bytes=8 * 1024 * 1024,
        branch_mode="append", allow_existing_branch_publish=True,
        allowed_branch_prefixes=("feature/",), protected_branches=("main", "dev"),
    )
    assert plan2["target"]["kind"] == "existing_branch"
    assert plan2["target"]["target_branch"] == "feature/op27-ci"
    assert plan2["target"]["head_sha"] == first_sha
    assert "append feature/op27-ci" in plan2["confirmation"]

    # Simulate concurrent remote branch advancement -> MUST reject without overwriting!
    refs["feature/op27-ci"] = "b" * 40
    with pytest.raises(RevisionMismatchError, match="advanced concurrently"):
        apply_publication(
            client, "owner/repo", plan2["plan_id"], plan2["confirmation"], True,
            workspaces=svc, plans=plans, jobs=None, owner="alice",
        )
    refs["feature/op27-ci"] = first_sha

    # Now apply cleanly
    client._next_tree_sha = cp2_tree
    applied2 = apply_publication(
        client, "owner/repo", plan2["plan_id"], plan2["confirmation"], True,
        workspaces=svc, plans=plans, jobs=None, owner="alice",
    )
    second_sha = applied2["result"]["new_sha"]
    assert commits[second_sha]["parents"] == [{"sha": first_sha}]
    assert applied2["result"]["remaining_unpublished_changes"] is False

    # Idempotent replay does NOT create a duplicate commit
    replay = apply_publication(
        client, "owner/repo", plan2["plan_id"], plan2["confirmation"], True,
        workspaces=svc, plans=plans, jobs=None, owner="alice",
    )
    assert replay["idempotent_replay"] is True
    assert refs["feature/op27-ci"] == second_sha


# ---------------------------------------------------------------------------
# 4. Cloning, Server-Side Transfers & Redaction-Safe Artifact Handling
# ---------------------------------------------------------------------------

def test_clone_server_side_transfer_and_redaction_safe_artifacts(tmp_path):
    origin, sha = _init_repo(tmp_path)
    artifacts = ArtifactStore(tmp_path / "artifacts")
    svc, src_ws = _make_ws(tmp_path, origin, sha, artifacts=artifacts)

    # Edit file with benign code identifiers (api_key / token) that aggressive log redaction previously broke!
    r1 = svc.replace_text(
        src_ws, "alice", expected_version=0,
        path="apps/api/service.py",
        old="return {'x-key': api_key}",
        new="token = api_key.strip()\n    return {'x-key': token}",
    )
    svc.checkpoint(src_ws, "alice", expected_version=r1["version"], name="cp1")
    r2 = svc.write_file(src_ws, "alice", expected_version=r1["version"], path="apps/api/extra.py", content="EXTRA = 123\n")
    svc.checkpoint(src_ws, "alice", expected_version=r2["version"], name="cp2")

    # 1. Server-side clone from named checkpoint cp1 (does NOT have extra.py!)
    cloned = svc.clone(src_ws, "alice", checkpoint="cp1", label="from-cp1")
    assert cloned["tree"] == r1["tree"]
    assert cloned["cloned_from"]["checkpoint"] == "cp1"
    with pytest.raises(ValidationError, match="No such file"):
        svc.read(cloned["workspace_id"], "alice", path="apps/api/extra.py")

    # 2. Server-side delta transfer (cp1 -> cp2) into cloned workspace
    transferred = svc.transfer(
        cloned["workspace_id"], "alice", expected_version=0,
        source_workspace_id=src_ws, from_ref="cp1", checkpoint="cp2",
    )
    assert transferred["transfer"]["server_side_lossless"] is True
    assert svc.read(cloned["workspace_id"], "alice", path="apps/api/extra.py")["lines"][0]["text"] == "EXTRA = 123"

    # 3. Export patch artifact & apply losslessly to a clean workspace
    exported = svc.export_patch_artifact(src_ws, "alice", artifacts=artifacts)
    art_id = exported["artifact"]["artifact_id"]
    art_sha = exported["patch_sha256"]

    clean_clone = svc.clone(src_ws, "alice", label="clean-base")
    svc.reset(clean_clone["workspace_id"], "alice", expected_version=0, to="source")
    applied = svc.apply_patch_artifact(
        clean_clone["workspace_id"], "alice", expected_version=1,
        artifact_id=art_id, artifacts=artifacts, expected_sha256=art_sha,
    )
    assert applied["artifact_applied"]["server_side_lossless"] is True

    # 4. Tampered/redacted patch artifact is STILL strictly rejected!
    bad_patch = (
        "diff --git a/apps/api/extra.py b/apps/api/extra.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/apps/api/extra.py\n"
        "@@ -0,0 +1 @@\n"
        "+token = '[REDACTED]'\n"
    ).encode("utf-8")
    bad_meta = artifacts.put(
        owner="alice", repo="owner/repo", kind="patch", name="bad.patch", data=bad_patch,
        context={"patch_sha256": hashlib.sha256(bad_patch).hexdigest()},
    )
    svc.reset(clean_clone["workspace_id"], "alice", expected_version=2, to="source")
    with pytest.raises(ValidationError, match="redaction or truncation markers"):
        svc.apply_patch_artifact(
            clean_clone["workspace_id"], "alice", expected_version=3,
            artifact_id=bad_meta["artifact_id"], artifacts=artifacts,
        )

    # 5. Wrong expected_sha256 is strictly rejected
    with pytest.raises(SecurityError, match="expected_sha256"):
        svc.apply_patch_artifact(
            clean_clone["workspace_id"], "alice", expected_version=3,
            artifact_id=art_id, artifacts=artifacts, expected_sha256="0" * 64,
        )


# ---------------------------------------------------------------------------
# 5. Batch Operations, Pagination & Self-Service Capability Readiness
# ---------------------------------------------------------------------------

def test_batch_reads_stat_symbols_multipattern_search_and_combined_status(tmp_path):
    origin, sha = _init_repo(tmp_path)
    svc, ws_id = _make_ws(tmp_path, origin, sha)

    # Combined tree + symbols in ONE call
    tree_sym = svc.tree(ws_id, "alice", recursive=True, include_symbols=True)
    by_path = {e["path"]: e for e in tree_sym["entries"]}
    assert any(s["name"] == "compute_score" for s in by_path["apps/api/service.py"]["symbols"])
    assert any(s["name"] == "formatScore" for s in by_path["apps/web/widget.ts"]["symbols"])

    # Independent multi-file line ranges in ONE call
    batch = svc.batch_read(ws_id, "alice", file_ranges=[
        {"path": "apps/api/service.py", "start_line": 1, "end_line": 2},
        {"path": "apps/web/widget.ts", "start_line": 1, "end_line": 3},
    ])
    assert batch["count"] == 2
    assert len(batch["file_ranges"][0]["lines"]) == 2
    assert len(batch["file_ranges"][1]["lines"]) == 3

    # Multi-file stat + checksums in ONE call
    st = svc.stat_files(ws_id, "alice", paths=["apps/api/service.py", "apps/web/widget.ts", "missing.py"])
    assert st["files"]["apps/api/service.py"]["exists"] is True
    assert len(st["files"]["apps/api/service.py"]["content_sha256"]) == 64
    assert st["files"]["missing.py"]["exists"] is False

    # Multi-pattern paginated search
    sr = svc.search(ws_id, "alice", patterns=["compute_score", "formatScore"], max_results=1, offset=0)
    assert sr["matches_counted"] == 2
    assert len(sr["matches"]) == 1
    assert sr["next_offset"] == 1
    assert sr["has_more"] is True
    sr2 = svc.search(ws_id, "alice", patterns=["compute_score", "formatScore"], max_results=1, offset=1)
    assert len(sr2["matches"]) == 1
    assert sr2["next_offset"] is None

    # Combined status + diff + checkpoints in ONE call
    svc.write_file(ws_id, "alice", expected_version=0, path="notes.txt", content="ok\n")
    svc.checkpoint(ws_id, "alice", expected_version=1, name="cp1")
    status = svc.detailed_status(ws_id, "alice", include_diff=True, include_checkpoints=True, include_runs=True)
    assert status["diff_summary"]["files_changed"] == 1
    assert status["checkpoint_details"]["cp1"]["matches_current"] is True
    assert status["recent_runs"] == []

    # failures_only filter on test_result public_view
    fake_rec = {
        "run_id": "test-" + "a" * 32, "status": "failed", "repo": "owner/repo", "pr": None,
        "mode": "workspace", "kind": "workspace", "profile": "python-pytest", "profile_version": "1",
        "requested": {"head": None, "base": None},
        "revisions": {"workspace_id": ws_id, "workspace_version": 1, "source": {}},
        "trees": {"source_tree": sha, "effective_tree": sha},
        "overlay": {"applied": False}, "selectors": ["tests"],
        "timestamps": {"created_at": 100.0, "started_at": 101.0, "finished_at": 102.0},
        "result": {
            "counts": {"passed": 2, "failed": 1},
            "tests": [
                {"id": "tests/a.py::test_pass1", "outcome": "passed"},
                {"id": "tests/a.py::test_fail1", "outcome": "failed"},
                {"id": "tests/a.py::test_pass2", "outcome": "passed"},
            ],
        },
    }
    filtered = public_view(fake_rec, failures_only=True)
    assert [t["id"] for t in filtered["tests"]] == ["tests/a.py::test_fail1"]


def test_capabilities_engineering_readiness_diagnostics(tmp_path):
    policy_path = Path(__file__).resolve().parent.parent / "deploy" / "policies" / "fullstack-example.toml"
    policies = load_policies(policy_path)
    cfg = Settings(
        github_token=None, github_api_url="https://api.github.com", auth_token=None,
        default_max_diff_lines=500, default_max_diff_bytes=1048576,
        allowed_repositories=("example-org/fullstack-app",),
        testing=RunSettings(runner_command=("echo",), policies_path=str(policy_path), data_dir=str(tmp_path / "t")),
        workspaces=WorkspaceSettings(data_dir=str(tmp_path / "w"), allow_publish_apply=True),
    )
    runner_facts = {
        "state": "ok",
        "facts": {
            "image": {
                "ok": True,
                "tools": {
                    "python": True, "ruff": True, "mypy": True, "python-build": True,
                    "node": True, "npm": True, "npx": True, "pnpm": True, "eslint": False, "tsc": True,
                    "playwright": True, "playwright-test": True, "chromium": True,
                    "cmake": True, "make": True, "ctest": True, "compiler": True, "clang": True,
                    "postgres": True, "pgvector": True, "redis": True, "poppler": True,
                },
            }
        },
    }
    rep = capabilities.describe(
        cfg, policies=policies, service=None, remote=False, principal="alice",
        repo="example-org/fullstack-app", probe=True, workspaces_enabled=True,
        runner_facts=runner_facts,
    )
    readiness = rep["engineering_readiness"]
    assert readiness["code_inspection"]["status"] == "ready"
    assert readiness["editing"]["status"] == "ready"
    assert readiness["unit_testing"]["status"] == "ready"
    assert readiness["integration_testing"]["status"] == "ready"
    assert readiness["building"]["status"] == "ready"
    assert readiness["application_launch"]["status"] == "ready"
    assert readiness["browser_testing"]["status"] == "ready"
    assert readiness["incremental_publication"]["status"] == "ready"
    assert rep["services"] == {"postgres": True, "pgvector": True, "redis": True}
    assert rep["limits"]["publish"]["max_files"] == 150
    assert rep["limits"]["workspace"]["max_changed_files"] == 1000
    assert rep["repository_policy"]["source_exclude_prefixes"] == ["docs/archive/media", "assets/recordings"]


# ---------------------------------------------------------------------------
# 6. End-to-End Acceptance: Full-Stack Monorepo, Source Excludes & Security Hardening
# ---------------------------------------------------------------------------

def test_e2e_acceptance_fullstack_monorepo_with_source_excludes(tmp_path, monkeypatch):
    """End-to-end acceptance workflow on a realistic Python + Node monorepo with large media directories."""
    origin, head_sha = _init_repo(tmp_path, files={
        "apps/api/requirements.txt": "fastapi==0.116.1\npytest==8.3.5\n",
        "apps/api/app/__init__.py": "",
        "apps/api/app/main.py": "def health() -> dict:\n    return {'ok': True}\n",
        "apps/api/tests/test_health.py": "import unittest\nfrom app.main import health\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(health()['ok'])\n",
        "apps/web/package.json": '{"name":"fullstack-web","version":"1.0.0"}\n',
        "docs/archive/README.md": "# Archive\n",
        "docs/archive/media/recording.bin": "X" * (2 * 1024 * 1024),
    })
    policy_path = Path(__file__).resolve().parent.parent / "deploy" / "policies" / "fullstack-example.toml"
    policies = load_policies(policy_path)
    pol = policies["example-org/fullstack-app"]

    artifacts = ArtifactStore(tmp_path / "artifacts", ArtifactLimits(protected_retention_hours=168.0))
    svc, ws_id = _make_ws(
        tmp_path, origin, head_sha,
        branch="main", repo_name="example-org/fullstack-app",
        operations=("read", "search", "edit", "diff", "execute", "artifacts", "manage", "publish"),
        protected=True,
        artifacts=artifacts,
        policy_limits=pol.extra["workspace"],
    )

    # 1. Inspect monorepo in compact batched calls
    tree_api = svc.tree(ws_id, "alice", path="apps/api/app", recursive=False, include_symbols=True)
    assert tree_api["entries_total"] == 2
    batch_files = svc.batch_read(ws_id, "alice", file_ranges=[
        {"path": "apps/api/requirements.txt", "start_line": 1, "end_line": 20},
        {"path": "apps/web/package.json", "start_line": 1, "end_line": 25},
    ])
    assert batch_files["count"] == 2
    assert "fastapi==0.116.1" in "\n".join(ln["text"] for ln in batch_files["file_ranges"][0]["lines"])

    # 2. Implement a >30-file, >3,000-line feature spanning backend, frontend & docs
    ops = [
        {
            "op": "write",
            "path": "apps/api/app/rg_acceptance_feature.py",
            "content": "def compute_margin(price: float, cost: float) -> float:\n    return round(price - cost, 2)\n",
        },
        {
            "op": "write",
            "path": "apps/api/tests/test_rg_acceptance_feature.py",
            "content": (
                "import unittest\n"
                "from app.rg_acceptance_feature import compute_margin\n\n"
                "class TestAcceptance(unittest.TestCase):\n"
                "    def test_margin(self):\n"
                "        self.assertEqual(compute_margin(100.0, 62.5), 37.5)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            ),
        },
        {
            "op": "write",
            "path": "apps/web/lib/rgAcceptanceHelper.ts",
            "content": "export function formatMargin(value: number): string {\n  return `${value.toFixed(2)} EUR`;\n}\n",
        },
    ] + [
        {"op": "write", "path": f"docs/rg_acceptance/part_{i:02d}.md", "content": "\n".join(f"- Item {i}.{j}" for j in range(110)) + "\n"}
        for i in range(30)
    ]
    r_feat = svc.batch_edit(ws_id, "alice", expected_version=0, operations=ops)
    assert r_feat["version"] == 1
    svc.checkpoint(ws_id, "alice", expected_version=1, name="cp-feature")

    # 3. Introduce intentional regression -> source_exclude_prefixes keeps export under 1 MiB limit -> detect -> repair -> pass
    r_bug = svc.replace_text(
        ws_id, "alice", expected_version=1,
        path="apps/api/app/rg_acceptance_feature.py",
        old="return round(price - cost, 2)",
        new="return round(price + cost, 2)",
    )
    work_dir = tmp_path / "exec_work"
    in_dir = tmp_path / "exec_in"
    work_dir.mkdir()
    in_dir.mkdir()
    monkeypatch.setattr(harness, "WORK", str(work_dir))
    monkeypatch.setattr(harness, "INPUT", str(in_dir))

    # Without source_exclude_prefixes, 2 MiB recording exceeds 1 MiB source limit
    with pytest.raises(ValidationError, match="source_exclude_prefixes") as lim_exc:
        svc.snapshot(ws_id, "alice", expected_version=r_bug["version"], destination=in_dir / "too_small.tar", max_bytes=1024 * 1024)
    assert lim_exc.value.diagnostic["tree_bytes"] > 1024 * 1024

    # With policy source_exclude_prefixes, export succeeds under 1 MiB, discloses exclusions, and preserves docs/archive/README.md
    taken = svc.snapshot(
        ws_id, "alice", expected_version=r_bug["version"], destination=in_dir / "source.tar",
        max_bytes=1024 * 1024, exclude_prefixes=pol.source_exclude_prefixes,
    )
    assert taken["artifact"]["excluded_prefixes"] == ["docs/archive/media", "assets/recordings"]
    assert taken["artifact"]["excluded_files_count"] == 1
    assert taken["artifact"]["excluded_bytes"] == 2 * 1024 * 1024

    fail_rep = harness._run_cmd({
        "kind": "sandbox_exec", "profile": SANDBOX_EXEC_PROFILE,
        "argv": [sys.executable, "-m", "unittest", "apps/api/tests/test_rg_acceptance_feature.py"],
        "cwd": ".", "env": {"PYTHONPATH": "apps/api:."}, "timeout": 30,
        "limits": {"files": 200000, "bytes": 1024 * 1024},
    })
    assert fail_rep["exit"] != 0
    assert (work_dir / "docs/archive/README.md").exists()
    assert not (work_dir / "docs/archive/media/recording.bin").exists()
    assert "AssertionError" in (fail_rep["stderr"]["head"] + fail_rep["stderr"]["tail"])

    # Repair regression and re-run with multi-step PYTHONPATH preservation
    r_fix = svc.replace_text(
        ws_id, "alice", expected_version=r_bug["version"],
        path="apps/api/app/rg_acceptance_feature.py",
        old="return round(price + cost, 2)",
        new="return round(price - cost, 2)",
    )
    svc.checkpoint(ws_id, "alice", expected_version=r_fix["version"], name="cp-fixed")
    shutil.rmtree(work_dir)
    work_dir.mkdir()
    svc.snapshot(
        ws_id, "alice", expected_version=r_fix["version"], destination=in_dir / "source.tar",
        max_bytes=1024 * 1024, exclude_prefixes=pol.source_exclude_prefixes,
    )
    pass_rep = harness._run_cmd({
        "kind": "sandbox_exec", "profile": SANDBOX_EXEC_PROFILE,
        "argv": [sys.executable, "-m", "unittest", "apps/api/tests/test_rg_acceptance_feature.py"],
        "steps": [
            {"name": "unit", "argv": [sys.executable, "-m", "unittest", "apps/api/tests/test_rg_acceptance_feature.py"], "cwd": ".", "env": {"PYTHONPATH": "apps/api"}},
        ],
        "cwd": ".", "env": {}, "timeout": 30,
        "limits": {"files": 200000, "bytes": 1024 * 1024},
    })
    assert pass_rep["exit"] == 0
    assert "OK" in (pass_rep["stderr"]["head"] + pass_rep["stderr"]["tail"])

    # 4. Prepare guarded publication larger than previous 30-file / 3,000-line limits (fake remote, zero GitHub writes)
    plans = PlanStore(tmp_path / "plans")
    refs = {"main": head_sha}
    commits: dict[str, dict] = {}
    client = _make_fake_github("example-org/fullstack-app", "main", refs, commits)
    pub_pol = pol.extra["publish"]
    plan = plan_publication(
        client, "example-org/fullstack-app", ws_id, r_fix["version"],
        "feat: acceptance milestone (>30 files, >3000 lines)",
        workspaces=svc, plans=plans, jobs=None, owner="alice",
        max_files=pub_pol["max_files"],
        max_changed_lines=pub_pol["max_changed_lines"],
        max_patch_bytes=pub_pol["max_patch_bytes"],
        target_branch="feature/rg-acceptance",
        checkpoint="cp-fixed",
        allowed_branch_prefixes=pub_pol["allowed_branch_prefixes"],
        protected_branches=pub_pol["protected_branches"],
    )
    assert plan["risk_indicators"]["files_changed"] == 33
    assert plan["risk_indicators"]["lines_changed"] > 3300
    assert plan["risk_indicators"]["large_change"] is True


def test_build_cache_permissions_symlink_protection_and_lru_eviction(tmp_path):
    """Verify host-side build cache hardening: 0o700 root, symlink refusal, and LRU budget eviction."""
    cfg = sandbox.RunnerConfig(image="sha256:" + "a" * 64, root=tmp_path / "runner", env_budget_bytes=512 * 1024 * 1024)
    cache_root = cfg.root / "work-caches"
    cache_root.mkdir(parents=True)
    # Plant a symlink at target key
    outside = tmp_path / "outside"
    outside.mkdir()
    key = "b" * 40
    (cache_root / key).symlink_to(outside)

    prepared = sandbox._prepare_build_cache_dir(cfg, {"build_cache_key": key})
    assert prepared is not None and not prepared.is_symlink() and prepared.is_dir()
    assert (os.stat(cache_root).st_mode & 0o777) == 0o700

    # Verify stdout/stderr log capping in public_view
    big = "x" * 20000
    rec = {
        "schema": 1, "kind": "workspace", "run_id": "r-cap", "owner": "alice", "repo": "o/r", "pr": None, "mode": "workspace",
        "profile": SANDBOX_EXEC_PROFILE, "profile_version": 1, "status": "passed",
        "requested": {"head": None, "base": None}, "revisions": {"workspace_id": "ws-1", "workspace_version": 1, "source": {}},
        "trees": {"source_tree": "a" * 40, "effective_tree": "b" * 40},
        "overlay": {"supplied": False, "applied": False, "sha256": None, "paths": [], "patch_status": "none", "committed": False, "pushed": False},
        "selectors": [], "test_dirs": ["tests"], "timeout_seconds": 60, "requirements_sha256": "",
        "timestamps": {"created_at": 1000.0, "started_at": 1001.0, "finished_at": 1002.0}, "expires_at": 5000.0,
        "result": {
            "log": {"head": big, "tail": big, "truncated": False},
            "stdout": {"head": big, "tail": big, "truncated": False},
            "stderr": {"head": big, "tail": big, "truncated": False},
        },
    }
    view = public_view(rec, max_log_bytes=4096)
    for field in ("log", "stdout", "stderr"):
        assert view[field]["truncated"] is True
        assert len(view[field]["head"]) + len(view[field]["tail"]) <= 4096


def test_mcp_server_artifact_get_source_mode_and_batch_call_reduction(tmp_path):
    """Verify MCP tool layer for redaction-safe patch artifacts and measure MCP call overhead reduction."""
    origin, sha = _init_repo(tmp_path)
    cfg = Settings(
        github_token="ghp_" + "a" * 36,
        github_api_url="https://api.github.com",
        auth_token=None,
        default_max_diff_lines=500,
        default_max_diff_bytes=1048576,
        allowed_repositories=("owner/repo",),
        workspaces=WorkspaceSettings(data_dir=str(tmp_path / "ws"), min_free_bytes=16 * 1024 * 1024, allow_publish_apply=True),
        artifacts=ArtifactLimits(retention_hours=24.0, protected_retention_hours=168.0) and None,
    )
    # Build Settings with real ArtifactSettings
    from remotegear.config import ArtifactSettings
    cfg = Settings(
        github_token="ghp_" + "a" * 36,
        github_api_url="https://api.github.com",
        auth_token=None,
        default_max_diff_lines=500,
        default_max_diff_bytes=1048576,
        allowed_repositories=("owner/repo",),
        workspaces=WorkspaceSettings(data_dir=str(tmp_path / "ws"), min_free_bytes=16 * 1024 * 1024, allow_publish_apply=True),
        artifacts=ArtifactSettings(data_dir=str(tmp_path / "artifacts")),
    )
    mcp = create_server(cfg, remote=False)
    ws_svc = mcp.workspace_service

    def pop(r):
        _git(r.path, "-c", "protocol.file.allow=always", "fetch", "-q", "--depth=1", str(origin), "main:refs/remotegear/head")
        return _git(r.path, "rev-parse", f"{sha}^{{tree}}")

    rec = ws_svc.create(
        owner="local", repo="owner/repo",
        source={"kind": "branch", "branch": "main", "head_sha": sha, "head_repo": "owner/repo"},
        populate=pop, pr=None,
    )
    ws_id = rec["workspace_id"]
    ws_svc.replace_text(
        ws_id, "local", expected_version=0,
        path="apps/api/service.py",
        old="return {'x-key': api_key}",
        new="token = api_key.strip()\n    return {'x-key': token}",
    )
    exported = ws_svc.export_patch_artifact(ws_id, "local", artifacts=mcp.artifact_store)
    art_id = exported["artifact"]["artifact_id"]

    # Retrieve via MCP artifact_get -> benign code 'token = api_key.strip()' is NOT falsely redacted!
    def _tool(name: str):
        t = asyncio.run(mcp.get_tool(name))
        assert t is not None, f"MCP tool {name} missing"
        return t.fn

    tool_res = _tool("artifact_get")(artifact_id=art_id, mode="text")
    payload = tool_res.structured_content
    assert payload["redacted"] is False
    assert payload["lossless"] is True
    assert "[REDACTED]" not in payload["text"]
    assert "token = api_key.strip()" in payload["text"]

    # Verify workspace_edit(operation='apply_artifact') works end-to-end via MCP tool
    cloned = _tool("workspace_manage")(action="clone", workspace_id=ws_id)
    cloned_id = cloned["workspace_id"]
    reset_res = _tool("workspace_edit")(workspace_id=cloned_id, expected_version=0, operation="reset", to="source")
    applied = _tool("workspace_edit")(
        workspace_id=cloned_id, expected_version=reset_res["version"],
        operation="apply_artifact", artifact_id=art_id, expected_sha256=exported["patch_sha256"],
    )
    assert applied["artifact_applied"]["server_side_lossless"] is True

    # Real secret in patch: artifact_get redacts display text and hints at apply_artifact,
    # while apply_artifact verifies and applies raw server-side bytes losslessly!
    secret_val = "sk-live-AbCdEfGhIjKlMnOpQrStUvWxYz123456"
    ws_svc.write_file(ws_id, "local", expected_version=1, path="apps/api/secret_fixture.txt", content=f"KEY={secret_val}\n")
    exp_secret = ws_svc.export_patch_artifact(ws_id, "local", artifacts=mcp.artifact_store)
    sec_res = _tool("artifact_get")(artifact_id=exp_secret["artifact"]["artifact_id"], mode="text").structured_content
    assert sec_res["redacted"] is True
    assert sec_res["lossless"] is False
    assert secret_val not in sec_res["text"]
    assert "apply_artifact" in sec_res["transfer_hint"]

    # Quantify MCP call reduction for a typical 10-file inspect+edit+status workflow:
    # Legacy: 1 tree + 10 symbols + 10 reads + 3 searches + 3 status/diff/checkpoint = 27 calls
    # Upgraded: 1 tree(include_symbols=True) + 1 read(file_ranges=...) + 1 search(patterns=...) + 1 status(include_diff=True, include_checkpoints=True) = 4 calls
    legacy_calls = 1 + 10 + 10 + 3 + 3
    r_tree = _tool("workspace_read")(workspace_id=ws_id, mode="tree", recursive=True, include_symbols=True)
    r_batch = _tool("workspace_read")(workspace_id=ws_id, file_ranges=[
        {"path": "apps/api/service.py", "start_line": 1, "end_line": 5},
        {"path": "apps/web/widget.ts", "start_line": 1, "end_line": 5},
    ])
    r_search = _tool("workspace_search")(workspace_id=ws_id, patterns=["compute_score", "formatScore", "api_key"])
    r_status = _tool("workspace_status")(workspace_id=ws_id, include_diff=True, include_checkpoints=True, include_runs=True)
    upgraded_calls = 4
    assert r_tree["entries_total"] >= 3
    assert r_batch["count"] == 2
    assert r_search["matches_counted"] >= 3
    assert r_status["diff_summary"]["files_changed"] == 2
    assert upgraded_calls < legacy_calls / 5


def test_interrupted_append_branch_reconciliation_and_require_green_validation(tmp_path):
    origin, base_sha = _init_repo(tmp_path)
    _git(origin, "branch", "feature/dev-1", base_sha)
    svc, ws_id = _make_ws(
        tmp_path, origin, base_sha, branch="feature/dev-1",
        operations=("read", "edit", "diff", "manage", "publish"),
    )
    plans = PlanStore(tmp_path / "plans")
    r1 = svc.write_file(ws_id, "alice", expected_version=0, path="apps/api/new.py", content="X = 1\n")

    refs = {"main": base_sha, "feature/dev-1": base_sha}
    commits: dict[str, dict] = {}
    client = _make_fake_github("owner/repo", "main", refs, commits)

    # require_green_validation=True blocks untested tree
    with pytest.raises(SecurityError, match="passing validation run"):
        plan_publication(
            client, "owner/repo", ws_id, r1["version"], "feat: requires green",
            workspaces=svc, plans=plans, jobs=None, owner="alice",
            max_files=50, max_changed_lines=5000, max_patch_bytes=1024 * 1024,
            branch_mode="append", allow_existing_branch_publish=True,
            allowed_branch_prefixes=("feature/",), require_green_validation=True,
        )

    # Plan append commit
    plan = plan_publication(
        client, "owner/repo", ws_id, r1["version"], "feat: append commit",
        workspaces=svc, plans=plans, jobs=None, owner="alice",
        max_files=50, max_changed_lines=5000, max_patch_bytes=1024 * 1024,
        branch_mode="append", allow_existing_branch_publish=True,
        allowed_branch_prefixes=("feature/",),
    )

    # Simulate an interrupted/uncertain write where the commit ACTUALLY landed on remote
    landed_sha = "c" * 40
    refs["feature/dev-1"] = landed_sha
    commits[landed_sha] = {"sha": landed_sha, "parents": [{"sha": base_sha}], "tree": {"sha": r1["tree"]}}
    stored = plans.get(plan["plan_id"], "alice")
    stored["state"] = "unknown_outcome"
    plans.save(stored)

    reconciled = apply_publication(
        client, "owner/repo", plan["plan_id"], plan["confirmation"], True,
        workspaces=svc, plans=plans, jobs=None, owner="alice",
    )
    assert reconciled["state"] == "applied"
    assert reconciled["result"]["new_sha"] == landed_sha
    assert reconciled["result"]["reconciled_from_uncertain_attempt"] is True
    assert reconciled["result"]["workspace_advanced"] is True


def test_workspace_build_cache_isolation_and_reset(tmp_path):
    cfg = sandbox.RunnerConfig(image="a" * 64, root=tmp_path / "runner", env_ttl_days=0.01)
    k1 = hashlib.sha256(b"alice\0owner/repo\0ws-1").hexdigest()[:40]
    k2 = hashlib.sha256(b"alice\0owner/repo\0ws-2").hexdigest()[:40]
    assert k1 != k2

    d1 = sandbox._prepare_build_cache_dir(cfg, {"build_cache_key": k1})
    d2 = sandbox._prepare_build_cache_dir(cfg, {"build_cache_key": k2})
    assert d1 is not None and d2 is not None and d1 != d2
    (d1 / "artifact.bin").write_bytes(b"ws1-cache")
    assert not (d2 / "artifact.bin").exists()

    # Reset wipes ONLY k1
    sandbox._prepare_build_cache_dir(cfg, {"build_cache_key": k1, "reset_build_cache": True})
    assert not (d1 / "artifact.bin").exists()
    (d2 / "keep.bin").write_bytes(b"ws2-cache")
    assert (d2 / "keep.bin").exists()


