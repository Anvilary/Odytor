"""Disposable engineering workspaces: exact-revision source an agent can read, search, edit, diff and test.

A workspace is a small private Git object store plus a JSON state record. Its working state is a *tree
object* and a monotonically increasing version, never a checked-out directory: paths exist only as tree
entries, so there is no filesystem to escape from and no symlink to follow. Reads (`ls-tree`, `cat-file`,
`grep <tree>`) and writes (`update-index --cacheinfo`, `write-tree`) go through hardened Git
(`GitWorkspace`: no inherited config, hooks, filters or credentials) and never execute repository code.

Concurrency: every mutation holds an exclusive per-workspace file lock and must name the version it was
based on (`expected_version`); a stale caller gets a VersionConflictError carrying the current version and
tree and changes nothing. Reads see an atomically replaced state record and immutable objects.

Nothing here talks to GitHub except creation (fetch) and publication (a separate module).
"""
from __future__ import annotations

import ast
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

from remotegear.config import WorkspaceSettings
from remotegear.diagnostics import REDACTION_MARKERS, redact_source_text, safe_text
from remotegear.errors import GitOperationError, GitPlusError, SecurityError, ValidationError
from remotegear.git_workspace import GitWorkspace
from remotegear.github import validate_sha
from remotegear.overlay import MAX_CHANGED_LINES, parse_patch
from remotegear.procs import run_bounded

SCHEMA = 1
POLICY_VERSION = 1
WS_ID = re.compile(r"ws-[0-9a-f]{32}")
CHECKPOINT_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,39}")
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")
MAX_BATCH_OPS = 50
MAX_HISTORY_LIMIT = 50
MAX_BLAME_LINES = 200
MAX_FETCH_DEPTH = 200
ALL_OPERATIONS = ("read", "search", "edit", "diff", "execute", "artifacts", "manage", "publish")
# "publish" is the only operation that can lead to a GitHub write, so a workspace never has it unless the creator asks for it by name.
DEFAULT_OPERATIONS = tuple(op for op in ALL_OPERATIONS if op != "publish")
MAX_HISTORY = 50
MAX_PATH_BYTES = 400
READ_MAX_LINES = 400
READ_MAX_BYTES = 65536
SEARCH_MAX_RESULTS = 100
TREE_MAX_ENTRIES = 500
SYMBOL_MAX_BYTES = 256 * 1024
_FORBIDDEN_WRITE_COMPONENTS = frozenset({".git", ".gitmodules"})
_REGULAR_MODES = frozenset({"100644", "100755"})


class VersionConflictError(GitPlusError):
    """The caller edited from a stale workspace version; nothing was changed."""

    def __init__(self, expected: int, current: int, tree: str) -> None:
        super().__init__(f"Workspace version conflict: expected {expected}, current is {current}. "
                         "Re-read the workspace state and reapply the change; nothing was modified.",
                         {"expected_version": expected, "current_version": current, "current_tree": tree})


def new_workspace_id() -> str:
    return "ws-" + os.urandom(16).hex()


def validate_path(path: Any, *, write: bool = False) -> str:
    """A plain repository-relative path. Nothing else ever reaches a Git argument or a tar header."""
    if not isinstance(path, str) or not path:
        raise ValidationError("path must be a non-empty repository-relative string.", {"stage": "path"})
    if len(path.encode("utf-8", errors="replace")) > MAX_PATH_BYTES:
        raise ValidationError("path is too long.", {"stage": "path"})
    if path.startswith("/") or path.endswith("/") or "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise SecurityError("path must be relative, use '/' separators and contain no control characters.", {"stage": "path"})
    parts = path.split("/")
    if any(p in {"", ".", ".."} for p in parts):
        raise SecurityError("path must not contain empty, '.' or '..' components.", {"stage": "path"})
    if any(p.casefold() == ".git" for p in parts):
        raise SecurityError("paths inside .git are not addressable.", {"stage": "path"})
    if write and any(p.casefold() in _FORBIDDEN_WRITE_COMPONENTS for p in parts):
        raise SecurityError(f"{parts[-1]} cannot be modified in a workspace.", {"stage": "path"})
    try:
        path.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationError("path must be valid UTF-8.", {"stage": "path"}) from exc
    return path


def _write_path(path: str) -> str:
    return validate_path(path, write=True)


class WorkspaceRepo(GitWorkspace):
    """The hardened GitWorkspace, pointed at a durable directory that is neither created nor removed per call."""

    def __init__(self, directory: Path, client: Any = None) -> None:
        super().__init__(client)
        self.root = directory
        self.path = directory / "repo"

    def __enter__(self) -> WorkspaceRepo:
        if not (self.path / ".git").exists():
            self.path.mkdir(parents=True, exist_ok=True)
            self.git("init", "--quiet", "--template=")
        return self

    def __exit__(self, *exc: Any) -> None:  # durable: the service decides when a workspace is removed
        return None

    def stream(self, *args: str, timeout: float = 20.0, max_bytes: int = 1 << 20) -> tuple[bytes, bool, int | None]:
        """Run a read-only git command with a hard output and time bound; returns (stdout, overflowed, returncode)."""
        result = run_bounded(self.command("-C", str(self.path), *args), env=self.environment(), timeout=timeout, max_stdout=max_bytes)
        if result.timed_out:
            raise GitOperationError("The search timed out; narrow the pattern or the path.", {"stage": "timeout"})
        return result.stdout, result.overflowed, result.returncode


def _iso(epoch: float | None) -> str | None:
    import datetime as dt
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat(timespec="seconds") if epoch else None


def _numbered(text: str, start: int) -> list[dict[str, Any]]:
    return [{"n": start + i, "text": line} for i, line in enumerate(text.split("\n"))]


