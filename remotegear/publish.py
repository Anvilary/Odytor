"""Guarded publication: turn a validated workspace change into one additive commit on a PR head, only when authorized.

Publication is two separate acts so that nothing reaches GitHub because tests happened to pass:

  plan   read-only. Binds the exact workspace version and tree, the complete patch digest, the expected remote
         head, the commit message, the validation evidence for that very tree and the known limitations. It
         changes nothing and returns the phrase an authorizer must repeat.
  apply  the only write. It refuses unless the caller states user authorization and quotes the plan's
         confirmation (which names the tree and patch digest), the workspace still holds exactly the planned tree,
         the recomputed patch digest equals the planned one, and the PR head is still the planned revision.

The write itself reuses the mechanisms quick_fix already earned its guarantees with: GitHub's atomic
`expectedHeadOid` for same-repository branches, a leased fast-forward push for contributor forks, the same path
policy on every changed file, no force push and no history rewrite. A plan is applied at most once. Intent is
recorded durably *before* the write; if the outcome of a write is uncertain, the next apply reconciles against the
real remote (is the head now a single child of the expected head carrying the planned tree?) instead of retrying
blindly, so a lost response can never produce a duplicate commit.

Nothing here merges, approves, comments, dispatches workflows or touches any branch but the PR head.
"""
from __future__ import annotations

import base64
import contextlib
import fcntl
import fnmatch
import hashlib
import hmac
import json
import os
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from remotegear.authorization import AUTHORIZATION_MODEL, mutation_authorization_metadata, require_user_authorization
from remotegear.diagnostics import (
    _PLACEHOLDER_WORDS,
    _PRIVATE_KEY_RE,
    _SOURCE_BEARER_RE,
    _SOURCE_SECRET_ASSIGN_RE,
    _SOURCE_TOKEN_RE,
    _SOURCE_UNQUOTED_SECRET_RE,
    safe_text,
)
from remotegear.errors import APIError, GitOperationError, GitPlusError, RevisionMismatchError, SecurityError, ValidationError
from remotegear.git_workspace import pr_context, validate_ref
from remotegear.github import validate_repo, validate_sha
from remotegear.jobs import TERMINAL
from remotegear.quick_fix import PatchSummary, _CREATE_COMMIT, _commit_identity, _validate_path
from remotegear.workspace import WorkspaceRepo, WorkspaceService

PLAN_ID = re.compile(r"^(?:pp|pb)-[0-9a-f]{32}$")
SCHEMA = 1
OPERATION = "workspace_publish"
PLAN_TTL_SECONDS = 3600
APPLIED_RETENTION_SECONDS = 24 * 3600
INLINE_PATCH_BYTES = 48 * 1024
MAX_COMMIT_MESSAGE_BYTES = 1440
MAX_BLOB_TOTAL = 1048576
_REGULAR = {"100644", "100755"}


def new_plan_id() -> str:
    return "pp-" + os.urandom(16).hex()


class PlanStore:
    """One atomic JSON file per plan; owner-bound; unapplied plans expire quickly, applied ones are kept for idempotency."""

    def __init__(self, directory: str | Path, clock: Callable[[], float] = time.time) -> None:
        self.root, self.clock = Path(directory), clock
        self._lock = threading.RLock()
        self._plan_locks: dict[str, threading.Lock] = {}

    def _thread_lock(self, plan_id: str) -> threading.Lock:
        with self._lock:
            lock = self._plan_locks.get(plan_id)
            if lock is None:
                lock = threading.Lock()
                self._plan_locks[plan_id] = lock
            return lock

    @contextlib.contextmanager
    def exclusive(self, plan_id: str) -> Iterator[None]:
        """Serialize apply/reconcile calls for a single plan across threads and processes."""
        self._path(plan_id)
        with self._thread_lock(plan_id):
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_path = self.root / f"{plan_id}.lock"
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def signing_key(self) -> bytes:
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            key_file = self.root / ".signing_key"
            if key_file.exists():
                try:
                    k = key_file.read_bytes()
                    if len(k) >= 32:
                        return k
                except OSError:
                    pass
            new_key = os.urandom(32)
            tmp = key_file.with_suffix(f".tmp-{os.getpid()}-{threading.get_ident()}")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(new_key)
            os.replace(tmp, key_file)
            return new_key

    def _path(self, plan_id: str) -> Path:
        if not isinstance(plan_id, str) or not PLAN_ID.fullmatch(plan_id):
            raise ValidationError("Unknown plan_id.")
        return self.root / f"{plan_id}.json"

    def save(self, plan: dict[str, Any]) -> None:
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            target = self._path(plan["plan_id"])
            tmp = target.with_suffix(f".tmp-{os.getpid()}-{threading.get_ident()}")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(plan, handle, separators=(",", ":"))
            os.replace(tmp, target)

    def get(self, plan_id: str, owner: str) -> dict[str, Any]:
        with self._lock:
            self.purge()
            try:
                plan = json.loads(self._path(plan_id).read_text())
            except (OSError, ValueError):
                plan = None
            if plan is None or plan["owner"] != owner:
                raise ValidationError("Unknown plan_id.")
            return plan

    def purge(self) -> None:
        now = self.clock()
        if not self.root.exists():
            return
        for path in self.root.glob("*.json"):
            if not PLAN_ID.fullmatch(path.stem):
                continue
            try:
                plan = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            keep_until = plan["expires_at"] if plan["state"] == "pending" else plan.get("applied_at", plan["created_at"]) + APPLIED_RETENTION_SECONDS
            if plan["state"] in {"pending", "applied"} and keep_until <= now:
                path.unlink(missing_ok=True)


def _iso(epoch: float | None) -> str | None:
    import datetime as dt
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat(timespec="seconds") if epoch else None


def confirmation_phrase(plan_id: str, tree: str, patch_sha256: str, *,
                        target_branch: str | None = None, create_draft_pr: bool = False,
                        branch_mode: str = "new") -> str:
    """What the authorizer must quote back: it names the plan, the exact tree, the patch digest, and any branch."""
    if target_branch:
        verb = "append" if branch_mode == "append" else "branch"
        suffix = " draft-pr" if create_draft_pr else ""
        return f"publish {plan_id} {verb} {target_branch} tree {tree[:12]} patch {patch_sha256[:12]}{suffix}"
    return f"publish {plan_id} tree {tree[:12]} patch {patch_sha256[:12]}"


def _normalize_expiry(expires_at: float | str) -> int:
    if isinstance(expires_at, (int, float)):
        return int(expires_at)
    import datetime as dt
    try:
        return int(dt.datetime.fromisoformat(str(expires_at)).timestamp())
    except Exception:
        return 0


def make_approval_token(key: bytes, plan_id: str, owner: str, repo: str, tree: str, patch_sha256: str, expires_at: float | str,
                        *, target_binding: str = "") -> str:
    msg = f"{plan_id}:{owner}:{repo}:{tree}:{patch_sha256}:{_normalize_expiry(expires_at)}"
    if target_binding:
        msg += f":{target_binding}"
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_approval_token(key: bytes, token: str, plan_id: str, owner: str, repo: str, tree: str, patch_sha256: str, expires_at: float | str,
                          *, target_binding: str = "") -> bool:
    if not isinstance(token, str) or not token:
        return False
    expected = make_approval_token(key, plan_id, owner, repo, tree, patch_sha256, expires_at, target_binding=target_binding)
    return hmac.compare_digest(token, expected)


def _target_binding(target: dict[str, Any], *, checkpoint: str | None = None) -> str:
    cp_part = f":cp={checkpoint}" if checkpoint else ""
    kind = target.get("kind")
    if kind == "new_branch":
        return f"new_branch:{target.get('target_branch')}:{target.get('source_branch')}:{target.get('source_sha')}:{int(bool(target.get('create_draft_pr')))}:{target.get('pr_title') or ''}:{target.get('pr_body_sha256') or ''}{cp_part}"
    if kind == "existing_branch":
        return f"existing_branch:{target.get('target_branch')}:{target.get('source_branch')}:{target.get('source_sha')}{cp_part}"
    return cp_part.lstrip(":")


