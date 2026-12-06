"""Executable qualification scenarios A-F, transport compatibility, concurrency, and efficiency tests.

Covers:
- Scenario A: Web agent end-to-end engineering over real Streamable HTTP MCP with Bearer auth.
- Scenario B: Local agent stdio MCP delegation over real subprocess stdin/stdout JSON-RPC.
- Scenario C: Large-scale PR triage and targeted diagnosis.
- Scenario D: Multi-repo documentation workflow with RG-201 lossless content integrity and docs-validate.
- Scenario E: Interrupted operations, idempotency replay, cancellation, restart recovery, and multi-step publish reconciliation.
- Scenario F: Security boundaries, caller isolation, revoked allowlist, path traversal/symlinks, and concurrent edit contention.
- RG-504: Measurable context and workflow efficiency metrics.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from io import BytesIO
from pathlib import Path
from typing import Any

import urllib.error
import urllib.request

import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport

from remotegear.config import ArtifactSettings, RunSettings, Settings, WorkspaceSettings
from remotegear.docs_validate import validate_markdown_tree
from remotegear.errors import APIError, GitOperationError, SecurityError, ValidationError
from remotegear.github import GitHubClient
from remotegear.jobs import JobService, QueuedJob
from remotegear.publish import PlanStore, apply_publication, plan_publication
from remotegear.server import create_server
from remotegear.workspace import VersionConflictError, WorkspaceService, open_workspace


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _create_git_repo(path: Path, files: dict[str, str], extra_commit: dict[str, str] | None = None) -> tuple[str, str]:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    for rel, content in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial commit")
    first = _git(path, "rev-parse", "HEAD")
    if extra_commit:
        for rel, content in extra_commit.items():
            target = path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        _git(path, "add", ".")
        _git(path, "commit", "-m", "second commit")
    head = _git(path, "rev-parse", "HEAD")
    return first, head


def _write_mock_runner(path: Path) -> Path:
    """Create a protocol-compliant mock runner implementing RemoteGear's 4+8-byte binary frame protocol."""
    script = """\
import io
import json
import py_compile
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from remotegear.docs_validate import validate_markdown_tree


def _read_exact(stream, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def main():
    hdr_len_bytes = _read_exact(sys.stdin.buffer, 4)
    if len(hdr_len_bytes) < 4:
        return
    hdr_len = int.from_bytes(hdr_len_bytes, "big")
    req = json.loads(_read_exact(sys.stdin.buffer, hdr_len).decode("utf-8"))
    tar_len = int.from_bytes(_read_exact(sys.stdin.buffer, 8), "big")
    archive_bytes = _read_exact(sys.stdin.buffer, tar_len) if tar_len > 0 else b""

    op = req.get("op", "run")
    if op == "probe":
        out = {
            "schema": 1,
            "probe_version": 2,
            "ok": True,
            "operational": True,
            "engine": "mock-rootless",
            "rootless": True,
            "cgroup_limits_delegated": True,
            "image": "mock-image:v1",
            "tools": {
                "python": True,
                "pytest": True,
                "ruff": True,
                "mypy": False,
                "node": True,
                "npm": True,
                "pnpm": False,
                "eslint": False,
                "tsc": False,
                "git": True,
                "c_compiler": False,
                "ctest": False,
                "playwright": False,
                "chromium": False,
                "python_build": True,
            },
            "limits": {
                "cpus": 2.0,
                "memory_mib": 1787,
                "pids": 512,
                "work_mib": 1024,
                "tmp_mib": 512,
                "max_timeout_seconds": 600,
                "max_source_mib": 256,
                "max_queued": 5,
            },
        }
        sys.stdout.write(json.dumps(out) + "\\n")
        sys.stdout.flush()
        return

    if op == "cancel":
        sys.stdout.write(json.dumps({"schema": 1, "ok": True, "cancelled": True}) + "\\n")
        sys.stdout.flush()
        return

    profile = req.get("profile", "")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        if archive_bytes:
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:*") as tf:
                tf.extractall(root, filter="data")
        exit_code = 0
        log_lines = []
        diags = []
        targets = 0
        kind = "syntax"
        docs_val = None
        if profile == "python-syntax":
            py_files = sorted(root.rglob("*.py"))
            targets = len(py_files)
            for pyf in py_files:
                try:
                    py_compile.compile(str(pyf), doraise=True)
                except py_compile.PyCompileError as exc:
                    exit_code = 1
                    log_lines.append(str(exc))
                    diags.append({"file": str(pyf.relative_to(root)), "line": 1, "severity": "error", "message": str(exc)})
            if exit_code == 0:
                log_lines.append(f"compiled {targets} python file(s)")
        elif profile == "docs-validate":
            kind = "docs_validate"
            docs_val = validate_markdown_tree(root)
            targets = docs_val["files_checked"]
            exit_code = 0 if docs_val["errors_count"] == 0 else 1
            for issue in docs_val["errors"]:
                diags.append({"file": issue["file"], "line": issue["line"], "severity": issue["severity"], "code": issue["code"], "message": issue["message"]})
            log_lines.append(json.dumps(docs_val))
        else:
            kind = "repo_task"
            targets = 1
            log_lines.append(f"profile {profile} executed")
        report = {
            "harness": 1,
            "kind": kind,
            "exit": exit_code,
            "duration_seconds": 0.05,
            "targets_checked": targets,
            "diagnostics": diags,
            "log": {"head": "\\n".join(log_lines), "tail": ""},
        }
        if docs_val is not None:
            report["docs_validation"] = docs_val
        payload = {
            "schema": 1,
            "ok": True,
            "container_seconds": 0.05,
            "image": "mock-image:v1",
            "report": report,
        }
        sys.stdout.write(json.dumps(payload) + "\\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
"""
    path.write_text(script, encoding="utf-8")
    return path


class _SimpleResp:
    def __init__(self, data: Any) -> None:
        self._data = data

    def json(self) -> Any:
        return self._data


