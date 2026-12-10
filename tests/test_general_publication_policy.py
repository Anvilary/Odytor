"""Regression and E2E tests for content-based publication security and workspace lifecycle."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from remotegear.config import WorkspaceSettings
from remotegear.errors import SecurityError
from remotegear.publish import PlanStore, apply_publication, plan_publication
from remotegear.workspace import WorkspaceService, open_workspace

OWNER = "octocat"
REPO = "acme/app"


def _init_bare_repo(tmp_path: Path) -> tuple[Path, str]:
    work = tmp_path / "seed"
    work.mkdir()
    subprocess.run(["git", "init", "-b", "feature/s1"], cwd=work, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=work, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=work, check=True, capture_output=True)
    (work / "README.md").write_text("# App\n", encoding="utf-8")
    (work / "core").mkdir()
    (work / "core" / "legacy_auth.py").write_text("def verify(): return True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=work, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=work, check=True, capture_output=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=work, text=True).strip()
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "--bare", str(work), str(bare)], check=True, capture_output=True)
    return bare, sha


def _make_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from remotegear.git_workspace import GitWorkspace

    bare, head = _init_bare_repo(tmp_path)

    def _fetch_tip(self, target, ref, label, **kwargs):
        subprocess.run(
            ["git", "-C", str(self.path), "-c", "protocol.file.allow=always", "fetch", "-q", str(bare), f"{ref}:refs/odytor/{label}"],
            check=True, capture_output=True,
        )
        return self.git("rev-parse", f"refs/odytor/{label}").decode().strip()

    def _fetch(self, target, ref, expected, label, **kwargs):
        actual = _fetch_tip(self, target, ref, label)
        return self.verify_fetched_revision(label, expected, actual, allow_base_ancestor=kwargs.get("allow_base_ancestor", False))

    monkeypatch.setattr(GitWorkspace, "fetch_tip", _fetch_tip)
    monkeypatch.setattr(GitWorkspace, "fetch", _fetch)
    ws = WorkspaceService(WorkspaceSettings(data_dir=str(tmp_path / "ws"), allow_publish_apply=True, min_free_bytes=64 * 1024 * 1024))
    plans = PlanStore(tmp_path / "plans")
    client = MagicMock()
    client.token = "ghs_dummy"
    client.base_url = "https://api.github.com"
    client.restricted_repo = None
    client.repo = REPO
    client.get_pr.return_value = {
        "number": 1,
        "state": "open",
        "merged": False,
        "head": {"sha": head, "ref": "feature/s1", "repo": {"full_name": REPO}},
        "base": {"sha": head, "ref": "main", "repo": {"full_name": REPO}},
    }

    def _req(method: str, path: str, **kwargs):
        if method == "GET" and path == f"repos/{REPO}":
            return SimpleNamespace(json=lambda: {"default_branch": "main", "permissions": {"pull": True, "push": True}})
        if method == "GET" and path.startswith(f"repos/{REPO}/branches/"):
            return SimpleNamespace(status_code=404, json=lambda: {})
        if method == "POST" and path == f"repos/{REPO}/git/refs":
            return SimpleNamespace(status_code=201, json=lambda: {"ref": kwargs.get("json", {}).get("ref")})
        return SimpleNamespace(status_code=200, json=lambda: {})

    client.request.side_effect = _req

    client.fetch_head = lambda r, n, dest: subprocess.run(
        ["git", "-C", str(dest), "fetch", "--depth=1", str(bare), f"{head}:refs/remotes/origin/feature/s1"],
        check=True, capture_output=True,
    )
    opened = open_workspace(
        client, REPO, service=ws, owner=OWNER, number=1, expected_head=head,
        operations=["read", "edit", "diff", "execute", "publish"], protected=True,
    )
    return ws, plans, client, bare, head, opened["workspace_id"]


def test_legitimate_engineering_paths_permitted_without_exemptions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, plans, client, _, _, ws_id = _make_stack(tmp_path, monkeypatch)
    edits = [
        {"op": "write", "path": "core/auth.py", "content": "def authenticate(user): return bool(user)\n"},
        {"op": "write", "path": "core/session_manager.py", "content": "class SessionManager: pass\n"},
        {"op": "write", "path": "core/session_header_migration.py", "content": "def migrate(): pass\n"},
        {"op": "write", "path": "src/secret_storage.py", "content": "class SecretStore: pass\n"},
        {"op": "write", "path": "routes/auth_routes.py", "content": "def login_route(): return 200\n"},
        {"op": "write", "path": "tests/test_email_oauth.py", "content": "def test_oauth(): assert True\n"},
        {"op": "write", "path": "tests/test_vault_password_not_in_argv.py", "content": "def test_vault(): assert True\n"},
        {"op": "write", "path": "tests/test_session_header_encryption_migration.py", "content": "def test_mig(): assert True\n"},
        {"op": "write", "path": "scripts/mlx_image_server.py", "content": "def serve(): pass\n"},
        {"op": "write", "path": "scripts/odysseus-mail", "content": "#!/usr/bin/env python3\nprint('mail')\n"},
        {"op": "write", "path": "scripts/build.sh", "content": "#!/bin/sh\necho ok\n"},
        {"op": "write", "path": "Dockerfile", "content": "FROM python:3.12-slim\n"},
        {"op": "write", "path": "pyproject.toml", "content": "[project]\nname = 'app'\nversion = '0.1.0'\n"},
        {"op": "write", "path": "uv.lock", "content": "version = 1\n"},
        {"op": "write", "path": ".env.example", "content": "API_KEY=example-placeholder-value\n"},
        {"op": "rename", "path": "core/legacy_auth.py", "destination": "core/auth_v2.py"},
    ]
    res = ws.batch_edit(ws_id, OWNER, expected_version=0, operations=edits)
    plan = plan_publication(
        client, REPO, ws_id, res["version"], "feat: legitimate security and build changes",
        workspaces=ws, plans=plans, jobs=None, owner=OWNER,
        max_files=50, max_changed_lines=5000, max_patch_bytes=1024 * 1024,
    )
    assert plan["plan_id"].startswith("pp-")
    assert len(plan["files"]) >= 15


def test_synthetic_credential_fixtures_allowed_real_credentials_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, plans, client, _, _, ws_id = _make_stack(tmp_path, monkeypatch)
    # Synthetic test fixtures are permitted
    r = ws.batch_edit(ws_id, OWNER, expected_version=0, operations=[
        {"op": "write", "path": "tests/test_creds.py",
         "content": (
             'AWS_EXAMPLE = "AKIAIOSFODNN7EXAMPLE"\n'
             'TEST_GH = "ghp_test_placeholder_000000000000000000"\n'
             'TEST_PW = "correct-horse-battery-staple"\n'
         )},
    ])
    plan = plan_publication(
        client, REPO, ws_id, r["version"], "test: synthetic fixtures",
        workspaces=ws, plans=plans, jobs=None, owner=OWNER,
        max_files=50, max_changed_lines=5000, max_patch_bytes=1024 * 1024,
    )
    assert plan["plan_id"].startswith("pp-")

    # Real token format in source or test is blocked
    r2 = ws.write_file(ws_id, OWNER, expected_version=r["version"], path="core/client.py",
                       content='GH_TOKEN = "ghp_A9kL2mNpQ8rStUvW3xYz5aBcDeFgHiJkLmN"\n')
    with pytest.raises(SecurityError) as exc:
        plan_publication(
            client, REPO, ws_id, r2["version"], "oops",
            workspaces=ws, plans=plans, jobs=None, owner=OWNER,
            max_files=50, max_changed_lines=5000, max_patch_bytes=1024 * 1024,
        )
    assert exc.value.diagnostic["stage"] == "secret_scan"
    assert exc.value.diagnostic["findings"][0]["kind"] == "credential_token"

    # Real private key is blocked
    r3 = ws.write_file(ws_id, OWNER, expected_version=r2["version"], path="core/client.py",
                       content='KEY = "-----BEGIN RSA PRIVATE KEY-----\\nMIIEpAIBAAKCAQEA..."\n')
    with pytest.raises(SecurityError) as exc2:
        plan_publication(
            client, REPO, ws_id, r3["version"], "oops",
            workspaces=ws, plans=plans, jobs=None, owner=OWNER,
            max_files=50, max_changed_lines=5000, max_patch_bytes=1024 * 1024,
        )
    assert exc2.value.diagnostic["stage"] == "secret_scan"
    assert exc2.value.diagnostic["findings"][0]["kind"] == "private_key"


@pytest.mark.parametrize("bad_path", [
    ".env", ".env.production", "id_rsa", "id_ed25519", "server.pem", "tls.key",
    "data/app.sqlite3", "auth.db", "credentials.json", "secrets.json", ".htpasswd",
    ".github/workflows/ci.yml", "deploy/k8s.yaml", "bin/native.so",
])
def test_sensitive_runtime_and_infra_paths_still_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_path: str) -> None:
    ws, plans, client, _, _, ws_id = _make_stack(tmp_path, monkeypatch)
    with pytest.raises(SecurityError):
        r = ws.write_file(ws_id, OWNER, expected_version=0, path=bad_path, content="x = 1\n")
        plan_publication(
            client, REPO, ws_id, r["version"], "test",
            workspaces=ws, plans=plans, jobs=None, owner=OWNER,
            max_files=50, max_changed_lines=5000, max_patch_bytes=1024 * 1024,
        )


def test_advance_workspace_false_honored_with_checkpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, plans, client, bare, head, ws_id = _make_stack(tmp_path, monkeypatch)
    r1 = ws.write_file(ws_id, OWNER, expected_version=0, path="core/auth.py", content="v1 = True\n")
    cp1 = ws.checkpoint(ws_id, OWNER, name="cp-auth", expected_version=r1["version"])
    r2 = ws.write_file(ws_id, OWNER, expected_version=cp1["version"], path="core/extra.py", content="wip = True\n")
    initial_source_tree = ws.get(ws_id, OWNER, operation="read")["source_tree"]

    plan = plan_publication(
        client, REPO, ws_id, r2["version"], "feat: auth checkpoint",
        workspaces=ws, plans=plans, jobs=None, owner=OWNER,
        max_files=50, max_changed_lines=5000, max_patch_bytes=1024 * 1024,
        checkpoint="cp-auth", advance_workspace=False,
    )
    assert plan["advance_workspace"] is False

    # Mock GitHub commit creation on PR head
    new_sha = "a" * 40
    client.graphql.return_value = {
        "createCommitOnBranch": {
            "commit": {
                "oid": new_sha,
                "url": f"https://github.com/{REPO}/commit/{new_sha}",
                "tree": {"oid": ws.get(ws_id, OWNER, operation="read")["checkpoints"]["cp-auth"]["tree"]},
                "parents": {"totalCount": 1, "nodes": [{"oid": head}]},
            }
        }
    }
    applied = apply_publication(
        client, REPO, plan["plan_id"], plan["confirmation"], True,
        workspaces=ws, plans=plans, jobs=None, owner=OWNER,
    )
    assert applied["state"] == "applied"
    assert applied.get("workspace_continuation", {}).get("workspace_advanced", False) is False

    # Baseline and unpublished WIP + checkpoints must all remain intact
    after = ws.get(ws_id, OWNER, operation="read")
    assert after["source_tree"] == initial_source_tree
    assert "cp-auth" in after["checkpoints"]
    assert [l["text"] for l in ws.read(ws_id, OWNER, path="core/extra.py")["lines"]] == ["wip = True"]

    # Idempotent retry returns the applied plan without re-committing
    retry = apply_publication(
        client, REPO, plan["plan_id"], plan["confirmation"], True,
        workspaces=ws, plans=plans, jobs=None, owner=OWNER,
    )
    assert retry["idempotent_replay"] is True
    assert client.graphql.call_count == 1


def test_secret_in_commit_message_and_version_conflict_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, plans, client, _, _, ws_id = _make_stack(tmp_path, monkeypatch)
    r1 = ws.write_file(ws_id, OWNER, expected_version=0, path="core/auth.py", content="ok = True\n")
    # Concurrent version conflict on stale expected_version=0
    from remotegear.workspace import VersionConflictError
    with pytest.raises(VersionConflictError):
        ws.write_file(ws_id, OWNER, expected_version=0, path="core/other.py", content="stale = True\n")

    # Secret in commit_message blocked
    with pytest.raises(SecurityError) as exc:
        plan_publication(
            client, REPO, ws_id, r1["version"], "feat: token ghp_A9kL2mNpQ8rStUvW3xYz5aBcDeFgHiJkLmN",
            workspaces=ws, plans=plans, jobs=None, owner=OWNER,
            max_files=50, max_changed_lines=5000, max_patch_bytes=1024 * 1024,
        )
    assert exc.value.diagnostic["stage"] == "secret_scan"
    assert exc.value.diagnostic["findings"][0]["path"] == "commit_message"