class WorkspaceService:
    """Durable, bounded workspaces owned by one authenticated caller each."""

    def __init__(self, cfg: WorkspaceSettings, clock: Callable[[], float] = time.time,
                 artifacts: Any | None = None) -> None:
        self.cfg = cfg
        self.clock = clock
        self.artifacts = artifacts
        self.root = Path(cfg.data_dir)
        self._last_purge = 0.0
        self._guard = threading.Lock()  # fcntl locks are per process; this serializes threads inside it
        self._locks: dict[str, threading.Lock] = {}
        self._started = False

    # --- storage ---------------------------------------------------------------------------
    def start(self) -> None:
        if not self._started:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.root, 0o700)
            self._started = True

    def _dir(self, ws_id: str) -> Path:
        if not isinstance(ws_id, str) or not WS_ID.fullmatch(ws_id):
            raise ValidationError("Unknown workspace_id.")
        return self.root / ws_id

    def _load(self, ws_id: str) -> dict[str, Any] | None:
        try:
            return json.loads((self._dir(ws_id) / "state.json").read_text())
        except (OSError, ValueError, ValidationError):
            return None

    def _save(self, record: dict[str, Any]) -> None:
        target = self._dir(record["workspace_id"]) / "state.json"
        tmp = target.with_suffix(f".tmp-{os.getpid()}-{threading.get_ident()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(record, handle, separators=(",", ":"))
        os.replace(tmp, target)

    def records(self) -> list[dict[str, Any]]:
        found = []
        for state in self.root.glob("ws-*/state.json"):
            try:
                found.append(json.loads(state.read_text()))
            except (OSError, ValueError):
                continue
        return found

    def _thread_lock(self, ws_id: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(ws_id, threading.Lock())

    @contextlib.contextmanager
    def _exclusive(self, ws_id: str) -> Iterator[None]:
        """Serialize mutations across threads and across processes that share the data directory."""
        directory = self._dir(ws_id)
        with self._thread_lock(ws_id):
            fd = os.open(directory / "lock", os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def get(self, ws_id: str, owner: str, *, operation: str) -> dict[str, Any]:
        """The caller's live workspace, or one indistinguishable error for unknown, foreign and expired ids."""
        self.start()
        self.purge()
        record = self._load(ws_id)
        if record is None or record["owner"] != owner or record["expires_at"] <= self.clock():
            raise ValidationError("Unknown workspace_id.")
        if operation not in record["scope"]["operations"]:
            raise SecurityError(f"This workspace's authorization scope does not include '{operation}'.",
                                {"allowed_operations": record["scope"]["operations"], "policy_version": POLICY_VERSION})
        return record

    # --- lifecycle -------------------------------------------------------------------------
    @staticmethod
    def _validate_label(label: Any) -> str | None:
        if label is None or label == "":
            return None
        if not isinstance(label, str) or not LABEL_RE.fullmatch(label.strip()):
            raise ValidationError("label must be 1-64 characters of letters, digits, '.', '_', ':', '/', or '-'.")
        return label.strip()

    @staticmethod
    def _validate_purpose(purpose: Any) -> str | None:
        if purpose is None or purpose == "":
            return None
        if not isinstance(purpose, str) or "\0" in purpose or len(purpose.strip()) > 160:
            raise ValidationError("purpose must be a string of at most 160 characters.")
        return purpose.strip()

    def _effective_limits(self, record: dict[str, Any] | None = None,
                          policy_limits: dict[str, Any] | None = None) -> dict[str, Any]:
        base = self.limits()
        if record is not None and isinstance(record.get("limits"), dict):
            base.update(record["limits"])
        if policy_limits:
            for k, v in policy_limits.items():
                if k in base and v is not None:
                    base[k] = v
        # Keep derived byte/MiB fields aligned
        base["max_workspace_bytes"] = int(base["max_workspace_mib"]) * (1 << 20)
        return base

    def create(self, *, owner: str, repo: str, source: dict[str, Any], populate: Callable[[WorkspaceRepo], str],
               pr: int | None, operations: tuple[str, ...] | None = None,
               label: str | None = None, purpose: str | None = None, protected: bool = False,
               policy_limits: dict[str, Any] | None = None) -> dict[str, Any]:
        """Reserve space, let `populate` fetch the objects, and record the workspace atomically (state.json last)."""
        clean_label = self._validate_label(label)
        clean_purpose = self._validate_purpose(purpose)
        self.start()
        self.purge(force=True)
        live = self.records()
        mine = [r for r in live if r["owner"] == owner and r["expires_at"] > self.clock()]
        if len(mine) >= self.cfg.max_per_owner:
            raise ValidationError("Workspace limit reached; close one with workspace_manage(action='close') first.",
                                  {"max_per_owner": self.cfg.max_per_owner, "open": [r["workspace_id"] for r in mine]})
        if protected:
            protected_mine = [r for r in mine if r.get("protected")]
            if len(protected_mine) >= self.cfg.max_protected_per_owner:
                raise ValidationError(
                    f"Protected workspace limit reached ({self.cfg.max_protected_per_owner}); unprotect or close an existing protected workspace first.",
                    {"max_protected_per_owner": self.cfg.max_protected_per_owner},
                )
        eff_limits = self._effective_limits(None, policy_limits)
        max_ws_bytes = eff_limits["max_workspace_bytes"]
        if sum(r.get("bytes", 0) for r in live) + min(max_ws_bytes, self.cfg.max_workspace_bytes) > self.cfg.max_total_bytes:
            raise ValidationError("The workspace store is full; retry after workspaces expire or are closed.")
        if shutil.disk_usage(self.root).free < self.cfg.min_free_bytes + min(max_ws_bytes, self.cfg.max_workspace_bytes):
            raise ValidationError("Insufficient disk space to create a workspace.")
        scope = tuple(dict.fromkeys(operations or DEFAULT_OPERATIONS))
        if not set(scope) <= set(ALL_OPERATIONS):
            raise ValidationError(f"operations must be a subset of: {', '.join(ALL_OPERATIONS)}.")
        ws_id = new_workspace_id()
        directory = self._dir(ws_id)
        directory.mkdir(mode=0o700)
        try:
            with WorkspaceRepo(directory) as repository:
                tree = populate(repository)
                size = self._repo_bytes(repository)
                if size > max_ws_bytes:
                    raise ValidationError("The repository exceeds the workspace size limit.", {"max_bytes": max_ws_bytes})
                repository.git("update-ref", "refs/remotegear/current", tree)
                repository.git("update-ref", "refs/remotegear/source", tree)
                files = self._count_files(repository, tree)
            now = self.clock()
            ttl_h = eff_limits["protected_ttl_hours"] if protected else eff_limits["ttl_hours"]
            public_limits = {k: v for k, v in eff_limits.items() if k != "max_workspace_bytes"}
            record = {"schema": SCHEMA, "workspace_id": ws_id, "owner": owner, "repo": repo, "pr": pr, "source": source,
                      "source_tree": tree, "tree": tree, "version": 0, "checkpoints": {}, "history": [],
                      "created_at": now, "updated_at": now, "expires_at": now + ttl_h * 3600,
                      "bytes": size, "files": files, "runs": [], "artifacts": [],
                      "label": clean_label, "purpose": clean_purpose, "protected": bool(protected),
                      "limits": public_limits, "scope": {"operations": list(scope), "policy_version": POLICY_VERSION}}
            self._save(record)
            return record
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise

    def limits(self) -> dict[str, Any]:
        c = self.cfg
        return {"ttl_hours": c.ttl_hours, "max_ttl_hours": c.max_ttl_hours,
                "protected_ttl_hours": c.protected_ttl_hours, "protected_max_ttl_hours": c.protected_max_ttl_hours,
                "recovery_retention_hours": c.recovery_retention_hours,
                "max_workspace_mib": c.max_workspace_bytes // (1 << 20),
                "max_file_bytes": c.max_file_bytes, "max_changed_files": c.max_changed_files,
                "max_checkpoints": c.max_checkpoints, "max_runs": c.max_runs,
                "read_max_lines": c.read_max_lines, "read_max_bytes": c.read_max_bytes,
                "search_max_results": c.search_max_results}

    def close(self, ws_id: str, owner: str, *, force: bool = False) -> dict[str, Any]:
        record = self.get(ws_id, owner, operation="manage")
        if record.get("protected") and not force:
            raise ValidationError(
                "This workspace is marked protected; pass force=true or clear protected first before closing.",
                {"stage": "protected", "workspace_id": ws_id},
            )
        with self._exclusive(ws_id):
            shutil.rmtree(self._dir(ws_id), ignore_errors=True)
        return {"workspace_id": ws_id, "closed": True, "repo": record["repo"], "final_version": record["version"],
                "final_tree": record["tree"], "unpublished_changes": record["tree"] != record["source_tree"]}

    def set_metadata(self, ws_id: str, owner: str, *, label: Any = ..., purpose: Any = ..., protected: bool | None = None) -> dict[str, Any]:
        record = self.get(ws_id, owner, operation="manage")
        new_label = record.get("label") if label is ... else self._validate_label(label)
        new_purpose = record.get("purpose") if purpose is ... else self._validate_purpose(purpose)
        if protected is True and not record.get("protected"):
            mine = [r for r in self.list_for(owner) if r.get("protected")]
            if len(mine) >= self.cfg.max_protected_per_owner:
                raise ValidationError(
                    f"Protected workspace limit reached ({self.cfg.max_protected_per_owner}).",
                    {"max_protected_per_owner": self.cfg.max_protected_per_owner},
                )
        with self._exclusive(ws_id):
            record = self._load(ws_id) or record
            record["label"] = new_label
            record["purpose"] = new_purpose
            if protected is not None:
                was_protected = bool(record.get("protected"))
                record["protected"] = bool(protected)
                if record["protected"] and not was_protected:
                    eff = self._effective_limits(record)
                    ceiling = record["created_at"] + eff["protected_max_ttl_hours"] * 3600
                    record["expires_at"] = min(max(record["expires_at"], self.clock() + eff["protected_ttl_hours"] * 3600), ceiling)
            record["updated_at"] = self.clock()
            self._save(record)
        return record

    def extend(self, ws_id: str, owner: str, hours: float) -> dict[str, Any]:
        record = self.get(ws_id, owner, operation="manage")
        eff = self._effective_limits(record)
        max_ttl = eff["protected_max_ttl_hours"] if record.get("protected") else eff["max_ttl_hours"]
        if not 0 < hours <= max_ttl:
            raise ValidationError(f"hours must be between 0 and {max_ttl}.")
        with self._exclusive(ws_id):
            record = self._load(ws_id) or record
            eff = self._effective_limits(record)
            max_ttl = eff["protected_max_ttl_hours"] if record.get("protected") else eff["max_ttl_hours"]
            ceiling = record["created_at"] + max_ttl * 3600
            record["expires_at"] = min(max(record["expires_at"], self.clock() + hours * 3600), ceiling)
            self._save(record)
        return record

    def peek(self, ws_id: str, owner: str) -> dict[str, Any] | None:
        """The caller's live workspace record, or None; unlike get() it is scope-free and never raises."""
        record = self._load(ws_id) if isinstance(ws_id, str) and WS_ID.fullmatch(ws_id) else None
        return record if record and record["owner"] == owner and record["expires_at"] > self.clock() else None

    def list_for(self, owner: str, *, repo: str | None = None, label: str | None = None,
                 purpose: str | None = None) -> list[dict[str, Any]]:
        self.start()
        self.purge()
        items = [r for r in self.records() if r["owner"] == owner and r["expires_at"] > self.clock()]
        if repo:
            rf = repo.strip().casefold()
            if rf.endswith("/*"):
                prefix = rf[:-1]
                items = [r for r in items if r["repo"].casefold().startswith(prefix)]
            else:
                items = [r for r in items if r["repo"].casefold() == rf]
        if label:
            lf = label.strip().casefold()
            items = [r for r in items if (r.get("label") or "").casefold() == lf]
        if purpose:
            pf = purpose.strip().casefold()
            items = [r for r in items if pf in (r.get("purpose") or "").casefold()]
        items.sort(key=lambda r: r.get("updated_at", 0.0), reverse=True)
        return items

    def owner_quota(self, owner: str) -> dict[str, Any]:
        mine = self.list_for(owner)
        return {
            "open_workspaces": len(mine),
            "max_per_owner": self.cfg.max_per_owner,
            "remaining_slots": max(self.cfg.max_per_owner - len(mine), 0),
            "owner_storage_bytes": sum(r.get("bytes", 0) for r in mine),
            "max_total_bytes": self.cfg.max_total_bytes,
            "protected_count": sum(1 for r in mine if r.get("protected")),
            "max_protected_per_owner": self.cfg.max_protected_per_owner,
        }

    def _recovery_dir(self) -> Path:
        return self.root / "recovery"

    def _preserve_on_expiry(self, record: dict[str, Any]) -> None:
        """Preserve an independently recoverable patch artifact when a protected workspace expires with unpublished work."""
        if self.artifacts is None or not record.get("protected"):
            return
        if record.get("tree") == record.get("source_tree"):
            return
        ws_id = record["workspace_id"]
        try:
            patch_bytes = self.canonical_patch(ws_id, record["source_tree"], record["tree"])
            if not patch_bytes:
                return
            eff = self._effective_limits(record)
            ret_h = eff["recovery_retention_hours"]
            patch_sha = hashlib.sha256(patch_bytes).hexdigest()
            meta = self.artifacts.put(
                owner=record["owner"],
                repo=record["repo"],
                kind="patch",
                name=f"recovery-{ws_id}-v{record['version']}.patch",
                data=patch_bytes,
                context={
                    "workspace_id": ws_id,
                    "workspace_version": record["version"],
                    "source_tree": record["source_tree"],
                    "tree": record["tree"],
                    "patch_sha256": patch_sha,
                    "recovery_reason": "protected_workspace_expired",
                },
                retention_hours=ret_h,
            )
            rec_dir = self._recovery_dir()
            rec_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            now = self.clock()
            tombstone = {
                "workspace_id": ws_id,
                "owner": record["owner"],
                "repo": record["repo"],
                "label": record.get("label"),
                "purpose": record.get("purpose"),
                "source": record.get("source"),
                "source_tree": record["source_tree"],
                "tree": record["tree"],
                "version": record["version"],
                "checkpoints": sorted(record.get("checkpoints") or {}),
                "artifact_id": meta["artifact_id"],
                "patch_sha256": patch_sha,
                "patch_bytes": len(patch_bytes),
                "expired_at": now,
                "recovery_expires_at": meta["expires_at"],
            }
            tmp = rec_dir / f"{ws_id}.tmp"
            tmp.write_text(json.dumps(tombstone, separators=(",", ":")))
            os.replace(tmp, rec_dir / f"{ws_id}.json")
        except Exception:
            # Never block expiry cleanup on recovery failure.
            return

    def list_recovered(self, owner: str, *, repo: str | None = None) -> list[dict[str, Any]]:
        """List recovery records for expired protected workspaces belonging to `owner`."""
        rec_dir = self._recovery_dir()
        if not rec_dir.is_dir():
            return []
        now = self.clock()
        found = []
        for path in rec_dir.glob("ws-*.json"):
            try:
                item = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if item.get("recovery_expires_at", 0) <= now:
                path.unlink(missing_ok=True)
                continue
            if item.get("owner") != owner:
                continue
            if repo:
                rf = repo.strip().casefold()
                if rf.endswith("/*"):
                    if not item.get("repo", "").casefold().startswith(rf[:-1]):
                        continue
                elif item.get("repo", "").casefold() != rf:
                    continue
            found.append({
                "workspace_id": item["workspace_id"],
                "repo": item["repo"],
                "label": item.get("label"),
                "purpose": item.get("purpose"),
                "source": item.get("source"),
                "version": item.get("version"),
                "checkpoints": item.get("checkpoints", []),
                "artifact_id": item["artifact_id"],
                "patch_sha256": item["patch_sha256"],
                "patch_bytes": item["patch_bytes"],
                "expired_at": _iso(item.get("expired_at")),
                "recovery_expires_at": _iso(item.get("recovery_expires_at")),
            })
        found.sort(key=lambda x: x.get("expired_at") or "", reverse=True)
        return found

    def purge(self, *, force: bool = False) -> int:
        """Remove expired workspaces and half-created debris; preserve protected unpublished work first."""
        now = self.clock()
        if not force and now - self._last_purge < 60:
            return 0
        self._last_purge = now
        removed = 0
        if not self.root.exists():
            return 0
        for directory in self.root.glob("ws-*"):
            state = directory / "state.json"
            record = None
            try:
                record = json.loads(state.read_text())
                expired = record["expires_at"] <= now
            except (OSError, ValueError, KeyError):
                expired = now - directory.stat().st_mtime > 3600  # a create that never finished
            if expired:
                if isinstance(record, dict):
                    self._preserve_on_expiry(record)
                shutil.rmtree(directory, ignore_errors=True)
                removed += 1
        rec_dir = self._recovery_dir()
        if rec_dir.is_dir():
            for path in rec_dir.glob("ws-*.json"):
                try:
                    if json.loads(path.read_text()).get("recovery_expires_at", 0) <= now:
                        path.unlink(missing_ok=True)
                except (OSError, ValueError):
                    continue
        return removed

    # --- helpers ---------------------------------------------------------------------------
    def _repo(self, ws_id: str) -> WorkspaceRepo:
        return WorkspaceRepo(self._dir(ws_id)).__enter__()

    @staticmethod
    def _repo_bytes(repository: WorkspaceRepo) -> int:
        out = repository.git("count-objects", "-v").decode()
        values = dict(line.split(": ", 1) for line in out.splitlines() if ": " in line)
        return (int(values.get("size", 0)) + int(values.get("size-pack", 0)) + int(values.get("size-garbage", 0))) * 1024

    @staticmethod
    def _count_files(repository: WorkspaceRepo, tree: str) -> int:
        return repository.git("ls-tree", "-r", "-z", "--name-only", tree).count(b"\0")

    def _entry(self, repository: WorkspaceRepo, tree: str, path: str) -> tuple[str, str, str, int | None] | None:
        """(mode, type, oid, size) of one exact path in a tree, or None."""
        out = repository.git("ls-tree", "-z", "-l", tree, "--", path)
        for raw in filter(None, out.split(b"\0")):
            meta, _, name = raw.partition(b"\t")
            if name.decode("utf-8", errors="replace") == path:
                mode, kind, oid, size = meta.decode().split()
                return mode, kind, oid, None if size == "-" else int(size)
        return None

    def _require_parents_are_directories(self, repository: WorkspaceRepo, tree: str, path: str) -> None:
        parts = path.split("/")
        prefixes = ["/".join(parts[:i]) for i in range(1, len(parts))]
        if not prefixes:
            return
        prefix_set = set(prefixes)
        out = repository.git("ls-tree", "-z", tree, "--", *prefixes)
        for raw in filter(None, out.split(b"\0")):
            meta, _, name = raw.partition(b"\t")
            name_str = name.decode("utf-8", errors="replace")
            if name_str in prefix_set and meta.split()[1] != b"tree":
                raise ValidationError(f"{name_str} is a file or link, so nothing can be created beneath it.",
                                      {"stage": "path", "path": path})

    # --- reads -----------------------------------------------------------------------------
    def summary(self, record: dict[str, Any]) -> dict[str, Any]:
        now = self.clock()
        eff = self._effective_limits(record)
        max_ttl = eff["protected_max_ttl_hours"] if record.get("protected") else eff["max_ttl_hours"]
        extendable_until = record["created_at"] + max_ttl * 3600
        out = {"workspace_id": record["workspace_id"], "repo": record["repo"], "pr": record["pr"], "source": record["source"],
               "version": record["version"], "tree": record["tree"], "source_tree": record["source_tree"],
               "modified": record["tree"] != record["source_tree"], "checkpoints": sorted(record["checkpoints"]),
               "created_at": _iso(record["created_at"]), "updated_at": _iso(record["updated_at"]),
               "expires_at": _iso(record["expires_at"]), "expires_in_seconds": max(int(record["expires_at"] - now), 0),
               "expiry_policy": {
                   "max_ttl_hours": max_ttl,
                   "extendable_until": _iso(extendable_until),
                   "recovery_on_expiry": bool(record.get("protected") and self.artifacts is not None),
                   "recovery_retention_hours": eff["recovery_retention_hours"],
               },
               "files": record.get("files"), "storage_bytes": record.get("bytes"),
               "runs_count": len(record.get("runs") or ()),
               "label": record.get("label"), "purpose": record.get("purpose"), "protected": bool(record.get("protected", False)),
               "limits": record["limits"], "scope": record["scope"]}
        if record.get("reconciled_from"):
            out["reconciled_from"] = record["reconciled_from"]
        if record.get("cloned_from"):
            out["cloned_from"] = record["cloned_from"]
        return out

    def detailed_status(self, ws_id: str, owner: str, *, jobs: Any | None = None,
                        include_diff: bool = False, include_runs: bool = False,
                        include_checkpoints: bool = False) -> dict[str, Any]:
        """Combined workspace status, diff summary, checkpoint details, and recent validation runs."""
        record = self.get(ws_id, owner, operation="manage")
        out = self.summary(record)
        if include_checkpoints:
            out["checkpoint_details"] = {
                name: {
                    "tree": cp.get("tree"),
                    "version": cp.get("version"),
                    "created_at": _iso(cp.get("created_at")),
                    "matches_current": cp.get("tree") == record["tree"],
                    "matches_source": cp.get("tree") == record["source_tree"],
                }
                for name, cp in sorted(record.get("checkpoints", {}).items())
            }
        if include_diff:
            repository = self._repo(ws_id)
            if record["source_tree"] == record["tree"]:
                out["diff_summary"] = {"changed": False, "files_changed": 0, "added_lines": 0, "removed_lines": 0, "files": []}
            else:
                files = self._parse_stat(repository, record["source_tree"], record["tree"])
                out["diff_summary"] = {
                    "changed": True,
                    "files_changed": len(files),
                    "added_lines": sum(f["added"] or 0 for f in files),
                    "removed_lines": sum(f["removed"] or 0 for f in files),
                    "files": files[:150],
                    "files_truncated": len(files) > 150,
                }
        if include_runs:
            run_summaries = []
            for run_id in reversed(record.get("runs") or ()):
                rec = jobs.store.load(run_id) if jobs is not None else None
                if rec is None:
                    continue
                res = rec.get("result") or {}
                run_summaries.append({
                    "run_id": run_id,
                    "profile": rec.get("profile"),
                    "status": rec.get("status"),
                    "green": rec.get("status") == "passed",
                    "workspace_version": (rec.get("revisions") or {}).get("workspace_version"),
                    "matches_current_tree": (rec.get("trees") or {}).get("effective_tree") == record["tree"],
                    "counts": res.get("counts"),
                    "failure": res.get("failure"),
                })
                if len(run_summaries) >= 25:
                    break
            out["recent_runs"] = run_summaries
        return out

    def tree(self, ws_id: str, owner: str, *, path: str = "", recursive: bool = False,
             max_entries: int = TREE_MAX_ENTRIES, playwright: bool = False, policies=None,
             include_symbols: bool = False) -> dict[str, Any]:
        record = self.get(ws_id, owner, operation="read")
        if path:
            validate_path(path)
        limit = min(max(int(max_entries), 1), TREE_MAX_ENTRIES)
        repository = self._repo(ws_id)
        args = ["ls-tree", "-z", "-l", *(["-r"] if recursive or playwright else []), record["tree"], *(["--", path + "/"] if path else [])]
        listing = repository.git(*args)
        entries, total = [], 0
        if playwright:
            from remotegear.profile import (PLAYWRIGHT_CONFIG_NAMES, PLAYWRIGHT_SPEC_PROFILE, ProfileError,
                                            playwright_settings_for_path,
                                            validate_playwright_spec_selector)
            policy = (policies or {}).get(record["repo"].casefold())
            enabled = policy is not None and PLAYWRIGHT_SPEC_PROFILE in policy.profiles
            table = policy.extra.get(PLAYWRIGHT_SPEC_PROFILE, {}) if enabled else {}
            config, launcher = table.get("config"), table.get("launcher")
            suites = list(table.get("suites", {}).values())
            configs = {item["config"] for item in suites} | {config}
            launchers = {item["launcher"] for item in suites} | {launcher}
        symbol_budget = 50
        for raw in filter(None, listing.split(b"\0")):
            meta, _, name = raw.partition(b"\t")
            mode, kind, _, size = meta.decode().split()
            name = name.decode("utf-8", errors="replace")
            details: dict[str, Any] = {}
            if playwright:
                executable = False
                if name in launchers:
                    file_kind = "launcher"
                    executable = True
                elif name in configs or name.rsplit("/", 1)[-1] in PLAYWRIGHT_CONFIG_NAMES:
                    file_kind = "config"
                    executable = enabled and (name in configs or (config is None and name in PLAYWRIGHT_CONFIG_NAMES))
                else:
                    try:
                        validate_playwright_spec_selector(name)
                    except ProfileError:
                        continue
                    file_kind = "spec"
                    if enabled:
                        try:
                            validate_playwright_spec_selector(name, table.get("specs", ()), table.get("spec_dirs", ()), policy.test_dirs)
                        except ProfileError:
                            pass
                        else:
                            executable = True
                details = {"file_kind": file_kind, "policy_authorized": executable and mode in {"100644", "100755"}}
                if file_kind == "spec" and executable:
                    details["configured_config"] = playwright_settings_for_path(table, name).get("config")
            total += 1
            if len(entries) < limit:
                file_size = None if size == "-" else int(size)
                if (include_symbols and symbol_budget > 0 and kind == "blob" and mode in _REGULAR_MODES
                        and (file_size or 0) <= SYMBOL_MAX_BYTES
                        and name.endswith((".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"))):
                    symbol_budget -= 1
                    try:
                        sym = self.symbols(ws_id, owner, path=name)
                        details["symbols"] = sym.get("symbols", [])[:40]
                        details["symbols_total"] = sym.get("symbols_total", 0)
                    except Exception:
                        pass
                entries.append({"path": name, "type": {"blob": "file", "tree": "dir", "commit": "submodule"}[kind],
                                "mode": mode, "size": file_size,
                                **({"symlink": True} if mode == "120000" else {}), **details})
        result = {**self._ident(record), "path": path or ".", "entries": entries, "entries_total": total,
                  "complete": total <= limit}
        if playwright:
            result["playwright"] = {"policy_enabled": enabled, "configured_launcher": launcher,
                                    "configured_config": config, "default_spec": table.get("default_spec")}
        return result

    def _ident(self, record: dict[str, Any]) -> dict[str, Any]:
        return {"workspace_id": record["workspace_id"], "repo": record["repo"], "version": record["version"], "tree": record["tree"]}

    def read(self, ws_id: str, owner: str, *, path: str, start_line: int = 1, end_line: int | None = None,
             max_lines: int | None = None, max_bytes: int | None = None) -> dict[str, Any]:
        record = self.get(ws_id, owner, operation="read")
        validate_path(path)
        if start_line < 1 or (end_line is not None and end_line < start_line):
            raise ValidationError("start_line must be >= 1 and end_line >= start_line.")
        eff = self._effective_limits(record)
        eff_max_lines = min(max(int(max_lines), 1), eff["read_max_lines"]) if max_lines is not None else eff["read_max_lines"]
        eff_max_bytes = min(max(int(max_bytes), 256), eff["read_max_bytes"]) if max_bytes is not None else eff["read_max_bytes"]
        repository = self._repo(ws_id)
        entry = self._entry(repository, record["tree"], path)
        if entry is None:
            raise ValidationError(f"No such file in the workspace: {path}", {"stage": "path"})
        mode, kind, oid, size = entry
        if kind != "blob":
            raise ValidationError(f"{path} is a {'directory' if kind == 'tree' else 'submodule'}; use workspace_read tree.", {"stage": "path"})
        if mode == "120000":
            target = repository.git("cat-file", "blob", oid)[:512].decode("utf-8", errors="replace")
            return {**self._ident(record), "path": path, "symlink_target": target, "type": "symlink"}
        cap = eff_max_bytes
        data = repository.git("cat-file", "blob", oid)
        content_sha256 = hashlib.sha256(data).hexdigest()
        base = {**self._ident(record), "path": path, "mode": mode, "blob_sha": oid,
                "content_sha256": content_sha256, "size_bytes": len(data)}
        if b"\0" in data[:8192]:
            return {**base, "binary": True, "lines": [], "complete": False, "truncated": False,
                    "redacted": False, "redaction_count": 0, "lossless": False}
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return {**base, "binary": True, "lines": [], "note": "Not valid UTF-8.",
                    "complete": False, "truncated": False, "redacted": False, "redaction_count": 0, "lossless": False}
        raw_lines = text.split("\n")
        has_trailing_nl = text.endswith("\n")
        if has_trailing_nl and raw_lines and raw_lines[-1] == "":
            raw_lines.pop()
        clean_full, full_hits = redact_source_text(text)
        clean_lines = clean_full.split("\n")
        # Pop the trailing empty element ONLY when the original text ended with '\n', so a
        # multi-line PEM private key at EOF without a trailing newline never loses its line count.
        if has_trailing_nl and clean_lines and clean_lines[-1] == "":
            clean_lines.pop()
        # Defensive guard: fall back to per-line count alignment if line counts ever diverge
        if len(clean_lines) != len(raw_lines):
            clean_lines = [redact_source_text(ln)[0] for ln in raw_lines]
        total = len(raw_lines)
        stop = min(end_line or start_line + eff_max_lines - 1, start_line + eff_max_lines - 1, total)
        out, used = [], 0
        redacted_line_count = 0
        line_truncated = False
        for number in range(start_line, stop + 1):
            raw_line = raw_lines[number - 1]
            clean_line = clean_lines[number - 1]
            if clean_line != raw_line:
                redacted_line_count += 1
            line_bytes = len(clean_line.encode("utf-8")) + 1
            if used + line_bytes > cap:
                if out:
                    stop = number - 1
                    break
                # Single line exceeds cap: clip at UTF-8 boundary and mark truncated/non-lossless.
                clipped = clean_line.encode("utf-8")[:max(1, cap - 1)].decode("utf-8", errors="ignore")
                out.append({"n": number, "text": clipped})
                stop = number
                line_truncated = True
                break
            used += line_bytes
            out.append({"n": number, "text": clean_line})
        complete = (stop >= total and start_line == 1 and not line_truncated)
        truncated = (not complete) or line_truncated
        redacted = redacted_line_count > 0
        redaction_count = full_hits if (complete and redacted) else redacted_line_count
        lossless = complete and not redacted and not truncated
        rep_text = "\n".join(item["text"] for item in out)
        if out and text.endswith("\n") and stop >= total and not line_truncated:
            rep_text += "\n"
        rep_sha256 = hashlib.sha256(rep_text.encode("utf-8")).hexdigest()
        res: dict[str, Any] = {
            **base, "binary": False, "total_lines": total, "start_line": start_line,
            "end_line": stop if out else start_line - 1, "lines": out,
            "representation_sha256": rep_sha256,
            "complete": complete, "truncated": truncated,
            "redacted": redacted, "redaction_count": redaction_count, "lossless": lossless,
            "next_start_line": stop + 1 if stop < total else None,
            "ends_with_newline": text.endswith("\n"),
        }
        if not lossless:
            res["reconstruction_warning"] = (
                "Returned file view is not a lossless full-file representation (partial, truncated, or redacted). "
                "Prefer workspace_edit(operation='replace') or operation='patch' to preserve untouched regions."
            )
        return res

    def batch_read(self, ws_id: str, owner: str, *, paths: list[str] | None = None,
                   file_ranges: list[dict[str, Any]] | None = None, max_files: int = 30,
                   max_lines: int | None = None, max_bytes: int | None = None) -> dict[str, Any]:
        record = self.get(ws_id, owner, operation="read")
        requests: list[tuple[str, int, int | None, int | None, int | None]] = []
        if file_ranges:
            if not isinstance(file_ranges, (list, tuple)):
                raise ValidationError("file_ranges must be a list of {path, start_line?, end_line?} objects.")
            if len(file_ranges) > max_files:
                raise ValidationError(f"At most {max_files} file ranges can be read in a single batch.")
            for idx, item in enumerate(file_ranges):
                if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"].strip():
                    raise ValidationError(f"file_ranges[{idx}] must include a non-empty 'path'.")
                requests.append((
                    item["path"].strip(),
                    int(item.get("start_line", 1)),
                    int(item["end_line"]) if item.get("end_line") is not None else None,
                    int(item["max_lines"]) if item.get("max_lines") is not None else max_lines,
                    int(item["max_bytes"]) if item.get("max_bytes") is not None else max_bytes,
                ))
        else:
            if not isinstance(paths, (list, tuple)) or not paths:
                raise ValidationError("paths must be a non-empty list of file paths.")
            if len(paths) > max_files:
                raise ValidationError(f"At most {max_files} files can be read in a single batch.")
            for p in paths:
                if isinstance(p, str) and p.strip():
                    requests.append((p.strip(), 1, None, max_lines, max_bytes))
        results: dict[str, Any] = {}
        range_results: list[dict[str, Any]] = []
        for clean_p, sl, el, ml, mb in requests:
            try:
                item_res = self.read(ws_id, owner, path=clean_p, start_line=sl, end_line=el, max_lines=ml, max_bytes=mb)
            except Exception as err:
                item_res = {"error": str(err), "path": clean_p}
            if file_ranges:
                range_results.append(item_res)
                key = clean_p if clean_p not in results else f"{clean_p}:{sl}-{el or 'end'}"
                results[key] = item_res
            else:
                results[clean_p] = item_res
        valid = [v for v in (range_results if file_ranges else list(results.values())) if isinstance(v, dict) and "error" not in v]
        total_items = len(range_results) if file_ranges else len(results)
        out: dict[str, Any] = {
            **self._ident(record), "files": results, "count": total_items,
            "any_redacted": any(v.get("redacted") is True for v in valid),
            "any_truncated": any(v.get("truncated") is True for v in valid),
            "all_lossless": bool(valid) and all(v.get("lossless") is True for v in valid) and len(valid) == total_items,
        }
        if file_ranges:
            out["file_ranges"] = range_results
        return out

    def stat_files(self, ws_id: str, owner: str, *, paths: list[str], max_files: int = 100) -> dict[str, Any]:
        """Multi-file metadata and SHA-256 checksums without transferring file content."""
        record = self.get(ws_id, owner, operation="read")
        if not isinstance(paths, (list, tuple)) or not paths:
            raise ValidationError("paths must be a non-empty list of file paths.")
        if len(paths) > max_files:
            raise ValidationError(f"At most {max_files} files can be inspected in one stat call.")
        repository = self._repo(ws_id)
        items: dict[str, Any] = {}
        for raw_p in paths:
            if not isinstance(raw_p, str) or not raw_p.strip():
                continue
            p = raw_p.strip()
            try:
                validate_path(p)
                entry = self._entry(repository, record["tree"], p)
                if entry is None:
                    items[p] = {"exists": False, "path": p}
                    continue
                mode, kind, oid, size = entry
                info: dict[str, Any] = {"exists": True, "path": p, "type": {"blob": "file", "tree": "dir", "commit": "submodule"}[kind],
                                        "mode": mode, "blob_sha": oid, "size_bytes": size}
                if kind == "blob" and mode in _REGULAR_MODES:
                    data = repository.git("cat-file", "blob", oid)
                    info["content_sha256"] = hashlib.sha256(data).hexdigest()
                    info["binary"] = b"\0" in data[:8192]
                    if not info["binary"]:
                        info["lines"] = data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1)
                items[p] = info
            except Exception as err:
                items[p] = {"exists": False, "path": p, "error": str(err)}
        return {**self._ident(record), "files": items, "count": len(items)}

    def search(self, ws_id: str, owner: str, *, pattern: str = "", patterns: list[str] | None = None,
               path: str = "", fixed: bool = True, ignore_case: bool = False,
               max_results: int | None = None, offset: int = 0) -> dict[str, Any]:
        record = self.get(ws_id, owner, operation="search")
        eff = self._effective_limits(record)
        cap_max = eff["search_max_results"]
        if patterns is not None:
            if not isinstance(patterns, (list, tuple)) or not patterns or len(patterns) > 10:
                raise ValidationError("patterns must be a non-empty list of at most 10 search strings.")
            pat_list = list(patterns)
        else:
            pat_list = [pattern]
        for pat in pat_list:
            if not isinstance(pat, str) or not pat or len(pat) > 200 or "\0" in pat or "\n" in pat:
                raise ValidationError("Each search pattern must be a single-line string of 1-200 characters.")
        if path:
            validate_path(path)
        if offset < 0:
            raise ValidationError("offset must be >= 0.")
        limit = min(max(int(max_results if max_results is not None else cap_max), 1), cap_max)
        repository = self._repo(ws_id)
        prefix = record["tree"] + ":"
        matches: list[dict[str, Any]] = []
        total = 0
        any_overflow = False
        per_pattern_counts: dict[str, int] = {}
        for pat in pat_list:
            args = ["grep", "-n", "-I", "-z", "--no-color", "-F" if fixed else "-E", *(["-i"] if ignore_case else []),
                    "-e", pat, record["tree"], "--", *([path] if path else [])]
            out, overflowed, code = repository.stream(*args, max_bytes=2 << 20)
            if code not in (0, 1):
                raise ValidationError("The search pattern was rejected by git grep." if not fixed else "The search failed.", {"stage": "search"})
            any_overflow = any_overflow or overflowed
            pat_count = 0
            # git grep -z -n: "<tree>:<path>\0<line>\0<text>\n"
            for chunk in out.decode("utf-8", errors="replace").split("\n"):
                fields = chunk.split("\0", 2)
                if len(fields) != 3 or not fields[0].startswith(prefix) or not fields[1].isdigit():
                    continue
                pat_count += 1
                idx = total
                total += 1
                if idx >= offset and len(matches) < limit:
                    entry = {"path": fields[0][len(prefix):], "line": int(fields[1]), "text": safe_text(fields[2][:240], 260)}
                    if patterns is not None:
                        entry["pattern"] = pat
                    matches.append(entry)
            per_pattern_counts[pat] = pat_count
        has_more = (offset + len(matches)) < total or any_overflow
        res: dict[str, Any] = {
            **self._ident(record), "pattern": pat_list[0], "fixed_string": fixed, "path": path or ".",
            "matches": matches, "matches_counted": total, "offset": offset,
            "next_offset": (offset + len(matches)) if (offset + len(matches)) < total else None,
            "has_more": has_more,
            "complete": (offset == 0 and total <= limit and not any_overflow), "output_truncated": any_overflow,
        }
        if patterns is not None:
            res["patterns"] = pat_list
            res["counts_by_pattern"] = per_pattern_counts
        return res

    def symbols(self, ws_id: str, owner: str, *, path: str) -> dict[str, Any]:
        """Definitions in one file: exact for Python (parsed, never executed), best-effort for JS/TS (pattern based)."""
        record = self.get(ws_id, owner, operation="read")
        validate_path(path)
        repository = self._repo(ws_id)
        entry = self._entry(repository, record["tree"], path)
        if entry is None or entry[1] != "blob" or entry[0] not in _REGULAR_MODES:
            raise ValidationError(f"No such regular file in the workspace: {path}", {"stage": "path"})
        if (entry[3] or 0) > SYMBOL_MAX_BYTES:
            raise ValidationError("The file is too large for symbol extraction; read it by range instead.")
        data = repository.git("cat-file", "blob", entry[2])
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError("The file is not UTF-8 text.") from exc
        found: list[dict[str, Any]] = []
        method = "unsupported"
        if path.endswith(".py"):
            method = "python_ast"
            try:
                tree = ast.parse(text, filename="<workspace>")
            except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
                return {**self._ident(record), "path": path, "method": method, "symbols": [], "complete": False,
                        "error": safe_text(f"{type(exc).__name__}: {exc}", 160)}
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    found.append({"name": node.name, "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                                  "line": node.lineno, "end_line": getattr(node, "end_lineno", node.lineno)})
        elif path.endswith((".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")):
            method = "pattern"
            declaration = re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?(function\*?|class|interface|type|enum|const|let)\s+([A-Za-z_$][\w$]*)")
            for number, line in enumerate(text.split("\n"), 1):
                match = declaration.match(line)
                if match and (match[1] != "const" and match[1] != "let" or "=>" in line or "function" in line):
                    found.append({"name": match[2], "kind": {"const": "function", "let": "function"}.get(match[1], match[1].rstrip("*")),
                                  "line": number})
        found.sort(key=lambda s: s["line"])
        return {**self._ident(record), "path": path, "method": method, "symbols": found[:300], "symbols_total": len(found),
                "complete": method == "python_ast" and len(found) <= 300}

    # --- diff ------------------------------------------------------------------------------
    def _base_tree(self, record: dict[str, Any], against: str) -> str:
        if against == "source":
            return record["source_tree"]
        if against in record["checkpoints"]:
            return record["checkpoints"][against]["tree"]
        raise ValidationError(f"Unknown diff base '{against}'. Use 'source' or a checkpoint name.",
                              {"checkpoints": sorted(record["checkpoints"])})

    def canonical_patch(self, ws_id: str, base_tree: str, tree: str) -> bytes:
        """The complete, deterministic patch from base to tree: full object ids, no renames, no external drivers."""
        repository = self._repo(ws_id)
        return repository.git("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--full-index",
                              "--src-prefix=a/", "--dst-prefix=b/", "-U3", base_tree, tree)

    def diff(self, ws_id: str, owner: str, *, against: str = "source", target: str = "current",
             path: str = "", max_lines: int = 400, offset: int = 0) -> dict[str, Any]:
        record = self.get(ws_id, owner, operation="diff")
        base = self._base_tree(record, against)
        target_tree = record["tree"] if target == "current" else self._base_tree(record, target)
        if path:
            validate_path(path)
        repository = self._repo(ws_id)
        if base == target_tree:
            return {**self._ident(record), "against": against, "target": target, "base_tree": base, "target_tree": target_tree,
                    "changed": False, "files": [], "patch": "",
                    "patch_sha256": hashlib.sha256(b"").hexdigest(), "patch_bytes": 0, "complete": True}
        files = self._parse_stat(repository, base, target_tree)
        full = self.canonical_patch(ws_id, base, target_tree)
        patch = full if not path else repository.git("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--full-index",
                                                       base, target_tree, "--", path)
        text = patch.decode("utf-8", errors="replace")
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        window = min(max(int(max_lines), 1), 5000)
        chunk = lines[offset:offset + window]
        return {**self._ident(record), "against": against, "target": target, "base_tree": base, "target_tree": target_tree,
                "changed": True, "files": files,
                "files_changed": len(files), "added_lines": sum(f["added"] or 0 for f in files), "removed_lines": sum(f["removed"] or 0 for f in files),
                "patch": "\n".join(chunk) + ("\n" if chunk else ""), "patch_lines_total": len(lines), "patch_offset": offset,
                "patch_lines_returned": len(chunk), "patch_has_more": offset + window < len(lines),
                "patch_sha256": hashlib.sha256(full).hexdigest(), "patch_bytes": len(full), "path_filter": path or None,
                "complete": offset == 0 and offset + window >= len(lines) and not path}

    @staticmethod
    def _parse_stat(repository: WorkspaceRepo, base: str, tree: str) -> list[dict[str, Any]]:
        names = repository.git("diff", "--no-renames", "--name-status", "-z", base, tree).split(b"\0")
        stats = repository.git("diff", "--no-renames", "--numstat", "-z", base, tree).split(b"\0")
        added: dict[str, tuple[int | None, int | None]] = {}
        for item in filter(None, stats):
            a, r, name = item.decode("utf-8", errors="replace").split("\t", 2)
            added[name] = (None if a == "-" else int(a), None if r == "-" else int(r))
        files = []
        for code, name in zip(names[0::2], names[1::2]):
            if not code:
                break
            path = name.decode("utf-8", errors="replace")
            a, r = added.get(path, (None, None))
            files.append({"path": path, "status": {"A": "added", "M": "modified", "D": "deleted"}.get(code.decode()[:1], code.decode()),
                          "added": a, "removed": r, "binary": a is None})
        return files

    # --- mutation --------------------------------------------------------------------------
    def edit(self, ws_id: str, owner: str, *, expected_version: int, operation: str, mutate: Callable[[WorkspaceRepo, dict[str, Any]], tuple[str, list[str]]]) -> dict[str, Any]:
        """Run one mutation atomically. `mutate` receives the repo (index loaded with the current tree) and returns (new_tree, paths)."""
        self.get(ws_id, owner, operation="edit")
        with self._exclusive(ws_id):
            record = self._load(ws_id)
            if record is None or record["expires_at"] <= self.clock():
                raise ValidationError("Unknown workspace_id.")
            if type(expected_version) is not int or expected_version != record["version"]:
                raise VersionConflictError(expected_version, record["version"], record["tree"])
            repository = self._repo(ws_id)
            repository.git("read-tree", record["tree"])
            new_tree, paths = mutate(repository, record)
            validate_sha(new_tree)
            if new_tree == record["tree"]:
                return {**self.summary(record), "changed": False, "operation": operation, "paths": paths}
            self._enforce_limits(repository, record, new_tree)
            record["version"] += 1
            record["tree"] = new_tree
            record["updated_at"] = self.clock()
            record["history"] = (record["history"] + [{"version": record["version"], "operation": operation,
                                                         "paths": paths[:10], "tree": new_tree, "at": record["updated_at"]}])[-MAX_HISTORY:]
            repository.git("update-ref", "refs/remotegear/current", new_tree)
            record["bytes"] = self._repo_bytes(repository)
            self._save(record)
            return {**self.summary(record), "changed": True, "operation": operation, "paths": paths}

    def _enforce_limits(self, repository: WorkspaceRepo, record: dict[str, Any], new_tree: str) -> None:
        eff = self._effective_limits(record)
        changed = repository.git("diff", "--no-renames", "--name-only", "-z", record["source_tree"], new_tree).count(b"\0")
        if changed > eff["max_changed_files"]:
            raise ValidationError(f"The workspace would differ from its source in {changed} files; the limit is {eff['max_changed_files']}.",
                                  {"stage": "limits"})
        if self._repo_bytes(repository) > eff["max_workspace_bytes"]:
            raise ValidationError("The workspace storage limit would be exceeded.", {"stage": "limits"})

    def _blob_text(self, repository: WorkspaceRepo, path: str, entry: tuple[str, str, str, int | None],
                   *, max_file_bytes: int | None = None) -> str:
        cap = max_file_bytes if max_file_bytes is not None else self.cfg.max_file_bytes
        if entry[1] != "blob" or entry[0] not in _REGULAR_MODES:
            raise ValidationError(f"{path} is not a regular file; only regular files can be edited.", {"stage": "path"})
        if (entry[3] or 0) > cap:
            raise ValidationError(f"{path} is larger than the {cap}-byte edit limit.", {"stage": "limits"})
        data = repository.git("cat-file", "blob", entry[2])
        if b"\0" in data:
            raise ValidationError(f"{path} is binary.", {"stage": "content"})
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError(f"{path} is not UTF-8 text.", {"stage": "content"}) from exc

    def _check_content(self, path: str, content: Any, *, max_file_bytes: int | None = None) -> bytes:
        cap = max_file_bytes if max_file_bytes is not None else self.cfg.max_file_bytes
        if not isinstance(content, str):
            raise ValidationError("content must be a string.", {"stage": "content"})
        if "\0" in content:
            raise ValidationError(f"{path}: content contains NUL; binary files cannot be written.", {"stage": "content"})
        try:
            data = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValidationError(f"{path}: content must be valid UTF-8.", {"stage": "content"}) from exc
        if len(data) > cap:
            raise ValidationError(f"{path}: content exceeds the {cap}-byte file limit.", {"stage": "limits"})
        return data

    def _check_lossy_markers(self, path: str, new_text: str, existing_text: str = "", *, allow_lossy_markers: bool = False) -> None:
        if allow_lossy_markers:
            return
        introduced = [m for m in REDACTION_MARKERS if new_text.count(m) > existing_text.count(m)]
        if introduced:
            raise ValidationError(
                f"Refusing to edit {path} with content introducing redaction or truncation markers "
                f"({', '.join(introduced)}) not present in the original blob. Preserve untouched regions "
                f"or pass allow_lossy_markers=true if intentional.",
                {"stage": "source_integrity", "path": path, "introduced_markers": introduced},
            )

    def write_file(self, ws_id: str, owner: str, *, expected_version: int, path: str, content: str, create: bool = True,
                   allow_lossy_markers: bool = False) -> dict[str, Any]:
        path = _write_path(path)
        rec_preview = self.get(ws_id, owner, operation="edit")
        max_fb = self._effective_limits(rec_preview)["max_file_bytes"]
        data = self._check_content(path, content, max_file_bytes=max_fb)

        def mutate(repository: WorkspaceRepo, record: dict[str, Any]):
            cap = self._effective_limits(record)["max_file_bytes"]
            entry = self._entry(repository, record["tree"], path)
            if entry is None:
                if not create:
                    raise ValidationError(f"{path} does not exist and create=false.", {"stage": "path"})
                self._require_parents_are_directories(repository, record["tree"], path)
                self._check_lossy_markers(path, content, "", allow_lossy_markers=allow_lossy_markers)
                mode = "100644"
            else:
                if entry[1] != "blob" or entry[0] not in _REGULAR_MODES:
                    raise ValidationError(f"{path} exists and is not a regular file.", {"stage": "path"})
                existing_text = self._blob_text(repository, path, entry, max_file_bytes=cap)
                self._check_lossy_markers(path, content, existing_text, allow_lossy_markers=allow_lossy_markers)
                mode = entry[0]
            oid = repository.git("hash-object", "-w", "--no-filters", "--stdin", input=data).decode().strip()
            repository.git("update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}")
            return repository.git("write-tree").decode().strip(), [path]
        return self.edit(ws_id, owner, expected_version=expected_version, operation="write_file", mutate=mutate)

    def replace_text(self, ws_id: str, owner: str, *, expected_version: int, path: str, old: str, new: str,
                     expected_occurrences: int = 1, allow_lossy_markers: bool = False) -> dict[str, Any]:
        path = _write_path(path)
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise ValidationError("old must be a non-empty string and new a string.", {"stage": "content"})

        def mutate(repository: WorkspaceRepo, record: dict[str, Any]):
            cap = self._effective_limits(record)["max_file_bytes"]
            entry = self._entry(repository, record["tree"], path)
            if entry is None:
                raise ValidationError(f"No such file in the workspace: {path}", {"stage": "path"})
            text = self._blob_text(repository, path, entry, max_file_bytes=cap)
            count = text.count(old)
            if count != expected_occurrences:
                where = [text.count("\n", 0, m.start()) + 1 for m in re.finditer(re.escape(old), text)][:5]
                raise ValidationError(f"Expected {expected_occurrences} occurrence(s) of the text in {path} but found {count}. "
                                      "Include more surrounding context to make it unique, or set expected_occurrences.",
                                      {"stage": "match", "found": count, "expected": expected_occurrences, "at_lines": where})
            updated = text.replace(old, new)
            self._check_lossy_markers(path, updated, text, allow_lossy_markers=allow_lossy_markers)
            data = self._check_content(path, updated, max_file_bytes=cap)
            oid = repository.git("hash-object", "-w", "--no-filters", "--stdin", input=data).decode().strip()
            repository.git("update-index", "--cacheinfo", f"{entry[0]},{oid},{path}")
            return repository.git("write-tree").decode().strip(), [path]
        return self.edit(ws_id, owner, expected_version=expected_version, operation="replace_text", mutate=mutate)

    def delete_path(self, ws_id: str, owner: str, *, expected_version: int, path: str, recursive: bool = False) -> dict[str, Any]:
        path = _write_path(path)

        def mutate(repository: WorkspaceRepo, record: dict[str, Any]):
            entry = self._entry(repository, record["tree"], path)
            if entry is None:
                raise ValidationError(f"No such path in the workspace: {path}", {"stage": "path"})
            if entry[1] == "tree":
                if not recursive:
                    raise ValidationError(f"{path} is a directory; set recursive=true to delete it.", {"stage": "path"})
                names = [n.decode("utf-8", errors="replace") for n in repository.git("ls-tree", "-r", "-z", "--name-only", record["tree"], "--", path + "/").split(b"\0") if n]
                if len(names) > 1000:
                    raise ValidationError("Refusing to delete more than 1000 files at once.", {"stage": "limits", "files": len(names)})
            else:
                names = [path]
            for name in names:
                repository.git("update-index", "--force-remove", "--", name)
            return repository.git("write-tree").decode().strip(), names[:50]
        return self.edit(ws_id, owner, expected_version=expected_version, operation="delete", mutate=mutate)

    def rename_file(self, ws_id: str, owner: str, *, expected_version: int, source: str, destination: str, overwrite: bool = False) -> dict[str, Any]:
        source, destination = _write_path(source), _write_path(destination)
        if source == destination:
            raise ValidationError("source and destination are the same path.", {"stage": "path"})

        def mutate(repository: WorkspaceRepo, record: dict[str, Any]):
            entry = self._entry(repository, record["tree"], source)
            if entry is None or entry[1] != "blob" or entry[0] not in _REGULAR_MODES:
                raise ValidationError(f"{source} is not an existing regular file (directories cannot be renamed).", {"stage": "path"})
            if self._entry(repository, record["tree"], destination) is not None and not overwrite:
                raise ValidationError(f"{destination} already exists; set overwrite=true to replace it.", {"stage": "path"})
            self._require_parents_are_directories(repository, record["tree"], destination)
            repository.git("update-index", "--force-remove", "--", source)
            repository.git("update-index", "--add", "--cacheinfo", f"{entry[0]},{entry[2]},{destination}")
            return repository.git("write-tree").decode().strip(), [source, destination]
        return self.edit(ws_id, owner, expected_version=expected_version, operation="rename", mutate=mutate)

    def apply_patch(self, ws_id: str, owner: str, *, expected_version: int, patch: str,
                    allow_lossy_markers: bool = False) -> dict[str, Any]:
        rec_preview = self.get(ws_id, owner, operation="edit")
        eff_preview = self._effective_limits(rec_preview)
        max_fb = eff_preview["max_file_bytes"]
        max_cf = eff_preview["max_changed_files"]
        summary = parse_patch(patch, check_path=_write_path, max_bytes=max_fb * 4, allow_delete=True,
                              modes=("100644", "100755"), max_files=max_cf,
                              max_changed_lines=max(MAX_CHANGED_LINES * 5, max_cf * 100))

        def mutate(repository: WorkspaceRepo, record: dict[str, Any]):
            cap = self._effective_limits(record)["max_file_bytes"]
            tree = record["tree"]
            originals: dict[str, str] = {}
            for path in summary.files:
                entry = self._entry(repository, tree, path)
                if path in summary.new_files:
                    if entry is not None:
                        raise ValidationError(f"The patch creates {path}, which already exists.", {"stage": "apply", "path": path})
                    self._require_parents_are_directories(repository, tree, path)
                    originals[path] = ""
                elif entry is None or entry[1] != "blob" or entry[0] not in _REGULAR_MODES:
                    raise ValidationError(f"The patch targets {path}, which is not an existing regular file.", {"stage": "apply", "path": path})
                else:
                    originals[path] = self._blob_text(repository, path, entry, max_file_bytes=cap)
            data = summary.canonical.encode("utf-8")
            try:
                repository.git("apply", "--cached", "--check", "--whitespace=nowarn", "-", input=data)
                repository.git("apply", "--cached", "--whitespace=nowarn", "-", input=data)
            except GitOperationError as exc:
                raise ValidationError(f"The patch does not apply to workspace version {record['version']}: {exc.message}",
                                      {"stage": "apply", "git_message": safe_text(exc.message, 600),
                                       "hint": "Context lines must match the current workspace content exactly; read the file and regenerate the diff."}) from exc
            raw = repository.git("diff", "--cached", "--raw", "-z", "--no-renames", tree).split(b"\0")
            changed: dict[str, str] = {}
            for meta, name in zip(raw[0::2], raw[1::2]):
                if not meta:
                    break
                fields = meta.decode().lstrip(":").split()
                status = fields[4][0]
                if status not in "AMD" or (status != "D" and fields[1] not in _REGULAR_MODES) or fields[0] not in {"000000", *_REGULAR_MODES}:
                    raise SecurityError("The patch produced a change other than a regular-file add, modify or delete.", {"stage": "apply"})
                changed[name.decode("utf-8", errors="replace")] = status
            if set(changed) != set(summary.files):
                raise SecurityError("Applied paths do not match the validated patch.", {"stage": "apply"})
            for path in summary.files:
                if path in summary.deleted_files:
                    continue
                blob = repository.git("show", ":" + path)
                if len(blob) > cap or b"\0" in blob:
                    raise ValidationError(f"The result for {path} is binary or too large.", {"stage": "content"})
                try:
                    decoded = blob.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise ValidationError(f"The result for {path} is not UTF-8 text.", {"stage": "content"}) from exc
                self._check_lossy_markers(path, decoded, originals.get(path, ""), allow_lossy_markers=allow_lossy_markers)
            return repository.git("write-tree").decode().strip(), list(summary.files)
        return self.edit(ws_id, owner, expected_version=expected_version, operation="apply_patch", mutate=mutate)

    def batch_edit(self, ws_id: str, owner: str, *, expected_version: int, operations: list[dict[str, Any]],
                   allow_lossy_markers: bool = False) -> dict[str, Any]:
        """Apply an ordered list of heterogeneous edits atomically under one expected_version (RG-401).

        If any operation fails, nothing is committed to the workspace tree or version and exact
        per-operation diagnostics (operation_index, operation, stage) are returned.
        """
        if not isinstance(operations, list) or not operations:
            raise ValidationError("operations must be a non-empty list of edit operations.", {"stage": "batch"})
        if len(operations) > MAX_BATCH_OPS:
            raise ValidationError(f"At most {MAX_BATCH_OPS} operations are allowed in one atomic batch.", {"stage": "batch"})
        allowed_ops = {"write", "replace", "delete", "rename", "patch"}
        for idx, spec in enumerate(operations):
            if not isinstance(spec, dict) or spec.get("op") not in allowed_ops:
                raise ValidationError(
                    f"Batch operation {idx}: 'op' must be one of {', '.join(sorted(allowed_ops))}.",
                    {"stage": "batch", "operation_index": idx},
                )

        op_results: list[dict[str, Any]] = []

        def mutate(repository: WorkspaceRepo, record: dict[str, Any]):
            eff = self._effective_limits(record)
            cap = eff["max_file_bytes"]
            max_cf = eff["max_changed_files"]
            current_tree = record["tree"]
            touched_paths: list[str] = []

            for idx, spec in enumerate(operations):
                op = spec["op"]
                try:
                    if op == "write":
                        path = _write_path(spec.get("path", ""))
                        content = spec.get("content")
                        create = bool(spec.get("create", True))
                        allow_lossy = bool(spec.get("allow_lossy_markers", allow_lossy_markers))
                        data = self._check_content(path, content, max_file_bytes=cap)
                        entry = self._entry(repository, current_tree, path)
                        if entry is None:
                            if not create:
                                raise ValidationError(f"{path} does not exist and create=false.", {"stage": "path"})
                            self._require_parents_are_directories(repository, current_tree, path)
                            self._check_lossy_markers(path, content, "", allow_lossy_markers=allow_lossy)
                            mode = "100644"
                        else:
                            if entry[1] != "blob" or entry[0] not in _REGULAR_MODES:
                                raise ValidationError(f"{path} exists and is not a regular file.", {"stage": "path"})
                            existing_text = self._blob_text(repository, path, entry, max_file_bytes=cap)
                            self._check_lossy_markers(path, content, existing_text, allow_lossy_markers=allow_lossy)
                            mode = entry[0]
                        oid = repository.git("hash-object", "-w", "--no-filters", "--stdin", input=data).decode().strip()
                        repository.git("update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}")
                        paths_here = [path]
                    elif op == "replace":
                        path = _write_path(spec.get("path", ""))
                        old = spec.get("old")
                        new = spec.get("new")
                        expected_occ = spec.get("expected_occurrences", 1)
                        if not isinstance(old, str) or not old or not isinstance(new, str):
                            raise ValidationError("old must be a non-empty string and new a string.", {"stage": "content"})
                        if type(expected_occ) is not int or expected_occ < 1:
                            raise ValidationError("expected_occurrences must be a positive integer.", {"stage": "content"})
                        entry = self._entry(repository, current_tree, path)
                        if entry is None:
                            raise ValidationError(f"No such file in the workspace: {path}", {"stage": "path"})
                        text = self._blob_text(repository, path, entry, max_file_bytes=cap)
                        count = text.count(old)
                        if count != expected_occ:
                            where = [text.count("\n", 0, m.start()) + 1 for m in re.finditer(re.escape(old), text)][:5]
                            raise ValidationError(
                                f"Expected {expected_occ} occurrence(s) in {path} but found {count}.",
                                {"stage": "match", "found": count, "expected": expected_occ, "at_lines": where},
                            )
                        allow_lossy = bool(spec.get("allow_lossy_markers", allow_lossy_markers))
                        updated = text.replace(old, new)
                        self._check_lossy_markers(path, updated, text, allow_lossy_markers=allow_lossy)
                        data = self._check_content(path, updated, max_file_bytes=cap)
                        oid = repository.git("hash-object", "-w", "--no-filters", "--stdin", input=data).decode().strip()
                        repository.git("update-index", "--cacheinfo", f"{entry[0]},{oid},{path}")
                        paths_here = [path]
                    elif op == "delete":
                        path = _write_path(spec.get("path", ""))
                        recursive = bool(spec.get("recursive", False))
                        entry = self._entry(repository, current_tree, path)
                        if entry is None:
                            raise ValidationError(f"No such path in the workspace: {path}", {"stage": "path"})
                        if entry[1] == "tree":
                            if not recursive:
                                raise ValidationError(f"{path} is a directory; set recursive=true to delete it.", {"stage": "path"})
                            names = [n.decode("utf-8", errors="replace") for n in repository.git("ls-tree", "-r", "-z", "--name-only", current_tree, "--", path + "/").split(b"\0") if n]
                            if len(names) > 1000:
                                raise ValidationError("Refusing to delete more than 1000 files at once.", {"stage": "limits", "files": len(names)})
                        else:
                            names = [path]
                        for name in names:
                            repository.git("update-index", "--force-remove", "--", name)
                        paths_here = names[:50]
                    elif op == "rename":
                        src_p = _write_path(spec.get("path") or spec.get("source") or "")
                        dst_p = _write_path(spec.get("destination", ""))
                        overwrite = bool(spec.get("overwrite", False))
                        if src_p == dst_p:
                            raise ValidationError("source and destination are the same path.", {"stage": "path"})
                        entry = self._entry(repository, current_tree, src_p)
                        if entry is None or entry[1] != "blob" or entry[0] not in _REGULAR_MODES:
                            raise ValidationError(f"{src_p} is not an existing regular file.", {"stage": "path"})
                        if self._entry(repository, current_tree, dst_p) is not None and not overwrite:
                            raise ValidationError(f"{dst_p} already exists; set overwrite=true to replace it.", {"stage": "path"})
                        self._require_parents_are_directories(repository, current_tree, dst_p)
                        repository.git("update-index", "--force-remove", "--", src_p)
                        repository.git("update-index", "--add", "--cacheinfo", f"{entry[0]},{entry[2]},{dst_p}")
                        paths_here = [src_p, dst_p]
                    else:  # patch
                        patch_text = spec.get("patch")
                        if not isinstance(patch_text, str):
                            raise ValidationError("patch must be a string.", {"stage": "apply"})
                        summary = parse_patch(patch_text, check_path=_write_path, max_bytes=cap * 4,
                                              allow_delete=True, modes=("100644", "100755"),
                                              max_files=max_cf, max_changed_lines=max(MAX_CHANGED_LINES * 5, max_cf * 100))
                        allow_lossy = bool(spec.get("allow_lossy_markers", allow_lossy_markers))
                        originals: dict[str, str] = {}
                        for p in summary.files:
                            entry = self._entry(repository, current_tree, p)
                            if p in summary.new_files:
                                if entry is not None:
                                    raise ValidationError(f"The patch creates {p}, which already exists.", {"stage": "apply", "path": p})
                                self._require_parents_are_directories(repository, current_tree, p)
                                originals[p] = ""
                            elif entry is None or entry[1] != "blob" or entry[0] not in _REGULAR_MODES:
                                raise ValidationError(f"The patch targets {p}, which is not an existing regular file.", {"stage": "apply", "path": p})
                            else:
                                originals[p] = self._blob_text(repository, p, entry, max_file_bytes=cap)
                        data = summary.canonical.encode("utf-8")
                        try:
                            repository.git("apply", "--cached", "--check", "--whitespace=nowarn", "-", input=data)
                            repository.git("apply", "--cached", "--whitespace=nowarn", "-", input=data)
                        except GitOperationError as exc:
                            raise ValidationError(f"The patch does not apply cleanly: {exc.message}", {"stage": "apply"}) from exc
                        for p in summary.files:
                            if p in summary.deleted_files:
                                continue
                            blob = repository.git("show", ":" + p)
                            if len(blob) > cap or b"\0" in blob:
                                raise ValidationError(f"The result for {p} is binary or too large.", {"stage": "content"})
                            try:
                                decoded = blob.decode("utf-8")
                            except UnicodeDecodeError as exc:
                                raise ValidationError(f"The result for {p} is not UTF-8 text.", {"stage": "content"}) from exc
                            self._check_lossy_markers(p, decoded, originals.get(p, ""), allow_lossy_markers=allow_lossy)
                        paths_here = list(summary.files)
                    next_tree = repository.git("write-tree").decode().strip()
                    op_results.append({
                        "index": idx, "op": op, "paths": paths_here, "changed": next_tree != current_tree,
                    })
                    current_tree = next_tree
                    touched_paths.extend(paths_here)
                except GitPlusError as exc:
                    diag = {**(exc.diagnostic or {}), "batch_aborted": True, "operation_index": idx, "operation": op}
                    if isinstance(exc, SecurityError):
                        raise SecurityError(f"Atomic batch failed at operation {idx} ({op}): {exc.message}", diag) from exc
                    raise ValidationError(f"Atomic batch failed at operation {idx} ({op}): {exc.message}", diag) from exc

            return current_tree, list(dict.fromkeys(touched_paths))[:50]

        res = self.edit(ws_id, owner, expected_version=expected_version, operation="batch", mutate=mutate)
        res["operation_results"] = op_results
        res["operations_applied"] = len(op_results)
        return res

    def reset(self, ws_id: str, owner: str, *, expected_version: int, to: str = "source") -> dict[str, Any]:
        """Return the working tree to the source revision or a checkpoint. History is kept; the version still advances."""
        def mutate(repository: WorkspaceRepo, record: dict[str, Any]):
            return self._base_tree(record, to), []
        return self.edit(ws_id, owner, expected_version=expected_version, operation=f"reset:{to}", mutate=mutate)

    def checkpoint(self, ws_id: str, owner: str, *, expected_version: int, name: str) -> dict[str, Any]:
        record = self.get(ws_id, owner, operation="edit")
        if not isinstance(name, str) or not CHECKPOINT_NAME.fullmatch(name):
            raise ValidationError("Checkpoint names are 1-40 characters: lowercase letters, digits, '.', '_' or '-'.")
        if name == "source":
            raise ValidationError("'source' is reserved.")
        with self._exclusive(ws_id):
            record = self._load(ws_id) or record
            if expected_version != record["version"]:
                raise VersionConflictError(expected_version, record["version"], record["tree"])
            max_cp = self._effective_limits(record)["max_checkpoints"]
            if name not in record["checkpoints"] and len(record["checkpoints"]) >= max_cp:
                raise ValidationError(f"At most {max_cp} checkpoints per workspace.")
            record["checkpoints"][name] = {"tree": record["tree"], "version": record["version"], "created_at": self.clock()}
            self._repo(ws_id).git("update-ref", f"refs/remotegear/cp/{name}", record["tree"])
            self._save(record)
        return {**self.summary(record), "checkpoint": name}

    # --- execution support -----------------------------------------------------------------
    def snapshot(self, ws_id: str, owner: str, *, expected_version: int, destination: Path, max_bytes: int,
                 attach_run: str | None = None, exclude_prefixes: tuple[str, ...] = ()) -> dict[str, Any]:
        """Export the current tree as an immutable tar while holding the lock, so a run can never see a newer tree."""
        self.get(ws_id, owner, operation="execute")
        with self._exclusive(ws_id):
            record = self._load(ws_id)
            if record is None or record["expires_at"] <= self.clock():
                raise ValidationError("Unknown workspace_id.")
            if type(expected_version) is not int or expected_version != record["version"]:
                raise VersionConflictError(expected_version, record["version"], record["tree"])
            budget = self._effective_limits(record)["max_runs"]
            if len(record["runs"]) >= budget:
                raise ValidationError(f"This workspace has used its budget of {budget} runs; open a new workspace to continue.",
                                      {"stage": "limits", "max_runs": budget})
            artifact = self._repo(ws_id).export_tree(record["tree"], destination, max_bytes=max_bytes,
                                                     exclude_prefixes=exclude_prefixes)
            if attach_run:
                keep = max(100, budget)
                record["runs"] = (record["runs"] + [attach_run])[-keep:]
                self._save(record)
            return {"record": record, "artifact": artifact}

    def attach_run(self, ws_id: str, run_id: str) -> None:
        with self._exclusive(ws_id):
            record = self._load(ws_id)
            if record is not None:
                keep = max(100, self._effective_limits(record)["max_runs"])
                record["runs"] = (record["runs"] + [run_id])[-keep:]
                self._save(record)

    # --- history (RG-402) ------------------------------------------------------------------
    def history(
        self,
        ws_id: str,
        owner: str,
        *,
        mode: str = "log",
        path: str = "",
        sha: str | None = None,
        limit: int = 20,
        start_line: int = 1,
        end_line: int | None = None,
        max_lines: int = 200,
        fetch_depth: int | None = None,
        client: Any | None = None,
    ) -> dict[str, Any]:
        """Bounded repository history inspection (log, commit, blame) with explicit shallowness disclosure.

        Never mutates workspace state: if fetch_depth is requested on a shallow workspace, fetches bounded
        authorized history into a temporary disposable GitWorkspace.
        """
        record = self.get(ws_id, owner, operation="read")
        if mode not in {"log", "commit", "blame"}:
            raise ValidationError("mode must be one of: log, commit, blame.")
        if path:
            validate_path(path)
        if sha is not None:
            sha = validate_sha(sha, "sha")
        if fetch_depth is not None and (type(fetch_depth) is not int or not 1 <= fetch_depth <= MAX_FETCH_DEPTH):
            raise ValidationError(f"fetch_depth must be between 1 and {MAX_FETCH_DEPTH}.")

        source = record["source"]
        head_sha = source.get("head_sha")

        def run_on(git_repo: GitWorkspace, target_ref: str) -> dict[str, Any]:
            is_shallow = git_repo.git("rev-parse", "--is-shallow-repository").decode().strip().lower() == "true"
            base_meta: dict[str, Any] = {
                **self._ident(record),
                "mode": mode,
                "source_head_sha": head_sha,
                "shallow": is_shallow,
                "fetched_depth": fetch_depth,
            }
            if is_shallow:
                base_meta["shallow_warning"] = (
                    "This repository history is shallow (truncated at fetch boundary). Pass fetch_depth (up to 200) "
                    "to retrieve deeper authorized history on demand."
                )

            if mode == "log":
                cap = min(max(int(limit), 1), MAX_HISTORY_LIMIT)
                fmt = "%H%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%s%x1e"
                args = ["log", f"--max-count={cap + 1}", f"--format={fmt}", target_ref]
                if path:
                    args += ["--", path]
                raw = git_repo.git(*args).decode("utf-8", errors="replace")
                commits = []
                for entry in raw.split("\x1e"):
                    entry = entry.strip()
                    if not entry:
                        continue
                    fields = entry.split("\x1f")
                    if len(fields) != 6:
                        continue
                    commits.append({
                        "sha": fields[0],
                        "parents": fields[1].split() if fields[1] else [],
                        "author_name": fields[2],
                        "author_email": fields[3],
                        "authored_at": fields[4],
                        "subject": fields[5][:240],
                    })
                has_more = len(commits) > cap
                commits = commits[:cap]
                return {
                    **base_meta,
                    "path": path or None,
                    "commits": commits,
                    "count": len(commits),
                    "has_more": has_more,
                    "history_complete": (not is_shallow) and (not has_more),
                }

            if mode == "commit":
                target = sha or target_ref
                try:
                    meta_raw = git_repo.git(
                        "show", "-s", "--format=%H%x1f%T%x1f%P%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%cI%x1f%s%x1f%b", target
                    ).decode("utf-8", errors="replace")
                except GitOperationError as exc:
                    raise ValidationError(
                        f"Commit {target} is not present in the currently fetched history"
                        + (" (repository is shallow; pass fetch_depth to fetch deeper history)." if is_shallow else "."),
                        {"stage": "history", "shallow": is_shallow},
                    ) from exc
                parts = meta_raw.split("\x1f", 10)
                if len(parts) < 11:
                    raise GitOperationError("Could not parse commit metadata.")
                stat_raw = git_repo.git("show", "--format=", "--numstat", "-z", target).split(b"\0")
                files_stat = []
                for item in filter(None, stat_raw):
                    cols = item.decode("utf-8", errors="replace").split("\t", 2)
                    if len(cols) == 3:
                        a, r, fname = cols
                        files_stat.append({"path": fname, "added": None if a == "-" else int(a), "removed": None if r == "-" else int(r)})
                patch_bytes = git_repo.git("show", "--format=", "--no-color", "--no-ext-diff", "--no-textconv", target)
                patch_lines = patch_bytes.decode("utf-8", errors="replace").splitlines()
                win = min(max(int(max_lines), 1), 1000)
                return {
                    **base_meta,
                    "commit": {
                        "sha": parts[0], "tree": parts[1], "parents": parts[2].split() if parts[2] else [],
                        "author_name": parts[3], "author_email": parts[4], "authored_at": parts[5],
                        "committer_name": parts[6], "committer_email": parts[7], "committed_at": parts[8],
                        "subject": parts[9][:240], "body": parts[10].strip()[:4000],
                    },
                    "files": files_stat[:200],
                    "files_total": len(files_stat),
                    "patch": "\n".join(patch_lines[:win]) + ("\n" if patch_lines[:win] else ""),
                    "patch_lines_total": len(patch_lines),
                    "patch_truncated": len(patch_lines) > win,
                    "history_complete": not is_shallow,
                }

            # blame
            if not path:
                raise ValidationError("path is required for mode='blame'.")
            if start_line < 1 or (end_line is not None and end_line < start_line):
                raise ValidationError("start_line must be >= 1 and end_line >= start_line.")
            stop_line = min(end_line or (start_line + MAX_BLAME_LINES - 1), start_line + MAX_BLAME_LINES - 1)
            try:
                raw_blame = git_repo.git(
                    "blame", "--porcelain", f"-L{start_line},{stop_line}", target_ref, "--", path
                ).decode("utf-8", errors="replace")
            except GitOperationError as exc:
                raise ValidationError(f"git blame failed for {path}: {exc.message}", {"stage": "blame"}) from exc
            entries = []
            commit_meta: dict[str, dict[str, Any]] = {}
            cur_sha = ""
            cur_line = 0
            for raw_ln in raw_blame.splitlines():
                if raw_ln.startswith("\t"):
                    meta = commit_meta.get(cur_sha, {})
                    entries.append({
                        "line": cur_line,
                        "sha": cur_sha,
                        "author": meta.get("author", ""),
                        "author_time": meta.get("author-time"),
                        "summary": meta.get("summary", "")[:160],
                        "boundary": meta.get("boundary", False),
                        "text": raw_ln[1:][:300],
                    })
                elif len(raw_ln) >= 40 and all(c in "0123456789abcdef" for c in raw_ln[:40]):
                    toks = raw_ln.split()
                    cur_sha = toks[0]
                    cur_line = int(toks[2]) if len(toks) >= 3 and toks[2].isdigit() else (cur_line + 1)
                    commit_meta.setdefault(cur_sha, {})
                elif cur_sha:
                    k, _, v = raw_ln.partition(" ")
                    if k in {"author", "summary"}:
                        commit_meta[cur_sha][k] = v
                    elif k == "author-time" and v.isdigit():
                        commit_meta[cur_sha][k] = int(v)
                    elif k == "boundary":
                        commit_meta[cur_sha]["boundary"] = True
            return {
                **base_meta,
                "path": path,
                "start_line": start_line,
                "end_line": entries[-1]["line"] if entries else start_line - 1,
                "lines": entries,
                "history_complete": not is_shallow,
            }

        if fetch_depth is not None:
            if client is None:
                raise ValidationError("On-demand history fetch requires an authenticated GitHub client.")
            head_repo = source.get("head_repo") or record["repo"]
            head_ref = source.get("branch") or source.get("head_ref")
            if not head_ref or not head_sha:
                raise ValidationError("Workspace source does not identify a fetchable branch revision.")
            with GitWorkspace(client) as temp_repo:
                temp_repo.fetch(head_repo, head_ref, head_sha, "head", depth=fetch_depth)
                return run_on(temp_repo, head_sha)

        repository = self._repo(ws_id)
        if not head_sha:
            raise ValidationError("Workspace source has no commit SHA to inspect history from.")
        return run_on(repository, head_sha)

    # --- recovery, continuation & server-side transfers ------------------------------------
    def export_patch_artifact(self, ws_id: str, owner: str, *, artifacts: Any, checkpoint: str | None = None) -> dict[str, Any]:
        """Store the workspace's complete canonical patch (or a named checkpoint) as a durable, recoverable artifact."""
        if artifacts is None:
            raise ValidationError("Artifact storage is disabled on this server (REMOTEGEAR_ARTIFACTS=off).")
        record = self.get(ws_id, owner, operation="diff")
        target_tree = record["tree"] if not checkpoint else self._base_tree(record, checkpoint)
        patch_bytes = self.canonical_patch(ws_id, record["source_tree"], target_tree)
        patch_sha = hashlib.sha256(patch_bytes).hexdigest()
        eff = self._effective_limits(record)
        ret_h = eff["recovery_retention_hours"] if record.get("protected") else None
        suffix = f"-cp-{checkpoint}" if checkpoint else f"-v{record['version']}"
        meta = artifacts.put(
            owner=owner,
            repo=record["repo"],
            kind="patch",
            name=f"{ws_id}{suffix}.patch",
            data=patch_bytes,
            context={
                "workspace_id": ws_id,
                "workspace_version": record["version"],
                "source_tree": record["source_tree"],
                "tree": target_tree,
                "patch_sha256": patch_sha,
                **({"checkpoint": checkpoint} if checkpoint else {}),
            },
            retention_hours=ret_h,
        )
        with self._exclusive(ws_id):
            fresh = self._load(ws_id)
            if fresh is not None:
                fresh["artifacts"] = (fresh.get("artifacts", []) + [meta["artifact_id"]])[-50:]
                self._save(fresh)
        return {
            **self._ident(record),
            "checkpoint": checkpoint,
            "target_tree": target_tree,
            "patch_sha256": patch_sha,
            "patch_bytes": len(patch_bytes),
            "artifact": artifacts.public(meta),
        }

    def clone(self, ws_id: str, owner: str, *, checkpoint: str | None = None,
              label: str | None = None, purpose: str | None = None,
              protected: bool = False, operations: tuple[str, ...] | None = None,
              include_checkpoints: bool = False) -> dict[str, Any]:
        """Clone/fork an existing workspace server-side (from current tree or a named checkpoint) with zero LLM transfer."""
        src = self.get(ws_id, owner, operation="read")
        src_repo_dir = self._dir(ws_id) / "repo"
        scope = operations if operations is not None else tuple(src["scope"]["operations"])
        policy_limits = dict(src.get("limits") or {})
        snapshot_meta: dict[str, Any] = {}

        def populate(dest_repo: WorkspaceRepo) -> str:
            with self._exclusive(ws_id):
                fresh = self._load(ws_id)
                if fresh is None or fresh["expires_at"] <= self.clock():
                    raise ValidationError("Unknown workspace_id.")
                chosen_tree = fresh["tree"] if not checkpoint else self._base_tree(fresh, checkpoint)
                snapshot_meta["source_tree"] = fresh["source_tree"]
                snapshot_meta["tree"] = chosen_tree
                snapshot_meta["version"] = fresh["version"]
                snapshot_meta["checkpoints"] = {k: dict(v) for k, v in (fresh.get("checkpoints") or {}).items()}
                if dest_repo.path.exists():
                    shutil.rmtree(dest_repo.path)
                shutil.copytree(src_repo_dir, dest_repo.path)
            dest_repo.git("update-ref", "refs/remotegear/source", snapshot_meta["source_tree"])
            dest_repo.git("update-ref", "refs/remotegear/current", snapshot_meta["tree"])
            return snapshot_meta["tree"]

        cloned = self.create(
            owner=owner,
            repo=src["repo"],
            source=dict(src["source"]),
            populate=populate,
            pr=src["pr"],
            operations=scope,
            label=label,
            purpose=purpose or src.get("purpose"),
            protected=protected,
            policy_limits=policy_limits,
        )
        with self._exclusive(cloned["workspace_id"]):
            rec = self._load(cloned["workspace_id"]) or cloned
            rec["source_tree"] = snapshot_meta["source_tree"]
            rec["tree"] = snapshot_meta["tree"]
            rec["cloned_from"] = {
                "workspace_id": ws_id,
                "version": snapshot_meta["version"],
                "checkpoint": checkpoint,
                "tree": snapshot_meta["tree"],
            }
            if include_checkpoints and snapshot_meta.get("checkpoints"):
                rec["checkpoints"] = snapshot_meta["checkpoints"]
            self._repo(rec["workspace_id"]).git("update-ref", "refs/remotegear/source", rec["source_tree"])
            self._repo(rec["workspace_id"]).git("update-ref", "refs/remotegear/current", rec["tree"])
            self._save(rec)
            cloned = rec
        return self.summary(cloned)

    def transfer(self, ws_id: str, owner: str, *, expected_version: int, source_workspace_id: str,
                 checkpoint: str | None = None, from_ref: str = "source",
                 allow_lossy_markers: bool = False) -> dict[str, Any]:
        """Transfer a lossless patch from another owned workspace (or named checkpoint) server-side."""
        dest = self.get(ws_id, owner, operation="edit")
        src = self.get(source_workspace_id, owner, operation="diff")
        if dest["repo"].casefold() != src["repo"].casefold():
            raise SecurityError("Cannot transfer patches between workspaces belonging to different repositories.")
        base_tree = self._base_tree(src, from_ref)
        target_tree = src["tree"] if not checkpoint else self._base_tree(src, checkpoint)
        if base_tree == target_tree:
            return {**self.summary(dest), "changed": False, "operation": "transfer", "patch_sha256": hashlib.sha256(b"").hexdigest(), "paths": []}
        patch_bytes = self.canonical_patch(source_workspace_id, base_tree, target_tree)
        patch_sha = hashlib.sha256(patch_bytes).hexdigest()
        try:
            patch_text = patch_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError("Transferred patch contains non-UTF-8 content.") from exc
        applied = self.apply_patch(ws_id, owner, expected_version=expected_version, patch=patch_text,
                                   allow_lossy_markers=allow_lossy_markers)
        applied["transfer"] = {
            "source_workspace_id": source_workspace_id,
            "from_ref": from_ref,
            "checkpoint": checkpoint,
            "source_base_tree": base_tree,
            "source_target_tree": target_tree,
            "patch_sha256": patch_sha,
            "patch_bytes": len(patch_bytes),
            "server_side_lossless": True,
        }
        return applied

    def apply_patch_artifact(self, ws_id: str, owner: str, *, expected_version: int, artifact_id: str,
                             artifacts: Any, expected_sha256: str | None = None) -> dict[str, Any]:
        """Lossless server-side application of a verified patch artifact directly from ArtifactStore.

        Never transports patch bytes through the LLM and never weakens redaction integrity:
        verifies ownership, repository binding, SHA-256 digest, and rejects corrupted/redacted artifacts.
        """
        if artifacts is None:
            raise ValidationError("Artifact storage is disabled on this server (REMOTEGEAR_ARTIFACTS=off).")
        dest = self.get(ws_id, owner, operation="edit")
        meta = artifacts.get(artifact_id, owner)
        if meta.get("kind") != "patch":
            raise ValidationError(f"Artifact '{artifact_id}' has kind '{meta.get('kind')}', expected 'patch'.",
                                  {"stage": "artifact_integrity"})
        if (meta.get("repo") or "").casefold() != dest["repo"].casefold():
            raise SecurityError("Artifact repository does not match destination workspace repository.",
                                {"stage": "artifact_integrity"})
        raw = artifacts.read(meta, 0, int(meta["size"]))
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != meta.get("sha256"):
            raise SecurityError("Artifact byte digest mismatch; refusing to apply potentially corrupted artifact.",
                                {"stage": "artifact_integrity"})
        if meta.get("patch_sha256") and actual_sha != meta["patch_sha256"]:
            raise SecurityError("Artifact patch_sha256 disagrees with stored bytes; refusing to apply.",
                                {"stage": "artifact_integrity"})
        if expected_sha256 is not None and actual_sha.lower() != expected_sha256.strip().lower():
            raise SecurityError("Artifact SHA-256 does not match expected_sha256; refusing to apply.",
                                {"stage": "artifact_integrity", "expected_sha256": expected_sha256, "actual_sha256": actual_sha})
        if not raw:
            return {**self.summary(dest), "changed": False, "operation": "apply_artifact", "artifact_id": artifact_id, "patch_sha256": actual_sha}
        try:
            patch_text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError("Patch artifact is not valid UTF-8.", {"stage": "artifact_integrity"}) from exc
        # Apply with allow_lossy_markers=False so genuinely redacted/corrupted patch artifacts are STILL refused!
        applied = self.apply_patch(ws_id, owner, expected_version=expected_version, patch=patch_text, allow_lossy_markers=False)
        applied["artifact_applied"] = {
            "artifact_id": artifact_id,
            "patch_sha256": actual_sha,
            "patch_bytes": len(raw),
            "source_workspace_id": meta.get("workspace_id"),
            "server_side_lossless": True,
        }
        return applied

    def advance_base(self, ws_id: str, owner: str, *, new_head_sha: str, new_base_tree: str,
                     new_branch: str | None = None, client: Any | None = None) -> dict[str, Any]:
        """Advance a workspace's baseline after a verified remote publication, preserving later unpublished work."""
        validate_sha(new_head_sha, "new_head_sha")
        validate_sha(new_base_tree, "new_base_tree")
        self.get(ws_id, owner, operation="manage")
        with self._exclusive(ws_id):
            record = self._load(ws_id)
            if record is None or record["expires_at"] <= self.clock():
                raise ValidationError("Unknown workspace_id.")
            repository = self._repo(ws_id)
            # Confirm new_base_tree exists in this workspace's object store
            repository.git("cat-file", "-e", f"{new_base_tree}^{{tree}}")
            old_source_sha = record["source"].get("head_sha")
            old_source_tree = record["source_tree"]
            record["source_tree"] = new_base_tree
            record["source"] = dict(record["source"])
            record["source"]["head_sha"] = new_head_sha
            if new_branch:
                if record["source"].get("kind") == "branch":
                    record["source"]["branch"] = new_branch
                else:
                    record["source"]["head_ref"] = new_branch
            if record["source"].get("kind") == "pr_head":
                record["source"]["head_tree"] = new_base_tree
            repository.git("update-ref", "refs/remotegear/source", new_base_tree)
            record["updated_at"] = self.clock()
            record["history"] = (record["history"] + [{
                "version": record["version"],
                "operation": "advance_base",
                "paths": [],
                "tree": record["tree"],
                "new_source_sha": new_head_sha,
                "old_source_sha": old_source_sha,
                "old_source_tree": old_source_tree,
                "at": record["updated_at"],
            }])[-MAX_HISTORY:]
            self._save(record)
            return record

    def reconcile_workspace(
        self,
        ws_id: str,
        owner: str,
        *,
        client: Any,
        preview: bool = True,
        new_label: str | None = None,
    ) -> dict[str, Any]:
        """Check whether the workspace's source branch/PR head advanced and preview or create a reconciled candidate.

        Always preserves the original workspace untouched. When preview=False and the source advanced with a
        conflict-free 3-way merge, creates a NEW candidate workspace at the newer revision carrying the changes
        with fresh (empty) validation run history so stale validation evidence is invalidated.
        """
        from remotegear.git_workspace import pr_context
        from remotegear.pr_conflicts import inspect_merge

        record = self.get(ws_id, owner, operation="manage")
        source = record["source"]
        kind = source.get("kind")
        if kind not in {"branch", "pr_head"}:
            raise ValidationError(f"Reconciliation supports 'branch' and 'pr_head' workspaces (got {kind!r}).")
        old_sha = source["head_sha"]
        head_repo = source.get("head_repo") or record["repo"]
        head_ref = source["branch"] if kind == "branch" else source["head_ref"]

        if kind == "pr_head":
            pr_data = client.get_pr(record["repo"], record["pr"])
            live_sha = validate_sha(((pr_data.get("head") or {}).get("sha") or ""), "live PR head SHA")
            if pr_data.get("state") != "open" or pr_data.get("merged"):
                raise ValidationError("The pull request is no longer open.")
        else:
            ref_data = client.request("GET", f"repos/{head_repo}/git/ref/heads/{head_ref}").json()
            live_sha = validate_sha(((ref_data.get("object") or {}).get("sha") or ""), "live branch tip SHA")

        if live_sha == old_sha:
            return {
                **self._ident(record),
                "source_advanced": False,
                "old_source_sha": old_sha,
                "live_source_sha": live_sha,
                "preview_only": preview,
                "note": "The source revision has not advanced; no reconciliation needed.",
            }

        ws_repo = self._repo(ws_id)
        has_changes = record["tree"] != record["source_tree"]
        patch_bytes = self.canonical_patch(ws_id, record["source_tree"], record["tree"]) if has_changes else b""
        patch_sha = hashlib.sha256(patch_bytes).hexdigest()

        with GitWorkspace(client) as temp:
            temp.fetch(head_repo, head_ref, live_sha, "head")
            # Build synthetic commit on old_sha carrying the workspace's working tree
            ws_tree_oid = record["tree"]
            # Copy local objects from ws_repo into temp so merge-tree can perform an exact 3-way merge
            if has_changes:
                # Apply canonical patch onto old_sha inside temp (or fetch old_sha and recreate commit)
                try:
                    temp.git("cat-file", "-e", f"{old_sha}^{{commit}}")
                except GitOperationError:
                    temp.git("fetch", "--quiet", "--no-tags", "--", temp.url(head_repo), old_sha, network=True, credential_repo=head_repo)
                temp.git("read-tree", f"{old_sha}^{{tree}}")
                temp.git("apply", "--cached", "--whitespace=nowarn", "-", input=patch_bytes)
                rebuilt_tree = temp.git("write-tree").decode().strip()
                work_commit = temp.git("commit-tree", rebuilt_tree, "-p", old_sha, "-m", "workspace snapshot").decode().strip()
                merge = inspect_merge(temp, live_sha, work_commit, max_paths=50)
                conflicting = bool(merge["conflicting"])
                merged_tree = None if conflicting else merge["merge_tree_sha"]
                conflicts = merge["conflicts"] if conflicting else []
                total_conflicts = merge["total_conflicting_paths"] if conflicting else 0
            else:
                conflicting = False
                merged_tree = temp.git("rev-parse", f"{live_sha}^{{tree}}").decode().strip()
                conflicts = []
                total_conflicts = 0

            result: dict[str, Any] = {
                **self._ident(record),
                "source_advanced": True,
                "old_source_sha": old_sha,
                "live_source_sha": live_sha,
                "has_local_changes": has_changes,
                "original_patch_sha256": patch_sha,
                "conflicting": conflicting,
                "total_conflicting_paths": total_conflicts,
                "conflicts": conflicts,
                "preview_only": preview,
                "original_workspace_preserved": True,
                "stale_validation_invalidated": True,
            }
            if preview or conflicting:
                if conflicting:
                    result["note"] = "Reconciliation conflicts with the advancing source revision; original workspace is untouched."
                return result

            # Compute canonical patch from live_sha^{tree} to merged_tree so we can populate a clean candidate workspace
            reconciled_patch = temp.git(
                "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--full-index",
                "--src-prefix=a/", "--dst-prefix=b/", "-U3", f"{live_sha}^{{tree}}", merged_tree,
            )

        new_source = {**source, "head_sha": live_sha}
        if kind == "pr_head":
            new_source["head_tree"] = ""

        def populate_candidate(cand_repo: WorkspaceRepo) -> str:
            cand_repo.client = client
            cand_repo.fetch(head_repo, head_ref, live_sha, "head", depth=1)
            base_tree = cand_repo.git("rev-parse", f"{live_sha}^{{tree}}").decode().strip()
            if kind == "pr_head":
                new_source["head_tree"] = base_tree
            return base_tree

        cand_label = new_label or (f"{record['label']}-reconciled"[:64] if record.get("label") else None)
        cand = self.create(
            owner=owner,
            repo=record["repo"],
            source=new_source,
            populate=populate_candidate,
            pr=record["pr"],
            operations=tuple(record["scope"]["operations"]),
            label=cand_label,
            purpose=record.get("purpose"),
            protected=False,
        )
        if reconciled_patch:
            self.apply_patch(cand["workspace_id"], owner, expected_version=0, patch=reconciled_patch.decode("utf-8"))
        with self._exclusive(cand["workspace_id"]):
            cand_rec = self._load(cand["workspace_id"]) or cand
            cand_rec["reconciled_from"] = {
                "workspace_id": ws_id,
                "version": record["version"],
                "tree": record["tree"],
                "old_source_sha": old_sha,
            }
            cand_rec["runs"] = []  # explicitly invalidate stale validation evidence
            self._save(cand_rec)
            cand = cand_rec
        result["candidate_workspace"] = self.summary(cand)
        return result


# --- creation from GitHub ------------------------------------------------------------------------------------

SOURCES = ("pr_head", "prospective_merge", "branch")


def open_workspace(client: Any, repo: str, *, service: WorkspaceService, owner: str, source: str = "pr_head",
                   number: int | None = None, expected_head: str | None = None, expected_base: str | None = None,
                   branch: str | None = None, expected_sha: str | None = None,
                   operations: list[str] | None = None,
                   label: str | None = None, purpose: str | None = None, protected: bool = False,
                   policy_limits: dict[str, Any] | None = None) -> dict[str, Any]:
    """Create a workspace at an exact revision. Every revision is verified against what was actually fetched."""
    from remotegear.errors import RevisionMismatchError
    from remotegear.git_workspace import pr_context, validate_ref, verify_context
    from remotegear.github import validate_repo
    from remotegear.pr_conflicts import inspect_merge
    from remotegear.run_tests import _require_pull_access

    validate_repo(repo)
    if source not in SOURCES:
        raise ValidationError(f"source must be one of: {', '.join(SOURCES)}.")
    if source == "branch":
        if number is not None or expected_head or expected_base or not branch or not expected_sha:
            raise ValidationError("source='branch' takes branch and expected_sha only.")
        validate_ref(branch)
        validate_sha(expected_sha, "expected_sha")
    else:
        if branch or expected_sha:
            raise ValidationError("branch and expected_sha are only valid with source='branch'.")
        if type(number) is not int or number <= 0 or not expected_head:
            raise ValidationError("PR sources require number and expected_head.")
        validate_sha(expected_head, "expected_head")
        if (source == "prospective_merge") != (expected_base is not None):
            raise ValidationError("expected_base (the live target-branch tip) is required for, and only valid with, source='prospective_merge'.")
        if expected_base is not None:
            validate_sha(expected_base, "expected_base")
    _require_pull_access(client, repo)
    context = pr_context(client, repo, number, expected_head) if source != "branch" else None
    if context and (context["state"] != "open" or context["merged"]):
        raise ValidationError("The pull request must be open to open a workspace on it.")
    descriptor: dict[str, Any] = {"kind": source}

    def populate(repository: WorkspaceRepo) -> str:
        repository.client = client  # credentials are passed per command through the environment, never stored
        if source == "branch":
            repository.fetch(repo, branch, expected_sha, "head", depth=1)
            descriptor.update(branch=branch, head_sha=expected_sha, head_repo=repo)
            return repository.git("rev-parse", f"{expected_sha}^{{tree}}").decode().strip()
        depth = 1 if source == "pr_head" else None
        repository.fetch(context["head_repo"], context["head_ref"], context["head_sha"], "head", depth=depth)
        descriptor.update(head_sha=context["head_sha"], head_repo=context["head_repo"], head_ref=context["head_ref"],
                          base_ref=context["base_ref"], pr_api_base_snapshot=context["base_sha"])
        head_tree = repository.git("rev-parse", f"{context['head_sha']}^{{tree}}").decode().strip()
        descriptor["head_tree"] = head_tree
        if source == "pr_head":
            tree = head_tree
        else:
            repository.fetch(context["base_repo"], context["base_ref"], expected_base, "base")
            merge = inspect_merge(repository, expected_base, context["head_sha"], max_paths=20)
            if merge["conflicting"]:
                raise ValidationError("The exact head and base conflict, so there is no merged tree to open.",
                                      {"stage": "merge_conflict", "total_conflicting_paths": merge["total_conflicting_paths"],
                                       "paths": [c["path"] for c in merge["conflicts"]],
                                       "hint": "Inspect them with pr_conflicts(merge_target='live_tip')."})
            descriptor.update(base_sha=expected_base, base_sha_role="live_target_branch_tip", merged_tree=merge["merge_tree_sha"])
            tree = merge["merge_tree_sha"]
        verify_context(client, repo, number, context)
        return tree

    record = service.create(owner=owner, repo=repo, source=descriptor, populate=populate, pr=number,
                            operations=tuple(operations) if operations else None,
                            label=label, purpose=purpose, protected=protected, policy_limits=policy_limits)
    return service.summary(record)
