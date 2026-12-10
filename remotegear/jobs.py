"""Bounded test-run queue, durable result store and evidence-based classification.

State is a small JSON file per run plus one in-process worker thread. There is no database
and no external queue. Tokens never enter a queued job: the trusted preparation (fetch, merge,
overlay, export) completes during the request and only a credential-free artifact is queued.
"""
from __future__ import annotations

import collections
import fcntl
import json
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from remotegear.config import RunSettings
from remotegear.diagnostics import safe_text
from remotegear.errors import GitPlusError, ValidationError
from remotegear.procs import run_bounded

SCHEMA = 1
TERMINAL = frozenset({"passed", "failed", "no_tests_collected", "no_tests_executed", "setup_error",
                      "timeout", "canceled", "merge_conflict", "completed"})
_RUN_ID = re.compile(r"test-[0-9a-f]{32}")
_CACHE_STATUS = {"hit", "miss", "hit_after_wait", "failed"}
_RUNNER_PASSTHROUGH = ("PATH", "HOME", "LANG", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
MAX_RUNNER_OUTPUT = 4 * 1024 * 1024
TEST_ENTRY_BUDGET = 30000
DRAIN_MARKER = "drain.requested"
ADMISSION_LOCK = "execution-admission.lock"


class QueueFullError(GitPlusError):
    """The bounded queue or spool disk cannot accept another run."""


def new_run_id() -> str:
    return "test-" + os.urandom(16).hex()


def execution_drain(root: Path, action: str) -> dict[str, bool]:
    """Operator-side drain control on the same persistent volume as the execution service."""
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = root / DRAIN_MARKER
    if action == "start":
        marker.touch(mode=0o600, exist_ok=True)
    elif action == "resume":
        marker.unlink(missing_ok=True)
    fd = os.open(root / ADMISSION_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"draining": marker.exists(), "quiescent": False}
        draining = marker.exists()
        return {"draining": draining, "quiescent": draining}
    finally:
        os.close(fd)


def _num(value: Any, high: float = 1e12) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= high else 0.0


def _int(value: Any, high: int = 10**9) -> int:
    return value if type(value) is int and 0 <= value <= high else 0


def _str(value: Any, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _tail_str(value: Any, limit: int) -> str:
    return value[-limit:] if isinstance(value, str) else ""


def _tail_safe_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = safe_text(value, limit=None)
    if len(cleaned) <= limit:
        return cleaned
    return "...\n" + cleaned[-(limit - 4):]


def _log_part(value: Any, limit: int) -> str:
    return _str(value, limit)


def _sanitize_log(raw: Any) -> dict[str, Any]:
    log = raw if isinstance(raw, dict) else {}
    raw_head = log.get("head") if isinstance(log.get("head"), str) else ""
    raw_tail = log.get("tail") if isinstance(log.get("tail"), str) else ""
    head_clean = _log_part(safe_text(raw_head, limit=None), 4096)
    tail_clean = _tail_safe_text(raw_tail, 8192)
    result = {"head": head_clean, "tail": tail_clean,
              "total_bytes": _int(log.get("total_bytes"), 10**13), "truncated": log.get("truncated") is True}
    if type(log.get("retained_complete")) is bool:
        result["retained_complete"] = log["retained_complete"]
        result["retained_bytes"] = _int(log.get("retained_bytes"), MAX_RUNNER_OUTPUT)
    return result


class RunStore:
    """One atomic JSON file per run; owner-only permissions."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def path(self, run_id: str) -> Path:
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            raise ValidationError("Unknown run_id.")
        return self.directory / f"{run_id}.json"

    def save(self, record: dict[str, Any]) -> None:
        target = self.path(record["run_id"])
        tmp = target.with_suffix(f".tmp-{os.getpid()}-{threading.get_ident()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(record, handle, separators=(",", ":"))
        os.replace(tmp, target)

    def load(self, run_id: str) -> dict[str, Any] | None:
        try:
            return json.loads(self.path(run_id).read_text())
        except (OSError, ValueError, ValidationError):  # malformed ids are simply unknown
            return None

    def records(self) -> list[dict[str, Any]]:
        found = []
        for file in self.directory.glob("test-*.json"):
            try:
                found.append(json.loads(file.read_text()))
            except (OSError, ValueError):
                continue
        return found

    def delete(self, run_id: str) -> None:
        self.path(run_id).unlink(missing_ok=True)


@dataclass
class QueuedJob:
    run_id: str
    spool: Path
    header: dict[str, Any]
    timeout: int
    max_output: int = 4 * 1024 * 1024  # profiles that return artifacts in their report raise this
    on_progress: Callable[[dict[str, Any]], None] | None = None


Runner = Callable[[QueuedJob, "threading.Event"], dict[str, Any]]


ALLOWED_EVENT_TYPES = frozenset({"phase", "collection", "test_start", "test_end", "diagnostic", "heartbeat"})


class RunTracker:
    """Live progress tracker for active test runs, with Condition variable for bounded waiters."""

    def __init__(self, run_id: str, max_events: int = 500, max_waiters: int = 20) -> None:
        self.run_id = run_id
        self.max_events = max_events
        self.max_waiters = max_waiters
        self.cv = threading.Condition()
        self.events: collections.deque[dict[str, Any]] = collections.deque(maxlen=max_events)
        self.event_seq = 0
        self.phase = "queued"
        self.active_tests: dict[str, dict[str, Any]] = {}
        self.counts = {"collected": 0, "executed": 0, "passed": 0, "failed": 0, "skipped": 0, "errors": 0}
        self.last_heartbeat: float = time.monotonic()
        self.last_progress: float = time.monotonic()
        self.waiters = 0
        self.terminal = False
        self.outcome: dict[str, Any] | None = None

    def record_event(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        ev_type = str(data.get("type", "event"))
        if ev_type not in ALLOWED_EVENT_TYPES:
            return

        with self.cv:
            if ev_type == "heartbeat":
                self.last_heartbeat = time.monotonic()
                return

            self.last_progress = time.monotonic()
            self.event_seq += 1
            now = time.time()
            event: dict[str, Any] = {
                "event_id": self.event_seq,
                "timestamp": now,
                "type": ev_type,
            }

            if "phase" in data and isinstance(data["phase"], str):
                phase_val = safe_text(_str(data["phase"], 50), 50)
                self.phase = phase_val
                event["phase"] = phase_val

            if ev_type == "collection":
                total = _int(data.get("total"), 100000)
                self.counts["collected"] = total
                event["total"] = total
            elif ev_type == "test_start":
                tid = safe_text(_str(data.get("id") or data.get("title") or "", 250), 250)
                title = safe_text(_str(data.get("title", tid), 200), 200)
                if tid not in self.active_tests and len(self.active_tests) >= self.max_events:
                    self.active_tests.pop(next(iter(self.active_tests)))
                self.active_tests[tid] = {"title": title, "started_at": now}
                event["id"] = tid
                event["title"] = title
            elif ev_type == "test_end":
                tid = safe_text(_str(data.get("id") or data.get("title") or "", 250), 250)
                title = safe_text(_str(data.get("title", tid), 200), 200)
                outcome = _str(data.get("outcome"), 20)
                if outcome not in {"passed", "failed", "error", "skipped", "flaky"}:
                    outcome = "unknown"
                dur = _int(data.get("duration_ms"), 100000000)
                retry = _int(data.get("retry"), 100)
                self.active_tests.pop(tid, None)
                self.counts["executed"] += 1
                if outcome == "passed":
                    self.counts["passed"] += 1
                elif outcome in {"failed", "error"}:
                    self.counts["failed"] += 1
                elif outcome == "skipped":
                    self.counts["skipped"] += 1
                event.update(id=tid, title=title, outcome=outcome, duration_ms=dur, retry=retry)
            elif ev_type == "diagnostic" or "message" in data:
                event["message"] = safe_text(_str(data.get("message"), 300), 300)

            self.events.append(event)
            self.cv.notify_all()

    def set_phase(self, phase: str) -> None:
        self.record_event({"type": "phase", "phase": phase})

    def mark_terminal(self, outcome: dict[str, Any]) -> None:
        with self.cv:
            self.terminal = True
            self.outcome = outcome
            self.last_progress = time.monotonic()
            self.phase = str(outcome.get("status", "completed"))
            self.active_tests.clear()
            self.event_seq += 1
            self.events.append({
                "event_id": self.event_seq,
                "timestamp": time.time(),
                "type": "terminal",
                "phase": self.phase,
                "status": outcome.get("status"),
            })
            self.cv.notify_all()

    def get_progress(self, after_event_id: int = 0, max_events: int = 50) -> dict[str, Any]:
        with self.cv:
            events_list = list(self.events)
            oldest_id = events_list[0]["event_id"] if events_list else 0
            cursor_gap = oldest_id > after_event_id + 1

            sliced = [e for e in events_list if e["event_id"] > after_event_id][:max_events]
            next_cursor = sliced[-1]["event_id"] if sliced else after_event_id
            remaining = sum(1 for e in events_list if e["event_id"] > next_cursor)
            has_more = remaining > 0

            return {
                "run_id": self.run_id,
                "phase": self.phase,
                "active_tests": list(self.active_tests.values()),
                "counts": dict(self.counts),
                "last_heartbeat_ago_seconds": round(time.monotonic() - self.last_heartbeat, 1),
                "last_progress_ago_seconds": round(time.monotonic() - self.last_progress, 1),
                "terminal": self.terminal,
                "events": sliced,
                "next_cursor": next_cursor,
                "has_more": has_more,
                "events_remaining": remaining,
                "latest_event_id": self.event_seq,
                "cursor_gap": cursor_gap,
                "cursor_expired": cursor_gap,
            }


def _frame(header: dict[str, Any], artifact: Path):
    encoded = json.dumps(header, separators=(",", ":")).encode()
    yield len(encoded).to_bytes(4, "big") + encoded + artifact.stat().st_size.to_bytes(8, "big")
    with artifact.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            yield chunk


def _probe_frame():
    encoded = json.dumps({"schema": SCHEMA, "op": "probe"}, separators=(",", ":")).encode()
    yield len(encoded).to_bytes(4, "big") + encoded + (0).to_bytes(8, "big")


def runner_environment() -> dict[str, str]:
    """The runner never inherits GitHub, OAuth or service credentials from this process."""
    env = {k: os.environ[k] for k in _RUNNER_PASSTHROUGH if k in os.environ}
    env.update({k: v for k, v in os.environ.items() if k.startswith(("REMOTEGEAR_RUNNER_", "ODYTOR_RUNNER_", "GIT_PLUS_RUNNER_"))})
    return env


def make_subprocess_runner(command: tuple[str, ...], *, extra_wait: int = 1500, cancel_grace: float = 5.0) -> Runner:
    def run(job: QueuedJob, cancel: threading.Event) -> dict[str, Any]:
        def on_err_line(line: str) -> None:
            for prefix in ("REMOTEGEAR_PROGRESS:", "ODYTOR_PROGRESS:"):
                if line.startswith(prefix) and job.on_progress is not None:
                    if len(line) > 16384:
                        return
                    try:
                        payload = json.loads(line[len(prefix):])
                        if isinstance(payload, dict):
                            job.on_progress(payload)
                    except Exception:
                        pass
                    return

        result = run_bounded(command, env=runner_environment(), timeout=job.timeout + extra_wait,
                             max_stdout=job.max_output, cancel=cancel, grace=cancel_grace,
                             stdin_chunks=_frame(job.header, job.spool / "source.tar"), hold_stdin=True,
                             on_stderr_line=on_err_line)
        if result.canceled:
            return {"canceled": True}
        stderr = safe_text(result.stderr_tail.decode("utf-8", "replace"), 600)
        if result.timed_out:
            return {"setup_error": {"stage": "runner", "message": "The runner did not respond in time.", "detail": {"stderr": stderr}}}
        if result.overflowed or result.returncode != 0:
            return {"setup_error": {"stage": "runner", "message": "The runner failed or returned oversized output.",
                                    "detail": {"exit_code": result.returncode, "stderr": stderr}}}
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            return {"setup_error": {"stage": "protocol", "message": "The runner returned invalid JSON.", "detail": {"stderr": stderr}}}
        return payload if isinstance(payload, dict) else {"setup_error": {"stage": "protocol", "message": "Invalid runner payload."}}
    return run


def _sanitize_runner(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    out: dict[str, Any] = {
        "image": _str(raw.get("image"), 200), "image_id": _str(raw.get("image_id"), 64),
        "image_digest": _str(raw.get("image_digest"), 80) or None, "platform": _str(raw.get("platform"), 40),
        "python": _str(raw.get("python"), 20), "engine": _str(raw.get("engine"), 20),
    }
    if isinstance(raw.get("execution_contract_sha256"), str):
        out["execution_contract_sha256"] = _str(raw["execution_contract_sha256"], 64)
    if isinstance(raw.get("interpreter_path"), str) and raw["interpreter_path"]:
        out["interpreter_path"] = _str(raw["interpreter_path"], 120)
    if isinstance(raw.get("available_pythons"), list):
        out["available_pythons"] = [
            {"version": _str(p.get("version"), 20), "executable": _str(p.get("executable") or p.get("path"), 120)}
            for p in raw["available_pythons"][:16] if isinstance(p, dict)
        ]
    return out


def _sanitize_environment(raw: Any) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    status = raw.get("cache_status") if raw.get("cache_status") in _CACHE_STATUS else "unknown"
    out: dict[str, Any] = {
        "cache_key": _str(raw.get("cache_key"), 40), "cache_status": status,
        "cache_hit": status in {"hit", "hit_after_wait"},
        "requirements_sha256": _str(raw.get("requirements_sha256"), 64),
        "prepare_seconds": round(_num(raw.get("prepare_seconds"), 1e6), 3),
        "prepared_at": _num(raw.get("prepared_at")), "size_bytes": _int(raw.get("size_bytes"), 10**13),
    }
    if isinstance(raw.get("ecosystem"), str):
        out["ecosystem"] = _str(raw["ecosystem"], 20)
    if isinstance(raw.get("manager"), str):
        out["manager"] = _str(raw["manager"], 20)
    if isinstance(raw.get("python"), str) and raw["python"]:
        out["python"] = _str(raw["python"], 20)
    if isinstance(raw.get("interpreter_path"), str) and raw["interpreter_path"]:
        out["interpreter_path"] = _str(raw["interpreter_path"], 120)
    if isinstance(raw.get("manifest_identity"), dict):
        mi = raw["manifest_identity"]
        out["manifest_identity"] = {
            k: v for k, v in mi.items()
            if k in {
                "source", "kind", "groups", "extras", "requires_python",
                "only_binary", "allow_source_distributions", "allowed_sdist_packages",
                "build_requirements_sha256", "sdist_build_requirements_sha256", "manager",
            }
        }
    if type(raw.get("lifecycle_scripts_allowed")) is bool:
        out["lifecycle_scripts_allowed"] = raw["lifecycle_scripts_allowed"]
    if isinstance(raw.get("node_environment"), dict):
        nested = {k: v for k, v in raw["node_environment"].items() if k != "node_environment"}
        out["node_environment"] = _sanitize_environment(nested)
    return out


def _classify_setup_error(problem: dict[str, Any], outcome: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """Extract structured, tail-preserving setup failure diagnostics without clipping the terminal error."""
    stage = _str(problem.get("stage"), 40) or "runner"
    message = _str(problem.get("message"), 300) or stage
    raw_detail = problem.get("detail") if isinstance(problem.get("detail"), dict) else {}
    if isinstance(raw_detail.get("log"), dict):
        outcome["log"] = _sanitize_log(raw_detail["log"])
    extra: dict[str, Any] = {}
    exit_val = raw_detail.get("exit") if "exit" in raw_detail else raw_detail.get("exit_code")
    if type(exit_val) is int or exit_val is None and "exit" in raw_detail:
        extra["exit_code"] = exit_val
    for flag in ("timed_out", "oom_killed", "resource_exhausted"):
        if type(raw_detail.get(flag)) is bool:
            extra[flag] = raw_detail[flag]
    for key, lim in (("phase", 64), ("python", 24), ("interpreter_path", 120), ("manager", 24),
                     ("cache_key", 40), ("attempted_cache_key", 40), ("requirements_sha256", 64)):
        if isinstance(raw_detail.get(key), str) and raw_detail[key]:
            extra[key] = _str(raw_detail[key], lim)
    if isinstance(raw_detail.get("command"), list):
        extra["command"] = [safe_text(str(a), 200) for a in raw_detail["command"][:32]]
    if isinstance(raw_detail.get("manifest_identity"), dict):
        extra["manifest_identity"] = raw_detail["manifest_identity"]
    if isinstance(raw_detail.get("error_summary"), str) and raw_detail["error_summary"]:
        extra["error_summary"] = _tail_safe_text(raw_detail["error_summary"], 2048)
        if extra["error_summary"] not in message:
            message = safe_text(f"{message} {extra['error_summary']}", 600)
    tail_src = raw_detail.get("output_tail") or raw_detail.get("stderr") or ""
    if isinstance(tail_src, str) and tail_src:
        extra["output_tail"] = _tail_safe_text(tail_src, 4096)
    compact = {k: v for k, v in raw_detail.items() if k not in {"log", "artifacts", "output_tail"}}
    if "output_tail" in extra:
        compact["output_tail"] = extra["output_tail"]
    extra["detail"] = _tail_safe_text(json.dumps(compact, default=str), 4096)
    return stage, message, extra


def _sanitize_storage(payload: dict[str, Any]) -> dict[str, Any]:
    storage = payload.get("storage") if isinstance(payload.get("storage"), dict) else {}
    cleanup = payload.get("cleanup") if isinstance(payload.get("cleanup"), dict) else {}
    totals = payload.get("cache_totals") if isinstance(payload.get("cache_totals"), dict) else {}
    evicted = [{"key": _str(e.get("key"), 40), "reason": _str(e.get("reason"), 20), "bytes": _int(e.get("bytes"), 10**13)}
               for e in (storage.get("evicted") or [])[:20] if isinstance(e, dict)]
    keys = ("env_bytes_before", "env_bytes_after", "env_count_before", "env_count_after", "free_bytes_before",
            "free_bytes_after", "debris_removed")
    return {**{k: _int(storage.get(k), 10**15) for k in keys}, "evicted": evicted,
            "protected_in_use": len(storage.get("protected") or []),
            "job_workspace_bytes": _int(cleanup.get("job_workspace_bytes"), 10**13),
            "job_workspace_removed": cleanup.get("job_workspace_removed") is True,
            "cache_totals": {k: _int(v, 10**9) for k, v in totals.items() if isinstance(k, str)}}


def _sanitize_tests(raw: Any) -> list[dict[str, Any]]:
    tests, used = [], 0
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        entry = {"id": _str(item.get("id"), 200), "outcome": _str(item.get("outcome"), 12),
                 "duration": round(_num(item.get("duration"), 1e6), 4)}
        if item.get("message"):
            entry["message"] = _str(item.get("message"), 200)
        used += len(json.dumps(entry))
        if used > TEST_ENTRY_BUDGET:
            break
        tests.append(entry)
    return tests


_COUNT_KEYS = ("collected", "reported", "passed", "failed", "errors", "skipped", "xfailed", "xpassed",
               "incomplete", "executed", "not_run")


def classify(payload: dict[str, Any], selectors: tuple[str, ...], expected_spec_sha: str,
             overlay_paths: tuple[str, ...] = ()) -> dict[str, Any]:
    """Map untrusted runner evidence to a status; success needs affirmative proof of executed passes."""
    outcome: dict[str, Any] = {"runner": _sanitize_runner(payload.get("runner")),
                               "environment": _sanitize_environment(payload.get("environment")),
                               "failure": None, "counts": None, "tests": [], "selector_coverage": [], "log": None,
                               "execution": None, "reports": {}, "storage": _sanitize_storage(payload)}

    def end(status: str, kind: str | None = None, message: str | None = None, **extra: Any) -> dict[str, Any]:
        outcome["status"] = status
        if kind:
            outcome["failure"] = {"kind": kind, "message": message or kind, **extra}
        return outcome

    problem = payload.get("setup_error")
    if isinstance(problem, dict):
        stage, message, extra = _classify_setup_error(problem, outcome)
        return end("setup_error", stage, message, **extra)
    sandbox = payload.get("sandbox") if isinstance(payload.get("sandbox"), dict) else {}
    limits = sandbox.get("limits") if isinstance(sandbox.get("limits"), dict) else {}
    admission = payload.get("admission") if isinstance(payload.get("admission"), dict) else {}
    outcome["execution"] = {
        "runner_queue_wait_seconds": round(_num(admission.get("waited_seconds"), 1e6), 3),
        "container_seconds": round(_num(sandbox.get("container_seconds"), 1e6), 3),
        "limits": {k: (v if isinstance(v, (int, float, str)) else None) for k, v in limits.items() if isinstance(k, str)}}
    if outcome["environment"]["requirements_sha256"] != expected_spec_sha:
        return end("setup_error", "spec_mismatch", "The prepared environment does not match the approved specification.")
    report = payload.get("report")
    if sandbox.get("timed_out"):
        return end("timeout", "timeout", "The sandbox exceeded its execution deadline.")
    if sandbox.get("output_overflow"):
        return end("setup_error", "output_overflow", "The sandbox exceeded its report output limit.")
    if not isinstance(report, dict) or report.get("harness") != 1 or report.get("kind") != "test":
        return end("setup_error", "missing_report", "The sandbox produced no valid report.",
                   engine_exit_code=sandbox.get("engine_exit_code"),
                   stderr=safe_text(_str(sandbox.get("engine_stderr_tail"), 600), 600))
    argv = report.get("argv")
    outcome["execution"]["invocation"] = [_str(a, 600) for a in argv[:80]] if isinstance(argv, list) else []
    if isinstance(report.get("error"), dict):
        err = report["error"]
        return end("setup_error", _str(err.get("stage"), 40) or "sandbox", _str(err.get("message"), 300))
    raw_counts = report.get("counts") if isinstance(report.get("counts"), dict) else {}
    counts = {key: _int(raw_counts.get(key)) for key in _COUNT_KEYS}
    outcome["counts"] = counts
    outcome["tests"] = _sanitize_tests(report.get("tests"))
    outcome["tests_total"] = _int(report.get("tests_total"))
    outcome["tests_truncated"] = outcome["tests_total"] > len(outcome["tests"])
    outcome["log"] = _sanitize_log(report.get("log"))
    outcome["execution"].update(pytest_exit_code=report.get("pytest_exit") if type(report.get("pytest_exit")) is int else None,
                                pytest_seconds=round(_num(report.get("duration_seconds"), 1e6), 3))
    outcome["reports"] = {"collect_errors": [{"id": _str(e.get("id"), 200), "message": _str(e.get("message"), 200)}
                                              for e in (report.get("collect_errors") or [])[:20] if isinstance(e, dict)],
                          "malformed_events": _int(report.get("malformed_events")),
                          "event_ids_truncated": bool(report.get("ids_truncated"))}
    coverage = []
    for item in report.get("selector_coverage") if isinstance(report.get("selector_coverage"), list) else []:
        if isinstance(item, dict):
            coverage.append({"selector": _str(item.get("selector"), 512), "collected": _int(item.get("collected")),
                             "executed": _int(item.get("executed"))})
    outcome["selector_coverage"] = coverage
    outcome["overlay_coverage"] = [{"path": _str(i.get("selector"), 300), "collected": _int(i.get("collected")),
                                    "executed": _int(i.get("executed"))}
                                   for i in report.get("overlay_coverage", []) if isinstance(i, dict)][:20]
    if report.get("timed_out"):
        return end("timeout", "timeout", "pytest exceeded the execution deadline.")
    code, finished = outcome["execution"]["pytest_exit_code"], report.get("finished_event")
    if code is None:
        return end("setup_error", "missing_report", "No pytest exit status was reported.")
    if code < 0:
        return end("failed", "killed_by_signal", f"pytest was killed by signal {-code} (possibly a resource limit).")
    if code == 5:
        return end("no_tests_collected", "no_tests_collected", "The selectors matched no tests.")
    if code == 4:
        return end("setup_error", "pytest_usage_error", "pytest rejected the invocation, often an unknown path or node ID.")
    if code == 3:
        return end("setup_error", "pytest_internal_error", "pytest reported an internal error.")
    if code == 2:
        kind = "collection_error" if outcome["reports"]["collect_errors"] else "interrupted"
        return end("setup_error", kind, "Test collection failed; this may be a missing dependency or a defect in the tests."
                   if kind == "collection_error" else "The pytest session was interrupted.")
    if code == 1 or counts["failed"] or counts["errors"]:
        return end("failed", "test_failures", "One or more tests failed or errored.")
    if code != 0:
        return end("failed", "unexpected_exit", f"pytest exited with status {code}.")
    if type(finished) is not int or finished != 0:
        return end("setup_error", "missing_report", "pytest exited cleanly but produced no session report.")
    if (type(report.get("malformed_events")) is not int or report["malformed_events"] != 0
            or any(type(raw_counts.get(key)) is not int or raw_counts[key] < 0 for key in _COUNT_KEYS)):
        return end("setup_error", "malformed_report", "The pytest event report or summary is malformed.")
    if outcome["reports"]["collect_errors"]:
        return end("setup_error", "collection_error", "The pytest event report recorded a collection failure.")
    if counts["collected"] == 0:
        return end("no_tests_collected", "no_tests_collected", "The selectors matched no tests.")
    if counts["reported"] == 0:
        return end("setup_error", "missing_report", "Tests were collected but no per-test results were reported.")
    if (counts["incomplete"] or counts["not_run"] or counts["reported"] != counts["collected"]
            or counts["reported"] != counts["executed"] + counts["skipped"]
            or counts["executed"] != sum(counts[key] for key in ("passed", "failed", "errors", "xfailed", "xpassed"))
            or counts["reported"] != outcome["tests_total"]):
        return end("failed", "incomplete_run", "The pytest report does not account for all collected tests.")
    if counts["executed"] == 0 or counts["passed"] < 1:
        return end("no_tests_executed", "no_tests_executed", "No test produced a passing result.")
    for item in coverage:
        if item["collected"] == 0:
            return end("no_tests_collected", "selector_matched_nothing", f"Selector matched no tests: {item['selector']}")
        if item["executed"] == 0:
            return end("no_tests_executed", "selector_not_executed", f"Selector executed no tests: {item['selector']}")
    if {c["selector"] for c in coverage} != set(selectors):
        return end("setup_error", "missing_report", "Selector coverage evidence is incomplete.")
    if overlay_paths:
        seen = {c["path"]: c["executed"] for c in outcome["overlay_coverage"]}
        missing = [p for p in overlay_paths if not seen.get(p)]
        if missing:
            return end("no_tests_executed", "overlay_not_executed",
                       "The reviewer overlay's test files did not execute: " + ", ".join(missing[:5]))
    return end("passed")


def _sanitize_steps(raw: Any, limit: int = 150) -> list[dict[str, Any]]:
    steps = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or len(steps) >= limit:
            continue
        entry = {"index": _int(item.get("index"), 1000), "op": _str(item.get("op"), 24), "ok": item.get("ok") if item.get("ok") in (True, False, None) else None,
                 "ms": _int(item.get("ms"), 10**7)}
        for key, bound in (("error", 300), ("artifact", 60), ("url", 200), ("title", 200), ("reason", 120)):
            if item.get(key):
                entry[key] = _str(item.get(key), bound)
        for key in ("status", "count", "requests", "bytes"):
            if type(item.get(key)) is int:
                entry[key] = _int(item.get(key), 10**9)
        for key in ("skipped", "assertion", "replayed", "stored"):
            if item.get(key) is True:
                entry[key] = True
        steps.append(entry)
    return steps


def _sanitize_browser(report: dict[str, Any]) -> dict[str, Any]:
    """Bounded, typed copy of browser evidence. The page under test chooses these strings, so each is clipped."""
    console = report.get("console") if isinstance(report.get("console"), dict) else {}
    network = report.get("network") if isinstance(report.get("network"), dict) else {}
    entries = []
    for item in (network.get("entries") or [])[:200]:
        if isinstance(item, dict):
            entry = {"method": _str(item.get("method"), 8), "path": _str(item.get("path"), 200), "type": _str(item.get("type"), 20),
                     "mocked": item.get("mocked") is True, "blocked": item.get("blocked") is True}
            if type(item.get("status")) is int:
                entry["status"] = _int(item.get("status"), 999)
            if item.get("failed"):
                entry["failed"] = _str(item.get("failed"), 80)
            entries.append(entry)
    by_path = {_str(k, 220): _int(v, 10**6) for k, v in list((network.get("by_path") or {}).items())[:100] if isinstance(k, str)}
    snapshots = []
    for snap in (report.get("snapshots") or [])[-4:]:
        if isinstance(snap, dict):
            snapshots.append({"step": snap.get("step") if snap.get("step") == "final" else _int(snap.get("step"), 1000),
                              "url": _str(snap.get("url"), 200), "title": _str(snap.get("title"), 200),
                              "selector": _str(snap.get("selector"), 100), "aria": _str(snap.get("aria"), 12000),
                              "text": _str(snap.get("text"), 4000), "aria_truncated": snap.get("aria_truncated") is True,
                              "text_truncated": snap.get("text_truncated") is True})
    browser = report.get("browser") if isinstance(report.get("browser"), dict) else {}
    messages = [{"type": _str(m.get("type"), 12), "text": _str(m.get("text"), 300), "at": _str(m.get("at"), 120) or None,
                 "line": m.get("line") if type(m.get("line")) is int else None}
                for m in (console.get("messages") or [])[:100] if isinstance(m, dict)]
    return {
        "browser": {"name": _str(browser.get("name"), 20), "version": _str(browser.get("version"), 30),
                    "viewport": {k: _int((browser.get("viewport") or {}).get(k), 4000) for k in ("width", "height")},
                    "locale": _str(browser.get("locale"), 20), "timezone": _str(browser.get("timezone"), 40),
                    "color_scheme": _str(browser.get("color_scheme"), 10)},
        "serve": {k: v for k, v in (report.get("serve") or {}).items() if k in {"kind", "port", "ready_path", "ready_seconds"}
                  and isinstance(v, (int, float, str))},
        "console": {"messages": messages, "counts": {_str(k, 12): _int(v, 10**6) for k, v in (console.get("counts") or {}).items() if isinstance(k, str)},
                    "errors": sum(1 for m in messages if m["type"] == "error")},
        "page_errors": [_str(e, 300) for e in (report.get("page_errors") or [])[:50] if isinstance(e, str)],
        "page_errors_total": _int(report.get("page_errors_total"), 10**6),
        "network": {"total": _int(network.get("total"), 10**6), "blocked": _int(network.get("blocked"), 10**6),
                    "mocked": _int(network.get("mocked"), 10**6), "failed": _int(network.get("failed"), 10**6),
                    "by_path": by_path, "entries": entries, "entries_truncated": network.get("entries_truncated") is True},
        "snapshots": snapshots,
        "events": [{_str(k, 30): _str(v, 120) if isinstance(v, str) else v for k, v in e.items()
                    if isinstance(v, (str, int, bool))} for e in (report.get("events") or [])[:20] if isinstance(e, dict)],
    }


def _base_outcome(payload: dict[str, Any]) -> dict[str, Any]:
    return {"runner": _sanitize_runner(payload.get("runner")), "environment": _sanitize_environment(payload.get("environment")),
            "failure": None, "counts": None, "tests": [], "selector_coverage": [], "log": None, "execution": None, "reports": {},
            "storage": _sanitize_storage(payload)}


def _common_runner_failures(payload: dict[str, Any], outcome: dict[str, Any], expected_kind: str):
    """Shared handling of runner errors, sandbox timeouts and absent reports; returns (status, failure-args) or None."""
    problem = payload.get("setup_error")
    if isinstance(problem, dict):
        stage, message, extra = _classify_setup_error(problem, outcome)
        return "setup_error", (stage, message, extra)
    sandbox = payload.get("sandbox") if isinstance(payload.get("sandbox"), dict) else {}
    limits = sandbox.get("limits") if isinstance(sandbox.get("limits"), dict) else {}
    admission = payload.get("admission") if isinstance(payload.get("admission"), dict) else {}
    outcome["execution"] = {"runner_queue_wait_seconds": round(_num(admission.get("waited_seconds"), 1e6), 3),
                            "container_seconds": round(_num(sandbox.get("container_seconds"), 1e6), 3),
                            "limits": {k: (v if isinstance(v, (int, float, str)) else None) for k, v in limits.items() if isinstance(k, str)}}
    if sandbox.get("timed_out"):
        return "timeout", ("timeout", "The sandbox exceeded its execution deadline.", {})
    if sandbox.get("output_overflow"):
        return "setup_error", ("output_overflow", "The sandbox produced more output than the runner accepts.", {})
    report = payload.get("report")
    if not isinstance(report, dict) or report.get("harness") != 1 or report.get("kind") != expected_kind:
        return "setup_error", ("missing_report", "The sandbox produced no valid report.",
                               {"engine_exit_code": sandbox.get("engine_exit_code"),
                                "stderr": safe_text(_str(sandbox.get("engine_stderr_tail"), 600), 600)})
    if report.get("timed_out"):
        return "timeout", ("timeout", "Execution exceeded its deadline.", {})
    if isinstance(report.get("error"), dict):
        err = report["error"]
        extra = {k: v for k, v in err.items() if k not in ("stage", "message")}
        return "setup_error", ("startup_failure" if err.get("stage") == "startup" else _str(err.get("stage"), 40) or "sandbox",
                               _str(err.get("message"), 300), extra)
    return None


def classify_node(payload: dict[str, Any], selectors: tuple[str, ...]) -> dict[str, Any]:
    """node --test: success needs the runner's own TAP summary showing executed, passing tests and nothing failed."""
    outcome = _base_outcome(payload)

    def end(status: str, kind: str | None = None, message: str | None = None, **extra: Any) -> dict[str, Any]:
        outcome["status"] = status
        if kind:
            outcome["failure"] = {"kind": kind, "message": message or kind, **extra}
        return outcome

    early = _common_runner_failures(payload, outcome, "node_test")
    if early:
        return end(early[0], early[1][0], early[1][1], **early[1][2])
    report = payload["report"]
    argv = report.get("argv")
    outcome["execution"]["invocation"] = [_str(a, 300) for a in argv[:60]] if isinstance(argv, list) else []
    tap = report.get("tap") if isinstance(report.get("tap"), dict) else {}
    raw = tap.get("counts") if isinstance(tap.get("counts"), dict) else {}
    c = {k: _int(raw.get(k)) for k in ("tests", "suites", "pass", "fail", "cancelled", "skipped", "todo")}
    outcome["counts"] = {"collected": c["tests"], "executed": c["pass"] + c["fail"] + c["cancelled"], "passed": c["pass"], "failed": c["fail"],
                         "errors": c["cancelled"], "skipped": c["skipped"], "todo": c["todo"]}
    outcome["tests"] = _sanitize_tests(report.get("tests"))
    outcome["tests_total"] = _int(report.get("tests_total"))
    outcome["tests_truncated"] = outcome["tests_total"] > len(outcome["tests"])
    outcome["log"] = _sanitize_log(report.get("log"))
    code = report.get("exit") if type(report.get("exit")) is int else None
    outcome["execution"].update(node_exit_code=code, node_seconds=round(_num(report.get("duration_seconds"), 1e6), 3))
    vacuous = [_str(v, 200) for v in (tap.get("vacuous_files") or [])[:20] if isinstance(v, str)]
    outcome["reports"] = {"tap_summary_found": tap.get("summary_found") is True, "tap_truncated": tap.get("truncated") is True,
                          "malformed_lines": _int(tap.get("malformed_lines")), "vacuous_test_files": vacuous}
    coverage = [{"selector": _str(i.get("selector"), 512), "exists": i.get("exists") is True}
                for i in (report.get("selector_exists") or [])[:20] if isinstance(i, dict)]
    outcome["selector_coverage"] = coverage
    if report.get("timed_out"):
        return end("timeout", "timeout", "node exceeded the execution deadline.")
    missing = [c_["selector"] for c_ in coverage if not c_["exists"]]
    if missing:
        return end("no_tests_collected", "selector_matched_nothing", f"Selector does not exist in the tested tree: {missing[0]}")
    if {i["selector"] for i in coverage} != set(selectors):
        return end("setup_error", "missing_report", "Selector evidence is incomplete.")
    if code is None:
        return end("setup_error", "missing_report", "No node exit status was reported.")
    if code < 0:
        return end("failed", "killed_by_signal", f"node was killed by signal {-code} (possibly a resource limit).")
    if not outcome["reports"]["tap_summary_found"]:
        return end("setup_error", "tap_summary_missing", "node produced no complete TAP summary, so no result can be trusted.")
    if (outcome["reports"]["tap_truncated"] or outcome["reports"]["malformed_lines"]
            or any(type(raw.get(k)) is not int or raw[k] < 0 for k in ("tests", "pass", "fail", "cancelled", "skipped", "todo"))):
        return end("setup_error", "malformed_report", "The TAP report is truncated or malformed.")
    if c["fail"] or c["cancelled"]:
        return end("failed", "test_failures", "One or more tests failed or were cancelled.")
    if code != 0:
        return end("failed", "unexpected_exit", f"node exited with status {code}.")
    if c["tests"] == 0:
        if vacuous:
            return end("no_tests_collected", "no_tests_collected", "Test files loaded but defined no tests (a file that merely loads is not a "
                       "passing test): " + ", ".join(vacuous[:5]))
        return end("no_tests_collected", "no_tests_collected", "The selectors matched no tests.")
    if c["pass"] == 0:
        return end("no_tests_executed", "no_tests_executed", "Tests were collected but none passed (all skipped or todo).")
    if c["pass"] + c["skipped"] + c["todo"] != c["tests"]:
        return end("failed", "incomplete_run", "The reported counts do not add up to the number of tests.")
    return end("passed")


def classify_browser(payload: dict[str, Any], expected_steps: int, replay: int) -> dict[str, Any]:
    """A browser run is green only when every step ran, a page was reached, and at least one assertion held."""
    outcome = _base_outcome(payload)

    def end(status: str, kind: str | None = None, message: str | None = None, **extra: Any) -> dict[str, Any]:
        outcome["status"] = status
        if kind:
            outcome["failure"] = {"kind": kind, "message": message or kind, **extra}
        return outcome

    early = _common_runner_failures(payload, outcome, "browser")
    if early:
        status, args = early
        kind, msg, extra = args
        if isinstance(extra.get("server_log_tail"), str) and extra["server_log_tail"]:
            outcome["server_log"] = _tail_str(extra.pop("server_log_tail"), 8192)
        return end(status, kind, msg, **extra)
    report = payload["report"]
    outcome.update(_sanitize_browser(report))
    steps = _sanitize_steps(report.get("steps"))
    outcome["steps"] = steps
    outcome["steps_total"] = _int(report.get("steps_total"))
    outcome["replayed_steps"] = replay
    ran = [s for s in steps if s["ok"] is not None]
    new_ran = [s for s in ran if s["index"] >= replay]
    asserted = [s for s in new_ran if s["op"].startswith("assert_")]
    outcome["counts"] = {"steps": len(steps), "executed": len(ran), "passed": sum(1 for s in ran if s["ok"]),
                         "failed": sum(1 for s in ran if s["ok"] is False), "skipped": sum(1 for s in steps if s.get("skipped")),
                         "assertions": len(asserted), "assertions_passed": sum(1 for s in asserted if s["ok"])}
    outcome["execution"]["browser_seconds"] = round(_num(report.get("duration_seconds"), 1e6), 3)
    if len(steps) != expected_steps or outcome["steps_total"] != expected_steps:
        return end("setup_error", "missing_report", "The step report does not match the scenario that was submitted.")
    if report.get("timed_out"):
        return end("timeout", "timeout", "The browser run reached its deadline before all steps finished.")
    failing = next((s for s in ran if s["ok"] is False), None)
    if failing is not None:
        if failing["index"] < replay:
            return end("failed", "replay_diverged", f"Replayed step {failing['index']} ({failing['op']}) failed; the session history "
                       "no longer reproduces, so this application behaves nondeterministically.", step=failing["index"])
        kind = "assertion_failed" if failing.get("assertion") else "step_failed"
        return end("failed", kind, f"Step {failing['index']} ({failing['op']}) failed: {failing.get('error', '')}"[:300], step=failing["index"])
    if not any(s["op"] == "goto" and s["ok"] for s in ran):
        return end("no_tests_executed", "no_navigation", "No page was ever loaded, so nothing was exercised.")
    if not asserted:
        return end("completed", "no_assertions", "All steps ran, but the new steps contained no assertions, so this is exploration "
                   "evidence and not a validation result.")
    return end("passed")


def classify_command(payload: dict[str, Any], profile: str) -> dict[str, Any]:
    outcome: dict[str, Any] = {
        "runner": _sanitize_runner(payload.get("runner")),
        "environment": _sanitize_environment(payload.get("environment")),
        "storage": _sanitize_storage(payload),
        "failure": None, "counts": None, "log": None, "execution": None,
        "diagnostics": [], "diagnostics_summary": {"errors": 0, "warnings": 0, "total": 0},
    }

    def end(status: str, kind: str | None = None, message: str | None = None, **extra: Any) -> dict[str, Any]:
        outcome["status"] = status
        if kind:
            outcome["failure"] = {"kind": kind, "message": message or kind, **extra}
        return outcome

    problem = payload.get("setup_error")
    if isinstance(problem, dict):
        stage, message, extra = _classify_setup_error(problem, outcome)
        return end("setup_error", stage, message, **extra)

    sandbox = payload.get("sandbox") if isinstance(payload.get("sandbox"), dict) else {}
    if sandbox.get("timed_out"):
        return end("timeout", "timeout", "The sandbox exceeded its execution deadline.")

    engine_code = sandbox.get("engine_exit_code")
    engine_stderr = _str(sandbox.get("engine_stderr_tail"), 600)
    report = payload.get("report")
    if not isinstance(report, dict) or report.get("harness") != 1:
        if engine_code == 137 or "oom" in engine_stderr.lower() or "out of memory" in engine_stderr.lower():
            return end("failed", "resource_exhausted",
                       "The sandbox container was killed due to memory or resource exhaustion (OOM / SIGKILL).",
                       oom_killed=True, engine_exit_code=engine_code, stderr=safe_text(engine_stderr, 600))
        return end("setup_error", "missing_report", "The sandbox produced no valid report.",
                   engine_exit_code=engine_code,
                   stderr=safe_text(engine_stderr, 600))

    if isinstance(report.get("services"), dict):
        outcome["services"] = report["services"]
    if isinstance(report.get("service_logs"), dict):
        outcome["service_logs"] = {
            _str(k, 32): safe_text(_str(v, 4096), 4096)
            for k, v in list(report["service_logs"].items())[:8]
            if isinstance(k, str) and isinstance(v, str)
        }

    if isinstance(report.get("error"), dict):
        err = report["error"]
        stage = _str(err.get("stage"), 40) or "sandbox"
        msg = _str(err.get("message"), 300)
        if stage == "spawn" and ("No such file" in msg or "not found" in msg.lower()):
            return end("setup_error", "missing_executable", msg)
        return end("setup_error", stage, msg)

    outcome["log"] = _sanitize_log(report.get("log"))
    if isinstance(report.get("stdout"), dict):
        outcome["stdout"] = _sanitize_log(report.get("stdout"))
    if isinstance(report.get("stderr"), dict):
        outcome["stderr"] = _sanitize_log(report.get("stderr"))
    if isinstance(report.get("steps"), list):
        clean_steps = []
        for st in report["steps"][:32]:
            if isinstance(st, dict):
                clean_steps.append({
                    "index": _int(st.get("index"), 100),
                    "name": _str(st.get("name"), 64),
                    "argv": [_str(a, 200) for a in (st.get("argv") or [])[:40]],
                    "cwd": _str(st.get("cwd"), 200) or ".",
                    "exit_code": st.get("exit_code") if type(st.get("exit_code")) is int else None,
                    "timed_out": bool(st.get("timed_out", False)),
                    "duration_seconds": round(_num(st.get("duration_seconds"), 1e6), 3),
                    "ok": bool(st.get("ok", False)),
                    "stdout_tail": _str(st.get("stdout_tail"), 2048),
                    "stderr_tail": _str(st.get("stderr_tail"), 2048),
                })
        outcome["steps"] = clean_steps
        outcome["steps_total"] = _int(report.get("steps_total"), 100)
        outcome["steps_executed"] = _int(report.get("steps_executed"), 100)
        outcome["steps_passed"] = _int(report.get("steps_passed"), 100)
    limits = sandbox.get("limits") if isinstance(sandbox.get("limits"), dict) else {}
    outcome["execution"] = {
        "container_seconds": round(_num(sandbox.get("container_seconds"), 1e6), 3),
        "exit_code": report.get("exit"),
        "duration_seconds": round(_num(report.get("duration_seconds"), 1e6), 3),
        "argv": [_str(a, 300) for a in (report.get("argv") or [])[:60]],
        "cwd": _str(report.get("cwd"), 200) or ".",
        "limits": {k: (v if isinstance(v, (int, float, str)) else None) for k, v in limits.items() if isinstance(k, str)},
    }
    if type(report.get("targets_checked")) is int:
        outcome["execution"]["targets_checked"] = _int(report.get("targets_checked"))
    if isinstance(report.get("executed_env_keys"), list):
        outcome["execution"]["executed_env_keys"] = [_str(k, 64) for k in report["executed_env_keys"][:64] if isinstance(k, str)]
    if isinstance(report.get("docs_validation"), dict):
        outcome["docs_validation"] = report["docs_validation"]
    if isinstance(report.get("build_artifacts"), list):
        clean_builds = []
        for ba in report["build_artifacts"][:16]:
            if isinstance(ba, dict) and isinstance(ba.get("name"), str):
                row_b: dict[str, Any] = {
                    "name": _str(ba.get("name"), 160),
                    "kind": _str(ba.get("kind"), 24),
                    "size_bytes": _int(ba.get("size_bytes"), 10**12),
                    "sha256": _str(ba.get("sha256"), 64),
                }
                if isinstance(ba.get("package_name"), str):
                    row_b["package_name"] = _str(ba["package_name"], 120)
                if isinstance(ba.get("version"), str):
                    row_b["version"] = _str(ba["version"], 64)
                if isinstance(ba.get("installed_version"), str):
                    row_b["installed_version"] = _str(ba["installed_version"], 64)
                for key in ("artifact_valid", "offline_install_ok", "installed_metadata_ok", "isolated_install_ok", "import_ok"):
                    if type(ba.get(key)) is bool:
                        row_b[key] = ba[key]
                clean_builds.append(row_b)
        if clean_builds:
            outcome["execution"]["build_artifacts"] = clean_builds

    diags = []
    err_count, warn_count = 0, 0
    for d in report.get("diagnostics") or []:
        if isinstance(d, dict):
            sev = str(d.get("severity", "error")).lower()
            if "err" in sev or "fatal" in sev:
                err_count += 1
            elif "warn" in sev:
                warn_count += 1
            diags.append({
                "file": _str(d.get("file"), 200),
                "line": _int(d.get("line")),
                "column": _int(d.get("col")) if d.get("col") is not None else None,
                "severity": _str(d.get("severity"), 20),
                "code": _str(d.get("code"), 40) or None,
                "message": _str(d.get("message"), 300),
            })
    outcome["diagnostics"] = diags[:50]
    outcome["diagnostics_summary"] = {"errors": err_count, "warnings": warn_count, "total": len(diags)}

    if report.get("timed_out"):
        return end("timeout", "timeout", f"Execution for profile '{profile}' timed out.")

    kind = report.get("kind", "")
    exit_code = report.get("exit")
    if profile == "python-build":
        outcome["execution"]["build_command_exit"] = report.get("build_command_exit")
        outcome["execution"]["build_verification_ok"] = report.get("build_verification_ok")
        if report.get("build_command_exit", exit_code) == 0 and report.get("build_verification_ok") is not True:
            return end("failed", "artifact_verification_failed",
                       "The Python build command succeeded but its distribution outputs failed verification.")
    log_sample = ((outcome["log"] or {}).get("head", "") + "\n" + (outcome["log"] or {}).get("tail", "")).lower()

    if kind in {"syntax", "docs_validate"}:
        targets = _int(report.get("targets_checked"))
        outcome["counts"] = {"collected": targets, "executed": targets, "passed": max(targets - err_count, 0) if exit_code == 0 else 0,
                             "failed": err_count}
        if targets == 0:
            return end("no_tests_collected", "no_targets_checked", f"Profile '{profile}' matched no files to validate.")
        if exit_code == 0:
            return end("passed")
        return end("failed", "validation_failed", f"Profile '{profile}' found {max(err_count, 1)} error(s).", exit_code=exit_code)

    if exit_code is None:
        return end("setup_error", "missing_report", f"Profile '{profile}' reported no exit status.")
    if exit_code in {-9, 137} or "memoryerror" in log_sample or "out of memory" in log_sample or "javascript heap out of memory" in log_sample:
        return end("failed", "resource_exhausted",
                   f"Profile '{profile}' terminated due to resource or memory exhaustion (exit {exit_code}).",
                   exit_code=exit_code, oom_killed=(exit_code in {-9, 137}))
    if exit_code < 0:
        return end("failed", "killed_by_signal", f"Profile '{profile}' was killed by signal {-exit_code} (possibly a resource limit).", exit_code=exit_code)

    if kind == "sandbox_exec":
        outcome["execution"]["command_succeeded"] = (exit_code == 0)
        if exit_code == 0:
            return end("completed")
        if exit_code == 127 or "command not found" in log_sample:
            return end("setup_error", "missing_executable", "Requested executable was not found in the sandbox image.", exit_code=exit_code)
        return end("failed", "nonzero_exit", f"Isolated command exited with status {exit_code}.", exit_code=exit_code)

    if exit_code == 0:
        if kind == "c_test" and ("no tests were found" in log_sample or "0 tests run" in log_sample):
            return end("no_tests_collected", "no_tests_collected", "ctest/make test reported no tests were found.")
        return end("passed")

    # Classify missing executables and unavailable dependencies distinctly from genuine code/test failures.
    if exit_code == 127 or "command not found" in log_sample or "no module named" in log_sample or "cannot find module" in log_sample or "could not determine executable to run" in log_sample:
        failure_kind = "missing_executable" if (exit_code == 127 or "command not found" in log_sample or "could not determine executable" in log_sample) else "unavailable_dependencies"
        return end("setup_error", failure_kind, f"Profile '{profile}' could not run because a required tool or dependency is unavailable (exit {exit_code}).",
                   exit_code=exit_code)
    if kind == "c_test" and ("no rule to make target 'test'" in log_sample or "no tests were found" in log_sample):
        return end("no_tests_collected", "no_tests_collected", "No test target or tests were found for c-test.", exit_code=exit_code)
    return end("failed", "nonzero_exit", f"Profile '{profile}' failed with exit code {exit_code}.", exit_code=exit_code)


def classify_playwright_spec(payload: dict[str, Any], selectors: tuple[str, ...]) -> dict[str, Any]:
    """playwright-spec: evaluates execution of repository-owned Playwright specs against the local app."""
    outcome = _base_outcome(payload)

    def end(status: str, kind: str | None = None, message: str | None = None, **extra: Any) -> dict[str, Any]:
        outcome["status"] = status
        if kind:
            outcome["failure"] = {"kind": kind, "message": message or kind, **extra}
        return outcome

    early = _common_runner_failures(payload, outcome, "playwright_spec")
    if early:
        status, args = early
        kind, msg, extra = args
        report_err = payload.get("report", {}).get("error", {}) if isinstance(payload.get("report"), dict) else {}
        stage = report_err.get("stage") if isinstance(report_err, dict) else None
        if kind == "startup_failure" or stage == "startup":
            kind = "app_startup_failure"
        elif stage == "dependency":
            kind = "dependency_failure"
        elif stage == "collection":
            status = "failed"
            kind = "collection_failure"
        report = payload.get("report")
        if isinstance(report, dict):
            outcome["log"] = _sanitize_log(report.get("log"))
            if report.get("server_log"):
                outcome["server_log"] = _log_part(report["server_log"], 8192)
        return end(status, kind, msg, **extra)

    report = payload["report"]
    argv = report.get("argv")
    outcome["execution"]["invocation"] = [_str(a, 300) for a in argv[:60]] if isinstance(argv, list) else []

    code = report.get("exit") if type(report.get("exit")) is int else None
    outcome["execution"].update(
        exit_code=code,
        duration_seconds=round(_num(report.get("duration_seconds"), 1e6), 3),
    )

    outcome["log"] = _sanitize_log(report.get("log"))
    if report.get("server_log"):
        outcome["server_log"] = _log_part(report["server_log"], 8192)

    if report.get("timed_out"):
        return end("timeout", "timeout", "Playwright spec run exceeded execution deadline.")
    if code is None:
        return end("setup_error", "missing_report", "No Playwright launcher exit status was reported.")
    if code < 0:
        return end("failed", "killed_by_signal", f"Playwright was killed by signal {-code}.")

    pw = report.get("playwright")
    if not isinstance(pw, dict):
        return end("setup_error", "missing_report", "No structured Playwright report was returned.")
    raw_counts = pw.get("counts")
    keys = ("collected", "executed", "passed", "failed", "skipped", "flaky", "incomplete", "timed_out", "errors")
    if not isinstance(raw_counts, dict) or any(type(raw_counts.get(k)) is not int or raw_counts[k] < 0 for k in keys):
        return end("setup_error", "malformed_report", "The Playwright report has invalid counts.")
    c = {key: _int(raw_counts[key]) for key in keys}
    outcome["counts"] = c
    raw_tests, specs, errors = (pw.get(key) for key in ("tests", "specs", "errors"))
    if not all(isinstance(items, list) for items in (raw_tests, specs, errors)):
        return end("setup_error", "malformed_report", "The Playwright report has invalid test, spec or error lists.")
    outcome["tests"] = [
        {"id": _str(t.get("id"), 250), "title": _str(t.get("title"), 200), "file": _str(t.get("file"), 512),
         "outcome": _str(t.get("outcome"), 20), "duration_seconds": round(_num(t.get("duration_seconds"), 1e6), 3),
         "error": _str(t.get("error"), 500) or None}
        for t in raw_tests[:200] if isinstance(t, dict)
    ]
    outcome["tests_total"] = _int(pw.get("tests_total"))
    outcome["tests_truncated"] = outcome["tests_total"] > len(outcome["tests"])
    outcome["playwright"] = {"specs": [_str(s, 512) for s in specs[:20]], "errors": [_str(e, 500) for e in errors[:10]]}
    if report.get("config"):
        outcome["playwright"]["config"] = _str(report["config"], 512)
    if c["errors"]:
        message = outcome["playwright"]["errors"][0] if errors else "Playwright collection error"
        return end("failed", "collection_failure", message)
    if c["timed_out"]:
        return end("timeout", "test_timeout", "One or more Playwright tests exceeded their deadlines.")
    if c["failed"]:
        failure = next((t["error"] for t in outcome["tests"] if t["outcome"] == "failed"), None)
        message = f"{c['failed']} test(s) failed."
        if failure:
            message += f" First failure: {failure[:200]}"
        return end("failed", "assertion_failure", message, failing_tests=c["failed"])
    if (c["incomplete"] or c["collected"] != sum(c[k] for k in ("passed", "skipped", "flaky"))
            or c["executed"] != c["passed"] + c["flaky"] or outcome["tests_total"] != c["collected"]
            or len(outcome["tests"]) != min(c["collected"], 200)):
        return end("failed", "incomplete_run", "The Playwright report does not account for all collected tests.")
    if c["flaky"]:
        return end("failed", "flaky_tests", "One or more Playwright tests passed only after retrying.")
    if code != 0:
        return end("failed", "unexpected_exit", f"Launcher exited with code {code}.")
    if not c["collected"]:
        return end("no_tests_collected", "no_tests_collected", "Playwright collected no tests.")

    coverage = pw.get("selector_coverage")
    if (len(selectors) != 1 or not isinstance(coverage, list) or len(coverage) != 1
            or not isinstance(coverage[0], dict) or coverage[0].get("selector") != selectors[0]
            or any(type(coverage[0].get(k)) is not int or not 0 <= coverage[0][k] <= c[k]
                   for k in ("collected", "executed"))):
        return end("setup_error", "missing_report", "Exact Playwright selector coverage is missing.")
    selected = coverage[0]
    outcome["selector_coverage"] = [{key: selected[key] for key in ("selector", "collected", "executed")}]
    if selected["collected"] != c["collected"]:
        return end("failed", "selector_mismatch", "Playwright collected tests outside the exact requested spec or title.")
    if not c["passed"] or selected["executed"] != c["executed"]:
        return end("no_tests_executed", "no_tests_executed", "The requested selector produced no verified passing execution.")
    return end("passed")


def classify_job(record: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Dispatch on the profile's kind: each profile has its own evidence rules; none falls through to pytest's."""
    from remotegear.profile import REGISTRY
    spec = REGISTRY.get(record.get("profile", ""))
    kind = spec.kind if spec else "pytest"
    if kind == "node_test":
        return classify_node(payload, tuple(record["selectors"]))
    if kind == "playwright_spec":
        return classify_playwright_spec(payload, tuple(record.get("selectors") or ()))
    if kind == "browser":
        return classify_browser(payload, record["browser"]["steps_total"], record["browser"]["replay"])
    if kind in {"linter", "typechecker", "builder", "c_test", "syntax", "docs_validate", "repo_task", "sandbox_exec"}:
        return classify_command(payload, record.get("profile", ""))
    return classify(payload, tuple(record["selectors"]), record["requirements_sha256"],
                    tuple((record.get("overlay") or {}).get("test_paths", [])))


class JobService:
    """Bounded queue with one worker thread, a durable result store and lazy retention cleanup."""

    def __init__(self, cfg: RunSettings, runner: Runner | None = None, clock: Callable[[], float] = time.time,
                 artifacts: Any | None = None) -> None:
        self.cfg = cfg
        self.artifacts = artifacts  # an ArtifactStore, or None when artifacts are not configured
        self.runner = runner or make_subprocess_runner(cfg.runner_command, cancel_grace=40.0)
        self.clock = clock
        self.root = Path(cfg.data_dir)
        self.store = RunStore(self.root / "results")
        self.spool_root = self.root / "spool"
        self.instance = os.urandom(8).hex()  # several local agent processes may share one data directory
        self._instance_fd: int | None = None
        self._cv = threading.Condition()
        self._queue: collections.deque[QueuedJob] = collections.deque()
        self._reserved = 0
        self._campaigns = 0
        self._admission_fd: int | None = None
        self._cancels: dict[str, threading.Event] = {}
        self._thread: threading.Thread | None = None
        self._stop = False
        self._last_purge = 0.0
        self._started = False
        self._probe_cache: tuple[float, dict[str, Any]] | None = None
        self._trackers: dict[str, RunTracker] = {}
        self._draining = False

    # --- lifecycle -------------------------------------------------------------------------
    def start(self) -> None:
        with self._cv:
            if self._started:
                return
            self.store.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.spool_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            (self.root / "instances").mkdir(exist_ok=True, mode=0o700)
            self._instance_fd = os.open(self._lock_path(self.instance), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(self._instance_fd, fcntl.LOCK_EX)  # held for the process lifetime: proves this instance is alive
            self._reconcile()
            self._started = True
            self._thread = threading.Thread(target=self._work, name="remotegear-test-worker", daemon=True)
            self._thread.start()

    def _lock_path(self, instance: str) -> Path:
        return self.root / "instances" / f"{instance}.lock"

    def _live_instances(self) -> set[str]:
        """Other service processes still alive on this data directory (their liveness lock cannot be taken)."""
        live: set[str] = set()
        for lock in (self.root / "instances").glob("*.lock"):
            if lock.stem == self.instance:
                continue
            try:
                fd = os.open(lock, os.O_RDWR)
            except OSError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                live.add(lock.stem)
            else:
                lock.unlink(missing_ok=True)  # its owner is gone
            finally:
                os.close(fd)
        return live

    def live_instances(self) -> set[str]:
        """Instances of this service still alive on the shared data directory, including this one."""
        self.start()
        return self._live_instances() | {self.instance}

    def _reconcile(self) -> None:
        """Close runs and spool that belonged to dead service instances; never touch a live sibling's."""
        live = self._live_instances() | {self.instance}
        for record in self.store.records():
            if record.get("status") in {"queued", "running"} and record.get("instance") not in live:
                self._finish(record, {"status": "setup_error", "failure": {
                    "kind": "service_restarted", "message": "RemoteGear restarted before this run finished."}})
        for child in self.spool_root.iterdir():
            if child.name not in live:
                shutil.rmtree(child, ignore_errors=True)
        self.purge(force=True)

    def shutdown(self, wait: float = 10.0) -> None:
        with self._cv:
            self._stop = True
            for event in self._cancels.values():
                event.set()
            while self._queue:
                job = self._queue.popleft()
                shutil.rmtree(job.spool, ignore_errors=True)
                record = self.store.load(job.run_id)
                if record and record["status"] == "queued":
                    self._finish(record, {"status": "canceled", "failure": {"kind": "shutdown", "message": "Service shut down."}})
            self._release_idle_admission()
            self._cv.notify_all()
        if self._thread:
            self._thread.join(wait)

    # --- admission -------------------------------------------------------------------------
    def _admit(self, *, admitted_campaign: bool = False) -> None:
        if self._stop:
            raise QueueFullError("The test service is shutting down.")
        if self._admission_fd is None:
            fd = os.open(self.root / ADMISSION_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH)
            except BaseException:
                os.close(fd)
                raise
            self._admission_fd = fd
        if (self._draining or (self.root / DRAIN_MARKER).exists()) and not (admitted_campaign and self._campaigns):
            self._release_idle_admission()
            raise QueueFullError("The test service is draining and is not accepting new execution.")

    def _release_idle_admission(self) -> None:
        if self._reserved or self._campaigns or self._queue or self._cancels:
            return
        if self._stop and self._instance_fd is not None:
            self._lock_path(self.instance).unlink(missing_ok=True)
            shutil.rmtree(self.spool_root / self.instance, ignore_errors=True)
            os.close(self._instance_fd)
            self._instance_fd = None
        if self._admission_fd is not None:
            os.close(self._admission_fd)
            self._admission_fd = None
        self._cv.notify_all()

    def begin_campaign(self) -> None:
        self.start()
        with self._cv:
            self._admit()
            self._campaigns += 1

    def end_campaign(self) -> None:
        with self._cv:
            self._campaigns -= 1
            self._release_idle_admission()

    def reserve(self, *, admitted_campaign: bool = False) -> None:
        self.start()
        self.purge()
        with self._cv:
            if len(self._queue) + self._reserved >= self.cfg.max_queued:
                raise QueueFullError("The test queue is full; retry later.", {"max_queued": self.cfg.max_queued})
            free = shutil.disk_usage(self.root).free
            if free < self.cfg.min_free_bytes + self.cfg.max_source_bytes:
                raise QueueFullError("Insufficient disk space to stage a test run.", {"free_bytes": free})
            self._admit(admitted_campaign=admitted_campaign)
            self._reserved += 1

    def release(self) -> None:
        with self._cv:
            self._reserved = max(self._reserved - 1, 0)
            self._release_idle_admission()

    def enqueue(self, record: dict[str, Any], job: QueuedJob) -> None:
        """Convert a held reservation into a queued job."""
        from remotegear.capabilities import source_revision

        build = source_revision()
        if build.get("working_tree_dirty") is not True:
            record["control_plane_revision"] = build["revision"]
        with self._cv:
            if self._stop:
                raise QueueFullError("The test service is shutting down.")
            record["instance"] = self.instance
            tracker = RunTracker(record["run_id"])
            self._trackers[record["run_id"]] = tracker
            job.on_progress = tracker.record_event
            self.store.save(record)
            self._queue.append(job)
            self._reserved = max(self._reserved - 1, 0)
            self._cv.notify()

    def spool_dir(self, run_id: str) -> Path:
        path = self.spool_root / self.instance / run_id
        path.mkdir(parents=True, mode=0o700)
        return path

    # --- retrieval -------------------------------------------------------------------------
    def get(self, run_id: str) -> dict[str, Any] | None:
        self.start()
        self.purge()
        return self.store.load(run_id)

    def cancel(self, run_id: str) -> str:
        """Cancel a queued or running run; returns the resulting state or 'not_cancelable'."""
        with self._cv:
            for job in list(self._queue):
                if job.run_id == run_id:
                    self._queue.remove(job)
                    shutil.rmtree(job.spool, ignore_errors=True)
                    record = self.store.load(run_id)
                    if record:
                        self._finish(record, {"status": "canceled", "failure": {"kind": "canceled", "message": "Canceled before execution."}})
                    self._release_idle_admission()
                    return "canceled"
            event = self._cancels.get(run_id)
            if event:
                event.set()
                return "canceling"
        return "not_cancelable"

    def mutate(self, run_id: str, change: Callable[[dict[str, Any]], None]) -> None:
        with self._cv:
            record = self.store.load(run_id)
            if record:
                change(record)
                self.store.save(record)

    # --- execution -------------------------------------------------------------------------
    def _finish(self, record: dict[str, Any], outcome: dict[str, Any]) -> None:
        now = self.clock()
        record["status"] = outcome["status"]
        record["result"] = outcome
        record["timestamps"]["finished_at"] = now
        started = record["timestamps"].get("started_at")
        if started:
            record["timestamps"]["duration_seconds"] = round(now - started, 3)
        self.store.save(record)
        tracker = self._trackers.get(record["run_id"])
        if tracker:
            tracker.mark_terminal(outcome)

    def _work(self) -> None:
        while True:
            with self._cv:
                while not self._queue and not self._stop:
                    self._cv.wait(timeout=1.0)
                if self._stop:
                    return
                job = self._queue.popleft()
                cancel = self._cancels[job.run_id] = threading.Event()
            try:
                outcome = self._run_one(job, cancel)
            except BaseException as exc:  # a crashing run must never kill the worker
                outcome = {"status": "setup_error", "failure": {
                    "kind": "worker_crash", "message": f"Internal worker failure: {type(exc).__name__}"}}
            finally:
                shutil.rmtree(job.spool, ignore_errors=True)
                with self._cv:
                    self._cancels.pop(job.run_id, None)
                    record = self.store.load(job.run_id)
                    if outcome is not None and record and record["status"] not in TERMINAL:
                        if cancel.is_set():
                            outcome = {"status": "canceled", "failure": {"kind": "canceled", "message": "Canceled while running."}}
                        self._finish(record, outcome)
                    self._release_idle_admission()
                    self._cv.notify_all()

    def _run_one(self, job: QueuedJob, cancel: threading.Event) -> dict[str, Any] | None:
        record = self.store.load(job.run_id)
        if not record or record["status"] != "queued":
            return
        record["status"] = "running"
        record["timestamps"]["started_at"] = self.clock()
        self.store.save(record)
        tracker = self._trackers.get(job.run_id)
        if tracker:
            tracker.set_phase("running")
        payload = self.runner(job, cancel)
        if payload.get("canceled") or cancel.is_set():
            return {"status": "canceled", "failure": {"kind": "canceled", "message": "Canceled while running."}}
        outcome = classify_job(record, payload)
        outcome["artifacts"] = self._intake_artifacts(record, payload)
        return outcome

    def find_by_idempotency_key(self, owner: str, repo: str, key: str) -> dict[str, Any] | None:
        """Find a retained non-expired run matching (owner, repo, idempotency_key)."""
        self.start()
        self.purge()
        now = self.clock()
        matches = [
            rec for rec in self.store.records()
            if rec.get("owner") == owner
            and rec.get("repo", "").casefold() == repo.casefold()
            and rec.get("idempotency_key") == key
            and (rec.get("status") not in TERMINAL or rec.get("expires_at", 0) > now)
        ]
        if not matches:
            return None
        matches.sort(key=lambda r: (r["timestamps"]["created_at"], r["run_id"]), reverse=True)
        return matches[0]

    def get_progress_or_wait(self, run_id: str, owner: str, wait_seconds: float = 0.0, after_event_id: int = 0,
                             max_events: int = 50, wait_mode: str = "progress") -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        self.start()
        self.purge()
        record = self.store.load(run_id)
        if record is None or record.get("owner") != owner:
            return None, None

        wait_seconds = max(0.0, min(float(wait_seconds), 60.0))
        tracker = self._trackers.get(run_id)
        if tracker is None:
            return record, None

        if wait_seconds > 0.0 and not tracker.terminal:
            with tracker.cv:
                if tracker.waiters < tracker.max_waiters:
                    tracker.waiters += 1
                    deadline = time.monotonic() + wait_seconds
                    try:
                        while not tracker.terminal and time.monotonic() < deadline:
                            if wait_mode != "completion" and any(e["event_id"] > after_event_id for e in tracker.events):
                                break
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                break
                            tracker.cv.wait(timeout=min(rem, 2.0))
                    finally:
                        tracker.waiters -= 1

        prog = tracker.get_progress(after_event_id=after_event_id, max_events=max_events)
        record = self.store.load(run_id) or record
        return record, prog

    def drain(self, timeout: float = 300.0) -> bool:
        """Stop accepting new work, allow active runs to finish, return True if all finished."""
        with self._cv:
            self._draining = True
            return self._cv.wait_for(lambda: self._admission_fd is None, timeout=timeout)

    def queue_depth(self) -> dict[str, int]:
        with self._cv:
            return {"queued": len(self._queue), "running": len(self._cancels), "reserved": self._reserved,
                    "campaigns": self._campaigns, "max_queued": self.cfg.max_queued,
                    "draining": self._draining or (self.root / DRAIN_MARKER).exists()}

    # --- discovery -------------------------------------------------------------------------
    def probe_runner(self, *, max_age: float = 60.0, timeout: float = 45.0) -> dict[str, Any]:
        """Ask the runner what it can actually do. Cached briefly; never raises; executes no repository code.

        Returns {"state": ...}: ok, degraded (reachable but a check failed), unreachable, or probe_unsupported
        (an older runner that predates the probe frame). Only an `ok` state means the runner is operational.
        """
        now = self.clock()
        if self._probe_cache and now - self._probe_cache[0] < max_age:
            return self._probe_cache[1]
        result = run_bounded(self.cfg.runner_command, env=runner_environment(), timeout=timeout,
                             max_stdout=MAX_RUNNER_OUTPUT, stdin_chunks=_probe_frame(), hold_stdin=True)
        if result.timed_out or result.returncode != 0 or result.overflowed:
            report: dict[str, Any] = {"state": "unreachable", "detail": safe_text(result.stderr_tail.decode("utf-8", "replace"), 200)}
        else:
            try:
                payload = json.loads(result.stdout)
            except ValueError:
                payload = None
            facts = payload.get("probe") if isinstance(payload, dict) else None
            problem = payload.get("setup_error") if isinstance(payload, dict) else None
            if isinstance(facts, dict):
                report = {"state": "ok" if facts.get("operational") is True else "degraded", "facts": facts}
            elif isinstance(problem, dict):
                report = {"state": "probe_unsupported" if problem.get("stage") == "validation" else "degraded",
                          "detail": _str(problem.get("message"), 200)}
            else:
                report = {"state": "degraded", "detail": "The runner returned an unrecognized probe response."}
        self._probe_cache = (now, report)
        return report

    def _intake_artifacts(self, record: dict[str, Any], payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Store runner-reported artifacts after re-deriving everything about them; failures are reported, never raised."""
        report = payload.get("report") if isinstance(payload.get("report"), dict) else {}
        setup_detail = (payload.get("setup_error") or {}).get("detail") if isinstance(payload.get("setup_error"), dict) else {}
        items: list[Any] = []
        if isinstance(report.get("artifacts"), list):
            items.extend(report["artifacts"])
        if isinstance(setup_detail, dict) and isinstance(setup_detail.get("artifacts"), list):
            items.extend(setup_detail["artifacts"])
        if not items:
            return []
        stored: list[dict[str, Any]] = []
        if self.artifacts is None:
            return [{"error": "Artifact storage is not configured; the runner's artifacts were discarded.", "discarded": len(items)}]
        ref = record.get("revisions") or {}
        context = {"run_id": record["run_id"], "workspace_id": ref.get("workspace_id"), "workspace_version": ref.get("workspace_version"),
                   "source_revision": {k: v for k, v in (ref.get("source") or {}).items() if k in {"kind", "head_sha", "head_repo", "base_sha"}},
                   "tested_tree": (record.get("trees") or {}).get("effective_tree")}
        limits, total = self.artifacts.limits, 0
        import base64, binascii
        for item in items[:limits.max_per_run]:
            if not isinstance(item, dict) or not isinstance(item.get("b64"), str):
                continue
            name = _str(item.get("name"), 80)
            try:
                if len(item["b64"]) > (limits.max_artifact_bytes * 4) // 3 + 8:
                    raise ValidationError("artifact exceeds the per-artifact limit")
                data = base64.b64decode(item["b64"], validate=True)
                kind_clean = _str(item.get("kind"), 20)
                if kind_clean == "log":
                    data = safe_text(data.decode("utf-8", "replace"), limit=None).encode("utf-8")
                total += len(data)
                if total > limits.max_run_bytes:
                    raise ValidationError("run artifact budget exceeded")
                meta = self.artifacts.put(owner=record["owner"], repo=record["repo"], kind=kind_clean, name=name,
                                          data=data, context=context)
                stored.append(self.artifacts.public(meta))
            except (ValidationError, binascii.Error, ValueError) as exc:
                stored.append({"name": name, "error": safe_text(str(exc), 160)})
        if len(items) > limits.max_per_run:
            stored.append({"error": f"{len(items) - limits.max_per_run} further artifact(s) were not stored (limit {limits.max_per_run})."})
        return stored

    # --- retention -------------------------------------------------------------------------
    def purge(self, *, force: bool = False) -> int:
        """Delete terminal results past their expiry; cheap enough to run lazily every minute."""
        now = self.clock()
        if not force and now - self._last_purge < 60:
            return 0
        self._last_purge = now
        removed = 0
        for record in self.store.records():
            if record.get("status") in TERMINAL and record.get("expires_at", 0) <= now:
                self.store.delete(record["run_id"])
                removed += 1
        for stale in self.store.directory.glob("*.tmp-*"):
            if now - stale.stat().st_mtime > 3600:
                stale.unlink(missing_ok=True)
        active_ids = {r.get("run_id") for r in self.store.records()}
        for rid in list(self._trackers.keys()):
            if rid not in active_ids:
                self._trackers.pop(rid, None)
        return removed