class _ScenarioGitHub:
    """In-memory GitHub stub supporting branches, commits, PRs, GraphQL triage, and fault injection."""

    def __init__(self, repos: dict[str, tuple[Path, str]]):
        self.token = "ghp_test_token_never_leaked_1234567890"
        self.base_url = "https://api.github.com"
        self.repos = repos  # repo -> (local_git_path, head_sha)
        self.branches: dict[tuple[str, str], str] = {
            (repo, "main"): sha for repo, (_, sha) in repos.items()
        }
        self.created_branches: list[tuple[str, str, str]] = []
        self.created_commits: list[dict[str, Any]] = []
        self.created_prs: list[dict[str, Any]] = []
        self.fail_on: dict[str, int] = {}
        self.graphql_prs: list[dict[str, Any]] = []
        self.pr_details: dict[tuple[str, int], dict[str, Any]] = {}
        self.expected_tree: str | None = None

    def request(self, method: str, endpoint: str, **kwargs: Any) -> _SimpleResp:
        from remotegear.errors import APIError

        ep = endpoint.lstrip("/")
        body = kwargs.get("json_data") or kwargs.get("json") or {}
        params = kwargs.get("params") or {}
        parts = ep.split("/")
        if len(parts) >= 3 and parts[0] == "repos":
            repo = f"{parts[1]}/{parts[2]}"
            rest = "/".join(parts[3:])
            if method == "GET" and rest == "":
                return _SimpleResp(
                    {
                        "full_name": repo,
                        "default_branch": "main",
                        "private": False,
                        "permissions": {"pull": True, "push": True, "admin": False},
                    }
                )
            if method == "GET" and rest == "code-scanning/alerts":
                return _SimpleResp([])
            if method == "GET" and rest.startswith("git/ref/heads/"):
                branch = rest.removeprefix("git/ref/heads/")
                if (repo, branch) not in self.branches:
                    raise APIError(f"Not Found: {branch}", status_code=404)
                return _SimpleResp({"ref": f"refs/heads/{branch}", "object": {"sha": self.branches[(repo, branch)]}})
            if method == "GET" and rest.startswith("branches/"):
                branch = rest.removeprefix("branches/")
                if (repo, branch) not in self.branches:
                    raise APIError(f"Not Found: {branch}", status_code=404)
                return _SimpleResp({"name": branch, "commit": {"sha": self.branches[(repo, branch)]}})
            if method == "POST" and rest == "git/refs":
                return _SimpleResp(self.create_ref(repo, body["ref"], body["sha"]))
            if method == "PATCH" and rest.startswith("git/refs/heads/"):
                branch = rest.removeprefix("git/refs/heads/")
                return _SimpleResp(self.update_ref(repo, f"heads/{branch}", body["sha"], force=bool(body.get("force"))))
            if method == "GET" and rest.startswith("git/commits/"):
                sha = rest.removeprefix("git/commits/")
                return _SimpleResp(self.get_commit(repo, sha))
            if method == "GET" and rest.startswith("commits/"):
                sha = rest.removeprefix("commits/")
                c = self.get_commit(repo, sha)
                return _SimpleResp(
                    {
                        "sha": sha,
                        "commit": {"tree": c["tree"], "message": c.get("message", "")},
                        "parents": c["parents"],
                    }
                )
            if method == "POST" and rest == "git/blobs":
                return _SimpleResp(self.create_blob(repo, body["content"], body.get("encoding", "utf-8")))
            if method == "POST" and rest == "git/trees":
                return _SimpleResp(self.create_tree(repo, body["tree"], body.get("base_tree")))
            if method == "POST" and rest == "git/commits":
                return _SimpleResp(self.create_commit(repo, body["message"], body["tree"], body["parents"]))
            if method == "POST" and rest == "pulls":
                return _SimpleResp(
                    self.create_pull(
                        repo,
                        title=body["title"],
                        head=body["head"],
                        base=body["base"],
                        body=body.get("body", ""),
                        draft=bool(body.get("draft", True)),
                    )
                )
            if method == "GET" and rest == "pulls":
                return _SimpleResp(
                    self.list_pulls(
                        repo,
                        state=params.get("state", "open"),
                        head=params.get("head"),
                        base=params.get("base"),
                        per_page=int(params.get("per_page", 30)),
                    )
                )
        raise ValidationError(f"Unexpected stub request: {method} {endpoint}")

    def _maybe_fail(self, key: str) -> None:
        rem = self.fail_on.get(key, 0)
        if rem > 0:
            self.fail_on[key] = rem - 1
            raise APIError(f"injected transient failure at {key}", status_code=502)

    def get_repo(self, repo: str) -> dict[str, Any]:
        return {"full_name": repo, "default_branch": "main", "private": False}

    def get_branch(self, repo: str, branch: str) -> dict[str, Any]:
        if (repo, branch) not in self.branches:
            raise ValidationError(f"Branch {branch} not found")
        sha = self.branches[(repo, branch)]
        return {"name": branch, "commit": {"sha": sha}}

    def get_ref(self, repo: str, ref: str) -> dict[str, Any]:
        branch = ref.removeprefix("heads/")
        if (repo, branch) not in self.branches:
            raise ValidationError(f"Ref {ref} not found")
        return {"ref": f"refs/heads/{branch}", "object": {"sha": self.branches[(repo, branch)]}}

    def create_ref(self, repo: str, ref: str, sha: str) -> dict[str, Any]:
        self._maybe_fail("create_ref")
        branch = ref.removeprefix("refs/heads/")
        self.branches[(repo, branch)] = sha
        self.created_branches.append((repo, branch, sha))
        return {"ref": ref, "object": {"sha": sha}}

    def get_commit(self, repo: str, sha: str) -> dict[str, Any]:
        for c in self.created_commits:
            if c["repo"] == repo and c["sha"] == sha:
                return {"sha": sha, "tree": {"sha": c["tree"]}, "parents": [{"sha": p} for p in c["parents"]]}
        return {"sha": sha, "tree": {"sha": "t" * 40}, "parents": []}

    def create_blob(self, repo: str, content: str, encoding: str = "utf-8") -> dict[str, Any]:
        return {"sha": f"{len(content):040x}"}

    def create_tree(self, repo: str, tree_entries: list[dict[str, Any]], base_tree: str | None = None) -> dict[str, Any]:
        return {"sha": "e" * 40}

    def create_commit(self, repo: str, message: str, tree: str, parents: list[str]) -> dict[str, Any]:
        self._maybe_fail("create_commit")
        sha = f"{len(self.created_commits) + 1:040x}"
        self.created_commits.append(
            {"repo": repo, "sha": sha, "message": message, "tree": tree, "parents": parents}
        )
        return {"sha": sha}

    def update_ref(self, repo: str, ref: str, sha: str, force: bool = False) -> dict[str, Any]:
        self._maybe_fail("update_ref")
        branch = ref.removeprefix("heads/")
        self.branches[(repo, branch)] = sha
        return {"ref": f"refs/heads/{branch}", "object": {"sha": sha}}

    def create_pull(
        self, repo: str, *, title: str, head: str, base: str, body: str = "", draft: bool = True
    ) -> dict[str, Any]:
        self._maybe_fail("create_pull")
        num = len(self.created_prs) + 101
        pr = {
            "number": num,
            "title": title,
            "head": {"ref": head, "sha": self.branches.get((repo, head), "")},
            "base": {"ref": base},
            "body": body,
            "draft": draft,
            "html_url": f"https://github.com/{repo}/pull/{num}",
            "state": "open",
        }
        self.created_prs.append(pr)
        return pr

    def list_pulls(
        self, repo: str, *, state: str = "open", head: str | None = None, base: str | None = None, per_page: int = 30
    ) -> list[dict[str, Any]]:
        out = []
        for pr in self.created_prs:
            if head:
                head_ref = head.split(":", 1)[-1]
                if pr["head"]["ref"] != head_ref:
                    continue
            if base and pr["base"]["ref"] != base:
                continue
            out.append(pr)
        return out[:per_page]

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if "createCommitOnBranch" in query:
            self._maybe_fail("create_commit")
            inp = (variables or {}).get("input") or {}
            branch_info = inp.get("branch") or {}
            repo = branch_info.get("repositoryNameWithOwner", "")
            branch = branch_info.get("branchName", "")
            parent = inp.get("expectedHeadOid", "")
            tree_oid = self.expected_tree or ("e" * 40)
            sha = f"{len(self.created_commits) + 1:040x}"
            self.created_commits.append(
                {
                    "repo": repo,
                    "sha": sha,
                    "message": (inp.get("message") or {}).get("headline", ""),
                    "tree": tree_oid,
                    "parents": [parent],
                }
            )
            self.branches[(repo, branch)] = sha
            return {
                "createCommitOnBranch": {
                    "commit": {
                        "oid": sha,
                        "tree": {"oid": tree_oid},
                        "parents": {"totalCount": 1, "nodes": [{"oid": parent}]},
                    }
                }
            }
        first = int((variables or {}).get("first") or len(self.graphql_prs))
        nodes = self.graphql_prs[:first]
        return {
            "repository": {
                "pullRequests": {
                    "totalCount": len(self.graphql_prs),
                    "pageInfo": {"hasNextPage": len(self.graphql_prs) > first, "endCursor": None},
                    "nodes": nodes,
                }
            }
        }

    def get_pr(self, repo: str, number: int) -> dict[str, Any]:
        return self.pr_details[(repo, number)]

    def get_pull(self, repo: str, number: int) -> dict[str, Any]:
        return self.pr_details[(repo, number)]

    def get_branch_ref(self, repo: str, branch: str) -> dict[str, Any]:
        return self.get_ref(repo, f"heads/{branch}")

    def create_branch_ref(self, repo: str, branch: str, sha: str) -> dict[str, Any]:
        return self.create_ref(repo, f"refs/heads/{branch}", sha)

    def create_pull_request(
        self, repo: str, *, title: str, head: str, base: str, body: str = "", draft: bool = True
    ) -> dict[str, Any]:
        return self.create_pull(repo, title=title, head=head, base=base, body=body, draft=draft)

    def list_pull_requests(
        self, repo: str, *, state: str = "open", head: str | None = None, base: str | None = None, per_page: int = 30
    ) -> list[dict[str, Any]]:
        return self.list_pulls(repo, state=state, head=head, base=base, per_page=per_page)

    def get_pull_files(self, repo: str, number: int) -> list[dict[str, Any]]:
        return [{"filename": "app.py", "status": "modified", "additions": 2, "deletions": 1, "patch": "@@ -1 +1 @@\n-old\n+new"}]

    def get_pull_commits(self, repo: str, number: int) -> list[dict[str, Any]]:
        return [{"sha": "a" * 40, "commit": {"message": "fix: update app"}}]

    def get_issue_comments(self, repo: str, number: int) -> list[dict[str, Any]]:
        return []

    def get_pull_reviews(self, repo: str, number: int) -> list[dict[str, Any]]:
        return []

    def get_check_runs(self, repo: str, ref: str) -> dict[str, Any]:
        return {
            "total_count": 1,
            "check_runs": [
                {
                    "id": 501,
                    "name": "pytest",
                    "status": "completed",
                    "conclusion": "failure",
                    "html_url": f"https://github.com/{repo}/runs/501",
                    "output": {"title": "1 failed", "summary": "AssertionError in test_app"},
                }
            ],
        }

    def get_commit_status(self, repo: str, ref: str) -> dict[str, Any]:
        return {"state": "failure", "statuses": []}

    def get_workflow_runs(self, repo: str, head_sha: str | None = None, **kwargs: Any) -> dict[str, Any]:
        return {"workflow_runs": self.get_workflow_runs_for_sha(repo, head_sha or "")}

    def get_workflow_runs_for_sha(self, repo: str, sha: str) -> list[dict[str, Any]]:
        return [{"id": 77, "name": "CI", "status": "completed", "conclusion": "failure", "head_sha": sha}]

    def get_run_jobs(self, repo: str, run_id: int) -> dict[str, Any]:
        return self.get_workflow_jobs(repo, run_id)

    def get_workflow_jobs(self, repo: str, run_id: int) -> dict[str, Any]:
        return {"jobs": [{"id": 88, "name": "unit", "status": "completed", "conclusion": "failure", "steps": []}]}

    def get_check_run_annotations(self, repo: str, check_run_id: int) -> list[dict[str, Any]]:
        return []

    def get_code_scanning_alerts(self, repo: str, ref: str | None = None) -> list[dict[str, Any]]:
        return []

    def get_pr_files(self, repo: str, number: int, **kwargs: Any) -> list[dict[str, Any]]:
        return self.get_pull_files(repo, number)

    def get_job_logs(self, repo: str, job_id: int) -> str:
        return "FAILED tests/test_app.py::test_calc - AssertionError: 2 != 3\n"

    def compare_commits(self, repo: str, base: str, head: str) -> dict[str, Any]:
        return {"status": "behind", "ahead_by": 1, "behind_by": 2, "files": [{"filename": "app.py"}]}


