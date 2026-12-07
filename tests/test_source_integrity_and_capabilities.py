"""Tests for RG-02: source content integrity (RG-201), capability reporting (RG-202),
authorization disclosures (RG-204), and RemoteGear self-validation policy (RG-205)."""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import subprocess

import pytest

from remotegear.authorization import AUTHORIZATION_MODEL
from remotegear.capabilities import describe
from remotegear.config import RunSettings, Settings, WorkspaceSettings
from remotegear.diagnostics import redact_source_text, redact_text, safe_payload
from remotegear.errors import ValidationError
from remotegear.profile import REGISTRY, RepoPolicy, load_policies, requirements_digest
from remotegear.sandbox import profile_availability
from remotegear.server import create_server
from remotegear.workspace import WorkspaceService


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
    ).decode().strip()


def _make_workspace(tmp_path: Path, files: dict[str, str]) -> tuple[WorkspaceService, str, dict]:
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
    return svc, rec["workspace_id"], rec


def test_rg201_markdown_badges_urls_placeholders_security_docs_and_unicode_are_lossless(tmp_path):
    doc = (
        "# RemoteGear Documentation\n"
        "[![License](https://img.shields.io/badge/license-AGPLv3-blue?style=flat-square&logo=gnu)](LICENSE)\n"
        "See https://github.com/Anvilary/RemoteGear?tab=linux&version=0.1.0 for setup.\n"
        "Set `REMOTEGEAR_AUTH_TOKEN=<your-token>` or `api_key = \"YOUR_API_KEY_HERE\"`.\n"
        "In Python: `auth_token = os.environ.get('REMOTEGEAR_AUTH_TOKEN')` and `password = ''`.\n"
        "Header format: `Authorization: Bearer <token>`.\n"
        "Unicode: café, naïve, 日本語, 🚀.\n"
    )
    svc, ws_id, _ = _make_workspace(tmp_path, {"README.md": doc})
    res = svc.read(ws_id, "local", path="README.md")
    sanitized = safe_payload(res, limit=262144, source_mode=True)

    assert sanitized["complete"] is True
    assert sanitized["truncated"] is False
    assert sanitized["redacted"] is False
    assert sanitized["redaction_count"] == 0
    assert sanitized["lossless"] is True
    assert "reconstruction_warning" not in sanitized
    assert sanitized["content_sha256"] == hashlib.sha256(doc.encode("utf-8")).hexdigest()
    assert sanitized["representation_sha256"] == sanitized["content_sha256"]

    reconstructed = "\n".join(line["text"] for line in sanitized["lines"]) + "\n"
    assert reconstructed == doc
    assert "?style=flat-square&logo=gnu" in reconstructed
    assert "?tab=linux&version=0.1.0" in reconstructed
    assert "REMOTEGEAR_AUTH_TOKEN=<your-token>" in reconstructed
    assert "日本語, 🚀" in reconstructed


def test_rg201_genuine_credentials_are_redacted_and_marked_non_lossless(tmp_path, monkeypatch):
    real_ghp = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    real_aws = "AKIA" + "3X9Q7M2N5P8R4T6V"
    real_env = "LiveEnvSecretValue_9876543210_XYZ"
    monkeypatch.setenv("REMOTEGEAR_TEST_SECRET_TOKEN", real_env)

    content = (
        "safe_line = 'hello'\n"
        f"token = '{real_ghp}'\n"
        f"aws = '{real_aws}'\n"
        f"url = 'https://service.example/dl?sig=SuperSecretSignature123456&tab=ok'\n"
        f"leaked_env = '{real_env}'\n"
        "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj\n-----END PRIVATE KEY-----\n"
    )
    svc, ws_id, _ = _make_workspace(tmp_path, {"secrets.txt": content})
    res = svc.read(ws_id, "local", path="secrets.txt")
    sanitized = safe_payload(res, limit=262144, source_mode=True)

    joined = "\n".join(line["text"] for line in sanitized["lines"])
    assert real_ghp not in joined
    assert real_aws not in joined
    assert "SuperSecretSignature123456" not in joined
    assert real_env not in joined
    assert "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj" not in joined
    assert "tab=ok" in joined  # benign query param preserved even alongside sensitive param
    assert sanitized["redacted"] is True
    assert sanitized["redaction_count"] >= 5
    assert sanitized["lossless"] is False
    assert sanitized["content_sha256"] != sanitized["representation_sha256"]
    assert "reconstruction_warning" in sanitized


