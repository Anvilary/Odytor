"""Focused regressions for RemoteGear autonomous engineering improvements:
- setup_error diagnostics & sanitized prep.log artifact retention
- --prefer-binary vs only_binary, pip & uv installers, and pyproject.toml + uv.lock resolution
- multi-Python runtime selection & incompatibility diagnostics
- DepCache identity, concurrency, corruption, invalidation, and eviction
- profile flexibility (python-pytest extra_args, python-typecheck tool/needs_env)
- browser app_profile, serve env/cwd/services validation, and server_log preservation
- honest capability readiness vs verified workflow state
"""
from __future__ import annotations

import base64
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from remotegear import browser, capabilities, dep_cache, harness, sandbox
from remotegear.artifacts import ArtifactLimits, ArtifactStore
from remotegear.browser_spec import SpecError, validate_serve
from remotegear.config import RunSettings, Settings, WorkspaceSettings
from remotegear.jobs import JobService, classify, classify_browser, classify_command, new_run_id
from remotegear.profile import (
    ProfileError,
    build_argv,
    build_profile_argv,
    export_requirements_from_uv_lock,
    load_policies,
    python_version_matches,
    validate_requirements,
    validate_pytest_extra_args,
    validate_uv_lock_spec,
)
from remotegear.run_tests import fetch_test_result, submit_workspace_run
from remotegear.workspace import WorkspaceService


SAMPLE_PYPROJECT = """
[project]
name = "sample-app"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = [
    "fastapi>=0.115.0",
    "pybars3==0.9.7",
]

[project.optional-dependencies]
extra = ["httpx>=0.27.0"]

[dependency-groups]
dev = ["pytest>=8.3.0"]
"""

SAMPLE_UV_LOCK = """
version = 1
revision = 3
requires-python = ">=3.12"

[[package]]
name = "sample-app"
version = "0.1.0"
source = { editable = "." }
dependencies = [
    { name = "fastapi" },
    { name = "pybars3" },
]

[package.optional-dependencies]
extra = [{ name = "httpx" }]

[package.dev-dependencies]
dev = [{ name = "pytest" }]

[[package]]
name = "fastapi"
version = "0.116.1"
source = { registry = "https://pypi.org/simple" }
wheels = [
    { url = "https://files.pythonhosted.org/packages/fastapi-0.116.1-py3-none-any.whl", hash = "sha256:1111111111111111111111111111111111111111111111111111111111111111" },
]

[[package]]
name = "pybars3"
version = "0.9.7"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://files.pythonhosted.org/packages/pybars3-0.9.7.tar.gz", hash = "sha256:2222222222222222222222222222222222222222222222222222222222222222" }
dependencies = [
    { name = "pymeta3" },
]

[[package]]
name = "pymeta3"
version = "0.5.1"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://files.pythonhosted.org/packages/pymeta3-0.5.1.tar.gz", hash = "sha256:3333333333333333333333333333333333333333333333333333333333333333" }

[[package]]
name = "httpx"
version = "0.28.1"
source = { registry = "https://pypi.org/simple" }
wheels = [
    { url = "https://files.pythonhosted.org/packages/httpx-0.28.1-py3-none-any.whl", hash = "sha256:4444444444444444444444444444444444444444444444444444444444444444" },
]

[[package]]
name = "pytest"
version = "8.3.5"
source = { registry = "https://pypi.org/simple" }
wheels = [
    { url = "https://files.pythonhosted.org/packages/pytest-8.3.5-py3-none-any.whl", hash = "sha256:5555555555555555555555555555555555555555555555555555555555555555" },
]
"""


def _init_sample_git_repo(tmp_path: Path, name: str = "origin") -> tuple[Path, str]:
    origin = tmp_path / name
    origin.mkdir()
    subprocess.check_call(["git", "init", "-q", "--initial-branch=main"], cwd=origin)
    (origin / "pyproject.toml").write_text(SAMPLE_PYPROJECT, encoding="utf-8")
    (origin / "uv.lock").write_text(SAMPLE_UV_LOCK, encoding="utf-8")
    (origin / "tests").mkdir()
    (origin / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    subprocess.check_call(["git", "-c", "user.name=Dev", "-c", "user.email=d@e.com", "add", "."], cwd=origin)
    subprocess.check_call(["git", "-c", "user.name=Dev", "-c", "user.email=d@e.com", "commit", "-qm", "init"], cwd=origin)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=origin).decode().strip()
    return origin, sha


def _make_sample_ws(tmp_path: Path, origin: Path, sha: str, *, artifacts: ArtifactStore | None = None) -> tuple[WorkspaceService, str]:
    ws_svc = WorkspaceService(WorkspaceSettings(data_dir=str(tmp_path / "ws")), artifacts=artifacts)

    def populate(rec):
        subprocess.check_call(
            ["git", "-c", "protocol.file.allow=always", "fetch", "-q", "--depth=1", str(origin), f"{sha}:refs/remotegear/head"],
            cwd=rec.path,
        )
        subprocess.check_call(["git", "checkout", "-q", "-B", "work", sha], cwd=rec.path)
        return subprocess.check_output(["git", "rev-parse", f"{sha}^{{tree}}"], cwd=rec.path).decode().strip()

    ws = ws_svc.create(
        owner="alice",
        repo="owner/app",
        source={"kind": "branch", "branch": "main", "head_sha": sha, "head_repo": "owner/app"},
        populate=populate,
        pr=None,
        label="qual",
    )
    return ws_svc, ws["workspace_id"]