def _is_protected_branch(branch: str, *, default_branch: str = "", protected_patterns: tuple[str, ...] = ()) -> bool:
    low = branch.casefold()
    if low in {"main", "master"}:
        return True
    if default_branch and low == default_branch.casefold():
        return True
    for pat in protected_patterns:
        if fnmatch.fnmatchcase(low, pat.casefold()):
            return True
    return False


def _changed_files(repository: WorkspaceRepo, base: str, tree: str) -> list[dict[str, Any]]:
    """Per-file status and modes between two trees; anything but a regular-file add, modify or delete is refused."""
    raw = repository.git("diff", "--raw", "--no-renames", "-z", "--no-ext-diff", "--no-textconv", base, tree).split(b"\0")
    stats: dict[str, tuple[int | None, int | None]] = {}
    for item in filter(None, repository.git("diff", "--no-renames", "--numstat", "-z", base, tree).split(b"\0")):
        a, r, name = item.decode("utf-8", errors="replace").split("\t", 2)
        stats[name] = (None if a == "-" else int(a), None if r == "-" else int(r))
    files = []
    for meta, name in zip(raw[0::2], raw[1::2]):
        if not meta:
            break
        old_mode, new_mode, _old, _new, status = meta.decode().lstrip(":").split()
        path = name.decode("utf-8", errors="replace")
        code = status[0]
        if code not in "AMD":
            raise SecurityError(f"{path}: only added, modified or deleted regular files can be published (found status {status}).")
        if code == "A" and new_mode != "100644":
            raise SecurityError(f"{path}: new files must be regular, non-executable (mode 100644), found {new_mode}.")
        if code == "M" and (old_mode != new_mode or new_mode not in _REGULAR):
            raise SecurityError(f"{path}: mode changes and non-regular files cannot be published ({old_mode} to {new_mode}).")
        if code == "D" and old_mode not in _REGULAR:
            raise SecurityError(f"{path}: only regular files can be deleted.")
        added, removed = stats.get(path, (None, None))
        if code != "D" and added is None:
            raise SecurityError(f"{path}: binary content cannot be published.")
        files.append({"path": path, "status": {"A": "added", "M": "modified", "D": "deleted"}[code], "added": added or 0, "removed": removed or 0,
                      "mode": new_mode if code != "D" else old_mode})
    return files


_KNOWN_DOC_SAMPLE_SECRETS = frozenset({
    "AKIAIOSFODNN7EXAMPLE",
    "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
})


def _is_test_or_fixture_path(path: str) -> bool:
    parts = [p.lower() for p in path.split("/")]
    return any(p in {"tests", "test", "fixtures", "fixture", "testdata", "test-int", "e2e"} for p in parts) or any(
        p.startswith("test_") or p.endswith(("_test.py", ".test.js", ".test.mjs", ".test.ts", ".spec.js", ".spec.mjs", ".spec.ts"))
        for p in parts
    )


def _is_placeholder_secret(value: str, line_text: str) -> bool:
    if value in _KNOWN_DOC_SAMPLE_SECRETS:
        return True
    low_val = value.lower()
    low_line = line_text.lower()
    if len(set(low_val)) <= 2:
        return True
    return any(w in low_val or w in low_line for w in _PLACEHOLDER_WORDS)


def _scan_publish_secrets(
    patch_bytes: bytes,
    *,
    commit_message: str = "",
    pr_title: str = "",
    pr_body: str = "",
) -> list[dict[str, Any]]:
    """Inspect added patch lines and publication metadata for real credentials/private keys.

    Distinguishes synthetic/placeholder test fixtures from live tokens and private keys
    without introducing a general-purpose secret-scanning bypass.
    """
    findings: list[dict[str, Any]] = []
    text = patch_bytes.decode("utf-8", errors="replace")
    current_path = "<unknown>"
    line_no = 0

    def _scan_line(path: str, lineno: int, line: str) -> None:
        if _PRIVATE_KEY_RE.search(line) or "-----BEGIN " in line and "PRIVATE KEY-----" in line:
            if not _is_placeholder_secret(line, line):
                findings.append({"path": path, "line": lineno, "kind": "private_key",
                                 "remediation": "Remove private key material from tracked source or use a clearly marked placeholder."})
                return
        for m in _SOURCE_TOKEN_RE.finditer(line):
            tok = m.group(0)
            if not _is_placeholder_secret(tok, line):
                findings.append({"path": path, "line": lineno, "kind": "credential_token",
                                 "remediation": "Remove live token/API key or replace with a synthetic placeholder fixture."})
                return
        for m in _SOURCE_BEARER_RE.finditer(line):
            tok = m.group(2)
            if not _is_placeholder_secret(tok, line):
                findings.append({"path": path, "line": lineno, "kind": "bearer_token",
                                 "remediation": "Remove live bearer token from source/metadata."})
                return
        if not _is_test_or_fixture_path(path):
            for pat in (_SOURCE_SECRET_ASSIGN_RE, _SOURCE_UNQUOTED_SECRET_RE):
                for m in pat.finditer(line):
                    val = m.group(3) if pat is _SOURCE_SECRET_ASSIGN_RE else m.group(2)
                    if not _is_placeholder_secret(val, line):
                        findings.append({"path": path, "line": lineno, "kind": "hardcoded_secret",
                                         "remediation": "Load credentials from runtime environment/secret store instead of hardcoding values."})
                        return

    for raw_line in text.splitlines():
        if raw_line.startswith("+++ b/"):
            current_path = raw_line[6:]
            line_no = 0
        elif raw_line.startswith("@@ "):
            parts = raw_line.split("+")
            if len(parts) > 1:
                try:
                    line_no = int(parts[1].split(",")[0].split(" ")[0]) - 1
                except ValueError:
                    line_no = 0
        elif raw_line.startswith("+") and not raw_line.startswith("+++"):
            line_no += 1
            _scan_line(current_path, line_no, raw_line[1:])

    for label, meta_text in (("commit_message", commit_message), ("pr_title", pr_title), ("pr_body", pr_body)):
        if meta_text:
            for idx, mline in enumerate(meta_text.splitlines(), 1):
                _scan_line(label, idx, mline)

    return findings


def _policy_violations(paths: list[str], repo: str | None = None,
                       path_exemptions: tuple[str, ...] | None = None,
                       allowed_categories: tuple[str, ...] = ()) -> list[dict[str, str]]:
    found = []
    for path in paths:
        try:
            _validate_path(path, repo=repo, path_exemptions=path_exemptions, allowed_categories=allowed_categories, policy_mode="publish")
        except GitPlusError as exc:
            found.append({"path": path, "reason": exc.message})
    return found


def _validation_evidence(jobs: Any | None, workspace: dict[str, Any], tree: str) -> dict[str, Any]:
    """Runs on exactly this tree, from the job store; runs on any other tree are counted, never mixed in."""
    on_tree, other = [], 0
    for run_id in workspace.get("runs", []):
        record = jobs.store.load(run_id) if jobs is not None else None
        if record is None:
            continue
        if (record.get("trees") or {}).get("effective_tree") == tree:
            on_tree.append({"run_id": run_id, "profile": record.get("profile"), "kind": record.get("kind"), "status": record.get("status"),
                            "green": record.get("status") == "passed",
                            "workspace_version": (record.get("revisions") or {}).get("workspace_version")})
        else:
            other += 1
    finished = [r for r in on_tree if r["status"] in TERMINAL and r["status"] != "completed"]
    return {"runs_on_this_tree": on_tree, "runs_on_other_trees": other,
            "any_green_on_this_tree": any(r["green"] for r in on_tree),
            "all_finished_runs_green": bool(finished) and all(r["green"] for r in finished),
            "runs_not_green": sum(not r["green"] for r in finished)}