def test_rg201_truncation_long_lines_and_multi_file_batch_read(tmp_path):
    long_line = "x" * 5000 + "\n"
    multi_line = "\n".join(f"line {i}" for i in range(1, 30)) + "\n"
    svc, ws_id, _ = _make_workspace(tmp_path, {
        "long.txt": long_line,
        "multi.txt": multi_line,
        "clean.md": "# Title\nhttps://img.shields.io/badge/a-b-green?style=flat\n",
    })

    # Partial range read is marked truncated & non-lossless
    partial = svc.read(ws_id, "local", path="multi.txt", start_line=1, end_line=10)
    assert partial["complete"] is False
    assert partial["truncated"] is True
    assert partial["lossless"] is False
    assert partial["next_start_line"] == 11

    # Single line exceeding max_bytes is clipped safely and marked non-lossless
    clipped = svc.read(ws_id, "local", path="long.txt", max_bytes=512)
    assert clipped["complete"] is False
    assert clipped["truncated"] is True
    assert clipped["lossless"] is False
    assert len(clipped["lines"][0]["text"].encode("utf-8")) <= 512

    # Multi-file batch read reports aggregate integrity flags
    batch = svc.batch_read(ws_id, "local", paths=["clean.md", "multi.txt"])
    assert batch["all_lossless"] is True
    assert batch["any_redacted"] is False
    assert batch["any_truncated"] is False


def test_rg201_unsafe_round_trip_rejected_and_replace_preserves_untouched_regions(tmp_path):
    real_ghp = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"
    original = f"title = 'v1'\nsecret_ref = '{real_ghp}'\nfooter = 'ok'\n"
    svc, ws_id, _ = _make_workspace(tmp_path, {"cfg.py": original})

    view = svc.read(ws_id, "local", path="cfg.py")
    assert view["redacted"] is True and view["lossless"] is False
    reconstructed = "\n".join(l["text"] for l in view["lines"]) + "\n"
    assert "[REDACTED]" in reconstructed

    # Overwriting with redacted content is rejected by default
    with pytest.raises(ValidationError, match="redaction or truncation markers") as exc_info:
        svc.write_file(ws_id, "local", expected_version=0, path="cfg.py", content=reconstructed)
    assert exc_info.value.diagnostic["stage"] == "source_integrity"

    # Server-side replace preserves the untouched secret line byte-for-byte
    updated = svc.replace_text(ws_id, "local", expected_version=0, path="cfg.py", old="title = 'v1'", new="title = 'v2'")
    assert updated["version"] == 1
    diff = svc.diff(ws_id, "local")
    assert "-title = 'v1'" in diff["patch"]
    assert "+title = 'v2'" in diff["patch"]
    assert "[REDACTED]" not in diff["patch"]


def test_rg201_protocol_identifiers_are_never_corrupted_by_safe_payload():
    payload = {
        "approval_token": "a" * 64,
        "confirmation": "publish pp-1234 tree abcdef123456 patch 9876543210ab",
        "patch_sha256": "deadbeef" * 8,
        "blob_sha": "1234567890abcdef" * 2 + "12345678",
        "base64": "dG9rZW49YWJjJnNlY3JldD14eXo=",
        "chunk": "password=12345&Authorization: Bearer abc",
        "next_cursor": 42,
        "url_with_badge": "https://img.shields.io/badge/ci-passing-green?style=flat&cacheSeconds=60",
    }
    out = safe_payload(payload)
    assert out["approval_token"] == payload["approval_token"]
    assert out["confirmation"] == payload["confirmation"]
    assert out["patch_sha256"] == payload["patch_sha256"]
    assert out["blob_sha"] == payload["blob_sha"]
    assert out["base64"] == payload["base64"]
    # Free-form 'chunk' text MUST be redacted, never exempted from secret redaction
    assert "Bearer abc" not in out["chunk"]
    assert out["next_cursor"] == 42
    assert out["url_with_badge"] == payload["url_with_badge"]