def test_setup_error_preserves_terminal_diagnostic_and_redacted_prep_log_artifact(tmp_path):
    noise = "\n".join(
        f"Collecting pkg{i}==1.0.{i} (from https://user:supersecretpass@pypi.example.com/simple)"
        for i in range(400)
    )
    terminal_err = (
        "ERROR: Could not find a version that satisfies the requirement pybars3==0.9.7 "
        "from versions: none (token=ghp_1234567890abcdefghijklmnopqrstuvwxyz)"
    )
    full_log = f"{noise}\n{terminal_err}\n"
    full_log_b64 = base64.b64encode(full_log.encode("utf-8")).decode("ascii")
    run_id = new_run_id()
    payload = {
        "schema": 1,
        "job_id": run_id,
        "setup_error": {
            "stage": "dependency_installation",
            "message": "Pip exited with status 1.",
            "detail": {
                "phase": "pip_install",
                "command": ["python3.12", "-m", "pip", "install", "--index-url", "https://user:secretpass@pypi.internal/simple"],
                "python": "3.12.3",
                "interpreter_path": "/usr/local/bin/python3.12",
                "manager": "pip",
                "error_summary": terminal_err,
                "output_tail": full_log[-8192:],
                "log": {
                    "head": full_log[:16384],
                    "tail": full_log[-32768:],
                    "bytes": len(full_log),
                    "truncated": len(full_log) > 49152,
                },
                "artifacts": [
                    {"name": "prep.log", "kind": "log", "b64": full_log_b64}
                ],
            },
        },
        "runner": {
            "image": "remotegear-runner:fullstack",
            "image_id": "sha256:" + "a" * 64,
            "python": "3.12.3",
            "interpreter_path": "/usr/local/bin/python3.12",
            "available_pythons": [{"version": "3.12.3", "path": "/usr/local/bin/python3.12"}],
        },
        "environment": {
            "requirements_sha256": "b" * 64,
            "cache": {"status": "failed", "key": "c" * 64},
        },
    }
    artifacts = ArtifactStore(tmp_path / "artifacts", ArtifactLimits())
    outcome = classify(payload, ("tests",), "b" * 64)
    service = JobService(
        RunSettings(runner_command=("echo",), policies_path=str(tmp_path / "p.toml"), data_dir=str(tmp_path / "runs")),
        artifacts=artifacts,
    )
    service.start()
    record = {
        "run_id": run_id,
        "owner": "alice",
        "repo": "owner/app",
        "pr": None,
        "mode": "workspace",
        "kind": "workspace",
        "profile": "python-pytest",
        "profile_version": "1",
        "status": "queued",
        "requested": {"head": None, "base": None},
        "revisions": {"workspace_id": "ws-1", "workspace_version": 0, "source": {"kind": "branch"}},
        "trees": {"source_tree": "1" * 40, "effective_tree": "1" * 40},
        "overlay": {"supplied": False, "applied": False, "sha256": None, "paths": [], "patch_status": "none", "committed": False, "pushed": False},
        "selectors": ["tests"],
        "test_dirs": ["tests"],
        "timeout_seconds": 60,
        "requirements_sha256": "b" * 64,
        "timestamps": {"created_at": 100.0, "started_at": 101.0, "finished_at": 102.0},
        "expires_at": 10000.0,
        "result": None,
    }
    outcome["artifacts"] = service._intake_artifacts(record, payload)
    assert outcome["status"] == "setup_error"
    assert outcome["failure"]["kind"] == "dependency_installation"
    assert "pybars3==0.9.7" in outcome["failure"]["message"]
    dumped = json.dumps(outcome)
    assert "ghp_" not in dumped
    assert "supersecretpass" not in dumped
    assert "secretpass" not in dumped
    assert outcome["log"] is not None
    assert "pybars3==0.9.7" in (outcome["log"].get("tail") or "")
    prep_artifacts = [a for a in outcome["artifacts"] if a["kind"] == "log" and a["name"].startswith("prep.")]
    assert len(prep_artifacts) == 1
    art_id = prep_artifacts[0]["artifact_id"]
    record["status"] = "setup_error"
    record["result"] = outcome
    service.store.save(record)

    view = fetch_test_result(None, "owner/app", run_id, service=service, owner="alice", max_log_bytes=2048)
    assert view["status"] == "setup_error"
    assert "pybars3==0.9.7" in view["failure"]["message"]
    # Even under aggressive max_log_bytes, tail-preserving truncation keeps the terminal error!
    assert "pybars3==0.9.7" in view["log"]["tail"]
    assert any(a["artifact_id"] == art_id for a in view["artifacts"])
    full_art = artifacts.content(art_id, "alice", mode="text", offset=0, length=65536)["text"]
    assert "ghp_" not in full_art and "supersecretpass" not in full_art
    assert "pybars3==0.9.7" in full_art