def plan_publication(client: Any, repo: str, workspace_id: str, expected_version: int, commit_message: str, *, workspaces: WorkspaceService,
                     plans: PlanStore, jobs: Any | None, owner: str, max_files: int, max_changed_lines: int, max_patch_bytes: int,
                     path_exemptions: tuple[str, ...] | None = None,
                     allowed_categories: tuple[str, ...] = (),
                     target_branch: str | None = None,
                     branch_mode: str = "new",
                     checkpoint: str | None = None,
                     advance_workspace: bool | None = None,
                     create_draft_pr: bool = False,
                     pr_title: str | None = None,
                     pr_body: str | None = None,
                     allow_new_branch_publish: bool = True,
                     allow_existing_branch_publish: bool = False,
                     allowed_branch_prefixes: tuple[str, ...] = (),
                     protected_branches: tuple[str, ...] = (),
                     require_green_validation: bool = False,
                     allow_draft_pr: bool = True) -> dict[str, Any]:
    """Prepare (never perform) a publication. Read-only: nothing is written anywhere."""
    validate_repo(repo)
    if branch_mode not in {"new", "append"}:
        raise ValidationError("branch_mode must be 'new' or 'append'.")
    record = workspaces.get(workspace_id, owner, operation="publish")
    if record["repo"].casefold() != repo.casefold():
        raise ValidationError("Unknown workspace_id.")
    if type(expected_version) is not int or expected_version != record["version"]:
        from remotegear.workspace import VersionConflictError
        raise VersionConflictError(expected_version, record["version"], record["tree"])
    source = record["source"]
    source_kind = source.get("kind")
    is_new_branch_mode = False
    is_existing_branch_mode = False
    if source_kind == "pr_head" and record.get("pr") is not None:
        if target_branch is not None or branch_mode != "new" or create_draft_pr or pr_title is not None or pr_body is not None:
            raise ValidationError("target_branch, branch_mode, and draft PR options apply only to source='branch' workspaces.")
    elif source_kind == "branch":
        if branch_mode == "append":
            if not allow_existing_branch_publish:
                raise SecurityError("Incremental publication to an existing branch is disabled by repository policy.")
            if create_draft_pr or pr_title is not None or pr_body is not None:
                raise ValidationError("Draft PR creation is only supported with branch_mode='new'.")
            is_existing_branch_mode = True
        else:
            if not target_branch:
                raise ValidationError(
                    "Only a workspace opened from a PR head (source='pr_head') can be published in place. "
                    "To publish a source='branch' workspace, pass a new target_branch (or branch_mode='append' for an authorized feature branch).",
                    {"source_kind": source_kind},
                )
            if not allow_new_branch_publish:
                raise SecurityError("New-branch publication is disabled by repository policy.")
            is_new_branch_mode = True
    else:
        raise ValidationError("Only a workspace opened from a PR head (source='pr_head') or a branch can be published. "
                              "Prospective-merge workspaces are for reading and testing only.",
                              {"source_kind": source_kind})
    if not isinstance(commit_message, str) or not commit_message.strip() or len(commit_message.encode()) > MAX_COMMIT_MESSAGE_BYTES or "\0" in commit_message:
        raise ValidationError(f"The commit message must be 1-{MAX_COMMIT_MESSAGE_BYTES} bytes without NUL.")
    base_tree = record["source_tree"]
    if checkpoint is not None:
        if checkpoint not in record.get("checkpoints", {}):
            raise ValidationError(f"Unknown checkpoint '{checkpoint}'.", {"checkpoints": sorted(record.get("checkpoints", {}))})
        tree = record["checkpoints"][checkpoint]["tree"]
    else:
        tree = record["tree"]
    if base_tree == tree:
        raise ValidationError("The selected tree has no changes against its source revision; there is nothing to publish.")
    repository = workspaces._repo(workspace_id)
    files = _changed_files(repository, base_tree, tree)
    if len(files) > max_files:
        raise ValidationError(f"The change touches {len(files)} files; the publication limit is {max_files}.", {"stage": "limits"})
    lines = sum(f["added"] + f["removed"] for f in files)
    if lines > max_changed_lines:
        raise ValidationError(f"The change touches {lines} lines; the publication limit is {max_changed_lines}.", {"stage": "limits"})
    violations = _policy_violations([f["path"] for f in files], repo=repo, path_exemptions=path_exemptions, allowed_categories=allowed_categories)
    if violations:
        raise SecurityError("Some changed paths are not publishable under the repository write policy.", {"stage": "path_policy", "violations": violations[:20]})
    patch = workspaces.canonical_patch(workspace_id, base_tree, tree)
    if len(patch) > max_patch_bytes:
        raise ValidationError(f"The complete patch is {len(patch)} bytes; the publication limit is {max_patch_bytes}.", {"stage": "limits"})
    secret_findings = _scan_publish_secrets(
        patch,
        commit_message=commit_message,
        pr_title=pr_title or "",
        pr_body=pr_body or "",
    )
    if secret_findings:
        raise SecurityError(
            "Publication blocked: potential real credential or private key detected in added content.",
            {"stage": "secret_scan", "findings": secret_findings[:20]},
        )
    total = 0
    for f in files:
        if f["status"] != "deleted":
            blob = repository.git("cat-file", "blob", f"{tree}:{f['path']}")
            total += len(blob)
            if b"\0" in blob:
                raise SecurityError(f"{f['path']}: binary content cannot be published.")
            try:
                blob.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValidationError(f"{f['path']} is not UTF-8 text.") from exc
    blob_cap = max(MAX_BLOB_TOTAL, max_patch_bytes * 2)
    if total > blob_cap:
        raise ValidationError(f"The changed files exceed {blob_cap} bytes in total.", {"stage": "limits"})

    evidence = _validation_evidence(jobs, record, tree)
    if require_green_validation and (not evidence["any_green_on_this_tree"] or evidence["runs_not_green"] > 0):
        raise SecurityError(
            "Repository policy requires at least one passing validation run (and no failing runs) on this exact tree before publication.",
            {"stage": "validation_required", "validation": evidence},
        )
    now = workspaces.clock()
    plan_id = new_plan_id()
    patch_sha = hashlib.sha256(patch).hexdigest()

    if not is_new_branch_mode and not is_existing_branch_mode:
        head = source["head_sha"]
        pr = client.get_pr(repo, record["pr"])
        live_head = ((pr.get("head") or {}).get("sha") or "").lower()
        if pr.get("state") != "open" or pr.get("merged"):
            raise ValidationError("The pull request is no longer open.")
        if live_head != head:
            raise RevisionMismatchError(head, live_head, "The PR head moved since this workspace was opened; open a new workspace on the new head.")
        fork = ((pr.get("head") or {}).get("repo") or {}).get("full_name", "").casefold() != repo.casefold()
        limitations = ["The commit is additive: one new commit on top of the PR head. No history is rewritten and nothing is force-pushed.",
                       "Nothing is merged, approved, commented or dispatched; CI on the PR head reruns by itself on push."]
        if fork:
            limitations.append("The PR head lives in a contributor fork: the push needs GitHub-confirmed maintainer access to that branch and is made "
                               "as a leased fast-forward; the commit will not be GitHub-signed.")
        target = {"kind": "pr_head", "number": record["pr"], "head_sha": head, "head_repo": source["head_repo"], "head_ref": source["head_ref"],
                  "is_fork": fork}
        confirm = confirmation_phrase(plan_id, tree, patch_sha)
    elif is_existing_branch_mode:
        dest_branch = validate_ref(target_branch or source["branch"])
        source_branch = source["branch"]
        source_sha = source["head_sha"]
        repo_meta = client.request("GET", f"repos/{repo}").json()
        default_branch = repo_meta.get("default_branch") or ""
        if _is_protected_branch(dest_branch, default_branch=default_branch, protected_patterns=protected_branches):
            raise SecurityError(f"Direct publication to protected or default branch '{dest_branch}' is forbidden.")
        if allowed_branch_prefixes and not any(dest_branch.startswith(p) for p in allowed_branch_prefixes):
            raise SecurityError(
                f"Branch '{dest_branch}' does not match any policy-allowed publication prefix ({', '.join(allowed_branch_prefixes)})."
            )
        dest_ref = _exact_branch_ref(client, repo, dest_branch)
        if dest_ref is None:
            raise ValidationError(
                f"Target branch '{dest_branch}' does not exist; use branch_mode='new' to create it first."
            )
        live_dest_sha = validate_sha(((dest_ref.get("object") or {}).get("sha") or ""), "target branch SHA")
        if live_dest_sha != source_sha:
            raise RevisionMismatchError(
                source_sha, live_dest_sha,
                f"Branch '{dest_branch}' advanced since this workspace was opened; reconcile before publishing.",
            )
        limitations = [
            f"Appends one additive commit directly onto existing feature branch '{dest_branch}'@{source_sha[:12]} using expectedHeadOid.",
            "Never force-pushes, rewrites history, or modifies default/protected branches.",
        ]
        target = {
            "kind": "existing_branch",
            "head_repo": repo,
            "head_ref": dest_branch,
            "head_sha": source_sha,
            "target_branch": dest_branch,
            "source_branch": source_branch,
            "source_sha": source_sha,
            "branch_mode": "append",
            "is_fork": False,
        }
        confirm = confirmation_phrase(plan_id, tree, patch_sha, target_branch=dest_branch, branch_mode="append")
    else:
        assert target_branch is not None
        dest_branch = validate_ref(target_branch)
        source_branch = source["branch"]
        source_sha = source["head_sha"]
        if dest_branch == source_branch or dest_branch.casefold() in {"main", "master"}:
            raise SecurityError(f"Direct publication to source or protected default branch '{dest_branch}' is forbidden.")
        repo_meta = client.request("GET", f"repos/{repo}").json()
        default_branch = repo_meta.get("default_branch") or ""
        if _is_protected_branch(dest_branch, default_branch=default_branch, protected_patterns=protected_branches):
            raise SecurityError(f"Direct publication to protected or default branch '{dest_branch}' is forbidden.")
        if allowed_branch_prefixes and not any(dest_branch.startswith(p) for p in allowed_branch_prefixes):
            raise SecurityError(
                f"Branch '{dest_branch}' does not match any policy-allowed publication prefix ({', '.join(allowed_branch_prefixes)})."
            )
        # Verify source branch still resolves to exact pinned revision
        src_ref = client.request("GET", f"repos/{repo}/git/ref/heads/{quote(source_branch, safe='/')}").json()
        live_src_sha = validate_sha(((src_ref.get("object") or {}).get("sha") or ""), "source branch SHA")
        if live_src_sha != source_sha:
            raise RevisionMismatchError(source_sha, live_src_sha,
                                        f"Source branch '{source_branch}' moved since this workspace was opened; reconcile or reopen.")
        # Verify destination branch does NOT already exist (handles GitHub prefix-array responses)
        if _exact_branch_ref(client, repo, dest_branch) is not None:
            raise ValidationError(f"Destination branch '{dest_branch}' already exists; choose a new branch name. Existing branches are never overwritten.")

        clean_title: str | None = None
        clean_body: str | None = None
        body_sha: str | None = None
        if create_draft_pr:
            if not allow_draft_pr:
                raise SecurityError("Draft pull request creation is disabled by repository policy.")
            if not isinstance(pr_title, str) or not pr_title.strip() or "\n" in pr_title or "\0" in pr_title or len(pr_title.strip()) > 256:
                raise ValidationError("create_draft_pr=true requires a single-line pr_title (1-256 characters).")
            clean_title = pr_title.strip()
            clean_body = "" if pr_body is None else pr_body
            if not isinstance(clean_body, str) or "\0" in clean_body or len(clean_body.encode("utf-8")) > 65536:
                raise ValidationError("pr_body must be valid UTF-8 text of at most 65536 bytes.")
            body_sha = hashlib.sha256(clean_body.encode("utf-8")).hexdigest()
        elif pr_title is not None or pr_body is not None:
            raise ValidationError("pr_title and pr_body are only valid when create_draft_pr=true.")

        limitations = [
            f"Creates a brand-new branch '{dest_branch}' from '{source_branch}'@{source_sha[:12]} and adds one commit carrying the exact planned tree.",
            "Existing branches and the repository default branch are never overwritten or force-pushed.",
        ]
        if create_draft_pr:
            limitations.append(f"Opens a DRAFT pull request from '{dest_branch}' into '{source_branch}'; it is never auto-marked ready, approved, or merged.")
        else:
            limitations.append("No pull request is opened; only the new branch and commit are created.")
        target = {
            "kind": "new_branch",
            "head_repo": repo,
            "head_ref": dest_branch,
            "head_sha": source_sha,
            "target_branch": dest_branch,
            "source_branch": source_branch,
            "source_sha": source_sha,
            "branch_mode": "new",
            "create_draft_pr": bool(create_draft_pr),
            "draft": True if create_draft_pr else None,
            "pr_title": clean_title,
            "pr_body": clean_body,
            "pr_body_sha256": body_sha,
            "is_fork": False,
        }
        confirm = confirmation_phrase(plan_id, tree, patch_sha, target_branch=dest_branch, create_draft_pr=bool(create_draft_pr), branch_mode="new")

    if not evidence["runs_on_this_tree"]:
        limitations.append("No test run exists for this exact tree. Run workspace_run on this version before authorizing, or accept that it is untested.")
    elif not evidence["any_green_on_this_tree"]:
        limitations.append("No run on this exact tree passed.")
    elif evidence["runs_not_green"]:
        limitations.append(f"{evidence['runs_not_green']} run(s) on this exact tree did not pass (see validation.runs_on_this_tree); a passing run "
                           "alongside them is not a clean result, so read those runs before authorizing.")

    should_advance = bool(advance_workspace) if advance_workspace is not None else bool(checkpoint is not None or is_existing_branch_mode)
    risk_indicators = {
        "files_changed": len(files),
        "lines_changed": lines,
        "patch_bytes": len(patch),
        "large_change": len(files) > 30 or lines > 3000,
        "untested_tree": not bool(evidence["runs_on_this_tree"]),
        "has_non_green_runs": evidence["runs_not_green"] > 0,
        "checkpoint_publish": checkpoint is not None,
        "target_kind": target["kind"],
    }
    approval_token = make_approval_token(
        plans.signing_key(), plan_id, owner, repo, tree, patch_sha, now + PLAN_TTL_SECONDS,
        target_binding=_target_binding(target, checkpoint=checkpoint),
    )
    plan = {"schema": SCHEMA, "plan_id": plan_id, "owner": owner, "repo": repo, "state": "pending", "workspace_id": workspace_id,
            "workspace_version": record["version"], "tree": tree, "base_tree": base_tree, "patch_sha256": patch_sha,
            "patch_bytes": len(patch), "files": files, "commit_message": commit_message.strip(),
            "checkpoint": checkpoint, "advance_workspace": should_advance, "risk_indicators": risk_indicators,
            "target": target, "steps": {},
            "validation": evidence, "limitations": limitations, "created_at": now, "expires_at": now + PLAN_TTL_SECONDS,
            "approval_token": approval_token, "confirmation": confirm}
    plans.save(plan)
    return public_plan(plan, patch)