def test_rg202_capability_reporting_honest_executables_license_and_six_states(tmp_path):
    # A runner image that has python + node but lacks ruff, mypy, eslint, tsc must NOT report linters installed
    partial_tools = {
        "python": True, "ruff": False, "mypy": False, "python-build": False,
        "node": True, "npm": True, "npx": True, "pnpm": False, "eslint": False, "tsc": False,
        "playwright": True, "playwright-test": True, "chromium": True,
        "cmake": True, "make": True, "ctest": True, "compiler": True, "clang": True,
    }
    avail = profile_availability(partial_tools)
    assert avail["python-pytest"]["installed"] is True
    assert avail["python-lint"]["installed"] is False and "ruff" in avail["python-lint"]["missing_tools"]
    assert avail["python-typecheck"]["installed"] is False and "mypy" in avail["python-typecheck"]["missing_tools"]
    assert avail["node-lint"]["installed"] is False and "eslint" in avail["node-lint"]["missing_tools"]
    assert avail["node-typecheck"]["installed"] is False and "tsc" in avail["node-typecheck"]["missing_tools"]

    # Older runner probe that omitted ruff/mypy reports installed=None (unobserved), never falsely True
    legacy_tools = {"python": True, "node": True}
    legacy_avail = profile_availability(legacy_tools)
    assert legacy_avail["python-pytest"]["installed"] is True
    assert legacy_avail["python-lint"]["installed"] is None
    assert "ruff" in legacy_avail["python-lint"]["unobserved_tools"]

    # Full describe() check: AGPL license, 6 states, compact vs detailed
    policy = RepoPolicy("owner/repo", "python-pytest", ("tests",), "pytest==9.2.0\n", requirements_digest("pytest==9.2.0\n"),
                        extra={"python-lint": {}})
    cfg = Settings(
        github_token="t", github_api_url="https://api.github.com", auth_token=None,
        default_max_diff_lines=500, default_max_diff_bytes=1048576, allowed_repositories=("owner/repo",),
        testing=RunSettings(runner_command=("true",), policies_path=str(tmp_path / "p.toml"), data_dir=str(tmp_path / "d")),
    )
    runner_facts = {"state": "ok", "facts": {"operational": True, "image": {"ok": True, "tools": partial_tools}, "limits": {"cpus": 2.0}}}
    compact = describe(cfg, policies={"owner/repo": policy}, service=None, remote=False, principal="local",
                       repo="owner/repo", runner_facts=runner_facts, operations=("remotegear_capabilities", "workspace_read"),
                       workspaces_enabled=True, detailed=False)
    assert compact["remotegear"]["license"] == "AGPL-3.0-or-later"
    assert compact["detail_level"] == "compact"
    for cap in compact["capabilities"]:
        for state in ("implemented", "configured", "installed", "operational", "authorized", "qualified"):
            assert state in cap
    lint_row = next(p for p in compact["execution_profiles"] if p["name"] == "python-lint")
    assert lint_row["installed_on_runner"] is False
    assert lint_row["qualified_for_repo"] is False
    pytest_row = next(p for p in compact["execution_profiles"] if p["name"] == "python-pytest")
    assert pytest_row["qualified_for_repo"] is True

    detailed = describe(cfg, policies={"owner/repo": policy}, service=None, remote=False, principal="local",
                        repo="owner/repo", runner_facts=runner_facts, operations=("remotegear_capabilities", "workspace_read"),
                        workspaces_enabled=True, detailed=True)
    assert detailed["detail_level"] == "detailed"
    assert "tool_categories" in detailed
    assert detailed["authorization_model"]["agent_flags_are_proof_of_human_consent"] is False
    assert detailed["authorization_model"]["revision_pinning_is_proof_of_human_consent"] is False