def test_prep_requires_a_separate_pinned_build_environment_for_sdists(tmp_path, monkeypatch):
    seen_commands: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        seen_commands.append(list(cmd))
        if "install" in cmd:
            if "--no-deps" in cmd:
                assert "--only-binary=:all:" in cmd and "--require-hashes" in cmd
                assert cmd[-1].endswith("sdist-build-requirements.txt")
                return subprocess.CompletedProcess(cmd, 0, stdout=b"Approved build wheels installed\n")
            if "--no-build-isolation" in cmd:
                assert "--require-hashes" in cmd
                if "--python" in cmd:
                    assert cmd[cmd.index("--python") + 1].endswith("/bin/python")
                return subprocess.CompletedProcess(cmd, 0, stdout=b"Source distributions built\n")
            if "--only-binary=:all:" in cmd or "--only-binary" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout=b"ERROR: Could not find a version that satisfies the requirement pybars3==0.9.7\n"
                )
            return subprocess.CompletedProcess(cmd, 0, stdout=b"Successfully installed pybars3-0.9.7\n")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"pytest 8.3.5\n")

    input_dir = tmp_path / "in"
    site_dir = tmp_path / "site"
    input_dir.mkdir()
    site_dir.mkdir()
    (input_dir / "requirements.txt").write_text("pytest==8.3.5\npybars3==0.9.7\n", encoding="utf-8")

    monkeypatch.setattr(harness.subprocess, "run", fake_run)
    monkeypatch.setattr(harness.shutil, "which", lambda _name: None)
    monkeypatch.setattr(harness, "INPUT", str(input_dir))
    monkeypatch.setattr(harness, "ENV_SITE", str(site_dir))

    # Conservative default: when only_binary omitted or True, --only-binary=:all: is enforced
    rep_default = harness._prep({
        "timeout": 60,
        "manager": "pip",
        "require_pytest": True,
        "python_executable": sys.executable,
    })
    assert rep_default["exit"] == 1
    assert any("--only-binary=:all:" in c for c in seen_commands)

    seen_commands.clear()
    missing = harness._prep({"timeout": 60, "only_binary": False, "manager": "pip"})
    assert missing["exit"] != 0
    assert seen_commands == []
    pinned_build = input_dir / "sdist-build-requirements.txt"
    pinned_build.write_text(f"setuptools==80.9.0 --hash=sha256:{'a' * 64}\n", encoding="utf-8")

    # Explicit opt-in with scoped allowed_sdist_packages uses --only-binary=:all: --no-binary=<pkg>
    seen_commands.clear()
    rep_scoped = harness._prep({
        "timeout": 60,
        "only_binary": False,
        "allowed_sdist_packages": ["pybars3", "pymeta3"],
        "manager": "pip",
        "require_pytest": True,
        "python_executable": sys.executable,
    })
    assert rep_scoped["exit"] == 0
    assert any("--only-binary=:all:" in c and "--no-binary=pybars3,pymeta3" in c for c in seen_commands)

    # Explicit broad sdist opt-in: --prefer-binary
    seen_commands.clear()
    rep_ok = harness._prep({
        "timeout": 60,
        "only_binary": False,
        "manager": "pip",
        "require_pytest": True,
        "python_executable": sys.executable,
    })
    assert rep_ok["exit"] == 0
    assert any("--prefer-binary" in c and "--only-binary=:all:" not in c for c in seen_commands)

    # uv scoped allowlist when uv binary exists
    seen_commands.clear()
    monkeypatch.setattr(harness.shutil, "which", lambda name: "/usr/local/bin/uv" if name == "uv" else None)
    rep_uv_scoped = harness._prep({
        "timeout": 60,
        "only_binary": False,
        "allowed_sdist_packages": ["pybars3", "pymeta3"],
        "manager": "auto",
        "require_pytest": True,
        "python_executable": sys.executable,
    })
    assert rep_uv_scoped["manager"] == "uv"
    assert rep_uv_scoped["exit"] == 0
    assert any(
        c[0] == "/usr/local/bin/uv"
        and "--only-binary" in c
        and "--no-binary" in c
        and "pybars3" in c
        for c in seen_commands
    )

    # uv broad sdist opt-in
    seen_commands.clear()
    rep_uv = harness._prep({
        "timeout": 60,
        "only_binary": False,
        "manager": "auto",
        "require_pytest": True,
        "python_executable": sys.executable,
    })
    assert rep_uv["exit"] == 0
    assert rep_uv["manager"] == "uv"
    assert any(c[0] == "/usr/local/bin/uv" and "--only-binary" not in c for c in seen_commands)