def public_plan(plan: dict[str, Any], patch: bytes | None = None) -> dict[str, Any]:
    out = {k: plan[k] for k in ("plan_id", "state", "repo", "workspace_id", "workspace_version", "tree", "base_tree", "patch_sha256", "patch_bytes",
                                "files", "commit_message", "target", "validation", "limitations", "confirmation")}
    if plan.get("checkpoint") is not None:
        out["checkpoint"] = plan["checkpoint"]
    if "advance_workspace" in plan:
        out["advance_workspace"] = bool(plan["advance_workspace"])
    if "risk_indicators" in plan:
        out["risk_indicators"] = plan["risk_indicators"]
    if "approval_token" in plan:
        out["approval_token"] = plan["approval_token"]
    out.update(created_at=_iso(plan["created_at"]), expires_at=_iso(plan["expires_at"]), github_mutations="none until publish_apply succeeds",
               required_authorization={"user_authorized": True, "confirm": plan["confirmation"],
                                       "approval_token": plan.get("approval_token"),
                                       "agent_flag_is_independent_human_proof": False,
                                       "note": "Show this plan to the user. Call publish_apply only with their explicit approval, passing "
                                               "user_authorized=true and the confirm text or approval_token above. Agent-supplied flags are "
                                               "policy gates, not independently verifiable proof of human consent."})
    if plan.get("result"):
        out["result"] = plan["result"]
    if patch is not None:
        if len(patch) <= INLINE_PATCH_BYTES:
            out["patch"] = patch.decode("utf-8", errors="replace")
        else:
            out["patch_omitted"] = "The complete patch is larger than the inline limit; page it with workspace_diff (its patch_sha256 equals this plan's)."
    return out


