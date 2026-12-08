"""Tests for RG-03 remote execution architecture (RG-301..RG-306) and docs-validate (RG-503)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import threading
import time

import pytest

from remotegear import dep_cache, docs_validate, harness, sandbox
from remotegear.config import RunSettings, WorkspaceSettings
from remotegear.errors import ValidationError
from remotegear.jobs import JobService, classify_command
from remotegear.profile import (
    DOCS_VALIDATE_PROFILE,
    NODE_SYNTAX_PROFILE,
    PYTHON_SYNTAX_PROFILE,
    REPO_TASK_PROFILE,
    SANDBOX_EXEC_PROFILE,
    ProfileError,
    load_policies,
    validate_sandbox_exec_request,
    validate_task_request,
)
from remotegear.run_tests import submit_workspace_run
from remotegear.workspace import WorkspaceService


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
    ).decode().strip()


def _make_workspace(tmp_path: Path, files: dict[str, str]) -> tuple[WorkspaceService, str]:
    src = tmp_path / "src_repo"
    src.mkdir()
    _git(src, "init", "-q", "--initial-branch=main")
    for rel, content in files.items():
        target = src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(src, "add", ".")
    _git(src, "commit", "-qm", "init")
    sha = _git(src, "rev-parse", "HEAD")

    svc = WorkspaceService(WorkspaceSettings(data_dir=str(tmp_path / "ws"), min_free_bytes=16 * 1024 * 1024))

    def populate(repo):
        _git(repo.path, "-c", "protocol.file.allow=always", "fetch", "-q", str(src), "main:refs/remotegear/head")
        return _git(repo.path, "rev-parse", f"{sha}^{{tree}}")

    rec = svc.create(owner="local", repo="owner/repo", source={"kind": "branch", "branch": "main", "head_sha": sha},
                     populate=populate, pr=None)
    return svc, rec["workspace_id"]


def test_rg301_classification_distinguishes_missing_tools_no_targets_and_failures():
    # Missing executable (exit 127) -> setup_error, NOT generic test failure
    out = classify_command({
        "runner": {"engine": "podman"},
        "sandbox": {"container_seconds": 0.2},
        "report": {"harness": 1, "kind": "linter", "exit": 127, "log": {"head": "ruff: command not found", "tail": ""}},
    }, "python-lint")
    assert out["status"] == "setup_error" and out["failure"]["kind"] == "missing_executable"

    # Missing python module -> setup_error / unavailable_dependencies
    out_dep = classify_command({
        "runner": {"engine": "podman"},
        "sandbox": {"container_seconds": 0.2},
        "report": {"harness": 1, "kind": "typechecker", "exit": 1, "log": {"head": "No module named mypy", "tail": ""}},
    }, "python-typecheck")
    assert out_dep["status"] == "setup_error" and out_dep["failure"]["kind"] == "unavailable_dependencies"

    # Syntax check matching zero files -> no_tests_collected (never false-positive passed)
    out_empty = classify_command({
        "runner": {"engine": "podman"},
        "sandbox": {"container_seconds": 0.1},
        "report": {"harness": 1, "kind": "syntax", "exit": 2, "targets_checked": 0, "diagnostics": [], "log": {"head": "", "tail": ""}},
    }, PYTHON_SYNTAX_PROFILE)
    assert out_empty["status"] == "no_tests_collected" and out_empty["failure"]["kind"] == "no_targets_checked"

    # c-test with "No tests were found" even at exit 0 -> no_tests_collected
    out_ctest = classify_command({
        "runner": {"engine": "podman"},
        "sandbox": {"container_seconds": 0.1},
        "report": {"harness": 1, "kind": "c_test", "exit": 0, "log": {"head": "No tests were found!!!", "tail": ""}},
    }, "c-test")
    assert out_ctest["status"] == "no_tests_collected"

    # sandbox-exec exit 0 -> completed (not formal test passed!)
    out_exec = classify_command({
        "runner": {"engine": "podman"},
        "sandbox": {"container_seconds": 0.1},
        "report": {"harness": 1, "kind": "sandbox_exec", "exit": 0, "argv": ["python3", "-c", "print(1)"],
                   "log": {"head": "1\n", "tail": "1\n"}},
    }, SANDBOX_EXEC_PROFILE)
    assert out_exec["status"] == "completed"
    assert out_exec["execution"]["command_succeeded"] is True


def test_rg302_repo_tasks_policy_and_header_validation(tmp_path):
    (tmp_path / "req.txt").write_text("pytest==9.2.0\n")
    policy_path = tmp_path / "policy.toml"
    policy_path.write_text(
        '[repos."owner/repo"]\n'
        'requirements = "req.txt"\n'
        '[repos."owner/repo".tasks.release_check]\n'
        'argv = ["make", "release-check"]\n'
        'cwd = "sub"\n'
        'timeout_seconds = 90\n'
        'memory_mib = 512\n'
        '[repos."owner/repo".tasks.pytest_custom]\n'
        'argv = ["python3", "-m", "pytest"]\n'
        'allow_extra_args = true\n'
        'max_extra_args = 2\n'
        'needs_env = true\n'
    )
    policies = load_policies(policy_path)
    pol = policies["owner/repo"]
    assert REPO_TASK_PROFILE in pol.profiles

    req = validate_task_request(pol, "release_check")
    assert req["argv"] == ["make", "release-check"] and req["cwd"] == "sub" and req["memory_mib"] == 512

    with pytest.raises(ProfileError, match="does not accept extra arguments"):
        validate_task_request(pol, "release_check", extra_args=["--verbose"])

    req2 = validate_task_request(pol, "pytest_custom", extra_args=["-k", "test_ok"])
    assert req2["argv"] == ["python3", "-m", "pytest", "-k", "test_ok"]

    with pytest.raises(ProfileError, match="at most 2"):
        validate_task_request(pol, "pytest_custom", extra_args=["a", "b", "c"])

    # Runner re-validates task header
    cfg = sandbox.RunnerConfig(image="a" * 64, root=tmp_path / "r", memory_mib=1024)
    job = sandbox.validate_header(cfg, {
        "schema": 1, "job_id": "test-" + "1" * 32, "repo": "owner/repo",
        "profile": REPO_TASK_PROFILE, "profile_version": "1", "timeout_seconds": 60,
        "test_dirs": ["tests"], "task_name": "release_check", "argv": ["make", "release-check"], "cwd": "sub", "memory_mib": 512,
    })
    assert job["argv"] == ["make", "release-check"] and job["memory_mib"] == 512

    with pytest.raises(sandbox.SetupError, match="Executable name"):
        sandbox.validate_header(cfg, {
            "schema": 1, "job_id": "test-" + "1" * 32, "repo": "owner/repo",
            "profile": REPO_TASK_PROFILE, "profile_version": "1", "timeout_seconds": 60,
            "test_dirs": ["tests"], "task_name": "bad", "argv": ["/bin/sh", "-c", "id"],
        })


def test_rg303_sandbox_exec_disabled_by_default_and_enforces_allowlist(tmp_path):
    (tmp_path / "req.txt").write_text("pytest==9.2.0\n")
    p_disabled = tmp_path / "disabled.toml"
    p_disabled.write_text(
        '[repos."owner/repo"]\n'
        'requirements = "req.txt"\n'
        'profiles = ["sandbox-exec"]\n'  # must NOT silently enable sandbox-exec!
    )
    pol_disabled = load_policies(p_disabled)["owner/repo"]
    assert SANDBOX_EXEC_PROFILE not in pol_disabled.profiles
    with pytest.raises(ProfileError, match="disabled by maintainer policy"):
        validate_sandbox_exec_request(pol_disabled, ["python3", "-c", "print(1)"])

    p_enabled = tmp_path / "enabled.toml"
    p_enabled.write_text(
        '[repos."owner/repo"]\n'
        'requirements = "req.txt"\n'
        '[repos."owner/repo".sandbox-exec]\n'
        'enabled = true\n'
        'allowed_executables = ["python3", "node"]\n'
        'max_timeout_seconds = 60\n'
    )
    pol_enabled = load_policies(p_enabled)["owner/repo"]
    assert SANDBOX_EXEC_PROFILE in pol_enabled.profiles

    cmd_req = validate_sandbox_exec_request(pol_enabled, ["python3", "-c", "print('hi')"], timeout_seconds=30)
    assert cmd_req["argv"] == ["python3", "-c", "print('hi')"] and cmd_req["timeout_seconds"] == 30

    script_req = validate_sandbox_exec_request(pol_enabled, script="console.log(42)\n", script_language="node")
    assert script_req["argv"] == ["node", "/in/repro_script.mjs"]
    assert script_req["script"]["language"] == "node"

    with pytest.raises(ProfileError, match="not permitted"):
        validate_sandbox_exec_request(pol_enabled, ["bash", "-c", "whoami"])
    with pytest.raises(ProfileError, match="between 1 and 60"):
        validate_sandbox_exec_request(pol_enabled, ["python3", "-V"], timeout_seconds=999)


def test_rg304_node_deps_policy_and_isolated_cache_keys(tmp_path):
    (tmp_path / "req.txt").write_text("pytest==9.2.0\n")
    (tmp_path / "pkg.json").write_text('{"name":"demo","version":"1.0.0"}\n')
    (tmp_path / "pkg-lock.json").write_text('{"lockfileVersion":3,"packages":{}}\n')
    p = tmp_path / "policy.toml"
    p.write_text(
        '[repos."owner/repo"]\n'
        'requirements = "req.txt"\n'
        'profiles = ["node-test", "node-build"]\n'
        '[repos."owner/repo".node-deps]\n'
        'manager = "npm"\n'
        'package_json = "pkg.json"\n'
        'lockfile = "pkg-lock.json"\n'
    )
    pol = load_policies(p)["owner/repo"]
    nd = pol.extra["node-deps"]
    assert nd["manager"] == "npm" and nd["allow_lifecycle_scripts"] is False

    # Cache keys are isolated across repos, ecosystems, and managers
    id_py = dep_cache.EnvIdentity("owner/repo", nd["sha256"], "3.12.3", "img1", "1", "linux/amd64", ecosystem="python", manager="pip")
    id_npm = dep_cache.EnvIdentity("owner/repo", nd["sha256"], "3.12.3", "img1", "1", "linux/amd64", ecosystem="node", manager="npm")
    id_pnpm = dep_cache.EnvIdentity("owner/repo", nd["sha256"], "3.12.3", "img1", "1", "linux/amd64", ecosystem="node", manager="pnpm")
    id_other = dep_cache.EnvIdentity("other/repo", nd["sha256"], "3.12.3", "img1", "1", "linux/amd64", ecosystem="node", manager="npm")
    assert len({id_py.key(), id_npm.key(), id_pnpm.key(), id_other.key()}) == 4

    # dep_cache.acquire supports node_modules directory cleanly
    root = tmp_path / "cache"
    def prep_node(tmp: Path) -> dict:
        (tmp / "node_modules" / "pkg").mkdir(parents=True, exist_ok=True)
        (tmp / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n")
        return {"manager": "npm"}

    with dep_cache.acquire(root, id_npm, prep_node) as h1:
        assert h1.cache_status == "miss" and (h1.path / "node_modules" / "pkg" / "index.js").is_file()
    with dep_cache.acquire(root, id_npm, prep_node) as h2:
        assert h2.cache_status == "hit" and h2.key == h1.key


def test_rg305_completion_waiting_progress_waiting_and_idempotency(tmp_path):
    ws_svc, ws_id = _make_workspace(tmp_path, {"tests/test_ok.py": "def test_ok():\n    assert True\n"})
    (tmp_path / "req.txt").write_text("pytest==9.2.0\n")
    (tmp_path / "policy.toml").write_text('[repos."owner/repo"]\nrequirements = "req.txt"\nprofiles = ["python-syntax"]\n')
    policies = load_policies(tmp_path / "policy.toml")

    calls = 0
    gate = threading.Event()

    def fast_or_gated_runner(job, cancel):
        nonlocal calls
        calls += 1
        if job.on_progress:
            job.on_progress({"type": "phase", "phase": "executing", "message": "working"})
        gate.wait(timeout=5.0)
        return {
            "runner": {"engine": "podman"},
            "sandbox": {"container_seconds": 0.05},
            "report": {"harness": 1, "kind": "syntax", "exit": 0, "targets_checked": 1, "diagnostics": [],
                       "log": {"head": "", "tail": ""}},
        }

    cfg = RunSettings(runner_command=("true",), policies_path=str(tmp_path / "policy.toml"), data_dir=str(tmp_path / "runs"))
    svc = JobService(cfg, runner=fast_or_gated_runner)
    try:
        # 1. Fast job with wait_seconds returns terminal result directly in submission response
        gate.set()
        res1 = submit_workspace_run(
            "owner/repo", ws_id, 0, workspaces=ws_svc, service=svc, policies=policies, owner="local", cfg=cfg,
            profile=PYTHON_SYNTAX_PROFILE, wait_seconds=5.0, wait_mode="completion", idempotency_key="key-1",
        )
        assert res1["status"] == "passed"
        assert res1["wait"]["reached_terminal"] is True
        assert calls == 1

        # 2. Idempotent replay returns same run_id without duplicate execution
        res1_replay = submit_workspace_run(
            "owner/repo", ws_id, 0, workspaces=ws_svc, service=svc, policies=policies, owner="local", cfg=cfg,
            profile=PYTHON_SYNTAX_PROFILE, wait_seconds=5.0, wait_mode="completion", idempotency_key="key-1",
        )
        assert res1_replay["run_id"] == res1["run_id"]
        assert res1_replay["idempotent_replay"] is True
        assert calls == 1

        # 3. Conflicting request with same idempotency_key is rejected
        with pytest.raises(ValidationError, match="different workspace_run"):
            submit_workspace_run(
                "owner/repo", ws_id, 0, workspaces=ws_svc, service=svc, policies=policies, owner="local", cfg=cfg,
                profile=PYTHON_SYNTAX_PROFILE, selectors=["tests"], idempotency_key="key-1",
            )

        # 4. Long job returns durable run_id when wait expires and stays alive to finish
        gate.clear()
        res2 = submit_workspace_run(
            "owner/repo", ws_id, 0, workspaces=ws_svc, service=svc, policies=policies, owner="local", cfg=cfg,
            profile=PYTHON_SYNTAX_PROFILE, wait_seconds=0.15, wait_mode="completion", idempotency_key="key-2",
        )
        assert res2["status"] in {"queued", "running"}
        assert res2["wait"]["reached_terminal"] is False
        gate.set()
        rec, _ = svc.get_progress_or_wait(res2["run_id"], "local", wait_seconds=5.0, wait_mode="completion")
        assert rec["status"] == "passed"
    finally:
        gate.set()
        svc.shutdown()


def test_rg306_profile_specific_resource_limits_never_exceed_host_ceiling(tmp_path):
    cfg = sandbox.RunnerConfig(image="a" * 64, root=tmp_path, cpus=2.0, memory_mib=4096, pids=512, work_mib=1024, tmp_mib=512)
    light = sandbox._effective_limits(cfg, {"kind": "syntax"})
    assert light["tier"] == "lightweight" and light["memory_mib"] == 512 and light["cpus"] == 1.0 and light["pids"] == 128

    std = sandbox._effective_limits(cfg, {"kind": "pytest"})
    assert std["tier"] == "standard" and std["memory_mib"] == 4096 and std["cpus"] == 2.0

    lowered = sandbox._effective_limits(cfg, {"kind": "repo_task", "memory_mib": 1024})
    assert lowered["tier"] == "standard" and lowered["memory_mib"] == 1024

    heavy = sandbox._effective_limits(cfg, {"kind": "browser"})
    assert heavy["tier"] == "heavy" and heavy["memory_mib"] == 4096

    # Requested task memory above host ceiling is clamped to host ceiling
    capped = sandbox._effective_limits(cfg, {"kind": "repo_task", "memory_mib": 99999})
    assert capped["memory_mib"] == cfg.memory_mib


def test_rg503_docs_validate_checks_structure_links_assets_alerts_collapsible_and_anchors(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "logo.png").write_bytes(b"\x89PNG\r\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("# Setup Guide\n\n## Install Steps\n\nReady.\n")
    (tmp_path / "README.md").write_text(
        "# Project\n\n"
        "> [!NOTE]\n"
        "> Helpful note.\n\n"
        "<details>\n<summary>Details</summary>\n\n"
        "See [Install](docs/guide.md#install-steps), [Self](#project), and [External](https://example.com/x).\n"
        "![Logo](assets/logo.png)\n\n"
        "```mermaid\ngraph LR\n  A --> B\n```\n"
        "</details>\n"
    )
    ok = docs_validate.validate_markdown_tree(tmp_path)
    assert ok["files_checked"] == 2 and ok["errors_count"] == 0
    assert ok["external_links_count"] == 1 and ok["external_links_verified"] is False
    assert ok["mermaid_blocks_count"] == 1 and ok["mermaid_syntax_verified"] is False
    assert ok["alerts_checked"] == 1 and ok["limitations"]

    # Broken doc: invalid alert, missing asset, broken anchor, unclosed details & code fence
    (tmp_path / "docs" / "broken.md").write_text(
        "# Broken\n"
        "> [!BOGUS]\n"
        "![Missing](assets/nope.png)\n"
        "[Bad anchor](guide.md#nonexistent)\n"
        "[Escape](../../etc/passwd)\n"
        "<details>\n<summary>Open\n"
        "```python\nprint(1)\n"
    )
    bad = docs_validate.validate_markdown_tree(tmp_path, ("docs/broken.md",))
    codes = {e["code"] for e in bad["errors"]}
    assert {"invalid_github_alert", "missing_local_asset", "broken_cross_file_anchor",
            "link_escapes_repo", "unclosed_details", "unclosed_summary", "unclosed_code_fence"} <= codes


def test_node_deps_security_validation_rejects_malicious_lockfiles_and_urls() -> None:
    """Regression for audit finding D-1: lockfile/package.json security validation on control plane and runner."""
    from remotegear.profile import ProfileError, validate_node_deps_spec
    from remotegear.sandbox import _validate_node_deps_header

    good_pkg = json.dumps({"name": "demo", "version": "1.0.0", "dependencies": {"ms": "2.1.3"}})
    good_lock = json.dumps({
        "name": "demo",
        "lockfileVersion": 3,
        "packages": {
            "node_modules/ms": {
                "version": "2.1.3",
                "resolved": "https://registry.npmjs.org/ms/-/ms-2.1.3.tgz",
            }
        },
    })
    parsed = validate_node_deps_spec("npm", good_pkg, good_lock)
    assert parsed["manager"] == "npm"
    # Registry URL must affect cache identity sha256
    parsed_custom = validate_node_deps_spec(
        "npm", good_pkg,
        good_lock.replace("registry.npmjs.org", "npm.example.com"),
        registry_url="https://npm.example.com",
    )
    assert parsed["sha256"] != parsed_custom["sha256"]

    # Rejects local file:, git+, http://, path traversal in package.json
    for bad_spec in ("file:../escape", "git+https://evil.example/repo.git", "http://registry.npmjs.org/a.tgz", "github:evil/pkg", "link:./local"):
        bad_pkg = json.dumps({"name": "demo", "dependencies": {"evil": bad_spec}})
        with pytest.raises(ProfileError):
            validate_node_deps_spec("npm", bad_pkg, good_lock)

    # Rejects untrusted tarball host, private/metadata IP, embedded credentials, and symlinked packages in package-lock.json
    for bad_resolved in (
        "https://evil.attacker.com/ms.tgz",
        "https://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/ms.tgz",
        "https://user:secret@registry.npmjs.org/ms.tgz",
        "http://registry.npmjs.org/ms.tgz",
    ):
        bad_lock = json.dumps({"packages": {"node_modules/ms": {"resolved": bad_resolved}}})
        with pytest.raises(ProfileError):
            validate_node_deps_spec("npm", good_pkg, bad_lock)
        with pytest.raises(ProfileError):
            _validate_node_deps_header({"manager": "npm", "package_json": good_pkg, "lockfile": bad_lock})

    link_lock = json.dumps({"packages": {"node_modules/local": {"link": True}}})
    with pytest.raises(ProfileError):
        validate_node_deps_spec("npm", good_pkg, link_lock)

    # Rejects malicious pnpm-lock.yaml URLs and schemes
    for bad_pnpm in (
        "packages:\n  evil:\n    resolution: {tarball: https://evil.example/a.tgz}\n",
        "packages:\n  evil:\n    resolution: {directory: ../../etc}\n",
        "packages:\n  evil:\n    resolution: {type: git, repo: git+ssh://git@github.com/a/b.git}\n",
        "packages:\n  evil:\n    resolution: {tarball: http://169.254.169.254/x.tgz}\n",
    ):
        with pytest.raises(ProfileError):
            validate_node_deps_spec("pnpm", good_pkg, bad_pnpm)


@pytest.mark.parametrize("bad_url", [
    "https://127.0.0.1/",
    "https://127.0.0.2/pkg.tgz",
    "https://[::1]/",
    "https://10.0.0.1/",
    "https://172.16.0.1/",
    "https://192.168.1.1/",
    "https://[fc00::1]/",
    "https://[fd12:3456::1]/",
    "https://169.254.169.254/latest/meta-data/",
    "https://[fe80::1]/",
    "https://100.64.0.1/",
    "https://100.127.255.254/",
    "https://[::ffff:127.0.0.1]/",
    "https://[::ffff:7f00:1]/",
    "https://[::ffff:169.254.169.254]/",
    "https://[::ffff:100.64.0.1]/",
    "https://[::ffff:10.0.0.1]/",
    "https://[64:ff9b::127.0.0.1]/",
    "https://[64:ff9b::a9fe:a9fe]/",
    "https://[64:ff9b:1::10.0.0.1]/",
    "https://127.1/",
    "https://127.0.1/",
    "https://0x7f000001/",
    "https://0177.0.0.1/",
    "https://2130706433/",
    "https://169.254.43518/",
    "https://0x7f.1/",
    "https://0/",
    "https://0.0.0.0/",
    "https://2852039166/",
    "https://1.1.1.1/",
    "https://localhost/",
    "https://localhost.localdomain/",
    "https://metadata/",
    "https://metadata.google.internal/",
    "https://metadata.azure.internal/",
    "https://redis.internal/",
    "https://printer.local/",
    "https://db.corp/",
    "https://app.lan/",
    "https://registry.npmjs.org:8443/",
    "https://registry.npmjs.org\\@evil.example/",
    "https://[fe80::1%25eth0]/",
])
def test_dep2_dep3_registry_validation_rejects_prohibited_ips_and_hosts(bad_url: str) -> None:
    """Regressions for DEP-2 and DEP-3: ProfileError not swallowed and alternative/non-global IPs rejected."""
    from remotegear.profile import ProfileError, _validate_https_host, validate_node_deps_spec

    with pytest.raises(ProfileError):
        _validate_https_host(bad_url, label="node-deps.registry_url")
    with pytest.raises(ProfileError):
        _validate_https_host(bad_url, allowed_hosts={"registry.npmjs.org"}, label="tarball")

    pkg = json.dumps({"name": "demo", "version": "1.0.0", "dependencies": {"ms": "2.1.3"}})
    lock = json.dumps({"packages": {"node_modules/ms": {"version": "2.1.3"}}})
    with pytest.raises(ProfileError):
        validate_node_deps_spec("npm", pkg, lock, registry_url=bad_url)


def test_dep1_provision_firewall_restricts_dns_ports_and_blocks_v4mapped_nat64() -> None:
    """Regression for DEP-1: provision.sh permits DNS only on port 53 and drops IPv4-mapped/NAT64/CGNAT."""
    script = (Path(__file__).resolve().parents[1] / "deploy" / "runner" / "provision.sh").read_text(encoding="utf-8")
    assert 'dns_set="127.0.0.0/8"' not in script
    assert "udp dport 53 accept" in script
    assert "tcp dport 53 accept" in script
    for cidr in ("0.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16", "127.0.0.0/8", "::ffff:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48", "fc00::/7", "fe80::/10"):
        assert cidr in script


def test_dep4_egress_allowlist_proxy_and_network_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression for DEP-4: dependency prep containers use --network=none and proxy enforces host + DNS IP checks."""
    import socket
    from remotegear.sandbox import ImageInfo, RunnerConfig, _EgressAllowlistProxy, _container_args, _resolve_validated_endpoints

    cfg = RunnerConfig(image="a" * 64, root=tmp_path)
    img = ImageInfo("a" * 64, "a" * 64, None, "linux/amd64", "3.12.0")
    prep_args = _container_args(
        cfg, "rg-prep-test", img, test=False, workspace="job-1",
        mounts=[], timeout=60, memory_mib=512, tmpfs=[], env={}, command=["/in/harness.py", "prep"],
    )
    assert "--network=none" in prep_args

    # DNS validation rejects any resolution returning forbidden/mapped/NAT64/CGNAT IPs, including mixed sets
    for bad_ips in (
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["100.64.0.1"],
        ["::ffff:127.0.0.1"],
        ["64:ff9b::127.0.0.1"],
        ["93.184.216.34", "127.0.0.1"],
    ):
        monkeypatch.setattr(
            socket, "getaddrinfo",
            lambda h, p, f=0, t=0, _ips=bad_ips: [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p)) for ip in _ips],
        )
        with pytest.raises(PermissionError):
            _resolve_validated_endpoints("registry.npmjs.org", 443)

    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda h, p, f=0, t=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p))],
    )
    endpoints = _resolve_validated_endpoints("registry.npmjs.org", 443)
    assert endpoints[0][3][0] == "93.184.216.34"

    # Real Unix socket proxy rejects non-CONNECT, non-443, non-allowlisted redirects, and IP literals
    import tempfile
    with tempfile.TemporaryDirectory(prefix="rgpxt-") as short_dir:
        sock_path = Path(short_dir) / "e.sock"
        with _EgressAllowlistProxy(sock_path, frozenset({"registry.npmjs.org"})):
            for req in (
                b"GET http://registry.npmjs.org/ HTTP/1.1\r\nHost: registry.npmjs.org\r\n\r\n",
                b"CONNECT evil.example:443 HTTP/1.1\r\nHost: evil.example:443\r\n\r\n",
                b"CONNECT registry.npmjs.org:80 HTTP/1.1\r\nHost: registry.npmjs.org:80\r\n\r\n",
                b"CONNECT 127.0.0.1:443 HTTP/1.1\r\nHost: 127.0.0.1:443\r\n\r\n",
                b"CONNECT 169.254.169.254:443 HTTP/1.1\r\nHost: 169.254.169.254:443\r\n\r\n",
                b"CONNECT [::ffff:127.0.0.1]:443 HTTP/1.1\r\nHost: [::ffff:127.0.0.1]:443\r\n\r\n",
            ):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                    cli.settimeout(5)
                    cli.connect(str(sock_path))
                    cli.sendall(req)
                    resp = cli.recv(4096)
                    assert resp.startswith(b"HTTP/1.1 403 Forbidden"), (req, resp)