def test_rg204_and_rg205_self_validation_policy_loads_cleanly():
    assert AUTHORIZATION_MODEL["agent_flags_are_proof_of_human_consent"] is False
    policy_file = Path(__file__).resolve().parents[1] / "deploy" / "policies" / "remotegear-self.toml"
    policies = load_policies(policy_file)
    assert "anvilary/remotegear" in policies
    pol = policies["anvilary/remotegear"]
    assert pol.profile == "python-pytest"
    assert "python-lint" in pol.profiles
    assert "python-build" in pol.profiles
    assert "remotegear/auth.py" in pol.extra["publish"]["exempt_paths"]


def test_rg201_pem_without_trailing_newline_never_leaks_key_body(tmp_path: Path, monkeypatch) -> None:
    """Regression for audit finding S-1a: PEM private key at EOF without trailing newline must redact all lines."""
    from test_qualification_scenarios import _ScenarioGitHub, _create_git_repo, _install_local_git_fetch
    from remotegear.config import WorkspaceSettings
    from remotegear.workspace import WorkspaceService, open_workspace

    pem_no_nl = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEpAIBAAKCAQEA7kP9mQxR2vW4zB8nC5jH3fL6dT0yU9eM1sK\n"
        "SECONDSECRETBODYLINE9876543210ABCDEFGHIJKLMNOPQRSTUVWXYZ\n"
        "-----END RSA PRIVATE KEY-----"
    )
    repo_dir = tmp_path / "repo_pem"
    _, head = _create_git_repo(repo_dir, {"key.pem": pem_no_nl, "crlf.txt": "line1\r\nline2\r\n"})
    repos = {"acme/pem": (repo_dir, head)}
    gh = _ScenarioGitHub(repos)
    _install_local_git_fetch(monkeypatch, repos)

    ws = WorkspaceService(WorkspaceSettings(data_dir=str(tmp_path / "ws"), min_free_bytes=1024 * 1024))
    opened = open_workspace(gh, "acme/pem", service=ws, owner="alice", source="branch", branch="main", expected_sha=head)
    ws_id = opened["workspace_id"]

    rd = ws.read(ws_id, "alice", path="key.pem")
    joined = "\n".join(x["text"] for x in rd["lines"])
    assert rd["redacted"] is True
    assert rd["lossless"] is False
    assert "MIIEpAIBAAKCAQEA" not in joined
    assert "SECONDSECRETBODYLINE" not in joined
    assert "[REDACTED PRIVATE KEY]" in joined

    # Partial read starting on line 2 must also never leak the PEM body
    rd_part = ws.read(ws_id, "alice", path="key.pem", start_line=2, end_line=3)
    part_joined = "\n".join(x["text"] for x in rd_part["lines"])
    assert "MIIEpAIBAAKCAQEA" not in part_joined
    assert "SECONDSECRETBODYLINE" not in part_joined

    # CRLF file read remains lossless and preserves exact byte hash
    rd_crlf = ws.read(ws_id, "alice", path="crlf.txt")
    assert rd_crlf["lossless"] is True
    assert rd_crlf["representation_sha256"] == rd_crlf["content_sha256"]