def _blobs(repository: WorkspaceRepo, tree: str, files: list[dict[str, Any]]) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    additions, deletions = [], []
    for f in files:
        if f["status"] == "deleted":
            deletions.append({"path": f["path"]})
        else:
            blob = repository.git("cat-file", "blob", f"{tree}:{f['path']}")
            additions.append({"path": f["path"], "contents": base64.b64encode(blob).decode()})
    return additions, deletions


def _reconcile(repository: WorkspaceRepo, plan: dict[str, Any]) -> dict[str, Any]:
    """Decide from the real remote whether an earlier attempt landed: a single child of the expected head with the planned tree."""
    target = plan["target"]
    tip = repository.fetch_tip(target["head_repo"], target["head_ref"], "head")
    if tip == target["head_sha"]:
        return {"state": "not_applied", "remote_head": tip}
    lineage = repository.git("rev-list", "--parents", "-n", "1", tip).decode().split()
    tip_tree = repository.git("rev-parse", f"{tip}^{{tree}}").decode().strip()
    if lineage == [tip, target["head_sha"]] and tip_tree == plan["tree"]:
        return {"state": "applied", "remote_head": tip}
    return {"state": "diverged", "remote_head": tip}


def _exact_branch_ref(client: Any, repo: str, branch: str) -> dict[str, Any] | None:
    """Fetch exact refs/heads/<branch>; safely handles GitHub's prefix-array response on partial matches."""
    wanted = f"refs/heads/{branch}"
    try:
        data = client.request("GET", f"repos/{repo}/git/ref/heads/{quote(branch, safe='/')}").json()
    except APIError as exc:
        if exc.status_code == 404:
            return None
        raise
    if isinstance(data, dict):
        return data if data.get("ref") == wanted else None
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and item.get("ref") == wanted:
                return item
    return None


def apply_publication(client: Any, repo: str, plan_id: str, confirm: str, user_authorized: bool, *, workspaces: WorkspaceService,
                      plans: PlanStore, jobs: Any | None, owner: str, approval_token: str | None = None,
                      path_exemptions: tuple[str, ...] | None = None,
                      allowed_categories: tuple[str, ...] = ()) -> dict[str, Any]:
    """The only GitHub write in this module. Every precondition is re-checked against live state, not against the plan alone."""
    validate_repo(repo)
    with plans.exclusive(plan_id):
        return _apply_publication_locked(
            client, repo, plan_id, confirm, user_authorized,
            workspaces=workspaces, plans=plans, jobs=jobs, owner=owner,
            approval_token=approval_token, path_exemptions=path_exemptions,
            allowed_categories=allowed_categories,
        )


def _apply_publication_locked(client: Any, repo: str, plan_id: str, confirm: str, user_authorized: bool, *, workspaces: WorkspaceService,
                              plans: PlanStore, jobs: Any | None, owner: str, approval_token: str | None = None,
                              path_exemptions: tuple[str, ...] | None = None,
                              allowed_categories: tuple[str, ...] = ()) -> dict[str, Any]:
    plan = plans.get(plan_id, owner)
    if plan["repo"].casefold() != repo.casefold():
        raise ValidationError("Unknown plan_id.")
    if plan["state"] == "applied":
        return {**public_plan(plan), "idempotent_replay": True, "note": "This plan was already applied; nothing was written again."}
    require_user_authorization(user_authorized, operation="Publishing")
    target = plan["target"]
    binding = _target_binding(target, checkpoint=plan.get("checkpoint"))
    token_valid = False
    if approval_token is not None:
        token_valid = verify_approval_token(plans.signing_key(), approval_token, plan_id, owner, plan["repo"],
                                            plan["tree"], plan["patch_sha256"], plan["expires_at"], target_binding=binding)
        if not token_valid:
            raise SecurityError("The supplied approval_token is invalid or does not match this plan.", {"required": "approval_token"})
    expected_confirm = (
        confirmation_phrase(plan_id, plan["tree"], plan["patch_sha256"],
                            target_branch=target.get("target_branch"), create_draft_pr=bool(target.get("create_draft_pr")),
                            branch_mode=target.get("branch_mode", "append" if target.get("kind") == "existing_branch" else "new"))
        if target.get("kind") in {"new_branch", "existing_branch"}
        else confirmation_phrase(plan_id, plan["tree"], plan["patch_sha256"])
    )
    confirm_valid = isinstance(confirm, str) and (confirm == plan["confirmation"] or confirm == expected_confirm)
    if not token_valid and not confirm_valid:
        raise SecurityError("The confirmation does not match this plan. It must quote the plan's confirmation text exactly, which names "
                            "the tree and patch digest the user approved.", {"required": "confirm"})
    if plan["state"] == "pending" and plan["expires_at"] <= workspaces.clock():
        raise ValidationError("This plan expired; create a new plan from the workspace.")
    if plan["state"] not in {"pending", "unknown_outcome", "applying"}:
        raise ValidationError(f"This plan is in state '{plan['state']}' and cannot be applied.")
    needs_reconcile = plan["state"] in {"unknown_outcome", "applying"}
    record = workspaces.get(plan["workspace_id"], owner, operation="publish")
    cp_name = plan.get("checkpoint")
    if cp_name is not None:
        cp_entry = (record.get("checkpoints") or {}).get(cp_name)
        if cp_entry is None or cp_entry.get("tree") != plan["tree"] or record["source_tree"] != plan["base_tree"]:
            raise SecurityError("The planned checkpoint or workspace baseline changed after this plan was made. Create a new plan.",
                                {"checkpoint": cp_name, "planned_tree": plan["tree"]})
    elif record["version"] != plan["workspace_version"] or record["tree"] != plan["tree"]:
        raise SecurityError("The workspace changed after this plan was made. Create a new plan for the current tree.",
                            {"planned_version": plan["workspace_version"], "current_version": record["version"]})
    repository = workspaces._repo(plan["workspace_id"])
    repository.client = client
    patch = workspaces.canonical_patch(plan["workspace_id"], plan["base_tree"], plan["tree"])
    if hashlib.sha256(patch).hexdigest() != plan["patch_sha256"]:
        raise SecurityError("The recomputed patch does not match the planned digest; refusing to publish.")
    files = _changed_files(repository, plan["base_tree"], plan["tree"])
    if files != plan["files"]:
        raise SecurityError("The changed-file list no longer matches the plan; refusing to publish.")
    if _policy_violations([f["path"] for f in files], repo=repo, path_exemptions=path_exemptions, allowed_categories=allowed_categories):
        raise SecurityError("The planned paths are no longer publishable under the repository write policy.")
    secret_findings = _scan_publish_secrets(
        patch,
        commit_message=plan.get("commit_message") or "",
        pr_title=(target.get("pr_title") or ""),
        pr_body=(target.get("pr_body") or ""),
    )
    if secret_findings:
        raise SecurityError(
            "Publication blocked: potential real credential or private key detected in added content.",
            {"stage": "secret_scan", "findings": secret_findings[:20]},
        )

    if target.get("kind") == "new_branch":
        return _apply_new_branch(client, repo, plan, repository, plans=plans, jobs=jobs, workspaces=workspaces,
                                 needs_reconcile=needs_reconcile)
    if target.get("kind") == "existing_branch":
        return _apply_existing_branch(client, repo, plan, repository, plans=plans, jobs=jobs, workspaces=workspaces,
                                      needs_reconcile=needs_reconcile)

    if needs_reconcile:
        verdict = _reconcile(repository, plan)
        if verdict["state"] == "applied":
            return _finish(plans, plan, verdict["remote_head"], target, reconciled=True, jobs=jobs, workspaces=workspaces)
        if verdict["state"] == "diverged":
            raise RevisionMismatchError(target["head_sha"], verdict["remote_head"],
                                        "The PR head is neither the expected head nor this plan's commit; nothing was written. Inspect the PR and re-plan.")
    context = pr_context(client, repo, target["number"], target["head_sha"], write=True, operation=OPERATION)
    if context["head_repo"].casefold() != target["head_repo"].casefold() or context["head_ref"] != target["head_ref"]:
        raise SecurityError("The PR now targets a different head branch than the plan.")
    plan["state"] = "applying"
    plan["attempts"] = plan.get("attempts", 0) + 1
    plans.save(plan)  # intent is durable before the write: a crash from here on is reconciled, never blindly retried
    try:
        if context["is_fork"]:
            new_sha = _push_fork(repository, client, repo, plan, context)
        else:
            new_sha = _create_commit(client, plan, context, repository)
    except (APIError, GitOperationError) as exc:
        outcome = (exc.diagnostic or {}).get("outcome", "unknown") if isinstance(exc, GitOperationError) else "unknown"
        plan["state"] = "pending" if outcome == "rejected" else "unknown_outcome"
        plans.save(plan)
        diag = {**(exc.diagnostic or {}), "outcome": outcome, "plan_id": plan_id, "plan_state": plan["state"]}
        message = ("GitHub rejected the write; nothing changed. The plan can be applied again." if outcome == "rejected" else
                   "The outcome of the write is uncertain. Do not create a new plan: call publish_apply again with the same plan and it will "
                   "reconcile against the real remote before doing anything.")
        raise GitOperationError(message, diag) from exc
    return _finish(plans, plan, new_sha, target, reconciled=False, jobs=jobs, workspaces=workspaces)