def test_uv_lock_export_respects_groups_extras_requires_python_and_rejects_unsafe():
    exported = export_requirements_from_uv_lock(SAMPLE_PYPROJECT, SAMPLE_UV_LOCK, groups=("dev",), extras=("extra",))
    assert "fastapi==0.116.1" in exported
    assert "pybars3==0.9.7" in exported
    assert "pymeta3==0.5.1" in exported
    assert "httpx==0.28.1" in exported
    assert "pytest==8.3.5" in exported
    assert "--hash=sha256:2222" in exported

    # Conservative default rejects sdist-only packages without allow_source_distributions=True
    with pytest.raises(ProfileError, match="allow_source_distributions=true"):
        validate_uv_lock_spec(SAMPLE_PYPROJECT, SAMPLE_UV_LOCK, groups=("dev",))

    # Partial allowlist missing transitive sdist pymeta3 is rejected
    with pytest.raises(ProfileError, match="pymeta3"):
        validate_uv_lock_spec(
            SAMPLE_PYPROJECT, SAMPLE_UV_LOCK, groups=("dev",),
            allow_source_distributions=True, allowed_sdist_packages=("pybars3",),
        )

    # Complete explicit sdist authorization succeeds
    spec = validate_uv_lock_spec(
        SAMPLE_PYPROJECT, SAMPLE_UV_LOCK, groups=("dev",),
        allow_source_distributions=True, allowed_sdist_packages=("pybars3", "pymeta3"),
    )
    assert spec["requires_python"] == ">=3.12"
    assert spec["only_binary"] is False
    assert spec["allow_source_distributions"] is True
    assert spec["allowed_sdist_packages"] == ["pybars3", "pymeta3"]
    assert len(spec["sha256"]) == 64

    bad_lock = SAMPLE_UV_LOCK.replace(
        'source = { editable = "." }',
        'source = { git = "https://github.com/evil/pkg.git" }',
    )
    with pytest.raises(ProfileError):
        validate_uv_lock_spec(SAMPLE_PYPROJECT, bad_lock, groups=("dev",), allow_source_distributions=True)

    # Untrusted [build-system].requires URLs/VCS refs are rejected
    bad_build_sys = SAMPLE_PYPROJECT + '\n[build-system]\nrequires = ["hatchling @ git+https://evil/repo.git"]\nbuild-backend = "hatchling.build"\n'
    with pytest.raises(ProfileError, match="build-system"):
        validate_uv_lock_spec(bad_build_sys, SAMPLE_UV_LOCK, groups=("dev",), allow_source_distributions=True)


def test_uv_lock_export_propagates_each_marker_path_to_transitive_requirements():
    lock = f"""
[[package]]
name = "app"
source = {{ editable = "." }}
dependencies = [
    {{ name = "shared", marker = "sys_platform == 'win32'" }},
    {{ name = "bridge" }},
]

[[package]]
name = "bridge"
version = "1.0"
dependencies = [{{ name = "shared", marker = "sys_platform == 'linux'" }}]

[[package]]
name = "shared"
version = "1.0"
dependencies = [{{ name = "leaf", marker = "implementation_name != 'pypy'" }}]

[[package]]
name = "leaf"
version = "1.0"
wheels = [{{ hash = "sha256:{'a' * 64}" }}]
"""
    exported = export_requirements_from_uv_lock('[project]\nname = "app"\n', lock)
    leaf = next(line for line in exported.splitlines() if line.startswith("leaf=="))
    assert "sys_platform == 'linux'" in leaf
    assert "sys_platform == 'win32'" in leaf
    assert "implementation_name != 'pypy'" in leaf
    assert f"--hash=sha256:{'a' * 64}" in leaf


def test_python_version_matching_and_incompatible_runtime_fail_early():
    assert python_version_matches("3.12.3", ">=3.12")
    assert python_version_matches("3.13.1", ">=3.12,<3.14")
    assert not python_version_matches("3.11.9", ">=3.12")
    assert not python_version_matches("3.14.0", ">=3.12,<3.14")

    img = sandbox.ImageInfo(
        ref="rg:test",
        image_id="sha256:" + "a" * 64,
        digest="sha256:" + "a" * 64,
        platform="linux/amd64",
        python="3.11.9",
        available_pythons=(
            {"version": "3.11.9", "path": "/usr/bin/python3.11"},
            {"version": "3.12.3", "path": "/usr/bin/python3.12"},
        ),
    )
    ver, path = sandbox._select_python(img, required_python=">=3.12")
    assert ver == "3.12.3" and path == "/usr/bin/python3.12"

    with pytest.raises(sandbox.SetupError) as exc_info:
        sandbox._select_python(img, required_python=">=3.13")
    assert exc_info.value.stage == "runtime_incompatible"
    assert "3.13" in exc_info.value.message


