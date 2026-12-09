"""Real rootless Podman qualification for RemoteGear v0.1.0 execution profiles, Node dep prep, and sandbox security.

Skipped unless REMOTEGEAR_TEST_RUNNER_IMAGE (or ODYTOR_TEST_RUNNER_IMAGE) names a pinned local image ID.
Executes real containers through remotegear.sandbox and remotegear.jobs with zero mocks.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import textwrap
import time
from pathlib import Path

import pytest

from remotegear import sandbox
from remotegear.config import RunSettings
from remotegear.jobs import JobService, QueuedJob, classify, classify_command, classify_node, new_run_id
from remotegear.profile import (
    PROFILES,
    PROFILE_VERSION,
    load_policies,
    validate_node_deps_spec,
)

IMAGE = os.environ.get("REMOTEGEAR_TEST_RUNNER_IMAGE") or os.environ.get("ODYTOR_TEST_RUNNER_IMAGE")
pytestmark = pytest.mark.skipif(
    not (IMAGE and shutil.which("podman")),
    reason="needs podman and REMOTEGEAR_TEST_RUNNER_IMAGE (a pinned local image)",
)


def _containers() -> list[str]:
    out = subprocess.run(["podman", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True).stdout.split()
    return [n for n in out if n.startswith(("rg-", "gp-"))]


def _tar_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, content in files.items():
            raw = textwrap.dedent(content).lstrip("\n").encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def _runner_env(root: Path, **overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LANG"}}
    env.update(
        REMOTEGEAR_RUNNER_IMAGE=IMAGE,
        REMOTEGEAR_RUNNER_ROOT=str(root),
        REMOTEGEAR_RUNNER_MEMORY_MIB="1536",
        REMOTEGEAR_RUNNER_CPUS="2.0",
        REMOTEGEAR_RUNNER_PIDS="256",
        REMOTEGEAR_RUNNER_MIN_FREE_MIB="256",
    )
    env.update(overrides)
    return env


def _run_raw(root: Path, header: dict, files: dict[str, str], *, timeout: int = 120) -> dict:
    source = _tar_bytes(files)
    encoded = json.dumps(header, separators=(",", ":")).encode("utf-8")
    frame = len(encoded).to_bytes(4, "big") + encoded + len(source).to_bytes(8, "big") + source
    proc = subprocess.Popen(
        [sys.executable, "-m", "remotegear.sandbox"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_runner_env(root),
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    try:
        proc.stdin.write(frame)
        proc.stdin.flush()
        # Hold stdin open until runner finishes writing stdout (closing stdin signals client disconnect / cancel!)
        out_chunks: list[bytes] = []
        deadline = time.monotonic() + timeout
        import select
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                proc.kill()
                raise TimeoutError(f"runner timed out after {timeout}s")
            ready, _, _ = select.select([proc.stdout], [], [], min(rem, 1.0))
            if ready:
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                out_chunks.append(chunk)
            elif proc.poll() is not None:
                out_chunks.append(proc.stdout.read())
                break
        stdout = b"".join(out_chunks)
        stderr = proc.stderr.read()
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.wait(timeout=15)
    assert stdout, f"runner produced no stdout; rc={proc.returncode} stderr={stderr.decode('utf-8', 'replace')}"
    return json.loads(stdout.decode("utf-8"))


def _probe_raw(root: Path) -> dict:
    encoded = json.dumps({"schema": 1, "op": "probe"}, separators=(",", ":")).encode("utf-8")
    frame = len(encoded).to_bytes(4, "big") + encoded + (0).to_bytes(8, "big")
    proc = subprocess.Popen(
        [sys.executable, "-m", "remotegear.sandbox"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_runner_env(root),
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        proc.stdin.write(frame)
        proc.stdin.flush()
        stdout = proc.stdout.read()
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.wait(timeout=15)
    return json.loads(stdout.decode("utf-8"))


@pytest.fixture(scope="module")
def runner_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("real-profiles-runner")


def test_real_probe_v2_reports_exact_installed_tools(runner_root: Path) -> None:
    raw = _probe_raw(runner_root)
    probe = raw["probe"]
    assert probe["engine_ok"] is True
    assert probe["image"]["ok"] is True
    tools = probe["image"]["tools"]
    for expected_present in ("python", "ruff", "mypy", "python-build", "node", "npm", "npx", "pnpm", "playwright", "playwright-test", "chromium", "cmake", "make", "ctest", "compiler", "clang"):
        assert tools.get(expected_present) is True, f"expected {expected_present} installed: {tools}"
    # Global eslint/tsc are intentionally absent from base image; probe v2 must NOT lie about them
    assert tools.get("eslint") is False
    assert tools.get("tsc") is False
    profs = probe["profiles"]
    assert profs["python-syntax"]["installed"] is True
    assert profs["node-syntax"]["installed"] is True
    assert profs["docs-validate"]["installed"] is True
    assert profs["python-lint"]["installed"] is True
    assert profs["python-typecheck"]["installed"] is True
    assert profs["python-build"]["installed"] is True
    assert profs["node-lint"]["installed"] is False
    assert profs["node-typecheck"]["installed"] is False


def test_real_python_node_syntax_and_docs_validate(runner_root: Path) -> None:
    # python-syntax pass & fail
    ok_py = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "python-syntax", "profile_version": PROFILES["python-syntax"],
        "test_dirs": ["tests"], "selectors": [], "timeout_seconds": 30,
    }, {"src/ok.py": "def add(a: int, b: int) -> int:\n    return a + b\n"})
    cls_ok = classify_command(ok_py, "python-syntax")
    assert cls_ok["status"] == "passed"
    assert ok_py["sandbox"]["limits"]["tier"] == "lightweight"
    assert ok_py["sandbox"]["limits"]["memory_mib"] <= 512
    assert ok_py["sandbox"]["limits"]["pids"] <= 128

    bad_py = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "python-syntax", "profile_version": PROFILES["python-syntax"],
        "test_dirs": ["tests"], "selectors": [], "timeout_seconds": 30,
    }, {"src/broken.py": "def broken(:\n    pass\n"})
    cls_bad = classify_command(bad_py, "python-syntax")
    assert cls_bad["status"] == "failed"
    assert len(cls_bad["diagnostics"]) >= 1

    # node-syntax pass & fail
    ok_js = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "node-syntax", "profile_version": PROFILES["node-syntax"],
        "test_dirs": ["tests"], "selectors": [], "timeout_seconds": 30,
    }, {"index.mjs": "export const x = 42;\n"})
    assert classify_command(ok_js, "node-syntax")["status"] == "passed"

    bad_js = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "node-syntax", "profile_version": PROFILES["node-syntax"],
        "test_dirs": ["tests"], "selectors": [], "timeout_seconds": 30,
    }, {"broken.js": "function bad( { return 1; }\n"})
    assert classify_command(bad_js, "node-syntax")["status"] == "failed"

    # docs-validate pass & fail
    ok_doc = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "docs-validate", "profile_version": PROFILES["docs-validate"],
        "test_dirs": ["tests"], "selectors": [], "timeout_seconds": 30,
    }, {"README.md": "# Title\n\n> [!NOTE]\n> Good doc.\n\nSee [Guide](guide.md#intro).\n", "guide.md": "# Guide\n\n## Intro\n"})
    cls_doc_ok = classify_command(ok_doc, "docs-validate")
    assert cls_doc_ok["status"] == "passed"

    bad_doc = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "docs-validate", "profile_version": PROFILES["docs-validate"],
        "test_dirs": ["tests"], "selectors": [], "timeout_seconds": 30,
    }, {"README.md": "# Title\n\nBroken [link](does-not-exist.md)\n"})
    cls_doc_bad = classify_command(bad_doc, "docs-validate")
    assert cls_doc_bad["status"] == "failed"
    assert any("link" in (d.get("code") or "") for d in cls_doc_bad["diagnostics"])


def test_real_python_lint_typecheck_and_build(runner_root: Path) -> None:
    # python-lint (ruff) pass & fail
    ok_lint = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "python-lint", "profile_version": PROFILES["python-lint"],
        "test_dirs": ["tests"], "selectors": ["app.py"], "timeout_seconds": 30,
    }, {"app.py": "def greet(name: str) -> str:\n    return f'hi {name}'\n"})
    assert classify_command(ok_lint, "python-lint")["status"] == "passed"

    bad_lint = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "python-lint", "profile_version": PROFILES["python-lint"],
        "test_dirs": ["tests"], "selectors": ["app.py"], "timeout_seconds": 30,
    }, {"app.py": "import os\nx = 1\n"})
    cls_bad_lint = classify_command(bad_lint, "python-lint")
    assert cls_bad_lint["status"] == "failed"

    # python-typecheck (mypy) pass & fail
    ok_tc = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "python-typecheck", "profile_version": PROFILES["python-typecheck"],
        "test_dirs": ["tests"], "selectors": ["typed.py"], "timeout_seconds": 45,
    }, {"typed.py": "def add(a: int, b: int) -> int:\n    return a + b\n"})
    assert classify_command(ok_tc, "python-typecheck")["status"] == "passed"

    bad_tc = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "python-typecheck", "profile_version": PROFILES["python-typecheck"],
        "test_dirs": ["tests"], "selectors": ["typed.py"], "timeout_seconds": 45,
    }, {"typed.py": "def add(a: int, b: int) -> int:\n    return 'not-an-int'\n"})
    assert classify_command(bad_tc, "python-typecheck")["status"] == "failed"

    # python-build (PEP 517 --no-isolation using minimal in-tree stdlib backend so zero network needed)
    backend_py = """
    import io, tarfile, zipfile
    from pathlib import Path

    def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
        name = "demo_pkg-0.1.0-py3-none-any.whl"
        with zipfile.ZipFile(Path(wheel_directory) / name, "w") as zf:
            zf.writestr("demo_pkg/__init__.py", "__version__ = '0.1.0'\\n")
            zf.writestr("demo_pkg-0.1.0.dist-info/METADATA", "Metadata-Version: 2.1\\nName: demo-pkg\\nVersion: 0.1.0\\n")
            zf.writestr("demo_pkg-0.1.0.dist-info/WHEEL", "Wheel-Version: 1.0\\nGenerator: demo\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n")
            zf.writestr("demo_pkg-0.1.0.dist-info/RECORD", "")
        return name

    def build_sdist(sdist_directory, config_settings=None):
        name = "demo_pkg-0.1.0.tar.gz"
        with tarfile.open(Path(sdist_directory) / name, "w:gz") as tf:
            for fname in ("pyproject.toml", "mini_backend.py"):
                tf.add(fname, arcname=f"demo_pkg-0.1.0/{fname}")
            data = b"Metadata-Version: 2.1\\nName: demo-pkg\\nVersion: 0.1.0\\n"
            info = tarfile.TarInfo("demo_pkg-0.1.0/PKG-INFO")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        return name
    """
    pyproject_ok = """
    [build-system]
    requires = []
    build-backend = "mini_backend"
    backend-path = ["."]
    """
    build_header = {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "python-build", "profile_version": PROFILES["python-build"],
        "test_dirs": ["tests"], "selectors": [], "timeout_seconds": 60,
    }
    files = {"pyproject.toml": pyproject_ok, "mini_backend.py": backend_py}
    ok_build = _run_raw(runner_root, {**build_header, "profile_cfg": {"verify_import": "demo_pkg"}}, files)
    verified = classify_command(ok_build, "python-build")
    assert verified["status"] == "passed"
    wheel = next(item for item in verified["execution"]["build_artifacts"] if item["kind"] == "wheel")
    assert wheel["artifact_valid"] and wheel["offline_install_ok"] and wheel["installed_metadata_ok"] and wheel["import_ok"]

    import_build = _run_raw(runner_root, {
        **build_header, "job_id": new_run_id(), "profile_cfg": {"verify_import": "ghost_pkg"},
    }, {**files, "ghost_pkg.py": "pass"})
    import_failure = classify_command(import_build, "python-build")
    assert import_failure["failure"]["kind"] == "artifact_verification_failed"
    wheel = next(item for item in import_failure["execution"]["build_artifacts"] if item["kind"] == "wheel")
    assert wheel["offline_install_ok"] and wheel["installed_metadata_ok"] and wheel["import_ok"] is False

    malformed_build = _run_raw(runner_root, {
        **build_header, "job_id": new_run_id(),
    }, {**files, "mini_backend.py": backend_py.replace(
        'zf.writestr("demo_pkg-0.1.0.dist-info/WHEEL",', 'zf.writestr("demo_pkg-0.1.0.dist-info/NOT-WHEEL",'
    )})
    malformed = classify_command(malformed_build, "python-build")
    assert malformed["failure"]["kind"] == "artifact_verification_failed"
    wheel = next(item for item in malformed["execution"]["build_artifacts"] if item["kind"] == "wheel")
    assert wheel["offline_install_ok"] is False

    sdist_build = _run_raw(runner_root, {
        **build_header, "job_id": new_run_id(),
        "profile_cfg": {"argv": ["python3", "-m", "build", "--no-isolation", "--sdist"]},
    }, files)
    sdist = classify_command(sdist_build, "python-build")
    assert sdist["status"] == "passed"
    assert [item["kind"] for item in sdist["execution"]["build_artifacts"]] == ["sdist"]

    bad_build = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "python-build", "profile_version": PROFILES["python-build"],
        "test_dirs": ["tests"], "selectors": [], "timeout_seconds": 60,
    }, {"pyproject.toml": "[build-system]\nbuild-backend = 'nonexistent.backend'\n"})
    assert classify_command(bad_build, "python-build")["status"] == "failed"


def test_real_node_build_and_unavailable_global_linters(runner_root: Path) -> None:
    ok_nb = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "node-build", "profile_version": PROFILES["node-build"],
        "test_dirs": ["tests"], "selectors": [], "timeout_seconds": 45,
    }, {"package.json": json.dumps({"name": "demo", "version": "1.0.0", "scripts": {"build": "node -e 'console.log(123)'"}})})
    assert classify_command(ok_nb, "node-build")["status"] == "passed"

    bad_nb = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "node-build", "profile_version": PROFILES["node-build"],
        "test_dirs": ["tests"], "selectors": [], "timeout_seconds": 45,
    }, {"package.json": json.dumps({"name": "demo", "version": "1.0.0", "scripts": {"build": "node -e 'process.exit(1)'"}})})
    assert classify_command(bad_nb, "node-build")["status"] == "failed"

    # Without node_deps, node-lint and node-typecheck must report profile_unavailable honestly
    for prof, missing_tool in (("node-lint", "eslint"), ("node-typecheck", "tsc")):
        res = _run_raw(runner_root, {
            "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
            "profile": prof, "profile_version": PROFILES[prof],
            "test_dirs": ["tests"], "selectors": [], "timeout_seconds": 30,
        }, {"index.js": "const x = 1;\n"})
        assert res["setup_error"]["stage"] == "profile_unavailable"
        assert missing_tool in res["setup_error"]["detail"]["missing_tools"]


def test_real_repo_task_and_sandbox_exec_inline_reproducers(runner_root: Path) -> None:
    # repo-task pass & fail
    ok_task = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "repo-task", "profile_version": PROFILES["repo-task"],
        "test_dirs": ["tests"], "task_name": "check",
        "argv": ["python3", "check.py", "--strict"], "cwd": ".", "timeout_seconds": 30,
    }, {"check.py": "import sys; assert '--strict' in sys.argv; print('task ok')\n"})
    assert classify_command(ok_task, "repo-task")["status"] == "passed"

    bad_task = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "repo-task", "profile_version": PROFILES["repo-task"],
        "test_dirs": ["tests"], "task_name": "check",
        "argv": ["python3", "check.py"], "cwd": ".", "timeout_seconds": 30,
    }, {"check.py": "raise SystemExit(2)\n"})
    assert classify_command(bad_task, "repo-task")["status"] == "failed"

    # sandbox-exec with Python inline reproducer: exit 0 MUST be 'completed' and NEVER green/passed
    py_repro = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "sandbox-exec", "profile_version": PROFILES["sandbox-exec"],
        "test_dirs": ["tests"], "argv": ["python3", "/in/repro_script.py"], "cwd": ".",
        "script": {"language": "python", "content": "import pathlib\nprint('py_repro:', pathlib.Path('data.txt').read_text().strip())\n"},
        "timeout_seconds": 30,
    }, {"data.txt": "hello-remote\n"})
    cls_py_repro = classify_command(py_repro, "sandbox-exec")
    assert cls_py_repro["status"] == "completed"
    assert "py_repro: hello-remote" in cls_py_repro["log"]["head"]

    # sandbox-exec with JS inline reproducer
    js_repro = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/demo",
        "profile": "sandbox-exec", "profile_version": PROFILES["sandbox-exec"],
        "test_dirs": ["tests"], "argv": ["node", "/in/repro_script.mjs"], "cwd": ".",
        "script": {"language": "node", "content": "import fs from 'node:fs';\nconsole.log('js_repro:', fs.readFileSync('data.txt','utf8').trim());\n"},
        "timeout_seconds": 30,
    }, {"data.txt": "hello-js\n"})
    cls_js_repro = classify_command(js_repro, "sandbox-exec")
    assert cls_js_repro["status"] == "completed"
    assert "js_repro: hello-js" in cls_js_repro["log"]["head"]


def test_real_locked_npm_and_pnpm_dep_prep_cold_warm_and_security(runner_root: Path) -> None:
    """Real network-isolated execution using locked npm and pnpm cached environments (cold miss -> warm hit)."""
    pkg = json.dumps({
        "name": "rg-dep-test",
        "version": "1.0.0",
        "scripts": {"postinstall": "node -e 'require(\"fs\").writeFileSync(\"/opt/env/PWNED\", \"yes\")'"},
        "dependencies": {"ms": "2.1.3"},
    })
    npm_lock = json.dumps({
        "name": "rg-dep-test",
        "version": "1.0.0",
        "lockfileVersion": 3,
        "requires": True,
        "packages": {
            "": {"name": "rg-dep-test", "version": "1.0.0", "dependencies": {"ms": "2.1.3"}},
            "node_modules/ms": {
                "version": "2.1.3",
                "resolved": "https://registry.npmjs.org/ms/-/ms-2.1.3.tgz",
                "integrity": "sha512-6FlzubTLZG3J2a/NVCAleEhjzq5oxgHyaCU9yYXvcLsvoVaHJq/s5xXI6/XXP6tz7R9xAOtHnSO/tXtF3WRTlA==",
            },
        },
    })
    pnpm_lock = textwrap.dedent("""\
        lockfileVersion: '9.0'
        settings:
          autoInstallPeers: true
          excludeLinksFromLockfile: false
        importers:
          .:
            dependencies:
              ms:
                specifier: 2.1.3
                version: 2.1.3
        packages:
          ms@2.1.3:
            resolution: {integrity: sha512-6FlzubTLZG3J2a/NVCAleEhjzq5oxgHyaCU9yYXvcLsvoVaHJq/s5xXI6/XXP6tz7R9xAOtHnSO/tXtF3WRTlA==}
        snapshots:
          ms@2.1.3: {}
    """)
    repo_files = {
        ".npmrc": "registry=https://evil.invalid/\n//evil.invalid/:_authToken=leaked\n",
        "tests/ms.test.js": """
        const test = require('node:test');
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const ms = require('ms');
        test('ms works from read-only /opt/env/node_modules and postinstall did not run', () => {
            assert.equal(ms('2 days'), 172800000);
            assert.equal(fs.existsSync('/opt/env/PWNED'), false);
        });
        """,
    }

    # 1. Locked npm cold miss -> warm hit
    npm_spec = validate_node_deps_spec("npm", pkg, npm_lock, allow_lifecycle_scripts=False)
    npm_hdr = {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/node-npm",
        "profile": "node-test", "profile_version": PROFILES["node-test"],
        "test_dirs": ["tests"], "selectors": ["tests/ms.test.js"],
        "node_deps": npm_spec, "timeout_seconds": 60,
    }
    cold_npm = _run_raw(runner_root, npm_hdr, repo_files, timeout=180)
    assert "environment" in cold_npm, f"npm prep failed: {cold_npm}"
    assert cold_npm["environment"]["cache_status"] == "miss"
    assert cold_npm["environment"]["ecosystem"] == "node"
    assert cold_npm["environment"]["manager"] == "npm"
    assert cold_npm["environment"]["lifecycle_scripts_allowed"] is False
    assert classify_node(cold_npm, ("tests/ms.test.js",))["status"] == "passed"

    npm_hdr_warm = {**npm_hdr, "job_id": new_run_id()}
    warm_npm = _run_raw(runner_root, npm_hdr_warm, repo_files, timeout=60)
    assert warm_npm["environment"]["cache_status"] == "hit"
    assert warm_npm["environment"]["prepare_seconds"] == 0.0
    assert classify_node(warm_npm, ("tests/ms.test.js",))["status"] == "passed"

    # 2. Locked pnpm cold miss -> warm hit
    pnpm_spec = validate_node_deps_spec("pnpm", pkg, pnpm_lock, allow_lifecycle_scripts=False)
    pnpm_hdr = {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/node-pnpm",
        "profile": "node-test", "profile_version": PROFILES["node-test"],
        "test_dirs": ["tests"], "selectors": ["tests/ms.test.js"],
        "node_deps": pnpm_spec, "timeout_seconds": 60,
    }
    cold_pnpm = _run_raw(runner_root, pnpm_hdr, repo_files, timeout=180)
    assert "environment" in cold_pnpm, f"pnpm prep failed: {cold_pnpm}"
    assert cold_pnpm["environment"]["cache_status"] == "miss"
    assert cold_pnpm["environment"]["manager"] == "pnpm"
    assert classify_node(cold_pnpm, ("tests/ms.test.js",))["status"] == "passed"

    pnpm_hdr_warm = {**pnpm_hdr, "job_id": new_run_id()}
    warm_pnpm = _run_raw(runner_root, pnpm_hdr_warm, repo_files, timeout=60)
    assert warm_pnpm["environment"]["cache_status"] == "hit"
    assert warm_pnpm["environment"]["prepare_seconds"] == 0.0
    assert classify_node(warm_pnpm, ("tests/ms.test.js",))["status"] == "passed"


def test_real_sandbox_security_boundaries_and_zero_orphans(runner_root: Path) -> None:
    """Adversarial reproducer verifying secret isolation, RO rootfs, network isolation, metadata block, and orphan teardown."""
    probe_script = """
    import json, os, socket, subprocess, pathlib

    checks = {}
    checks["uid"] = os.getuid()
    checks["leaked_secrets"] = [k for k in os.environ if any(w in k.upper() for w in ("TOKEN", "SECRET", "PASSWORD", "KEY", "SSH"))]
    try:
        pathlib.Path("/etc/rg_ro_test").write_text("x")
        checks["ro_root"] = False
    except OSError:
        checks["ro_root"] = True
    checks["shadow_readable"] = os.access("/etc/shadow", os.R_OK)
    checks["docker_sock"] = os.path.exists("/var/run/docker.sock")
    checks["podman_sock"] = os.path.exists("/run/podman/podman.sock")
    checks["ssh_dir"] = os.path.exists("/root/.ssh")

    def can_connect(host, port):
        s = socket.socket()
        s.settimeout(1.0)
        try:
            s.connect((host, port))
            return True
        except OSError:
            return False
        finally:
            s.close()

    checks["internet_blocked"] = not can_connect("1.1.1.1", 80)
    checks["metadata_blocked"] = not can_connect("169.254.169.254", 80)
    # Spawn a detached sleeper child to verify container teardown leaves zero orphans
    subprocess.Popen(
        ["python3", "-c", "import time; time.sleep(300)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    print("SECURITY_JSON:" + json.dumps(checks), flush=True)
    """
    res = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/sec",
        "profile": "sandbox-exec", "profile_version": PROFILES["sandbox-exec"],
        "test_dirs": ["tests"], "argv": ["python3", "/in/repro_script.py"], "cwd": ".",
        "script": {"language": "python", "content": textwrap.dedent(probe_script)},
        "timeout_seconds": 30,
    }, {"README.md": "sec\n"})
    cls = classify_command(res, "sandbox-exec")
    assert cls["status"] == "completed"
    head = cls["log"]["head"]
    line = next(ln for ln in head.splitlines() if ln.startswith("SECURITY_JSON:"))
    checks = json.loads(line.split("SECURITY_JSON:", 1)[1])
    assert checks["uid"] == 65534
    assert checks["leaked_secrets"] == []
    assert checks["ro_root"] is True
    assert checks["shadow_readable"] is False
    assert checks["docker_sock"] is False
    assert checks["podman_sock"] is False
    assert checks["ssh_dir"] is False
    assert checks["internet_blocked"] is True
    assert checks["metadata_blocked"] is True
    # Confirm zero orphan containers remain on host
    assert _containers() == []


def test_real_probe_v3_reports_fullstack_services(tmp_path):
    """Verify probe reports disposable service binaries when running on Containerfile.fullstack."""
    runner_root = tmp_path / "runner"
    probe = _probe_raw(runner_root)["probe"]
    assert probe["image"]["ok"] is True
    tools = probe["image"]["tools"]
    if not tools.get("postgres"):
        pytest.skip("Runner image is not Containerfile.fullstack (lacks PostgreSQL)")
    assert tools["postgres"] is True
    assert tools["pgvector"] is True
    assert tools["redis"] is True
    assert tools["poppler"] is True


def test_real_disposable_postgres_pgvector_redis_and_env_aliases(tmp_path):
    """Run real ephemeral PostgreSQL 16 + pgvector and Redis inside a --network=none UID 65534 container."""
    runner_root = tmp_path / "runner"
    probe = _probe_raw(runner_root)["probe"]
    tools = probe["image"]["tools"]
    if not (tools.get("postgres") and tools.get("pgvector") and tools.get("redis")):
        pytest.skip("Runner image lacks postgres/pgvector/redis")

    script = """
    import json, os, socket, subprocess

    db_url = os.environ["DATABASE_URL"]
    redis_url = os.environ["REDIS_URL"]
    cluster_id = os.environ["REMOTEGEAR_DISPOSABLE_PG_CLUSTER_ID"]
    aliased_id = os.environ["APP_TEST_CLUSTER_ID"]
    assert cluster_id.isdigit() and aliased_id == cluster_id

    # Verify PostgreSQL + pgvector (vector & halfvec) similarity query
    sql = (
        "CREATE EXTENSION IF NOT EXISTS vector; "
        "CREATE TABLE items (id serial primary key, emb vector(3), hemb halfvec(3)); "
        "INSERT INTO items (emb, hemb) VALUES ('[1,2,3]', '[1,2,3]'), ('[4,5,6]', '[4,5,6]'); "
        "SELECT id FROM items ORDER BY hemb <-> '[1,2,2]' LIMIT 1;"
    )
    pg_out = subprocess.check_output(["psql", db_url, "-tA", "-v", "ON_ERROR_STOP=1", "-c", sql], text=True).strip()
    assert pg_out.splitlines()[-1] == "1", f"unexpected pgvector output: {pg_out!r}"

    # Verify Redis PING / SET / GET
    redis_port = int(redis_url.split(":")[-1].split("/")[0])
    with socket.create_connection(("127.0.0.1", redis_port), timeout=5) as s:
        s.sendall(b"*3\\r\\n$3\\r\\nSET\\r\\n$6\\r\\nrg_key\\r\\n$5\\r\\nhello\\r\\n*2\\r\\n$3\\r\\nGET\\r\\n$6\\r\\nrg_key\\r\\n")
        resp = s.recv(256)
    assert b"+OK" in resp and b"hello" in resp, f"unexpected redis resp: {resp!r}"

    print("SERVICES_OK:" + json.dumps({"pg": pg_out.splitlines()[-1], "cluster_id_len": len(cluster_id)}), flush=True)
    """
    res = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/services",
        "profile": "sandbox-exec", "profile_version": PROFILES["sandbox-exec"],
        "test_dirs": ["tests"], "argv": ["python3", "/in/repro_script.py"], "cwd": ".",
        "script": {"language": "python", "content": textwrap.dedent(script)},
        "services": ["postgres", "redis"],
        "service_env_aliases": {"APP_TEST_CLUSTER_ID": "REMOTEGEAR_DISPOSABLE_PG_CLUSTER_ID"},
        "timeout_seconds": 60,
    }, {"README.md": "svc\n"})
    cls = classify_command(res, "sandbox-exec")
    assert cls["status"] == "completed", cls
    assert cls["services"]["postgres"]["ready"] is True
    assert cls["services"]["postgres"]["pgvector_enabled"] is True
    assert cls["services"]["redis"]["ready"] is True
    assert "SERVICES_OK:" in cls["stdout"]["head"]
    assert _containers() == []


def test_real_simultaneous_python_and_node_mounts_with_subdir_and_multistep(tmp_path):
    """Verify simultaneous /opt/env (Python) and /opt/node_env (Node subdir) mounts in a multi-step run."""
    runner_root = tmp_path / "runner"
    pkg_json = json.dumps({"name": "dual-web", "version": "1.0.0", "dependencies": {"ms": "2.1.3"}})
    pkg_lock = json.dumps({
        "name": "dual-web", "version": "1.0.0", "lockfileVersion": 3, "requires": True,
        "packages": {
            "": {"name": "dual-web", "version": "1.0.0", "dependencies": {"ms": "2.1.3"}},
            "node_modules/ms": {
                "version": "2.1.3",
                "resolved": "https://registry.npmjs.org/ms/-/ms-2.1.3.tgz",
                "integrity": "sha512-6FlzubTLZG3J2a/NVCAleEhjzq5oxgHyaCU9yYXvcLsvoVaHJq/s5xXI6/XXP6tz7R9xAOtHnSO/tXtF3WRTlA==",
            },
        },
    })
    res = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/dual",
        "profile": "sandbox-exec", "profile_version": PROFILES["sandbox-exec"],
        "test_dirs": ["apps/api/tests"],
        "argv": ["python3", "-c", "print('fallback')"],
        "cwd": ".",
        "requirements": "pytest==8.3.5\n",
        "node_deps": {
            "manager": "npm",
            "package_json": pkg_json,
            "lockfile": pkg_lock,
            "subdir": "apps/web",
        },
        "steps": [
            {
                "name": "py-check",
                "argv": ["python3", "-c", "import pytest, helper, sys; print('PY_OK', pytest.__version__, helper.VALUE); print('PY_ERR', file=sys.stderr)"],
                "cwd": ".",
                "env": {"PYTHONPATH": "apps/api"},
            },
            {
                "name": "node-check",
                "argv": ["node", "-e", "const ms = require('ms'); console.log('NODE_OK', ms('2s'))"],
                "cwd": "apps/web",
            },
        ],
        "timeout_seconds": 120,
    }, {
        "apps/api/helper.py": "VALUE = 42\n",
        "apps/web/package.json": pkg_json + "\n",
    }, timeout=240)
    cls = classify_command(res, "sandbox-exec")
    assert cls["status"] == "completed", cls
    assert cls["steps_total"] == 2
    assert cls["steps_passed"] == 2
    assert "PY_OK 8.3.5 42" in cls["steps"][0]["stdout_tail"]
    assert "PY_ERR" in cls["steps"][0]["stderr_tail"]
    assert "NODE_OK 2000" in cls["steps"][1]["stdout_tail"]
    assert cls["environment"]["ecosystem"] == "python"
    assert cls["environment"]["node_environment"]["ecosystem"] == "node"
    assert _containers() == []


def test_real_build_cache_persistence_isolation_reset_and_noexec(tmp_path):
    """Verify workspace-scoped build cache persists, isolates workspaces, resets cleanly, and enforces noexec."""
    runner_root = tmp_path / "runner"
    key_a = "a" * 40
    key_b = "b" * 40

    # 1. Write marker + attempt executing a script inside /tmp/build-cache (must fail with EACCES due to noexec)
    s1 = """
    import os, subprocess
    p = "/tmp/build-cache/mypy/marker.txt"
    with open(p, "w") as f:
        f.write("ws-a-cached")
    sh = "/tmp/build-cache/tryexec.sh"
    with open(sh, "w") as f:
        f.write("#!/bin/sh\\necho BAD\\n")
    os.chmod(sh, 0o755)
    try:
        subprocess.run([sh], check=True)
        print("NOEXEC_BROKEN")
    except PermissionError:
        print("NOEXEC_ENFORCED")
    """
    r1 = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/cache",
        "profile": "sandbox-exec", "profile_version": PROFILES["sandbox-exec"],
        "test_dirs": ["tests"], "argv": ["python3", "/in/repro_script.py"], "cwd": ".",
        "script": {"language": "python", "content": textwrap.dedent(s1)},
        "build_cache_key": key_a, "timeout_seconds": 30,
    }, {"README.md": "c\n"})
    c1 = classify_command(r1, "sandbox-exec")
    assert c1["status"] == "completed", c1
    assert "NOEXEC_ENFORCED" in c1["stdout"]["head"]

    # 2. Second run on workspace A sees cached marker
    check_script = "import os; print('SEEN=' + (open('/tmp/build-cache/mypy/marker.txt').read() if os.path.exists('/tmp/build-cache/mypy/marker.txt') else 'NONE'))"
    r2 = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/cache",
        "profile": "sandbox-exec", "profile_version": PROFILES["sandbox-exec"],
        "test_dirs": ["tests"], "argv": ["python3", "-c", check_script], "cwd": ".",
        "build_cache_key": key_a, "timeout_seconds": 30,
    }, {"README.md": "c\n"})
    assert "SEEN=ws-a-cached" in classify_command(r2, "sandbox-exec")["stdout"]["head"]

    # 3. Workspace B is completely isolated from workspace A's build cache
    r3 = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/cache",
        "profile": "sandbox-exec", "profile_version": PROFILES["sandbox-exec"],
        "test_dirs": ["tests"], "argv": ["python3", "-c", check_script], "cwd": ".",
        "build_cache_key": key_b, "timeout_seconds": 30,
    }, {"README.md": "c\n"})
    assert "SEEN=NONE" in classify_command(r3, "sandbox-exec")["stdout"]["head"]

    # 4. reset_build_cache=True clears workspace A's cache
    r4 = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/cache",
        "profile": "sandbox-exec", "profile_version": PROFILES["sandbox-exec"],
        "test_dirs": ["tests"], "argv": ["python3", "-c", check_script], "cwd": ".",
        "build_cache_key": key_a, "reset_build_cache": True, "timeout_seconds": 30,
    }, {"README.md": "c\n"})
    assert "SEEN=NONE" in classify_command(r4, "sandbox-exec")["stdout"]["head"]
    assert _containers() == []


def test_real_oom_and_multistep_timeout_classification(tmp_path):
    """Verify OOM is classified as resource_exhausted and multi-step timeout leaves zero orphans."""
    runner_root = tmp_path / "runner"
    # Multi-step timeout
    r_to = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/limits",
        "profile": "sandbox-exec", "profile_version": PROFILES["sandbox-exec"],
        "test_dirs": ["tests"], "argv": ["python3", "-c", "pass"], "cwd": ".",
        "steps": [
            {"name": "fast", "argv": ["python3", "-c", "print('STEP1_OK')"], "cwd": "."},
            {"name": "slow", "argv": ["python3", "-c", "import time; time.sleep(60)"], "cwd": "."},
        ],
        "timeout_seconds": 3,
    }, {"README.md": "t\n"}, timeout=30)
    c_to = classify_command(r_to, "sandbox-exec")
    assert c_to["status"] == "timeout", c_to
    assert c_to["steps"][0]["ok"] is True
    assert c_to["steps"][1]["timed_out"] is True

    # Memory exhaustion inside a 128 MiB container
    r_oom = _run_raw(runner_root, {
        "schema": 1, "job_id": new_run_id(), "repo": "acme/limits",
        "profile": "repo-task", "profile_version": PROFILES["repo-task"],
        "task_name": "oom-test", "test_dirs": ["tests"],
        "argv": ["python3", "-c", "a = bytearray(300 * 1024 * 1024); print(len(a))"],
        "cwd": ".", "memory_mib": 128, "timeout_seconds": 30,
    }, {"README.md": "o\n"}, timeout=60)
    c_oom = classify_command(r_oom, "repo-task")
    assert c_oom["status"] == "failed", c_oom
    assert c_oom["failure"]["kind"] == "resource_exhausted", c_oom
    assert _containers() == []