def _reconcile_new_branch(client: Any, repo: str, plan: dict[str, Any]) -> dict[str, Any]:
    """Inspect real remote branch/commit/PR state before retrying an uncertain new-branch publication."""
    target = plan["target"]
    dest_branch = target["target_branch"]
    source_sha = target["source_sha"]
    owner_name = repo.split("/", 1)[0]
    info: dict[str, Any] = {"branch_exists": False, "commit_sha": None, "pr": None}
    ref = _exact_branch_ref(client, repo, dest_branch)
    if ref is None:
        info["state"] = "not_created"
        return info
    live_sha = validate_sha(((ref.get("object") or {}).get("sha") or ""), "target branch SHA")
    info["branch_exists"] = True
    if live_sha == source_sha:
        info["state"] = "branch_at_base"
    else:
        commit = client.request("GET", f"repos/{repo}/git/commits/{live_sha}").json()
        parents = [p.get("sha") for p in (commit.get("parents") or []) if isinstance(p, dict)]
        tree_sha = (commit.get("tree") or {}).get("sha")
        if parents == [source_sha] and tree_sha == plan["tree"]:
            info["state"] = "commit_landed"
            info["commit_sha"] = live_sha
        else:
            info["state"] = "diverged"
            info["remote_head"] = live_sha
            return info
    if target.get("create_draft_pr") and info.get("state") == "commit_landed":
        prs = client.request("GET", f"repos/{repo}/pulls", params={
            "state": "open", "head": f"{owner_name}:{dest_branch}", "base": target["source_branch"],
        }).json()
        if isinstance(prs, list):
            for pr in prs:
                if (pr.get("head") or {}).get("ref") == dest_branch and (pr.get("base") or {}).get("ref") == target["source_branch"]:
                    info["pr"] = {
                        "number": pr.get("number"),
                        "url": pr.get("html_url"),
                        "draft": bool(pr.get("draft")),
                    }
                    break
    return info


def _apply_new_branch(client: Any, repo: str, plan: dict[str, Any], repository: WorkspaceRepo, *,
                      plans: PlanStore, jobs: Any | None, workspaces: WorkspaceService,
                      needs_reconcile: bool = False) -> dict[str, Any]:
    target = plan["target"]
    dest_branch = target["target_branch"]
    source_branch = target["source_branch"]
    source_sha = target["source_sha"]
    steps = plan.setdefault("steps", {})
    reconciled = False

    if needs_reconcile or plan["state"] in {"unknown_outcome", "applying"}:
        reconciled = True
        verdict = _reconcile_new_branch(client, repo, plan)
        if verdict["state"] == "diverged":
            raise RevisionMismatchError(
                source_sha, verdict["remote_head"],
                f"Branch '{dest_branch}' exists with unexpected commits; refusing to overwrite. Inspect remote and re-plan.",
            )
        if verdict["state"] in {"branch_at_base", "commit_landed"}:
            steps["branch_created"] = {"ref": dest_branch, "base_sha": source_sha}
        if verdict["state"] == "commit_landed":
            steps["commit_created"] = {"sha": verdict["commit_sha"], "tree": plan["tree"]}
        if verdict.get("pr"):
            steps["pr_created"] = verdict["pr"]
        plans.save(plan)
    else:
        if _exact_branch_ref(client, repo, dest_branch) is not None:
            raise ValidationError(f"Destination branch '{dest_branch}' already exists; refusing to overwrite.")

    plan["state"] = "applying"
    plan["attempts"] = plan.get("attempts", 0) + 1
    plans.save(plan)

    try:
        # Step 1: Create new branch at exact source_sha
        if "branch_created" not in steps:
            client.request("POST", f"repos/{repo}/git/refs", json_data={
                "ref": f"refs/heads/{dest_branch}",
                "sha": source_sha,
            })
            steps["branch_created"] = {"ref": dest_branch, "base_sha": source_sha}
            plans.save(plan)

        # Step 2: Create additive commit with expectedHeadOid = source_sha
        if "commit_created" not in steps:
            ctx = {"head_repo": repo, "head_ref": dest_branch, "head_sha": source_sha}
            new_sha = _create_commit(client, plan, ctx, repository)
            steps["commit_created"] = {"sha": new_sha, "tree": plan["tree"]}
            plans.save(plan)
        else:
            new_sha = steps["commit_created"]["sha"]

        # Step 3: Optionally create draft pull request
        pr_info = steps.get("pr_created")
        if target.get("create_draft_pr") and not pr_info:
            pr_resp = client.request("POST", f"repos/{repo}/pulls", json_data={
                "title": target["pr_title"],
                "head": dest_branch,
                "base": source_branch,
                "body": target.get("pr_body") or "",
                "draft": True,
            }).json()
            pr_info = {
                "number": pr_resp.get("number"),
                "url": pr_resp.get("html_url") or f"https://github.com/{repo}/pull/{pr_resp.get('number')}",
                "draft": bool(pr_resp.get("draft", True)),
                "head_ref": dest_branch,
                "base_ref": source_branch,
            }
            steps["pr_created"] = pr_info
            plans.save(plan)
    except (APIError, GitOperationError) as exc:
        plan["state"] = "unknown_outcome"
        plans.save(plan)
        diag = {
            **(exc.diagnostic or {}),
            "outcome": "unknown",
            "plan_id": plan["plan_id"],
            "plan_state": plan["state"],
            "completed_steps": sorted(steps.keys()),
        }
        raise GitOperationError(
            "The multi-step branch publication was interrupted or returned an uncertain outcome. "
            "Call publish_apply again with the same plan_id to reconcile completed steps without duplicating branches, commits, or PRs.",
            diag,
        ) from exc

    return _finish(plans, plan, new_sha, target, reconciled=reconciled, jobs=jobs, workspaces=workspaces,
                   extra_result={
                       "target_branch": dest_branch,
                       "source_branch": source_branch,
                       "branch_url": f"https://github.com/{repo}/tree/{dest_branch}",
                       **({"pull_request": steps["pr_created"]} if "pr_created" in steps else {}),
                       "completed_steps": sorted(steps.keys()),
                   })