def test_dep_cache_identity_corruption_invalidation_concurrency_and_eviction(tmp_path):
    root = tmp_path / "cache"
    id_a = dep_cache.EnvIdentity(
        repo="owner/repo", requirements_sha256="a" * 64, python="3.12.3",
        image_id="img1", profile_version="1", platform="linux/amd64",
        interpreter_path="/usr/bin/python3.12", contract_sha256="c" * 64,
    )
    id_b = dep_cache.EnvIdentity(
        repo="owner/repo", requirements_sha256="a" * 64, python="3.13.1",
        image_id="img1", profile_version="1", platform="linux/amd64",
        interpreter_path="/usr/bin/python3.13", contract_sha256="c" * 64,
    )
    assert id_a.key() != id_b.key()

    # Failed preparation must never publish a valid cache
    def fail_prep(staging: Path) -> dict:
        (staging / "site" / "partial.py").write_text("broken")
        raise dep_cache.EnvPreparationError("Simulated install failure", detail={"exit": 1})

    with pytest.raises(dep_cache.EnvPreparationError):
        with dep_cache.acquire(root, id_a, fail_prep):
            pass
    assert not dep_cache.is_cached_ready(root, id_a)

    # Concurrent preparation builds once and reuses
    calls = 0
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def ok_prep(staging: Path) -> dict:
        nonlocal calls
        with lock:
            calls += 1
        (staging / "site" / "pkg.py").write_text("X" * 600)
        return {"ok": True}

    statuses: list[str] = []

    def worker():
        barrier.wait(timeout=5)
        with dep_cache.acquire(root, id_a, ok_prep) as h:
            statuses.append(h.cache_status)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert calls == 1
    assert set(statuses) == {"miss", "hit_after_wait"}
    assert dep_cache.is_cached_ready(root, id_a)

    # Corrupt directory without valid ready marker is rebuilt automatically
    entry_dir = root / "envs" / id_a.key()
    (entry_dir / dep_cache.READY).unlink()
    assert not dep_cache.is_cached_ready(root, id_a)
    with dep_cache.acquire(root, id_a, ok_prep) as h2:
        assert h2.cache_status == "miss" and calls == 2

    # Force rebuild invalidates and rebuilds atomically
    with dep_cache.acquire(root, id_a, ok_prep, force_rebuild=True) as h3:
        assert h3.cache_status == "miss" and calls == 3

    # Eviction under tight budget evicts id_a while protecting leased id_b
    with dep_cache.acquire(root, id_b, ok_prep):
        ev = dep_cache.collect(root, ttl_seconds=3600, budget_bytes=200, min_free_bytes=0, debris_grace=0.0)
        assert any(item["key"] == id_a.key() for item in ev["evicted"])
        assert id_b.key() in ev["protected"]
    assert not dep_cache.is_cached_ready(root, id_a)
    assert dep_cache.is_cached_ready(root, id_b)

    # Explicit invalidation removes id_b
    assert dep_cache.invalidate(root, id_b) is True
    assert not dep_cache.is_cached_ready(root, id_b)


def test_pytest_extra_args_typecheck_tool_and_browser_app_profile_wiring(tmp_path):
    assert validate_pytest_extra_args(["--no-cov", "-q", "-x", "-k", "test_recovery"]) == (
        "--no-cov", "-q", "-x", "-k", "test_recovery"
    )
    argv = build_argv(("tests/test_a.py",), extra_args=("--no-cov", "-k", "fast"))
    assert "--no-cov" in argv and argv[argv.index("--") + 1] == "tests/test_a.py"
    with pytest.raises(ProfileError):
        validate_pytest_extra_args(["-o", "addopts=--bad"])
    with pytest.raises(ProfileError):
        validate_pytest_extra_args(["--rootdir=/etc"])

    ty_argv = build_profile_argv("python-typecheck", ("src/app",), prof_cfg={"tool": "ty"})
    assert ty_argv == ["ty", "check", "src/app"]
    pr_argv = build_profile_argv("python-typecheck", ("src/app",), prof_cfg={"tool": "pyright"})
    assert pr_argv == ["pyright", "src/app"]

    policy_path = tmp_path / "policy.toml"
    (tmp_path / "sdist-build.txt").write_text(f"setuptools==80.9.0 --hash=sha256:{'a' * 64}\n", encoding="utf-8")
    policy_path.write_text("""
[repos."owner/app"]
profile = "python-pytest"
test_dirs = ["tests"]
profiles = ["python-pytest", "python-typecheck", "browser-playwright"]

[repos."owner/app".python-deps]
source = "repo"
groups = ["dev"]
allow_source_distributions = true
allowed_sdist_packages = ["pybars3", "pymeta3"]
sdist_build_requirements = "sdist-build.txt"
manager = "auto"

[repos."owner/app".python-typecheck]
tool = "ty"
needs_env = true

[repos."owner/app".browser-playwright]
default_profile = "static"

[repos."owner/app".browser-playwright.profiles.static]
kind = "static"
root = "apps/owner"
port = 8765

[repos."owner/app".browser-playwright.profiles.api]
kind = "command"
argv = ["uvicorn", "sample_app:app", "--port", "8765"]
port = 8765
ready_path = "/openapi.json"
cwd = "."
env = { APP_MODE = "test" }
services = ["postgres"]
""", encoding="utf-8")
    policies = load_policies(policy_path)
    pol = policies["owner/app"]
    assert pol.extra["python-deps"]["source"] == "repo"
    assert pol.extra["python-typecheck"]["tool"] == "ty"
    assert pol.extra["browser-playwright"]["profiles"]["api"]["env"] == {"APP_MODE": "test"}

    with pytest.raises(SpecError):
        validate_serve({"kind": "command", "argv": ["uvicorn", "app:app"], "env": {"LD_PRELOAD": "/tmp/x.so"}})

    origin, sha = _init_sample_git_repo(tmp_path)
    artifacts = ArtifactStore(tmp_path / "art", ArtifactLimits())
    ws_svc, ws_id = _make_sample_ws(tmp_path, origin, sha, artifacts=artifacts)
    run_cfg = RunSettings(runner_command=("echo",), policies_path=str(policy_path), data_dir=str(tmp_path / "runs"))
    sessions = browser.SessionStore(tmp_path / "sessions")
    queued_headers: list[dict] = []
    job_svc = JobService(run_cfg, artifacts=artifacts)
    job_svc.enqueue = lambda record, qj: (queued_headers.append(qj.header), job_svc.store.save(record))

    sub_b = browser.submit_browser_run(
        "owner/app", ws_id, 0, [{"op": "goto", "url": "/openapi.json"}, {"op": "assert_visible", "selector": "body"}],
        workspaces=ws_svc, sessions=sessions, service=job_svc, policies=policies, owner="alice", cfg=run_cfg,
        app_profile="api",
    )
    assert sub_b["status"] == "queued"
    bh = queued_headers[0]
    assert bh["serve"]["profile"] == "api"
    assert bh["serve"]["env"] == {"APP_MODE": "test"}
    assert bh["serve"]["services"] == ["postgres"]
    assert "pybars3==0.9.7" in bh["requirements"]

    # classify_browser preserves server_log tail on startup failure
    bout = classify_browser({
        "schema": 1,
        "environment": {"requirements_sha256": bh["python_deps"]["sha256"], "cache": {"status": "hit"}},
        "report": {
            "harness": 1,
            "kind": "browser",
            "error": {"stage": "startup_failure", "message": "Bind failed on port 8765", "server_log_tail": "ModuleNotFoundError: No module named 'sample_app'"},
        },
    }, expected_steps=2, replay=0)
    assert bout["status"] == "setup_error"
    assert bout["failure"]["kind"] == "startup_failure"
    assert "sample_app" in bout["server_log"]