def test_rg201_protocol_preserve_cannot_bypass_redaction_and_unquoted_secrets_redacted() -> None:
    """Regression for audit findings S-1b and S-1c."""
    from remotegear.diagnostics import redact_source_text, safe_payload

    # Unquoted high-entropy secret in .env is redacted; benign placeholder is preserved
    env_doc = (
        "API_SECRET=A7kP9mQxR2vW4zB8nC5jH3fL6\n"
        "EXAMPLE_SECRET=your_placeholder_secret_here\n"
        "BADGE=https://img.shields.io/badge/ok-green?style=flat-square\n"
    )
    cleaned, hits = redact_source_text(env_doc)
    assert hits == 1
    assert "A7kP9mQxR2vW4zB8nC5jH3fL6" not in cleaned
    assert "API_SECRET=[REDACTED]" in cleaned
    assert "your_placeholder_secret_here" in cleaned
    assert "?style=flat-square" in cleaned

    # Nested dict under 'tree' or arbitrary text under 'chunk' or tampered 'confirmation' MUST NOT bypass redaction
    payload = {
        "tree": {"nested_secret": "ghp_A7kP9mQxR2vW4zB8nC5jH3fL6dT0yU9eM1sK"},
        "chunk": "token=ghp_A7kP9mQxR2vW4zB8nC5jH3fL6dT0yU9eM1sK",
        "confirmation": "not-a-valid-phrase ghp_A7kP9mQxR2vW4zB8nC5jH3fL6dT0yU9eM1sK",
        "patch_sha256": "a" * 64,
        "workspace_id": "ws-" + "b" * 32,
    }
    out = safe_payload(payload)
    assert "ghp_A7kP9mQxR2vW4zB8nC5jH3fL6dT0yU9eM1sK" not in str(out)
    assert out["patch_sha256"] == "a" * 64
    assert out["workspace_id"] == "ws-" + "b" * 32


def test_rg201_lossy_markers_blocked_across_create_replace_patch_and_batch(tmp_path: Path, monkeypatch) -> None:
    """Regression for audit finding S-1d and safe_payload truncation metadata (S-1e)."""
    from test_qualification_scenarios import _ScenarioGitHub, _create_git_repo, _install_local_git_fetch
    from remotegear.config import WorkspaceSettings
    from remotegear.diagnostics import safe_payload
    from remotegear.errors import ValidationError
    from remotegear.workspace import WorkspaceService, open_workspace

    repo_dir = tmp_path / "repo_lossy"
    _, head = _create_git_repo(repo_dir, {"app.txt": "hello world\n"})
    repos = {"acme/lossy": (repo_dir, head)}
    gh = _ScenarioGitHub(repos)
    _install_local_git_fetch(monkeypatch, repos)

    ws = WorkspaceService(WorkspaceSettings(data_dir=str(tmp_path / "ws"), min_free_bytes=1024 * 1024))
    opened = open_workspace(gh, "acme/lossy", service=ws, owner="alice", source="branch", branch="main", expected_sha=head)
    ws_id = opened["workspace_id"]

    # New file containing [REDACTED] is rejected unless allow_lossy_markers=True
    with pytest.raises(ValidationError, match="redaction or truncation markers"):
        ws.write_file(ws_id, "alice", expected_version=0, path="new.txt", content="SECRET=[REDACTED]\n")

    # replace_text introducing [REDACTED] is rejected
    with pytest.raises(ValidationError, match="redaction or truncation markers"):
        ws.replace_text(ws_id, "alice", expected_version=0, path="app.txt", old="world", new="[REDACTED]")

    # apply_patch introducing [REDACTED] is rejected
    bad_patch = (
        "diff --git a/app.txt b/app.txt\n"
        "--- a/app.txt\n"
        "+++ b/app.txt\n"
        "@@ -1 +1 @@\n"
        "-hello world\n"
        "+hello [REDACTED]\n"
    )
    with pytest.raises(ValidationError, match="redaction or truncation markers"):
        ws.apply_patch(ws_id, "alice", expected_version=0, patch=bad_patch)

    # batch_edit replace introducing [REDACTED] is rejected atomically
    with pytest.raises(ValidationError, match="redaction or truncation markers"):
        ws.batch_edit(ws_id, "alice", expected_version=0, operations=[
            {"op": "replace", "path": "app.txt", "old": "world", "new": "[REDACTED]"},
        ])

    # safe_payload truncation updates count and representation_sha256 accurately
    big = {
        "lines": [{"n": i, "text": "x" * 100} for i in range(1, 50)],
        "complete": True,
        "lossless": True,
        "representation_sha256": "0" * 64,
    }
    trimmed = safe_payload(big, total_bytes=1024, source_mode=True)
    assert trimmed["truncated"] is True
    assert trimmed["complete"] is False
    assert trimmed["lossless"] is False
    assert trimmed["representation_sha256"] != "0" * 64
    assert "reconstruction_warning" in trimmed