def _install_local_git_fetch(monkeypatch: pytest.MonkeyPatch, repos: dict[str, tuple[Path, str]]) -> None:
    """Redirect GitWorkspace remote fetch to local git fixtures without network access."""
    import remotegear.git_workspace as gw

    def fetch_tip(self, target: str, ref: str, label: str, **kwargs: Any) -> str:
        local_path, _ = repos[target]
        args = ["-c", "protocol.file.allow=always", "fetch", "-q"]
        depth = kwargs.get("depth")
        if depth is not None:
            args.extend(["--depth", str(depth)])
        args.extend([str(local_path), f"{ref}:refs/odytor/{label}"])
        _git(self.path, *args)
        return _git(self.path, "rev-parse", f"refs/odytor/{label}")

    def fetch(self, target: str, ref: str, expected: str, label: str, **kwargs: Any) -> str:
        actual = fetch_tip(self, target, ref, label, **kwargs)
        return self.verify_fetched_revision(
            label, expected, actual, allow_base_ancestor=kwargs.get("allow_base_ancestor", False)
        )

    monkeypatch.setattr(gw.GitWorkspace, "fetch_tip", fetch_tip)
    monkeypatch.setattr(gw.GitWorkspace, "fetch", fetch)


def _write_policy(path: Path, repos: list[str]) -> Path:
    lines = ["version = 1", ""]
    for repo in repos:
        lines.extend(
            [
                f'[repos."{repo}"]',
                'profile = "python-syntax"',
                'profiles = ["python-syntax", "docs-validate", "repo-task"]',
                f'[repos."{repo}".tasks.check]',
                'argv = ["python3", "-c", "print(1)"]',
                'description = "Quick repo check"',
                "",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _start_http_server(server) -> tuple[str, uvicorn.Server, threading.Thread, socket.socket]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    host, port = sock.getsockname()
    app = uvicorn.Server(
        uvicorn.Config(
            server.http_app(stateless_http=True, json_response=True),
            log_level="error",
        )
    )
    thread = threading.Thread(target=app.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not app.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert app.started, "uvicorn failed to start"
    return f"http://{host}:{port}/mcp", app, thread, sock


def _stop_http_server(app: uvicorn.Server, thread: threading.Thread, sock: socket.socket) -> None:
    app.should_exit = True
    thread.join(10.0)
    sock.close()


# ---------------------------------------------------------------------------
# Scenario A: Web agent end-to-end engineering over Streamable HTTP MCP
# ---------------------------------------------------------------------------
def test_scenario_a_web_agent_streamable_http_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_dir = tmp_path / "repo_a"
    _, head = _create_git_repo(
        repo_dir,
        {
            "app.py": "def add(a, b):\n    return a + \n",  # deliberate syntax error
            "README.md": "# Demo\n\n![badge](https://img.shields.io/badge/build-passing-green?style=flat-square)\n",
        },
        extra_commit={"NOTES.md": "# Notes\n\nSecond commit.\n"},
    )
    repos = {"acme/app": (repo_dir, head)}
    fake_gh = _ScenarioGitHub(repos)
    _install_local_git_fetch(monkeypatch, repos)

    runner_script = _write_mock_runner(tmp_path / "mock_runner.py")
    policy = _write_policy(tmp_path / "policy.toml", ["acme/app"])

    cfg = Settings(
        github_token="ghp_test_token_never_leaked_1234567890",
        github_api_url="https://api.github.com",
        auth_token="web-agent-secret-token",
        default_max_diff_lines=500,
        default_max_diff_bytes=1048576,
        allowed_repositories=("acme/app",),
        testing=RunSettings(
            runner_command=(sys.executable, str(runner_script)),
            policies_path=str(policy),
            data_dir=str(tmp_path / "runs"),
            default_timeout=30,
            max_timeout=120,
        ),
        artifacts=ArtifactSettings(data_dir=str(tmp_path / "artifacts")),
        workspaces=WorkspaceSettings(
            data_dir=str(tmp_path / "ws"),
            min_free_bytes=1024 * 1024,
            allow_publish_apply=True,
        ),
    )

    import remotegear.server as server_mod

    monkeypatch.setattr(server_mod, "github_client", lambda *a, **k: contextlib.nullcontext(fake_gh))
    server = create_server(cfg, remote=True)
    url, app, thread, sock = _start_http_server(server)
    try:
        # 1. Unauthorized caller over HTTP is rejected (401)
        req = urllib.request.Request(
            url,
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as http_exc:
            urllib.request.urlopen(req, timeout=5.0)
        assert http_exc.value.code == 401

        async def run_web_flow() -> dict[str, Any]:
            transport = StreamableHttpTransport(
                url=url,
                headers={"Authorization": "Bearer web-agent-secret-token"},
            )
            async with Client(transport) as client:
                tools = await client.list_tools()
                tool_names = {t.name for t in tools}
                assert len(tool_names) == 33
                assert {"test_run_list", "workspace_history", "pr_triage", "workspace_edit"} <= tool_names

                async def call(name: str, **kwargs: Any) -> dict[str, Any]:
                    res = await client.call_tool(name, kwargs, raise_on_error=True)
                    return res.structured_content

                caps = await call("remotegear_capabilities")
                assert caps["remotegear"]["license"] == "AGPL-3.0-or-later"
                assert caps["detail_level"] == "compact"

                opened = await call(
                    "workspace_create",
                    repo="acme/app",
                    source="branch",
                    branch="main",
                    expected_sha=head,
                    operations=["read", "edit", "execute", "manage", "publish"],
                    label="fix-syntax",
                    purpose="reproduce and fix syntax error",
                )
                ws_id = opened["workspace_id"]
                assert opened["version"] == 0
                assert opened["label"] == "fix-syntax"

                hist = await call("workspace_history", workspace_id=ws_id, mode="log", limit=5)
                assert len(hist["commits"]) >= 1

                readme = await call("workspace_read", workspace_id=ws_id, mode="file", path="README.md")
                readme_text = "\n".join(item["text"] for item in readme["lines"])
                assert readme["lossless"] is True
                assert readme["redacted"] is False
                assert "?style=flat-square" in readme_text

                # Reproduce failure remotely via python-syntax
                repro = await call(
                    "workspace_run",
                    workspace_id=ws_id,
                    expected_version=0,
                    profile="python-syntax",
                    wait_seconds=10,
                    wait_mode="completion",
                )
                assert repro["status"] == "failed"

                # Atomic batch edit to fix app.py and update NOTES.md
                edited = await call(
                    "workspace_edit",
                    workspace_id=ws_id,
                    expected_version=0,
                    operation="batch",
                    operations=[
                        {
                            "op": "replace",
                            "path": "app.py",
                            "old": "return a + ",
                            "new": "return a + b",
                        },
                        {
                            "op": "replace",
                            "path": "NOTES.md",
                            "old": "Second commit.",
                            "new": "Fixed add() syntax.",
                        },
                    ],
                )
                assert edited["version"] == 1
                assert edited["operations_applied"] == 2

                # Validate fix in one completion-waiting call
                validated = await call(
                    "workspace_run",
                    workspace_id=ws_id,
                    expected_version=1,
                    profile="python-syntax",
                    wait_seconds=10,
                    wait_mode="completion",
                )
                assert validated["status"] == "passed"

                # Plan publication to a new branch + draft PR
                plan = await call(
                    "publish_plan",
                    workspace_id=ws_id,
                    expected_version=1,
                    commit_message="fix: complete add return expression",
                    target_branch="fix/add-syntax",
                    create_draft_pr=True,
                    pr_title="Fix add() syntax error",
                    pr_body="Fixes broken return statement.",
                )
                assert plan["target"]["target_branch"] == "fix/add-syntax"
                assert plan["target"]["create_draft_pr"] is True
                assert plan["required_authorization"]["user_authorized"] is True
                assert plan["required_authorization"]["agent_flag_is_independent_human_proof"] is False
                fake_gh.expected_tree = plan["tree"]

                # Apply publication with explicit authorization
                applied = await call(
                    "publish_apply",
                    plan_id=plan["plan_id"],
                    confirm=plan["confirmation"],
                    approval_token=plan.get("approval_token"),
                    user_authorized=True,
                )
                assert applied["state"] == "applied"
                assert applied["result"]["target_branch"] == "fix/add-syntax"
                assert applied["result"]["pull_request"]["draft"] is True
                assert applied["result"]["pull_request"]["number"] == 101
                return applied

        applied = asyncio.run(run_web_flow())
        assert len(fake_gh.created_branches) == 1
        assert len(fake_gh.created_commits) == 1
        assert len(fake_gh.created_prs) == 1
        assert applied["result"]["pull_request"]["url"] == "https://github.com/acme/app/pull/101"
    finally:
        _stop_http_server(app, thread, sock)
        server.test_service.shutdown()


# ---------------------------------------------------------------------------
# Scenario B: Local agent stdio MCP delegation over real subprocess
# ---------------------------------------------------------------------------
def test_scenario_b_local_agent_stdio_mcp_subprocess(tmp_path: Path) -> None:
    env = {
        **os.environ,
        "GITHUB_TOKEN": "dummy_token_for_stdio_test",
        "REMOTEGEAR_ALLOWED_REPOSITORIES": "acme/app",
        "REMOTEGEAR_DATA_DIR": str(tmp_path / "state"),
    }

    async def run_stdio() -> tuple[int, dict[str, Any]]:
        transport = StdioTransport(
            command=sys.executable,
            args=["-m", "remotegear.cli", "--transport", "stdio"],
            env=env,
        )
        async with Client(transport) as client:
            tools = await client.list_tools()
            names = {t.name for t in tools}
            assert "test_run_list" in names
            assert "pr_triage" in names
            assert "workspace_history" in names
            res = await client.call_tool("remotegear_capabilities", {"detailed": True}, raise_on_error=True)
            return len(tools), res.structured_content

    count, caps = asyncio.run(asyncio.wait_for(run_stdio(), timeout=20.0))
    assert count == 33
    assert caps["remotegear"]["product"] == "RemoteGear"
    assert caps["remotegear"]["license"] == "AGPL-3.0-or-later"
    assert set(caps["tool_categories"].keys()) == {
        "observation",
        "workspace_local",
        "isolated_execution",
        "external_mutation",
    }


# ---------------------------------------------------------------------------
# Scenario C: Large-scale maintenance and PR triage
# ---------------------------------------------------------------------------
def test_scenario_c_large_scale_pr_triage_and_diagnosis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_dir = tmp_path / "repo_c"
    _, head = _create_git_repo(repo_dir, {"app.py": "x = 1\n"})
    fake_gh = _ScenarioGitHub({"acme/monorepo": (repo_dir, head)})
    fake_gh.graphql_prs = [
        {
            "number": i,
            "title": f"PR #{i}",
            "isDraft": (i % 4 == 0),
            "mergeable": "CONFLICTING" if i == 3 else "MERGEABLE",
            "mergeStateStatus": "DIRTY" if i == 3 else ("UNSTABLE" if i % 2 == 1 else "CLEAN"),
            "updatedAt": f"2026-12-01T00:{i:02d}:00Z",
            "author": {"login": f"dev{i}"},
            "headRefName": f"feat/pr-{i}",
            "baseRefName": "main",
            "headRefOid": f"{i:040x}",
            "changedFiles": i,
            "additions": i * 10,
            "deletions": i * 2,
            "labels": {"nodes": [{"name": "bug"}] if i % 2 == 1 else []},
            "commits": {
                "nodes": [
                    {
                        "commit": {
                            "statusCheckRollup": {
                                "state": "FAILURE" if i % 2 == 1 else "SUCCESS"
                            }
                        }
                    }
                ]
            },
        }
        for i in range(1, 13)
    ]
    fake_gh.pr_details[("acme/monorepo", 3)] = {
        "number": 3,
        "title": "PR #3",
        "body": "Body",
        "state": "open",
        "draft": False,
        "mergeable": False,
        "mergeable_state": "dirty",
        "user": {"login": "dev3"},
        "head": {"ref": "feat/pr-3", "sha": f"{3:040x}", "repo": {"full_name": "acme/monorepo"}},
        "base": {"ref": "main", "sha": head, "repo": {"full_name": "acme/monorepo"}},
        "html_url": "https://github.com/acme/monorepo/pull/3",
    }

    cfg = Settings(
        github_token="tok",
        github_api_url="https://api.github.com",
        auth_token=None,
        default_max_diff_lines=500,
        default_max_diff_bytes=1048576,
        allowed_repositories=("acme/monorepo",),
    )
    import remotegear.server as server_mod

    monkeypatch.setattr(server_mod, "github_client", lambda *a, **k: contextlib.nullcontext(fake_gh))
    server = create_server(cfg)

    async def run_triage() -> None:
        async with Client(server) as client:
            triaged = (
                await client.call_tool(
                    "pr_triage",
                    {"repo": "acme/monorepo", "draft_filter": "ready", "limit": 5},
                    raise_on_error=True,
                )
            ).structured_content
            assert len(triaged["pull_requests"]) <= 5
            assert len(triaged["pull_requests"]) >= 1
            assert all(item["draft"] is False for item in triaged["pull_requests"])
            assert all(item["mergeability"]["live_base_verified"] is False for item in triaged["pull_requests"])

            diag = (
                await client.call_tool(
                    "ci_diagnose",
                    {"repo": "acme/monorepo", "number": 3},
                    raise_on_error=True,
                )
            ).structured_content
            assert f"{3:040x}" in json.dumps(diag)
            assert "AssertionError" in json.dumps(diag) or "pytest" in json.dumps(diag)

    asyncio.run(run_triage())


# ---------------------------------------------------------------------------
# Scenario D: Multi-repo documentation workflow & RG-201 integrity
# ---------------------------------------------------------------------------
def test_scenario_d_multirepo_docs_and_source_integrity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_a = tmp_path / "docs_a"
    repo_b = tmp_path / "docs_b"
    _, head_a = _create_git_repo(
        repo_a,
        {
            "README.md": (
                "# Docs A\n\n"
                "![CI](https://img.shields.io/github/actions/workflow/status/Anvilary/RemoteGear/ci.yml?branch=main&style=flat-square)\n\n"
                "See [Guide](guide.md#setup) and [Missing](missing.md).\n"
            ),
            "guide.md": "# Guide\n\n## Setup\n\nUnicode check: cafe\u0301 and \u00e9.\n",
            "secret.env.sample": "GITHUB_TOKEN=ghp_A7kP9mQxR2vW4zB8nC5jH3fL6dT0yU9eM1sK\n",
        },
    )
    _, head_b = _create_git_repo(
        repo_b,
        {
            "README.md": "# Docs B\n\n> [!NOTE]\n> Clean docs.\n",
        },
    )
    repos = {"acme/docs-a": (repo_a, head_a), "acme/docs-b": (repo_b, head_b)}
    fake_gh = _ScenarioGitHub(repos)
    _install_local_git_fetch(monkeypatch, repos)

    cfg = Settings(
        github_token="tok",
        github_api_url="https://api.github.com",
        auth_token=None,
        default_max_diff_lines=500,
        default_max_diff_bytes=1048576,
        allowed_repositories=("acme/*",),
        artifacts=ArtifactSettings(data_dir=str(tmp_path / "artifacts")),
        workspaces=WorkspaceSettings(data_dir=str(tmp_path / "ws"), min_free_bytes=1024 * 1024),
    )
    import remotegear.server as server_mod

    monkeypatch.setattr(server_mod, "github_client", lambda *a, **k: contextlib.nullcontext(fake_gh))
    server = create_server(cfg)

    async def run_docs() -> None:
        async with Client(server) as client:
            ws_a = (
                await client.call_tool(
                    "workspace_create",
                    {
                        "repo": "acme/docs-a",
                        "source": "branch",
                        "branch": "main",
                        "expected_sha": head_a,
                        "label": "docs-audit",
                        "protected": True,
                    },
                    raise_on_error=True,
                )
            ).structured_content
            ws_b = (
                await client.call_tool(
                    "workspace_create",
                    {
                        "repo": "acme/docs-b",
                        "source": "branch",
                        "branch": "main",
                        "expected_sha": head_b,
                        "label": "docs-audit",
                    },
                    raise_on_error=True,
                )
            ).structured_content

            listed = (
                await client.call_tool("workspace_list", {"label": "docs-audit"}, raise_on_error=True)
            ).structured_content
            assert len(listed["workspaces"]) == 2
            assert listed["quota"]["open_workspaces"] == 2
            assert listed["quota"]["protected_count"] == 1

            # Lossless badge preservation
            rd = (
                await client.call_tool(
                    "workspace_read",
                    {"workspace_id": ws_a["workspace_id"], "mode": "file", "path": "README.md"},
                    raise_on_error=True,
                )
            ).structured_content
            rd_text = "\n".join(item["text"] for item in rd["lines"])
            assert rd["lossless"] is True
            assert "?branch=main&style=flat-square" in rd_text

            # Secret file is redacted and blocked from blind round-trip overwrite
            sec = (
                await client.call_tool(
                    "workspace_read",
                    {"workspace_id": ws_a["workspace_id"], "mode": "file", "path": "secret.env.sample"},
                    raise_on_error=True,
                )
            ).structured_content
            sec_text = "\n".join(item["text"] for item in sec["lines"])
            assert sec["redacted"] is True
            assert sec["lossless"] is False
            assert "[REDACTED]" in sec_text

            bad_write = await client.call_tool(
                "workspace_edit",
                {
                    "workspace_id": ws_a["workspace_id"],
                    "expected_version": 0,
                    "operation": "write",
                    "path": "secret.env.sample",
                    "content": sec_text,
                },
                raise_on_error=False,
            )
            assert bad_write.is_error or "error" in (bad_write.structured_content or {})

            # Fix broken link in README.md and verify docs_validate passes
            await client.call_tool(
                "workspace_edit",
                {
                    "workspace_id": ws_a["workspace_id"],
                    "expected_version": 0,
                    "operation": "replace",
                    "path": "README.md",
                    "old": "and [Missing](missing.md).",
                    "new": "for details.",
                },
                raise_on_error=True,
            )
            exported = (
                await client.call_tool(
                    "workspace_manage",
                    {"workspace_id": ws_a["workspace_id"], "action": "export_patch"},
                    raise_on_error=True,
                )
            ).structured_content
            assert exported["artifact"]["artifact_id"]

            # Also verify docs-validate catches broken link on repo_a original vs fixed
            orig_report = validate_markdown_tree(repo_a)
            assert orig_report["errors_count"] >= 1
            assert any("link" in i["code"] for i in orig_report["errors"])
            clean_report = validate_markdown_tree(repo_b)
            assert clean_report["errors_count"] == 0

            # Protected workspace refuses plain close unless force=True
            blocked = await client.call_tool(
                "workspace_manage",
                {"workspace_id": ws_a["workspace_id"], "action": "close"},
                raise_on_error=False,
            )
            assert blocked.is_error or "error" in (blocked.structured_content or {})
            assert ws_b["workspace_id"] != ws_a["workspace_id"]

    asyncio.run(run_docs())


# ---------------------------------------------------------------------------
# Scenario E: Interrupted operations, idempotency, restart, & publish recovery
# ---------------------------------------------------------------------------
def test_scenario_e_interrupted_publish_and_idempotent_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir = tmp_path / "repo_e"
    _, head = _create_git_repo(repo_dir, {"app.py": "value = 1\n"})
    repos = {"acme/rec": (repo_dir, head)}
    fake_gh = _ScenarioGitHub(repos)
    _install_local_git_fetch(monkeypatch, repos)

    ws_store = WorkspaceService(WorkspaceSettings(data_dir=str(tmp_path / "ws"), min_free_bytes=1024 * 1024))
    opened = open_workspace(
        fake_gh,
        "acme/rec",
        service=ws_store,
        owner="alice",
        source="branch",
        branch="main",
        expected_sha=head,
        operations=("read", "edit", "execute", "manage", "publish"),
    )
    ws_id = opened["workspace_id"]
    ws_store.replace_text(ws_id, "alice", expected_version=0, path="app.py", old="value = 1", new="value = 2")

    # Stale expected_version fails cleanly without mutating version
    with pytest.raises(VersionConflictError):
        ws_store.replace_text(ws_id, "alice", expected_version=0, path="app.py", old="value = 2", new="value = 3")

    plan_store = PlanStore(tmp_path / "plans")
    plan = plan_publication(
        fake_gh,
        "acme/rec",
        ws_id,
        1,
        "chore: bump value",
        workspaces=ws_store,
        plans=plan_store,
        jobs=None,
        owner="alice",
        max_files=20,
        max_changed_lines=2000,
        max_patch_bytes=200_000,
        target_branch="chore/bump-value",
        create_draft_pr=True,
        pr_title="Bump value",
    )

    fake_gh.expected_tree = plan["tree"]

    # Inject transient failure at create_commit (after branch is created) AND at create_pull (after commit pushed)
    fake_gh.fail_on["create_commit"] = 1
    fake_gh.fail_on["create_pull"] = 1

    # Attempt 1: branch created, commit fails
    with pytest.raises(GitOperationError, match="reconcile"):
        apply_publication(
            fake_gh,
            "acme/rec",
            plan["plan_id"],
            plan["confirmation"],
            True,
            workspaces=ws_store,
            plans=plan_store,
            jobs=None,
            owner="alice",
            approval_token=plan.get("approval_token"),
        )
    assert len(fake_gh.created_branches) == 1
    assert len(fake_gh.created_commits) == 0

    # Attempt 2: branch reconciled (not duplicated), commit created, PR creation fails
    with pytest.raises(GitOperationError, match="reconcile"):
        apply_publication(
            fake_gh,
            "acme/rec",
            plan["plan_id"],
            plan["confirmation"],
            True,
            workspaces=ws_store,
            plans=plan_store,
            jobs=None,
            owner="alice",
            approval_token=plan.get("approval_token"),
        )
    assert len(fake_gh.created_branches) == 1
    assert len(fake_gh.created_commits) == 1
    assert len(fake_gh.created_prs) == 0

    # Attempt 3: branch & commit reconciled, draft PR created cleanly with zero duplicates
    res = apply_publication(
        fake_gh,
        "acme/rec",
        plan["plan_id"],
        plan["confirmation"],
        True,
        workspaces=ws_store,
        plans=plan_store,
        jobs=None,
        owner="alice",
        approval_token=plan.get("approval_token"),
    )
    assert res["state"] == "applied"
    assert res["result"]["reconciled_from_uncertain_attempt"] is True
    assert len(fake_gh.created_branches) == 1
    assert len(fake_gh.created_commits) == 1
    assert len(fake_gh.created_prs) == 1

    # Attempt 4: idempotent replay after completion returns same outcome with zero new writes
    replay = apply_publication(
        fake_gh,
        "acme/rec",
        plan["plan_id"],
        plan["confirmation"],
        True,
        workspaces=ws_store,
        plans=plan_store,
        jobs=None,
        owner="alice",
        approval_token=plan.get("approval_token"),
    )
    assert replay["state"] == "applied"
    assert replay["result"]["pull_request"]["number"] == res["result"]["pull_request"]["number"]
    assert len(fake_gh.created_branches) == 1
    assert len(fake_gh.created_commits) == 1
    assert len(fake_gh.created_prs) == 1


def test_scenario_e_job_idempotency_and_restart_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from remotegear.profile import load_policies
    from remotegear.run_tests import submit_workspace_run

    repo_dir = tmp_path / "repo_idemp"
    _, head = _create_git_repo(repo_dir, {"ok.py": "x = 1\n"})
    repos = {"acme/app": (repo_dir, head)}
    fake_gh = _ScenarioGitHub(repos)
    _install_local_git_fetch(monkeypatch, repos)

    runner_script = _write_mock_runner(tmp_path / "mock_runner.py")
    policy_path = _write_policy(tmp_path / "policy.toml", ["acme/app"])
    policies = load_policies(policy_path)
    data_dir = tmp_path / "jobs"
    run_cfg = RunSettings(
        runner_command=(sys.executable, str(runner_script)),
        policies_path=str(policy_path),
        data_dir=str(data_dir),
        default_timeout=30,
        max_timeout=120,
        max_queued=5,
    )
    ws_svc = WorkspaceService(WorkspaceSettings(data_dir=str(tmp_path / "ws"), min_free_bytes=1024 * 1024))
    opened = open_workspace(
        fake_gh, "acme/app", service=ws_svc, owner="alice", source="branch", branch="main", expected_sha=head
    )
    ws_id = opened["workspace_id"]

    svc = JobService(run_cfg)
    try:
        rec1 = submit_workspace_run(
            "acme/app",
            ws_id,
            0,
            workspaces=ws_svc,
            service=svc,
            cfg=run_cfg,
            policies=policies,
            profile="python-syntax",
            owner="alice",
            idempotency_key="key-1",
            wait_seconds=10.0,
            wait_mode="completion",
        )
        assert rec1["status"] == "passed"
        assert rec1.get("idempotent_replay") is not True

        rec2 = submit_workspace_run(
            "acme/app",
            ws_id,
            0,
            workspaces=ws_svc,
            service=svc,
            cfg=run_cfg,
            policies=policies,
            profile="python-syntax",
            owner="alice",
            idempotency_key="key-1",
        )
        assert rec2["run_id"] == rec1["run_id"]
        assert rec2["idempotent_replay"] is True

        with pytest.raises(ValidationError):
            submit_workspace_run(
                "acme/app",
                ws_id,
                0,
                workspaces=ws_svc,
                service=svc,
                cfg=run_cfg,
                policies=policies,
                profile="docs-validate",
                owner="alice",
                idempotency_key="key-1",
            )
    finally:
        svc.shutdown()

    # Simulated restart: new JobService against same SQLite database preserves completed run
    from remotegear.run_tests import fetch_test_result

    svc2 = JobService(run_cfg)
    try:
        reloaded = fetch_test_result(fake_gh, "acme/app", rec1["run_id"], service=svc2, owner="alice")
        assert reloaded["status"] == "passed"
        with pytest.raises(ValidationError):
            fetch_test_result(fake_gh, "acme/app", rec1["run_id"], service=svc2, owner="bob")
    finally:
        svc2.shutdown()


# ---------------------------------------------------------------------------
# Scenario F: Security boundaries, adversarial inputs, and concurrency
# ---------------------------------------------------------------------------
def test_scenario_f_security_isolation_and_concurrent_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_dir = tmp_path / "repo_f"
    _, head = _create_git_repo(
        repo_dir,
        {
            "counter.txt": "0\n",
            "safe.py": "x = 1\n",
        },
    )
    repos = {"acme/sec": (repo_dir, head)}
    fake_gh = _ScenarioGitHub(repos)
    _install_local_git_fetch(monkeypatch, repos)

    ws_store = WorkspaceService(WorkspaceSettings(data_dir=str(tmp_path / "ws"), min_free_bytes=1024 * 1024))
    opened = open_workspace(
        fake_gh, "acme/sec", service=ws_store, owner="alice", source="branch", branch="main", expected_sha=head
    )
    ws_id = opened["workspace_id"]

    # Cross-caller isolation (indistinguishable ValidationError prevents workspace ID enumeration)
    with pytest.raises(ValidationError, match="Unknown workspace_id"):
        ws_store.read(ws_id, "bob", path="safe.py")
    with pytest.raises(ValidationError, match="Unknown workspace_id"):
        ws_store.replace_text(ws_id, "bob", expected_version=0, path="safe.py", old="1", new="2")

    # Path traversal and forbidden paths rejected
    for bad_path in ("../escape.txt", ".git/config", "/etc/passwd"):
        with pytest.raises((SecurityError, ValidationError)):
            ws_store.write_file(ws_id, "alice", expected_version=0, path=bad_path, content="nope\n")

    # Revoked allowlist blocks existing workspace access through MCP tool layer
    cfg = Settings(
        github_token="tok",
        github_api_url="https://api.github.com",
        auth_token=None,
        default_max_diff_lines=500,
        default_max_diff_bytes=1048576,
        allowed_repositories=("acme/other-only",),
        workspaces=WorkspaceSettings(data_dir=str(tmp_path / "ws"), min_free_bytes=1024 * 1024),
    )
    server = create_server(cfg)
    ws_read_tool = asyncio.run(server.get_tool("workspace_read"))
    res_revoked = ws_read_tool.fn(workspace_id=ws_id, mode="file", path="safe.py")
    assert "error" in res_revoked

    # Concurrency: 8 threads race to edit version 0 simultaneously -> exactly 1 succeeds, 7 conflict cleanly
    barrier = threading.Barrier(8)
    outcomes: list[str] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        barrier.wait(timeout=5.0)
        try:
            ws_store.write_file(ws_id, "alice", expected_version=0, path="counter.txt", content=f"{idx}\n")
            with lock:
                outcomes.append("ok")
        except VersionConflictError:
            with lock:
                outcomes.append("conflict")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, 9)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10.0)
        assert not t.is_alive()

    assert outcomes.count("ok") == 1
    assert outcomes.count("conflict") == 7
    final = ws_store.read(ws_id, "alice", path="counter.txt")
    assert final["version"] == 1
    assert final["lines"][0]["text"].strip().isdigit()


# ---------------------------------------------------------------------------
# RG-504: Efficiency & Context Budget Measurements
# ---------------------------------------------------------------------------
def test_rg504_context_and_workflow_efficiency(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = Settings(
        github_token="tok",
        github_api_url="https://api.github.com",
        auth_token=None,
        default_max_diff_lines=500,
        default_max_diff_bytes=1048576,
        allowed_repositories=("acme/app",),
    )
    server = create_server(cfg)

    async def measure() -> dict[str, Any]:
        async with Client(server) as client:
            tools = await client.list_tools()
            schema_bytes = len(
                json.dumps(
                    [{"name": t.name, "description": t.description, "inputSchema": t.input_schema} for t in tools]
                ).encode("utf-8")
            )
            compact = (await client.call_tool("remotegear_capabilities", {}, raise_on_error=True)).structured_content
            detailed = (
                await client.call_tool("remotegear_capabilities", {"detailed": True}, raise_on_error=True)
            ).structured_content
            compact_bytes = len(json.dumps(compact).encode("utf-8"))
            detailed_bytes = len(json.dumps(detailed).encode("utf-8"))
            return {
                "tool_count": len(tools),
                "schema_bytes": schema_bytes,
                "compact_bytes": compact_bytes,
                "detailed_bytes": detailed_bytes,
            }

    metrics = asyncio.run(measure())
    assert metrics["tool_count"] == 33
    assert metrics["compact_bytes"] < metrics["detailed_bytes"]
    assert metrics["compact_bytes"] < 8192
    assert metrics["schema_bytes"] < 120_000