def test_workspace_run_repo_uv_lock_and_capabilities_honest_verification(tmp_path):
    policy_path = tmp_path / "policy.toml"
    (tmp_path / "sdist-build.txt").write_text(f"setuptools==80.9.0 --hash=sha256:{'a' * 64}\n", encoding="utf-8")
    (tmp_path / "build.requirements.txt").write_text("hatchling==1.27.0\nuv-dynamic-versioning==0.8.2\n", encoding="utf-8")
    policy_path.write_text("""
[repos."owner/app"]
profile = "python-pytest"
test_dirs = ["tests"]
profiles = ["python-pytest", "python-typecheck", "python-build", "browser-playwright"]

[repos."owner/app".python-deps]
source = "repo"
groups = ["dev"]
allow_source_distributions = true
allowed_sdist_packages = ["pybars3", "pymeta3"]
sdist_build_requirements = "sdist-build.txt"

[repos."owner/app".python-typecheck]
tool = "ty"
needs_env = true

[repos."owner/app".python-build]
needs_env = true
build_requirements = "build.requirements.txt"

[repos."owner/app".browser-playwright]
kind = "command"
argv = ["python", "-m", "uvicorn", "sample_app:app", "--port", "8765"]
ready_path = "/health"
env = { APP_ENV = "isolated" }
""", encoding="utf-8")
    policies = load_policies(policy_path)
    artifacts = ArtifactStore(tmp_path / "art", ArtifactLimits())
    origin, sha = _init_sample_git_repo(tmp_path)
    ws_svc, ws_id = _make_sample_ws(tmp_path, origin, sha, artifacts=artifacts)

    run_cfg = RunSettings(runner_command=("echo",), policies_path=str(policy_path), data_dir=str(tmp_path / "runs"))
    queued_headers: list[dict] = []
    job_svc = JobService(run_cfg, artifacts=artifacts)
    job_svc.enqueue = lambda record, qj: (queued_headers.append(qj.header), job_svc.store.save(record))

    sub = submit_workspace_run(
        "owner/app", ws_id, 0, workspaces=ws_svc, service=job_svc, policies=policies,
        owner="alice", cfg=run_cfg, profile="python-pytest", selectors=["tests/test_ok.py"],
        extra_args=["--no-cov", "-q"], reset_dep_cache=True,
    )
    assert sub["status"] == "queued"
    assert len(queued_headers) == 1
    hdr = queued_headers[0]
    assert hdr["extra_args"] == ["--no-cov", "-q"]
    assert hdr["reset_dep_cache"] is True
    assert hdr["python_deps"]["requires_python"] == ">=3.12"
    assert "pybars3==0.9.7" in hdr["requirements"]

    # python-build uses the pinned build_requirements separately (wheel-only by default, pytest not required)
    sub_build = submit_workspace_run(
        "owner/app", ws_id, 0, workspaces=ws_svc, service=job_svc, policies=policies,
        owner="alice", cfg=run_cfg, profile="python-build",
    )
    assert sub_build["status"] == "queued"
    bhdr = queued_headers[1]
    assert "hatchling==1.27.0" in bhdr["requirements"]
    assert bhdr["python_deps"]["kind"] == "build_requirements"
    assert bhdr["python_deps"]["only_binary"] is True
    assert bhdr["python_deps"]["require_pytest"] is False

    # Record a simulated setup_error for this repo and verify capabilities reports it honestly
    job_svc.mutate(sub["run_id"], lambda r: r.update({
        "status": "setup_error",
        "result": {
            "status": "setup_error",
            "failure": {"kind": "dependency_installation", "message": "Pip exited with status 1: pybars3"},
            "environment": {"cache": {"status": "failed"}},
        },
    }))
    cfg = Settings(
        github_token=None, github_api_url="https://api.github.com", auth_token=None,
        default_max_diff_lines=500, default_max_diff_bytes=1048576,
        allowed_repositories=("owner/app",), testing=run_cfg,
        workspaces=WorkspaceSettings(data_dir=str(tmp_path / "ws")),
    )
    facts = {
        "state": "ok",
        "facts": {
            "image": {
                "ok": True,
                "pythons": [{"version": "3.12.3", "executable": "/usr/bin/python"}],
                "tools": {"python": True, "ty": True, "mypy": False, "python-build": True, "playwright": True, "playwright-test": True, "chromium": True},
            }
        },
    }
    cap = capabilities.describe(
        cfg, policies=policies, service=job_svc, remote=False, principal="alice",
        repo="owner/app", probe=True, workspaces_enabled=True, runner_facts=facts,
    )
    assert cap["available_pythons"] == [{"version": "3.12.3", "executable": "/usr/bin/python"}]
    assert cap["repository_policy"]["build_requirements_configured"] is True
    assert cap["engineering_readiness"]["dependency_preparation"]["status"] == "configured"
    assert cap["engineering_readiness"]["dependency_preparation"]["last_setup_error"]["historical"] is True
    assert cap["engineering_readiness"]["building"]["status"] == "ready"
    assert cap["engineering_readiness"]["building"]["workflow_verified"] is None
    assert cap["engineering_readiness"]["verification_summary"]["dep_env_prepared"] is None
    assert cap["engineering_readiness"]["verification_summary"]["workflow_verified"] is None
    tc_prof = {p["name"]: p for p in cap["execution_profiles"]}["python-typecheck"]
    assert tc_prof["installed_on_runner"] is True