def _reconcile_existing_branch(client: Any, repo: str, plan: dict[str, Any]) -> dict[str, Any]:
    """Inspect real remote branch state before retrying an uncertain additive branch commit."""
    target = plan["target"]
    dest_branch = target["target_branch"]
    source_sha = target["source_sha"]
    ref = _exact_branch_ref(client, repo, dest_branch)
    if ref is None:
        return {"state": "missing", "remote_head": None}
    live_sha = validate_sha(((ref.get("object") or {}).get("sha") or ""), "target branch SHA")
    if live_sha == source_sha:
        return {"state": "not_applied", "remote_head": live_sha}
    commit = client.request("GET", f"repos/{repo}/git/commits/{live_sha}").json()
    parents = [p.get("sha") for p in (commit.get("parents") or []) if isinstance(p, dict)]
    tree_sha = (commit.get("tree") or {}).get("sha")
    if parents == [source_sha] and tree_sha == plan["tree"]:
        return {"state": "applied", "remote_head": live_sha}
    return {"state": "diverged", "remote_head": live_sha}


def _apply_existing_branch(client: Any, repo: str, plan: dict[str, Any], repository: WorkspaceRepo, *,
                           plans: PlanStore, jobs: Any | None, workspaces: WorkspaceService,
                           needs_reconcile: bool = False) -> dict[str, Any]:
    target = plan["target"]
    dest_branch = target["target_branch"]
    source_sha = target["source_sha"]
    reconciled = False

    if needs_reconcile or plan["state"] in {"unknown_outcome", "applying"}:
        verdict = _reconcile_existing_branch(client, repo, plan)
        if verdict["state"] == "applied":
            return _finish(plans, plan, verdict["remote_head"], target, reconciled=True, jobs=jobs, workspaces=workspaces,
                           extra_result={
                               "target_branch": dest_branch,
                               "branch_mode": "append",
                               "branch_url": f"https://github.com/{repo}/tree/{dest_branch}",
                           })
        if verdict["state"] == "diverged":
            raise RevisionMismatchError(
                source_sha, verdict["remote_head"],
                f"Branch '{dest_branch}' diverged from expected head {source_sha[:12]}; refusing to overwrite.",
            )
        if verdict["state"] == "missing":
            raise ValidationError(f"Target branch '{dest_branch}' no longer exists on remote.")
        reconciled = True
    else:
        dest_ref = _exact_branch_ref(client, repo, dest_branch)
        if dest_ref is None:
            raise ValidationError(f"Target branch '{dest_branch}' does not exist on remote.")
        live_sha = validate_sha(((dest_ref.get("object") or {}).get("sha") or ""), "target branch SHA")
        if live_sha != source_sha:
            raise RevisionMismatchError(
                source_sha, live_sha,
                f"Branch '{dest_branch}' advanced concurrently on remote; reconcile before publishing.",
            )

    plan["state"] = "applying"
    plan["attempts"] = plan.get("attempts", 0) + 1
    plans.save(plan)

    try:
        ctx = {"head_repo": repo, "head_ref": dest_branch, "head_sha": source_sha}
        new_sha = _create_commit(client, plan, ctx, repository)
    except (APIError, GitOperationError) as exc:
        outcome = (exc.diagnostic or {}).get("outcome", "unknown") if isinstance(exc, GitOperationError) else "unknown"
        plan["state"] = "pending" if outcome == "rejected" else "unknown_outcome"
        plans.save(plan)
        diag = {**(exc.diagnostic or {}), "outcome": outcome, "plan_id": plan["plan_id"], "plan_state": plan["state"]}
        message = (
            "GitHub rejected the additive branch commit; nothing changed." if outcome == "rejected"
            else "The outcome of the additive branch commit is uncertain. Call publish_apply again with the same plan_id to reconcile."
        )
        raise GitOperationError(message, diag) from exc

    return _finish(plans, plan, new_sha, target, reconciled=reconciled, jobs=jobs, workspaces=workspaces,
                   extra_result={
                       "target_branch": dest_branch,
                       "branch_mode": "append",
                       "branch_url": f"https://github.com/{repo}/tree/{dest_branch}",
                   })


def _create_commit(client: Any, plan: dict[str, Any], context: dict[str, Any], repository: WorkspaceRepo) -> str:
    additions, deletions = _blobs(repository, plan["tree"], plan["files"])
    headline, _, body = plan["commit_message"].partition("\n")
    data = client.graphql(_CREATE_COMMIT, {"input": {
        "branch": {"repositoryNameWithOwner": context["head_repo"], "branchName": context["head_ref"]},
        "expectedHeadOid": context["head_sha"], "message": {"headline": headline, "body": body},
        "fileChanges": {"additions": additions, **({"deletions": deletions} if deletions else {})}}})
    commit = (data.get("createCommitOnBranch") or {}).get("commit") or {}
    parents = commit.get("parents") or {}
    if (commit.get("tree", {}).get("oid") != plan["tree"] or parents.get("totalCount") != 1
            or parents.get("nodes") != [{"oid": context["head_sha"]}]):
        raise GitOperationError("The commit response did not match the plan; reconcile before retrying.",
                                {"outcome": "unknown", "commit": commit.get("oid"), "expected_tree": plan["tree"], "observed_tree": (commit.get("tree") or {}).get("oid")})
    return validate_sha(commit.get("oid", ""))


def _push_fork(repository: WorkspaceRepo, client: Any, repo: str, plan: dict[str, Any], context: dict[str, Any]) -> str:
    login, email = _commit_identity(client)
    repository.identity = (login, email)
    head_repo, head_ref, head_sha = context["head_repo"], context["head_ref"], context["head_sha"]
    new_sha = validate_sha(repository.git("commit-tree", plan["tree"], "-p", head_sha, "-m", plan["commit_message"]).decode().strip())
    repository.push_fast_forward(head_repo, head_ref, head_sha, new_sha, OPERATION)
    try:
        remote = repository.git("ls-remote", "--refs", "--", repository.url(head_repo), f"refs/heads/{head_ref}", network=True,
                                credential_repo=head_repo).decode().split()
    except GitOperationError as exc:
        raise GitOperationError("Push accepted, remote verification unavailable. Reconcile before retrying.", {"outcome": "unknown", "new_sha": new_sha}) from exc
    if not remote or remote[0] != new_sha:
        raise GitOperationError("Push returned success but the remote revision differs; reconcile before retrying.",
                                {"outcome": "unknown", "new_sha": new_sha, "observed_sha": remote[0] if remote else None})
    return new_sha


def _finish(plans: PlanStore, plan: dict[str, Any], new_sha: str, target: dict[str, Any], *, reconciled: bool, jobs: Any | None,
            workspaces: WorkspaceService, extra_result: dict[str, Any] | None = None) -> dict[str, Any]:
    plan["state"] = "applied"
    plan["applied_at"] = workspaces.clock()
    ws_id = plan.get("workspace_id")
    owner = plan.get("owner")
    continuation: dict[str, Any] = {}
    if "advance_workspace" in plan:
        should_advance = bool(plan["advance_workspace"])
    else:
        should_advance = plan.get("checkpoint") is not None
    if ws_id and owner:
        if should_advance and hasattr(workspaces, "advance_base"):
            try:
                advanced = workspaces.advance_base(
                    ws_id, owner,
                    new_head_sha=new_sha,
                    new_base_tree=plan["tree"],
                    new_branch=target.get("target_branch") or target.get("head_ref"),
                )
                continuation = {
                    "workspace_advanced": True,
                    "workspace_preserved": True,
                    "remaining_unpublished_changes": advanced["tree"] != advanced["source_tree"],
                    "preserved_checkpoints": sorted(advanced.get("checkpoints") or {}),
                }
            except Exception as exc:
                continuation = {"workspace_advanced": False, "workspace_preserved": True, "advance_error": str(exc)[:200]}
        elif hasattr(workspaces, "close"):
            try:
                workspaces.close(ws_id, owner)
            except Exception:
                pass
    plan["result"] = {"new_sha": new_sha, "expected_head": target["head_sha"], "head_repo": target["head_repo"], "head_ref": target["head_ref"],
                      "tree_sha": plan["tree"], "commit_url": f"https://github.com/{target['head_repo']}/commit/{new_sha}",
                      "changed_files": [f["path"] for f in plan["files"]], "patch_sha256": plan["patch_sha256"],
                      "reconciled_from_uncertain_attempt": reconciled, "remote_verified": True, "force_push": False, "history_rewritten": False,
                      "validation_at_apply": {"tests_run_by_this_call": False, **plan["validation"]},
                      **({"checkpoint": plan["checkpoint"]} if plan.get("checkpoint") else {}),
                      **continuation,
                      **(extra_result or {})}
    plans.save(plan)
    return public_plan(plan)