def test_source_distribution_security_boundaries_and_build_contract(tmp_path):
    # Wheel-only is strict default: repo without allow_source_distributions fails on sdist-only deps
    p_default = tmp_path / "p_default.toml"
    p_default.write_text("""
[repos."owner/strict"]
profile = "python-pytest"
test_dirs = ["tests"]
profiles = ["python-pytest"]

[repos."owner/strict".python-deps]
source = "repo"
groups = ["dev"]
""", encoding="utf-8")
    pols = load_policies(p_default)
    assert pols["owner/strict"].extra["python-deps"]["only_binary"] is True
    assert pols["owner/strict"].extra["python-deps"]["allow_source_distributions"] is False

    # Contradictory policy setting only_binary=false without allow_source_distributions=true is rejected
    p_bad = tmp_path / "p_bad.toml"
    p_bad.write_text("""
[repos."owner/bad"]
profile = "python-pytest"
test_dirs = ["tests"]
[repos."owner/bad".python-deps]
source = "repo"
groups = ["dev"]
only_binary = false
""", encoding="utf-8")
    with pytest.raises(ProfileError, match="allow_source_distributions=true"):
        load_policies(p_bad)

    # allowed_sdist_packages without allow_source_distributions=true is rejected
    p_bad2 = tmp_path / "p_bad2.toml"
    p_bad2.write_text("""
[repos."owner/bad2"]
profile = "python-pytest"
test_dirs = ["tests"]
[repos."owner/bad2".python-deps]
source = "repo"
groups = ["dev"]
allowed_sdist_packages = ["pybars3"]
""", encoding="utf-8")
    with pytest.raises(ProfileError, match="allow_source_distributions=true"):
        load_policies(p_bad2)

    # Build requirements file path traversal outside policy directory is rejected
    p_bad3 = tmp_path / "p_bad3.toml"
    p_bad3.write_text("""
[repos."owner/bad3"]
profile = "python-build"
test_dirs = ["tests"]
requirements = "req.txt"
[repos."owner/bad3".python-build]
build_requirements = "../outside.txt"
""", encoding="utf-8")
    (tmp_path / "req.txt").write_text("pytest==8.3.5\n", encoding="utf-8")
    with pytest.raises(ProfileError, match="beside the policy file"):
        load_policies(p_bad3)

    with pytest.raises(ProfileError, match="hash every package"):
        validate_requirements("setuptools==80.9.0\n", require_pytest=False, require_hashes=True)
    with pytest.raises(ProfileError, match="at least one package"):
        validate_requirements("# empty lock\n", require_pytest=False, require_hashes=True)


def test_python_build_verification_failure_is_a_failed_run():
    artifact = {"name": "demo-1.0-py3-none-any.whl", "kind": "wheel", "artifact_valid": True,
                "offline_install_ok": False, "installed_metadata_ok": False, "isolated_install_ok": False}
    report = {"harness": 1, "kind": "builder", "exit": 1, "build_command_exit": 0,
              "build_artifacts": [artifact], "build_verification_ok": False}
    result = classify_command({"report": report}, "python-build")
    assert result["status"] == "failed"
    assert result["failure"]["kind"] == "artifact_verification_failed"
    assert result["execution"]["build_command_exit"] == 0
    assert result["execution"]["build_artifacts"][0]["offline_install_ok"] is False
    assert classify_command({"report": {"harness": 1, "kind": "builder", "exit": 0}}, "python-build")["status"] == "failed"


def test_capability_current_evidence_requires_exact_provenance(tmp_path, monkeypatch):
    repo = "owner/app"
    policy_path = tmp_path / "policy.toml"
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("pytest==8.3.5\n")
    policy_path.write_text('[repos."owner/app"]\nprofile = "python-pytest"\ntest_dirs = ["tests"]\n'
                           'requirements = "requirements.txt"\n')
    run_cfg = RunSettings(runner_command=("echo",), policies_path=str(policy_path), data_dir=str(tmp_path / "runs"))
    cfg = Settings(github_token=None, github_api_url="https://api.github.com", auth_token=None,
                   default_max_diff_lines=500, default_max_diff_bytes=1048576,
                   allowed_repositories=(repo,), testing=run_cfg)
    service = JobService(run_cfg)
    service.store.directory.mkdir(parents=True)
    revision, tree, image, contract = "1" * 40, "2" * 40, "3" * 64, "4" * 64
    monkeypatch.setattr(capabilities, "source_revision", lambda: {"revision": revision})
    policies = load_policies(policy_path)

    def store(status, created_at, *, owner="alice", provenance=True):
        run_id = new_run_id()
        record = {"run_id": run_id, "repo": repo, "owner": owner, "profile": "python-pytest", "status": status,
                  "timestamps": {"created_at": created_at},
                  "trees": {"effective_tree": tree},
                  "requirements_sha256": policies[repo].requirements_sha256,
                  "result": {"runner": {"image_id": image, "execution_contract_sha256": contract},
                             "environment": {"cache_status": "miss"}}}
        if status == "setup_error":
            record["result"]["failure"] = {"kind": "prepare", "message": "A required wheel is unavailable."}
            record["result"]["environment"]["cache_status"] = "failed"
        if provenance:
            record["control_plane_revision"] = revision
            record["execution_policy_sha256"] = policies[repo].execution_digest()
        service.store.save(record)
        return run_id

    def describe(*, source_tree=tree, image_id=image, runner_contract=contract, probe=True, owner="alice"):
        facts = {"state": "ok", "facts": {"image": {"full_id": image_id, "tools": {"python": True}},
                                        "execution_contract_sha256": runner_contract}}
        return capabilities.describe(
            cfg, policies=load_policies(policy_path), service=service, remote=True, principal=owner,
            repo=repo, detailed=True, runner_facts=facts if probe else None, source_tree=source_tree,
        )["engineering_readiness"]

    store("passed", 1, provenance=False)
    assert describe()["verification_summary"]["verified_profiles"] == []
    assert describe()["verification_summary"]["historical_verified_profiles"] == ["python-pytest"]
    store("passed", 2)
    assert describe()["verification_summary"]["verified_profiles"] == ["python-pytest"]
    assert describe()["dependency_preparation"]["env_prepared"] is True
    for changed in ({"source_tree": None}, {"source_tree": "5" * 40}, {"probe": False}, {"owner": "bob"},
                    {"image_id": "6" * 64}, {"runner_contract": "7" * 64}):
        assert describe(**changed)["verification_summary"]["verified_profiles"] == []
    monkeypatch.setattr(capabilities, "source_revision", lambda: {"revision": "8" * 40})
    assert describe()["verification_summary"]["verified_profiles"] == []
    monkeypatch.setattr(capabilities, "source_revision", lambda: {"revision": revision})
    requirements.write_text("pytest==8.4.0\n")
    assert describe()["verification_summary"]["verified_profiles"] == []
    requirements.write_text("pytest==8.3.5\n")
    policy_path.write_text(policy_path.read_text() + 'source_exclude_prefixes = ["vendor"]\n')
    assert describe()["verification_summary"]["verified_profiles"] == []
    policy_path.write_text(policy_path.read_text().split("source_exclude_prefixes", 1)[0])

    failure = store("setup_error", 3)
    store("passed", 4, owner="bob")
    readiness = describe()
    assert readiness["dependency_preparation"]["status"] == "setup_error"
    assert readiness["dependency_preparation"]["last_setup_error"]["run_id"] == failure
    assert readiness["verification_summary"]["workflow_verified"] is False
    assert readiness["verification_summary"]["latest_profile_evidence"]["python-pytest"]["run_id"] == failure
    store("passed", 5)
    assert describe()["verification_summary"]["workflow_verified"] is True