def new_body_plan_id() -> str:
    return "pb-" + os.urandom(16).hex()


def confirmation_phrase_body(plan_id: str, repo: str, number: int, current_digest: str, replacement_digest: str) -> str:
    return (
        f"I approve updating the body of draft PR #{number} on {repo} "
        f"(plan {plan_id}, current digest {current_digest[:8]}, replacement digest {replacement_digest[:8]})"
    )


def plan_pr_body(
    client: Any,
    repo: str,
    number: int,
    expected_head: str,
    body: str,
    *,
    plans: PlanStore,
    owner: str,
) -> dict[str, Any]:
    """Prepare a body-only update plan for a draft PR. Read-only: nothing is written to GitHub."""
    validate_repo(repo)
    if type(number) is not int or number <= 0:
        raise ValidationError(f"Pull request number must be positive (got {number}).")
    expected_head = validate_sha(expected_head, "expected_head").lower()
    if not isinstance(body, str):
        raise ValidationError("body must be a string.")
    body_bytes = body.encode("utf-8")
    if len(body_bytes) > 65536:
        raise ValidationError(f"Replacement body exceeds limit of 65536 bytes (got {len(body_bytes)} bytes).")

    pr = client.get_pr(repo, number)
    if pr.get("state") != "open" or pr.get("merged"):
        raise ValidationError("The pull request is no longer open.")
    if pr.get("draft") is not True:
        raise SecurityError(
            "pr_body operations are only permitted on draft pull requests to protect public review context.",
            {"draft": pr.get("draft", False)},
        )
    live_head = ((pr.get("head") or {}).get("sha") or "").lower()
    if live_head != expected_head:
        raise RevisionMismatchError(expected_head, live_head, "The PR head moved; inspect the PR before planning.")

    current_body = pr.get("body") or ""
    current_digest = hashlib.sha256(current_body.encode("utf-8")).hexdigest()
    replacement_digest = hashlib.sha256(body_bytes).hexdigest()

    plan_id = new_body_plan_id()
    now = plans.clock()
    expires_at = now + PLAN_TTL_SECONDS
    confirm = confirmation_phrase_body(plan_id, repo, number, current_digest, replacement_digest)

    plan = {
        "schema": SCHEMA,
        "kind": "pr_body",
        "plan_id": plan_id,
        "owner": owner,
        "repo": repo,
        "number": number,
        "expected_head": expected_head,
        "expected_draft": True,
        "current_body_digest": current_digest,
        "replacement_body": body,
        "replacement_body_digest": replacement_digest,
        "state": "pending",
        "created_at": now,
        "expires_at": expires_at,
        "confirmation": confirm,
    }
    plans.save(plan)

    return {
        "plan_id": plan_id,
        "kind": "pr_body",
        "repo": repo,
        "number": number,
        "expected_head": expected_head,
        "is_draft": True,
        "current_body_digest": current_digest,
        "replacement_body_digest": replacement_digest,
        "body_preview": safe_text(body, 500),
        "confirmation": confirm,
        "expires_at": _iso(expires_at),
        "state": "pending",
    }


def apply_pr_body(
    client: Any,
    repo: str,
    plan_id: str,
    confirm: str,
    user_authorized: bool,
    *,
    plans: PlanStore,
    owner: str,
) -> dict[str, Any]:
    """Apply an approved body update plan to a draft PR with strict invariant verification."""
    validate_repo(repo)
    with plans.exclusive(plan_id):
        return _apply_pr_body_locked(client, repo, plan_id, confirm, user_authorized, plans=plans, owner=owner)


def _apply_pr_body_locked(
    client: Any,
    repo: str,
    plan_id: str,
    confirm: str,
    user_authorized: bool,
    *,
    plans: PlanStore,
    owner: str,
) -> dict[str, Any]:
    plan = plans.get(plan_id, owner)
    if plan.get("kind") != "pr_body" or plan["repo"].casefold() != repo.casefold():
        raise ValidationError("Unknown plan_id.")
    if plan["state"] == "applied":
        return {
            "plan_id": plan_id,
            "kind": "pr_body",
            "repo": repo,
            "number": plan["number"],
            "status": "applied",
            "idempotent_replay": True,
            "note": "This plan was already applied; nothing was written again.",
        }
    require_user_authorization(user_authorized, operation="Updating the PR body")
    if not isinstance(confirm, str) or confirm != plan["confirmation"]:
        raise SecurityError(
            "The confirmation does not match this plan. It must quote the plan's confirmation text exactly.",
            {"required": "confirm"},
        )
    if plan["expires_at"] <= plans.clock():
        raise ValidationError("This plan expired; create a new body plan.")
    if plan["state"] != "pending":
        raise ValidationError(f"This plan is in state '{plan['state']}' and cannot be applied.")

    number = plan["number"]
    # Re-read PR before write
    pr = client.get_pr(repo, number)
    if pr.get("state") != "open" or pr.get("merged"):
        raise ValidationError("The pull request is no longer open.")
    if pr.get("draft") is not True:
        raise SecurityError("The PR is no longer a draft; body update aborted.")
    live_head = ((pr.get("head") or {}).get("sha") or "").lower()
    if live_head != plan["expected_head"].lower():
        raise RevisionMismatchError(plan["expected_head"], live_head, "PR head moved before body update.")

    live_body = pr.get("body") or ""
    live_digest = hashlib.sha256(live_body.encode("utf-8")).hexdigest()
    if live_digest != plan["current_body_digest"]:
        raise SecurityError("The PR body changed since this plan was created; re-plan with current body.")

    orig_title = pr.get("title")
    orig_base_ref = (pr.get("base") or {}).get("ref")
    orig_base_sha = (pr.get("base") or {}).get("sha")

    # Update body
    try:
        client.request("PATCH", f"repos/{repo}/pulls/{number}", json_data={"body": plan["replacement_body"]})
    except Exception as exc:
        raise GitOperationError(f"GitHub rejected the body update: {exc}") from exc

    # Immediate post-write read-back to verify invariants
    after_pr = client.get_pr(repo, number)
    after_head = ((after_pr.get("head") or {}).get("sha") or "").lower()
    after_base_ref = (after_pr.get("base") or {}).get("ref")
    after_base_sha = (after_pr.get("base") or {}).get("sha")
    after_draft = after_pr.get("draft") is True
    after_title = after_pr.get("title")
    after_body = after_pr.get("body") or ""

    invariants_ok = (
        after_head == plan["expected_head"].lower()
        and after_base_ref == orig_base_ref
        and after_base_sha == orig_base_sha
        and after_draft is True
        and after_title == orig_title
        and after_body == plan["replacement_body"]
    )
    if not invariants_ok:
        raise GitOperationError("Invariant violation after PR body update: title, base, head, or draft state changed unexpectedly.")

    plan["state"] = "applied"
    plan["applied_at"] = plans.clock()
    plans.save(plan)

    return {
        "plan_id": plan_id,
        "kind": "pr_body",
        "repo": repo,
        "number": number,
        "status": "applied",
        "body_sha256": plan["replacement_body_digest"],
        "invariants_verified": {
            "title": True,
            "base_ref": True,
            "base_sha": True,
            "head_sha": True,
            "draft": True,
            "body_matches": True,
        },
        "applied_at": _iso(plan["applied_at"]),
    }
