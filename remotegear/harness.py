"""In-sandbox entry point: unpack the source artifact, run the fixed invocation, report.

Standard library only; copied beside the job inputs. The container has no network and no
credentials. Everything this module reports is evidence from inside the sandbox, which
the code under test can influence, and is validated by the host before use.
"""
import base64
import collections
import contextlib
import glob
import json
import os
import platform
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

MARK = "REMOTEGEAR_HARNESS_RESULT:"
PROGRESS_PREFIX = "REMOTEGEAR_PROGRESS:"
WORK, ENV_SITE, INPUT = "/work", "/opt/env/site", "/in"
EVENTS = "/tmp/gp/events.jsonl"
MAX_EVENT_BYTES = 8 * 1024 * 1024
MAX_TESTS = 200
MAX_TEXT = 200
LOG_HEAD, LOG_TAIL = 4096, 8192

_REMOTEGEAR_REPORTER_JS = """class RemoteGearReporter {
  onBegin(config, suite) {
    try {
      const total = suite.allTests().length;
      process.stderr.write('\\nREMOTEGEAR_PROGRESS:' + JSON.stringify({
        type: 'collection',
        phase: 'executing_tests',
        total: total
      }) + '\\n');
    } catch (e) {}
  }
  onTestBegin(test) {
    try {
      const fullTitle = typeof test.titlePath === 'function' ? test.titlePath().join(' > ') : (test.title || '');
      process.stderr.write('\\nREMOTEGEAR_PROGRESS:' + JSON.stringify({
        type: 'test_start',
        phase: 'executing_tests',
        id: fullTitle,
        title: test.title || fullTitle,
        file: (test.location && test.location.file) || ''
      }) + '\\n');
    } catch (e) {}
  }
  onTestEnd(test, result) {
    try {
      const fullTitle = typeof test.titlePath === 'function' ? test.titlePath().join(' > ') : (test.title || '');
      process.stderr.write('\\nREMOTEGEAR_PROGRESS:' + JSON.stringify({
        type: 'test_end',
        phase: 'executing_tests',
        id: fullTitle,
        title: test.title || fullTitle,
        outcome: result.status,
        duration_ms: Math.round(result.duration || 0),
        retry: result.retry || 0
      }) + '\\n');
    } catch (e) {}
  }
  onEnd(result) {
    try {
      process.stderr.write('\\nREMOTEGEAR_PROGRESS:' + JSON.stringify({
        type: 'phase',
        phase: 'finalizing',
        status: result.status
      }) + '\\n');
    } catch (e) {}
  }
}
module.exports = RemoteGearReporter;
"""


def _emit_progress(**event):
    try:
        event.setdefault("ts", round(time.time(), 3))
        sys.stderr.write(PROGRESS_PREFIX + json.dumps(event) + "\n")
        sys.stderr.flush()
    except Exception:
        pass



def _extract(limit_files, limit_bytes):
    count = total = 0
    skipped = []

    def keep_safe(member, dest):
        try:
            return tarfile.data_filter(member, dest)
        except tarfile.FilterError:
            if member.issym() or member.islnk():
                skipped.append(member.name)
                return None
            raise

    with tarfile.open(os.path.join(INPUT, "source.tar")) as archive:
        members = []
        for member in archive:
            count += 1
            total += max(member.size, 0)
            if count > limit_files or total > limit_bytes:
                raise RuntimeError("source artifact exceeds the extraction limits")
            members.append(member)
        archive.extractall(WORK, members=members, filter=keep_safe)
    return count, total, skipped


def _read_events():
    events, malformed, size = [], 0, 0
    try:
        with open(EVENTS, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                size += len(line)
                if size > MAX_EVENT_BYTES:
                    malformed += 1
                    break
                try:
                    item = json.loads(line)
                except ValueError:
                    malformed += 1
                    continue
                if isinstance(item, dict) and _valid_pytest_event(item):
                    events.append(item)
                else:
                    malformed += 1
    except OSError:
        pass
    return events, malformed


def _valid_pytest_event(event):
    kind = event.get("e")
    if kind == "collected":
        ids = event.get("ids")
        count = event.get("n")
        return (type(count) is int and isinstance(ids, list) and 0 <= len(ids) <= count
                and all(isinstance(nodeid, str) and nodeid for nodeid in ids))
    if kind == "finish":
        return type(event.get("exit")) is int
    if kind == "collect_error":
        return isinstance(event.get("id"), str)
    return (kind == "report" and isinstance(event.get("id"), str)
            and event.get("w") in ("setup", "call", "teardown")
            and event.get("o") in ("passed", "failed", "skipped"))


def _num(value, high=1e12):
    try:
        n = float(value)
        return min(max(n, 0.0), high) if n == n else 0.0
    except (TypeError, ValueError):
        return 0.0


def _matches(selector, nodeid):
    if "::" not in selector and not selector.endswith(".py"):
        return nodeid.startswith(selector.rstrip("/") + "/")
    return nodeid == selector or nodeid.startswith((selector + "::", selector + "["))


def _coverage(selectors, collected, tests):
    ids = (collected or {}).get("ids", [])
    ran = {t["id"] for t in tests if t["outcome"] in {"passed", "failed", "error", "xfailed", "xpassed"}}
    return [{"selector": sel, "collected": sum(_matches(sel, i) for i in ids),
             "executed": sum(_matches(sel, i) for i in ran)} for sel in selectors]


def _summarize(events):
    collected, collect_errors, finish = None, [], None
    phases = collections.OrderedDict()
    for event in events:
        kind = event.get("e")
        if kind == "collected" and collected is None and isinstance(event.get("n"), int):
            ids = event.get("ids") if isinstance(event.get("ids"), list) else []
            collected = {"count": event["n"], "ids": [i[:MAX_TEXT] for i in ids if isinstance(i, str)]}
        elif kind == "collect_error":
            collect_errors.append({"id": str(event.get("id", ""))[:MAX_TEXT], "message": str(event.get("msg", ""))[:MAX_TEXT]})
        elif kind == "finish" and isinstance(event.get("exit"), int):
            finish = event["exit"]
        elif kind == "report" and isinstance(event.get("id"), str):
            phases.setdefault(event["id"], []).append(event)
    tests = []
    for nodeid, reports in phases.items():
        outcome, message, duration = None, "", 0.0
        for rep in reports:
            duration += _num(rep.get("d"))
            state, when, xfail = rep.get("o"), rep.get("w"), bool(rep.get("xfail"))
            if state == "failed":
                outcome = "failed" if when == "call" and outcome != "error" else "error"
                message = message or str(rep.get("msg", ""))
            elif state == "skipped" and outcome is None:
                outcome = "xfailed" if xfail else "skipped"
                message = str(rep.get("msg", ""))
            elif state == "passed" and when == "call" and outcome is None:
                outcome = "xpassed" if xfail else "passed"
        expected = ["setup", "call", "teardown"] if reports[0].get("o") == "passed" else ["setup", "teardown"]
        if [rep.get("w") for rep in reports] != expected:
            outcome = "incomplete"
        tests.append({"id": nodeid[:MAX_TEXT], "outcome": outcome or "incomplete", "duration": round(duration, 4),
                      "message": message[:MAX_TEXT]})
    return collected, collect_errors, finish, tests


def _counts(tests, collected):
    counts = collections.Counter(item["outcome"] for item in tests)
    reported = len(tests)
    return {"collected": collected["count"] if collected else 0, "reported": reported,
            "passed": counts["passed"], "failed": counts["failed"], "errors": counts["error"],
            "skipped": counts["skipped"], "xfailed": counts["xfailed"], "xpassed": counts["xpassed"],
            "incomplete": counts["incomplete"],
            "executed": counts["passed"] + counts["failed"] + counts["error"] + counts["xfailed"] + counts["xpassed"],
            "not_run": max((collected["count"] if collected else 0) - reported + counts["incomplete"], 0)}


RETAIN_HEAD, RETAIN_TAIL = 96 * 1024, 160 * 1024   # bounded copy of the whole log, returned as an artifact when the snippets are not enough
_LOGS = []


class _Log:
    """Constant-memory log capture: snippets (first and last bytes plus a total) and a larger bounded retained copy."""

    def __init__(self):
        self.head, self.tail, self.total = b"", collections.deque(), 0
        self._tail_len = 0
        self.keep_head, self.keep_tail, self._keep_tail_len = bytearray(), collections.deque(), 0
        _LOGS.append(self)

    def feed(self, chunk):
        self.total += len(chunk)
        rest = chunk
        if len(self.keep_head) < RETAIN_HEAD:
            take = RETAIN_HEAD - len(self.keep_head)
            self.keep_head += rest[:take]
            rest = rest[take:]
        if rest:
            self.keep_tail.append(rest)
            self._keep_tail_len += len(rest)
            while self._keep_tail_len - len(self.keep_tail[0]) >= RETAIN_TAIL:
                self._keep_tail_len -= len(self.keep_tail.popleft())
        if len(self.head) < LOG_HEAD:
            take = LOG_HEAD - len(self.head)
            self.head += chunk[:take]
            chunk = chunk[take:]
        if chunk:
            self.tail.append(chunk)
            self._tail_len += len(chunk)
            while self._tail_len - len(self.tail[0]) >= LOG_TAIL:
                self._tail_len -= len(self.tail.popleft())

    def render(self):
        tail = b"".join(self.tail)[-LOG_TAIL:]
        truncated = self.total > len(self.head) + len(tail)
        return {"head": self.head.decode("utf-8", "replace"), "tail": tail.decode("utf-8", "replace"),
                "total_bytes": self.total, "truncated": truncated}

    def retained(self):
        """(bytes, complete): the retained copy, and whether it is the entire log."""
        tail = b"".join(self.keep_tail)[-RETAIN_TAIL:]
        complete = self.total <= len(self.keep_head) + len(tail)
        if complete:
            return bytes(self.keep_head) + tail, True
        return bytes(self.keep_head) + b"\n[... %d bytes omitted by the runner ...]\n" % (self.total - len(self.keep_head) - len(tail)) + tail, False


class _ProgressTap:
    """Child output filter: forwards progress lines a child writes into its merged output as live events and
    passes everything else to the log. Without it those lines only ever reached the final log."""

    PREFIXES = (b"REMOTEGEAR_PROGRESS:", b"ODYTOR_PROGRESS:")

    def __init__(self, log):
        self.log, self.buf = log, bytearray()

    def feed(self, chunk):
        self.buf += chunk
        while True:
            end = self.buf.find(b"\n")
            if end < 0:
                break
            line = bytes(self.buf[:end + 1])
            del self.buf[:end + 1]
            self._line(line)
        if len(self.buf) > 65536:  # an overlong unterminated line is plain output
            self.log.feed(bytes(self.buf))
            self.buf.clear()

    def _line(self, line):
        matched = next((p for p in self.PREFIXES if line.startswith(p)), None)
        if matched is None:
            self.log.feed(line)
            return
        if len(line) > 16384:
            return
        try:
            event = json.loads(line[len(matched):])
            if isinstance(event, dict):
                _emit_progress(**{k: v for k, v in event.items() if isinstance(k, str)})
        except (ValueError, TypeError):
            self.log.feed(line)

    def close(self):
        if self.buf:
            self.log.feed(bytes(self.buf))
            self.buf.clear()


def _attach_log_artifact(report, *, name="run.log", always=False):
    """When the report's log snippets are not the whole log (or always on setup failure), keep a bounded copy as an artifact."""
    if always:
        candidates = [lg for lg in _LOGS if lg.total > 0]
    else:
        candidates = [lg for lg in _LOGS if lg.total > len(lg.head) + len(b"".join(lg.tail)[-LOG_TAIL:])]
    if not candidates or isinstance(report.get("artifacts"), list) and any(a.get("name") == name for a in report["artifacts"]):
        return
    log = max(candidates, key=lambda lg: lg.total)
    data, complete = log.retained()
    report.setdefault("artifacts", []).append({"name": name, "kind": "log", "b64": base64.b64encode(data).decode("ascii")})
    if isinstance(report.get("log"), dict):
        report["log"]["retained_bytes"] = len(data)
        report["log"]["retained_complete"] = complete


def _prepend_env_site_paths(env):
    path_parts = []
    site_bin = os.path.join(ENV_SITE, "bin")
    if os.path.isdir(site_bin):
        path_parts.append(site_bin)
    if env.get("PATH"):
        path_parts.append(env["PATH"])
    env["PATH"] = ":".join(path_parts) if path_parts else "/usr/local/bin:/usr/bin:/bin"


def _resolve_python_executable(spec):
    exe = spec.get("python_executable")
    if isinstance(exe, str) and exe and os.path.isfile(exe):
        return exe
    return sys.executable


def _apply_python_executable(argv, py_exe):
    if not argv or py_exe == sys.executable:
        return list(argv)
    out = list(argv)
    if out[0] in {"python", "python3"}:
        out[0] = py_exe
    return out


def _extract_terminal_error(text, max_chars=1200):
    """Extract the actionable terminal error lines from installer or runner output, keeping the end."""
    if not text:
        return ""
    lines = text.splitlines()
    error_indices = [
        i for i, ln in enumerate(lines)
        if any(tok in ln for tok in (
            "ERROR:", "error:", "npm error", "ERR_PNPM", "Traceback (most recent call last):",
            "ModuleNotFoundError:", "ImportError:", "SyntaxError:", "No matching distribution",
            "Could not find a version", "ResolutionImpossible", "fatal:",
        ))
    ]
    if error_indices:
        start = max(0, error_indices[-1] - 3)
        snippet = "\n".join(lines[start:]).strip()
        if len(snippet) <= max_chars:
            return snippet
        return "...\n" + snippet[-(max_chars - 4):]
    tail = "\n".join(lines[-20:]).strip()
    if len(tail) <= max_chars:
        return tail
    return "...\n" + tail[-(max_chars - 4):]


def _run_tests(spec):
    report = {"harness": 1, "kind": "test", "extract": {"ok": False}}
    os.makedirs(os.path.dirname(EVENTS), exist_ok=True)
    os.makedirs("/tmp/home", exist_ok=True)
    try:
        files, size, skipped = _extract(spec["limits"]["files"], spec["limits"]["bytes"])
        report["extract"] = {"ok": True, "members": files, "bytes": size, "skipped_unsafe_links": skipped[:20],
                             "skipped_unsafe_link_count": len(skipped)}
    except Exception as exc:
        report["error"] = {"stage": "extract", "message": f"{type(exc).__name__}: {exc}"[:400]}
        return report
    py_exe = _resolve_python_executable(spec)
    src_dir = os.path.join(WORK, "src")
    py_path_parts = [ENV_SITE, INPUT]
    if os.path.isdir(src_dir):
        py_path_parts.append(src_dir)
    py_path_parts.append(WORK)
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": "/tmp/home", "TMPDIR": "/tmp",
           "LANG": "C.UTF-8", "PYTHONPATH": ":".join(py_path_parts), "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONUNBUFFERED": "1", "REMOTEGEAR_EVENTS": EVENTS, "REMOTEGEAR_STREAM_EVENTS": "1",
           "ODYTOR_EVENTS": EVENTS, "ODYTOR_STREAM_EVENTS": "1"}
    _prepend_env_site_paths(env)
    if isinstance(spec.get("env"), dict):
        for k, v in spec["env"].items():
            if isinstance(k, str) and isinstance(v, str):
                if k == "PYTHONPATH":
                    env["PYTHONPATH"] = f"{v}:{env['PYTHONPATH']}"
                else:
                    env[k] = v
    log, started = _Log(), time.monotonic()
    argv = _apply_python_executable(spec["argv"], py_exe)
    report["argv"] = argv
    _emit_progress(type="phase", phase="collecting", message="Collecting pytest tests")
    try:
        proc = subprocess.Popen(argv, cwd=WORK, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        report["error"] = {"stage": "spawn", "message": str(exc)[:400]}
        return report

    tap = _ProgressTap(log)

    def pump():
        for chunk in iter(lambda: proc.stdout.read1(8192), b""):
            tap.feed(chunk)
        tap.close()

    stop_heartbeat = threading.Event()

    def heartbeat():
        while not stop_heartbeat.wait(4.0):
            _emit_progress(type="heartbeat", elapsed_seconds=round(time.monotonic() - started, 1))

    hb = threading.Thread(target=heartbeat, daemon=True)
    hb.start()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=spec["timeout"])
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    proc.wait()
    stop_heartbeat.set()
    hb.join(timeout=1)
    reader.join(timeout=5)
    _emit_progress(type="phase", phase="finalizing", message="Finalizing pytest report")
    events, malformed = _read_events()
    collected, collect_errors, finish, tests = _summarize(events)
    if ([event["e"] for event in events].count("collected") > 1
            or [event["e"] for event in events].count("finish") > 1
            or finish is not None and events[-1]["e"] != "finish"):
        malformed += 1
    if collected and collected["count"] == len(collected["ids"]):
        known_ids = set(collected["ids"])
        if len(known_ids) != collected["count"] or any(test["id"] not in known_ids for test in tests):
            malformed += 1
    counts = _counts(tests, collected)
    order = {"failed": 0, "error": 1, "incomplete": 2, "xpassed": 3, "skipped": 4, "xfailed": 5, "passed": 6}
    ranked = sorted(tests, key=lambda item: order.get(item["outcome"], 9))
    report.update({
        "pytest_exit": proc.returncode, "timed_out": timed_out, "finished_event": finish,
        "duration_seconds": round(time.monotonic() - started, 3), "counts": counts,
        "selector_coverage": _coverage(spec["selectors"], collected, tests),
        "overlay_coverage": _coverage(spec.get("overlay_paths", []), collected, tests),
        "ids_truncated": bool(collected and collected["count"] > len(collected["ids"])),
        "collect_errors": collect_errors[:20],
        "tests": ranked[:MAX_TESTS], "tests_total": len(tests), "tests_truncated": len(tests) > MAX_TESTS,
        "malformed_events": malformed, "log": log.render(),
    })
    return report


TAP_FILE = "/tmp/gp/node.tap"
MAX_TAP_BYTES = 8 * 1024 * 1024
_TAP_RESULT = re.compile(r"^(\s*)(not ok|ok) \d+ - (.*?)(?: # (SKIP|TODO)\b.*)?$")
_TAP_SUMMARY = re.compile(r"^# (tests|suites|pass|fail|cancelled|skipped|todo) (\d+)\s*$")


def _parse_tap(path, root=WORK):
    """Counts from the runner's own summary plus per-test names; `summary_found` is false unless every count arrived.

    Node reports a test *file* that loads and exits cleanly as one passing test named after the file, so a file with
    no tests in it would otherwise count as a pass. Top-level entries named after a file that exists in the tested
    tree are file-level: a passing one is excluded from the counts and listed as vacuous; a failing one (the file
    crashed or did not parse) stays a failure.
    """
    counts, tests, errors, malformed, last_failed = {}, [], {}, 0, None
    vacuous = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(MAX_TAP_BYTES + 1)
    except OSError:
        return {"summary_found": False, "counts": {}, "tests": [], "tests_total": 0, "malformed_lines": 0, "truncated": False,
                "vacuous_files": []}
    truncated = len(text) > MAX_TAP_BYTES
    for line in text.splitlines():
        summary = _TAP_SUMMARY.match(line)
        if summary:
            counts[summary.group(1)] = int(summary.group(2))
            continue
        result = _TAP_RESULT.match(line)
        if result:
            name = result.group(3)
            top_level = not result.group(1)
            state = "failed" if result.group(2) == "not ok" else "passed"
            if result.group(4) == "SKIP":
                state = "skipped"
            elif result.group(4) == "TODO":
                state = "todo"
            if top_level and state == "passed" and not name.startswith(("/", "..")) and os.path.isfile(os.path.join(root, name)):
                vacuous.append(name[:MAX_TEXT])
                last_failed = None
                continue
            tests.append({"id": name[:MAX_TEXT], "outcome": state, "duration": 0.0, "message": ""})
            last_failed = tests[-1] if state == "failed" else None
        elif last_failed is not None and line.strip().startswith("error:") and not last_failed["message"]:
            last_failed["message"] = line.strip()[len("error:"):].strip().strip("'\"")[:MAX_TEXT]
        elif line.startswith("not ok") or line.startswith("ok "):
            malformed += 1
    needed = {"tests", "pass", "fail", "cancelled", "skipped", "todo"}
    if needed <= set(counts):
        # the summary counted each vacuous file as one passing test; take them back out
        counts["tests"] = max(counts["tests"] - len(vacuous), 0)
        counts["pass"] = max(counts["pass"] - len(vacuous), 0)
    return {"summary_found": needed <= set(counts), "counts": counts, "tests": tests[:MAX_TESTS], "tests_total": len(tests),
            "malformed_lines": malformed, "truncated": truncated, "vacuous_files": vacuous[:20]}


def _run_node(spec):
    report = {"harness": 1, "kind": "node_test", "extract": {"ok": False}}
    os.makedirs(os.path.dirname(TAP_FILE), exist_ok=True)
    os.makedirs("/tmp/home", exist_ok=True)
    try:
        files, size, skipped = _extract(spec["limits"]["files"], spec["limits"]["bytes"])
        report["extract"] = {"ok": True, "members": files, "bytes": size, "skipped_unsafe_links": skipped[:20],
                             "skipped_unsafe_link_count": len(skipped)}
    except Exception as exc:
        report["error"] = {"stage": "extract", "message": f"{type(exc).__name__}: {exc}"[:400]}
        return report
    report["selector_exists"] = []
    for selector in spec["selectors"]:
        target = os.path.join(WORK, selector.rstrip("/"))
        report["selector_exists"].append({"selector": selector, "exists": os.path.exists(target),
                                          "is_dir": os.path.isdir(target)})
    rel_cwd = spec.get("cwd") or "."
    run_cwd = os.path.realpath(os.path.join(WORK, rel_cwd))
    work_real = os.path.realpath(WORK)
    if run_cwd != work_real and not run_cwd.startswith(work_real + os.sep):
        report["error"] = {"stage": "validation", "message": "Working directory escapes workspace root."}
        return report
    if not os.path.isdir(run_cwd):
        report["error"] = {"stage": "startup", "message": f"Working directory does not exist in tree: {rel_cwd}"}
        return report
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": "/tmp/home", "TMPDIR": "/tmp",
           "LANG": "C.UTF-8", "NODE_ENV": "test", "CI": "1", "NO_COLOR": "1"}
    env_nm = _link_node_modules(WORK, run_cwd, spec.get("node_deps_subdir"))
    if env_nm:
        env["NODE_PATH"] = env_nm
        env["PATH"] = f"{env_nm}/.bin:" + env["PATH"]
    log, started = _Log(), time.monotonic()
    report["argv"] = spec["argv"]
    _emit_progress(type="phase", phase="executing_tests", message="Executing node tests")
    try:
        proc = subprocess.Popen(spec["argv"], cwd=run_cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        report["error"] = {"stage": "spawn", "message": str(exc)[:400]}
        return report

    def pump():
        written = 0
        tap_buf = bytearray()
        with open(TAP_FILE, "wb") as sink:
            for chunk in iter(lambda: proc.stdout.read(8192), b""):
                log.feed(chunk)
                if written < MAX_TAP_BYTES + 1:
                    sink.write(chunk)
                    written += len(chunk)
                tap_buf.extend(chunk)
                while b"\n" in tap_buf:
                    line_bytes, _, rest = tap_buf.partition(b"\n")
                    tap_buf[:] = rest
                    line_str = line_bytes.decode("utf-8", "replace")
                    m = _TAP_RESULT.match(line_str)
                    if m:
                        t_name = m.group(3)
                        t_state = "failed" if m.group(2) == "not ok" else "passed"
                        if m.group(4) == "SKIP":
                            t_state = "skipped"
                        _emit_progress(type="test_end", phase="executing_tests", id=t_name[:MAX_TEXT],
                                       title=t_name[:MAX_TEXT], outcome=t_state, duration_ms=0, retry=0)

    stop_heartbeat = threading.Event()

    def heartbeat():
        while not stop_heartbeat.wait(4.0):
            _emit_progress(type="heartbeat", elapsed_seconds=round(time.monotonic() - started, 1))

    hb = threading.Thread(target=heartbeat, daemon=True)
    hb.start()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=spec["timeout"])
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    proc.wait()
    stop_heartbeat.set()
    hb.join(timeout=1)
    reader.join(timeout=5)
    _emit_progress(type="phase", phase="finalizing", message="Finalizing node report")
    tap = _parse_tap(TAP_FILE)
    order = {"failed": 0, "skipped": 1, "todo": 2, "passed": 3}
    report.update({"exit": proc.returncode, "timed_out": timed_out, "duration_seconds": round(time.monotonic() - started, 3),
                   "tap": {"summary_found": tap["summary_found"], "counts": tap["counts"], "malformed_lines": tap["malformed_lines"],
                           "truncated": tap["truncated"], "vacuous_files": tap["vacuous_files"]},
                   "tests": sorted(tap["tests"], key=lambda t: order.get(t["outcome"], 9)), "tests_total": tap["tests_total"],
                   "log": log.render()})
    return report


@contextlib.contextmanager
def _egress_proxy_relay(sock_path="/proxy/egress.sock"):
    """Bridge local 127.0.0.1 HTTP CONNECT proxy calls to the host-side Unix socket allowlist proxy."""
    if not os.path.exists(sock_path):
        yield None
        return
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(64)
    srv.settimeout(0.5)
    port = srv.getsockname()[1]
    stop = threading.Event()
    workers = []
    lock = threading.Lock()

    def _pipe(tcp_sock):
        unix_sock = None
        try:
            unix_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            unix_sock.settimeout(15)
            unix_sock.connect(sock_path)
            unix_sock.settimeout(None)
            tcp_sock.settimeout(None)
            sockets = [tcp_sock, unix_sock]
            while not stop.is_set():
                r, _, x = select.select(sockets, [], sockets, 0.5)
                if x:
                    break
                for src in r:
                    dst = unix_sock if src is tcp_sock else tcp_sock
                    data = src.recv(65536)
                    if not data:
                        return
                    dst.sendall(data)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                tcp_sock.close()
            if unix_sock is not None:
                with contextlib.suppress(OSError):
                    unix_sock.close()

    def _accept():
        while not stop.is_set():
            try:
                client, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=_pipe, args=(client,), daemon=True)
            with lock:
                workers[:] = [w for w in workers if w.is_alive()]
                workers.append(t)
            t.start()

    accept_t = threading.Thread(target=_accept, daemon=True)
    accept_t.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        stop.set()
        with contextlib.suppress(OSError):
            srv.close()
        accept_t.join(timeout=2)
        with lock:
            cur = list(workers)
        for t in cur:
            t.join(timeout=2)


def _prep(spec):
    py_exe = _resolve_python_executable(spec)
    py_ver = platform.python_version()
    if py_exe != sys.executable:
        with contextlib.suppress(Exception):
            vp = subprocess.run([py_exe, "-c", "import platform;print(platform.python_version())"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
            if vp.returncode == 0 and vp.stdout.decode().strip():
                py_ver = vp.stdout.decode().strip()
    only_binary = bool(spec.get("only_binary", True))
    allowed_sdist = [
        re.sub(r"[-_.]+", "-", str(p)).lower()
        for p in (spec.get("allowed_sdist_packages") or ())
        if isinstance(p, str) and p.strip()
    ]
    req_mgr = spec.get("manager", "auto")
    uv_bin = shutil.which("uv")
    use_uv = (req_mgr == "uv" and bool(uv_bin)) or (req_mgr == "auto" and bool(uv_bin) and spec.get("prefer_uv", True))
    manager = "uv" if use_uv else "pip"
    req_path = os.path.join(INPUT, "requirements.txt")
    if use_uv:
        if only_binary:
            bin_flags = ["--only-binary", ":all:"]
        elif allowed_sdist:
            bin_flags = ["--only-binary", ":all:", *(arg for pkg in allowed_sdist for arg in ("--no-binary", pkg))]
        else:
            bin_flags = []
    else:
        if only_binary:
            bin_flags = ["--only-binary=:all:"]
        elif allowed_sdist:
            bin_flags = ["--only-binary=:all:", f"--no-binary={','.join(allowed_sdist)}"]
        else:
            bin_flags = ["--prefer-binary"]
    report = {
        "harness": 1, "kind": "prep", "phase": "preparing_python_dependencies",
        "python": py_ver, "interpreter_path": py_exe, "machine": platform.machine(),
        "manager": manager, "only_binary": only_binary, "allowed_sdist_packages": allowed_sdist,
    }
    os.makedirs("/tmp/home", exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k.startswith("PIP_") or k in {"PATH", "LANG"}}
    env.update(HOME="/tmp/home", TMPDIR="/tmp", PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_CACHE_DIR="1")
    if use_uv and env.get("PIP_INDEX_URL"):
        env["UV_DEFAULT_INDEX"] = env["PIP_INDEX_URL"]
    log = _Log()
    code = 1
    deadline = time.monotonic() + spec["timeout"]

    def run(argv, process_env):
        report["command"] = argv
        result = subprocess.run(
            argv, env=process_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=max(0.01, deadline - time.monotonic()),
        )
        log.feed(result.stdout or b"")
        return result.returncode

    try:
        with contextlib.ExitStack() as stack:
            proxy_url = stack.enter_context(_egress_proxy_relay())
            if proxy_url:
                env.update(HTTP_PROXY=proxy_url, HTTPS_PROXY=proxy_url, http_proxy=proxy_url, https_proxy=proxy_url, NO_PROXY="", no_proxy="")
            install_py = py_exe
            build_flags = []
            if not only_binary:
                report["phase"] = "preparing_sdist_build_environment"
                build_reqs = os.path.join(INPUT, "sdist-build-requirements.txt")
                if not os.path.isfile(build_reqs):
                    raise OSError("Approved source distribution build requirements are missing.")
                venv = stack.enter_context(tempfile.TemporaryDirectory(prefix="rg-sdist-"))
                install_py = os.path.join(venv, "bin", "python")
                code = run([py_exe, "-I", "-m", "venv", "--without-pip", venv], env)
                build_flags = ["--no-build-isolation", "--require-hashes"]
                if not use_uv:
                    build_flags.append("--check-build-dependencies")

            if use_uv:
                installer = [uv_bin, "--no-config", "pip", "install", "--python", install_py, "--no-cache"]
            else:
                installer = [py_exe, "-I", "-m", "pip"]
                if not only_binary:
                    installer.extend(["--python", install_py])
                installer.append("install")
            if not only_binary and code == 0:
                code = run([*installer, "--only-binary=:all:", "--no-deps", "--require-hashes", "-r", build_reqs], env)
            if only_binary or code == 0:
                report["phase"] = "preparing_python_dependencies"
                install_env = env
                if not only_binary:
                    install_env = {**env, "VIRTUAL_ENV": venv, "PATH": f"{venv}/bin:{env.get('PATH', os.defpath)}"}
                    # The invoking pip is outside the unseeded venv. With uv, also disable index
                    # access for pip subprocesses launched by legacy backends.
                    if use_uv:
                        install_env["PIP_NO_INDEX"] = "1"
                code = run([*installer, *bin_flags, *build_flags, "--target", ENV_SITE, "-r", req_path], install_env)
        if code == 0 and spec.get("require_pytest", True):
            report["phase"] = "verifying_python_environment"
            check = subprocess.run([py_exe, "-m", "pytest", "--version"],
                                   env={**env, "PYTHONPATH": ENV_SITE}, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
            chk_bytes = check.stdout or b""
            log.feed(chk_bytes)
            code = check.returncode
            if code != 0:
                report["command"] = [py_exe, "-m", "pytest", "--version"]
        if code == 0:
            subprocess.run(["chmod", "-R", "a+rX", ENV_SITE], check=False, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        report["exit"] = code
    except OSError as exc:
        err_b = f"{type(exc).__name__}: {exc}\n".encode("utf-8", "replace")
        log.feed(err_b)
        report["exit"] = 127
    except subprocess.TimeoutExpired as exc:
        out_bytes = exc.stdout or b""
        log.feed(out_bytes)
        report["exit"], report["timed_out"] = None, True
    rendered = log.render()
    report["log"] = rendered
    report["output_tail"] = rendered["tail"][-4096:] if rendered["tail"] else rendered["head"][-4096:]
    if report.get("exit") != 0 or report.get("timed_out"):
        full_tail = (rendered["head"] + "\n" + rendered["tail"]).strip() if rendered["truncated"] else (rendered["head"] + rendered["tail"])
        report["error_summary"] = _extract_terminal_error(full_tail)
        _attach_log_artifact(report, name="prep.log", always=True)
    return report


_DIAG_LINE = re.compile(
    r"^(?P<file>[A-Za-z0-9_./+-]+):(?P<line>\d+)(?::(?P<col>\d+))?:\s*(?:(?P<severity>error|warning|fatal error|note|info):\s*)?(?:(?P<code>[A-Za-z0-9_\[\]-]+)\s+)?(?P<message>.+)$"
)


def _parse_diagnostics(text, max_items=50):
    items = []
    for line in text.splitlines():
        line_str = line.strip()
        m = _DIAG_LINE.match(line_str)
        if m:
            d = m.groupdict()
            items.append({
                "file": d["file"],
                "line": int(d["line"]),
                "col": int(d["col"]) if d["col"] else None,
                "severity": d["severity"] or "error",
                "code": d["code"] or "",
                "message": d["message"].strip()[:200],
            })
            if len(items) >= max_items:
                break
    return items


def _prep_node(spec):
    mgr = spec.get("manager", "npm")
    allow_scripts = bool(spec.get("allow_lifecycle_scripts", False))
    if mgr == "pnpm":
        argv = ["pnpm", "install", "--frozen-lockfile", "--store-dir=/tmp/pnpm-store", "--node-linker=hoisted"]
        if not allow_scripts:
            argv.append("--ignore-scripts")
    else:
        argv = ["npm", "ci", "--no-audit", "--no-fund"]
        if not allow_scripts:
            argv.append("--ignore-scripts")
    report = {
        "harness": 1, "kind": "prep_node", "phase": "preparing_node_dependencies",
        "manager": mgr, "machine": platform.machine(), "command": argv,
    }
    os.makedirs("/tmp/home", exist_ok=True)
    work = "/tmp/node-prep"
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, exist_ok=True)
    lock_name = spec.get("lockfile_name") or ("pnpm-lock.yaml" if mgr == "pnpm" else "package-lock.json")
    shutil.copyfile(os.path.join(INPUT, "package.json"), os.path.join(work, "package.json"))
    shutil.copyfile(os.path.join(INPUT, lock_name), os.path.join(work, lock_name))
    user_rc = "/tmp/npm-empty-user.rc"
    global_rc = "/tmp/npm-empty-global.rc"
    for rc_path in (user_rc, global_rc):
        with open(rc_path, "w", encoding="utf-8"):
            pass
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "LANG"}}
    env.update(
        HOME="/tmp/home", TMPDIR="/tmp", CI="1", npm_config_cache="/tmp/npm-cache",
        npm_config_userconfig=user_rc, npm_config_globalconfig=global_rc,
        npm_config_update_notifier="false", npm_config_fund="false", npm_config_audit="false",
    )
    if spec.get("registry_url"):
        env["npm_config_registry"] = spec["registry_url"]
    log = _Log()
    try:
        with _egress_proxy_relay() as proxy_url:
            if proxy_url:
                env.update(
                    HTTP_PROXY=proxy_url, HTTPS_PROXY=proxy_url, http_proxy=proxy_url, https_proxy=proxy_url,
                    NO_PROXY="", no_proxy="", npm_config_proxy=proxy_url, npm_config_https_proxy=proxy_url,
                    npm_config_noproxy="",
                )
            result = subprocess.run(argv, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=spec["timeout"])
        out_bytes, code = result.stdout or b"", result.returncode
        log.feed(out_bytes)
        src_nm = os.path.join(work, "node_modules")
        dst_nm = "/opt/env/node_modules"
        if code == 0 and os.path.isdir(src_nm):
            if os.path.exists(dst_nm):
                shutil.rmtree(dst_nm, ignore_errors=True)
            shutil.copytree(src_nm, dst_nm, symlinks=True)
            # Ensure unprivileged UID 65534 can read/traverse/execute prepared packages and .bin shims
            subprocess.run(["chmod", "-R", "a+rX", dst_nm], check=False, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif code == 0:
            os.makedirs(dst_nm, exist_ok=True)
            os.chmod(dst_nm, 0o755)
        node_ver = subprocess.run(["node", "--version"], env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
        report["node"] = node_ver.stdout.decode("utf-8", "replace").strip() if node_ver.returncode == 0 else "unknown"
        report["exit"] = code
    except OSError as exc:
        report["exit"] = 127
        log.feed(str(exc).encode("utf-8", "replace"))
    except subprocess.TimeoutExpired as exc:
        log.feed(exc.stdout or b"")
        report["exit"], report["timed_out"] = None, True
    rendered = log.render()
    report["log"] = rendered
    report["output_tail"] = rendered["tail"][-4096:] if rendered["tail"] else rendered["head"][-4096:]
    if report.get("exit") != 0 or report.get("timed_out"):
        full_tail = (rendered["head"] + "\n" + rendered["tail"]).strip() if rendered["truncated"] else (rendered["head"] + rendered["tail"])
        report["error_summary"] = _extract_terminal_error(full_tail)
        _attach_log_artifact(report, name="prep.log", always=True)
    return report


def _run_syntax(spec):
    import py_compile
    profile = spec.get("profile", "python-syntax")
    report = {"harness": 1, "kind": "syntax", "profile": profile, "extract": {"ok": False}}
    os.makedirs("/tmp/gp", exist_ok=True)
    os.makedirs("/tmp/home", exist_ok=True)
    try:
        files, size, skipped = _extract(spec["limits"]["files"], spec["limits"]["bytes"])
        report["extract"] = {"ok": True, "members": files, "bytes": size, "skipped_unsafe_links": skipped[:20],
                             "skipped_unsafe_link_count": len(skipped)}
    except Exception as exc:
        report["error"] = {"stage": "extract", "message": f"{type(exc).__name__}: {exc}"[:400]}
        return report

    started = time.monotonic()
    selectors = spec.get("selectors") or []
    is_node = profile == "node-syntax"
    exts = (".js", ".mjs", ".cjs") if is_node else (".py",)
    targets = []
    roots = [os.path.join(WORK, s) for s in selectors] if selectors else [WORK]
    for r in roots:
        if os.path.isfile(r):
            if r.endswith(exts):
                targets.append(r)
        elif os.path.isdir(r):
            for dirpath, dirnames, filenames in os.walk(r):
                dirnames[:] = sorted(d for d in dirnames if d not in {".git", "node_modules", ".venv", "__pycache__"})
                for fn in sorted(filenames):
                    if fn.endswith(exts):
                        targets.append(os.path.join(dirpath, fn))
    targets = sorted(dict.fromkeys(targets))[:1000]
    diagnostics = []
    log = _Log()
    deadline = started + spec["timeout"]
    timed_out = False
    for path in targets:
        if time.monotonic() > deadline:
            timed_out = True
            break
        rel = os.path.relpath(path, WORK)
        if not is_node:
            try:
                py_compile.compile(path, cfile="/tmp/gp/check.pyc", doraise=True)
            except py_compile.PyCompileError as exc:
                msg = str(exc.msg)[:200]
                lineno = getattr(exc.exc_value, "lineno", 1) or 1
                diagnostics.append({"file": rel, "line": int(lineno), "col": getattr(exc.exc_value, "offset", None),
                                    "severity": "error", "code": "SyntaxError", "message": msg})
                log.feed(f"{rel}:{lineno}: error: {msg}\n".encode("utf-8", "replace"))
        else:
            env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": "/tmp/home", "TMPDIR": "/tmp", "LANG": "C.UTF-8"}
            try:
                rem = max(1.0, deadline - time.monotonic())
                res = subprocess.run(["node", "--check", path], cwd=WORK, env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=rem)
                if res.returncode != 0:
                    out_txt = res.stdout.decode("utf-8", "replace")
                    log.feed(res.stdout)
                    diagnostics.append({"file": rel, "line": 1, "col": None, "severity": "error",
                                        "code": "SyntaxError", "message": out_txt.strip().splitlines()[-1][:200] if out_txt.strip() else "Syntax error"})
            except subprocess.TimeoutExpired:
                timed_out = True
                break
            except OSError as exc:
                report["error"] = {"stage": "spawn", "message": str(exc)[:400]}
                return report
    exit_code = 0 if (targets and not diagnostics and not timed_out) else (2 if not targets else 1)
    report.update({
        "argv": ["node", "--check"] if is_node else ["python", "-m", "py_compile"],
        "exit": exit_code,
        "timed_out": timed_out,
        "targets_checked": len(targets),
        "duration_seconds": round(time.monotonic() - started, 3),
        "log": log.render(),
        "diagnostics": diagnostics[:50],
        "diagnostics_count": len(diagnostics),
    })
    return report


def _run_docs_validate(spec):
    report = {"harness": 1, "kind": "docs_validate", "profile": "docs-validate", "extract": {"ok": False}}
    os.makedirs("/tmp/home", exist_ok=True)
    try:
        files, size, skipped = _extract(spec["limits"]["files"], spec["limits"]["bytes"])
        report["extract"] = {"ok": True, "members": files, "bytes": size, "skipped_unsafe_links": skipped[:20],
                             "skipped_unsafe_link_count": len(skipped)}
    except Exception as exc:
        report["error"] = {"stage": "extract", "message": f"{type(exc).__name__}: {exc}"[:400]}
        return report
    started = time.monotonic()
    sys.path.insert(0, INPUT)
    import docs_validate
    from pathlib import Path as _Path
    selectors = tuple(spec.get("selectors") or ())
    res = docs_validate.validate_markdown_tree(_Path(WORK), selectors)
    diags = [{"file": e["file"], "line": e["line"], "col": None, "severity": "error", "code": e["code"], "message": e["message"]}
             for e in res["errors"][:50]]
    exit_code = 0 if (res["files_checked"] > 0 and res["errors_count"] == 0) else (2 if res["files_checked"] == 0 else 1)
    report.update({
        "argv": ["python", "-m", "remotegear.docs_validate", *selectors],
        "exit": exit_code,
        "timed_out": False,
        "targets_checked": res["files_checked"],
        "duration_seconds": round(time.monotonic() - started, 3),
        "docs_validation": res,
        "diagnostics": diags,
        "diagnostics_count": res["errors_count"],
        "log": {"head": "", "tail": "", "total_bytes": 0, "truncated": False},
    })
    return report


def _find_pg_bin():
    for candidate in ("/usr/lib/postgresql/16/bin", "/usr/lib/postgresql/17/bin", "/usr/lib/postgresql/15/bin"):
        if os.path.isfile(os.path.join(candidate, "initdb")) and os.path.isfile(os.path.join(candidate, "pg_ctl")):
            return candidate
    initdb = shutil.which("initdb")
    if initdb:
        return os.path.dirname(initdb)
    return None


def _pick_ephemeral_port(avoid=frozenset({5432, 55439, 55450})):
    for _ in range(32):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        finally:
            sock.close()
        if port not in avoid and port >= 10000:
            return port
    return 55491


def _link_node_modules(work_dir, run_cwd, extra_subdir=None):
    env_nm = "/opt/node_env/node_modules" if os.path.isdir("/opt/node_env/node_modules") else "/opt/env/node_modules"
    if not os.path.isdir(env_nm):
        return None
    targets = [os.path.join(work_dir, "node_modules")]
    if run_cwd and os.path.isdir(run_cwd) and os.path.realpath(run_cwd) != os.path.realpath(work_dir):
        targets.append(os.path.join(run_cwd, "node_modules"))
    if extra_subdir:
        sub_dir = os.path.realpath(os.path.join(work_dir, extra_subdir))
        work_real = os.path.realpath(work_dir)
        if sub_dir.startswith(work_real + os.sep) and os.path.isdir(sub_dir):
            targets.append(os.path.join(sub_dir, "node_modules"))
    for target in dict.fromkeys(targets):
        if not os.path.exists(target):
            with contextlib.suppress(OSError):
                os.symlink(env_nm, target)
    return env_nm


class _DisposableServices:
    """Manage ephemeral in-container PostgreSQL and Redis instances with deterministic teardown."""

    def __init__(self, services, base_env):
        self.requested = list(services or ())
        self.base_env = dict(base_env)
        self.env_overrides = {}
        self.status = {}
        self.logs = {}
        self._pg_bin = None
        self._pg_data = "/tmp/rg-pgdata"
        self._pg_sock = "/tmp/rg-pgsock"
        self._pg_log = "/tmp/rg-pg.log"
        self._redis_proc = None
        self._redis_log = "/tmp/rg-redis.log"

    def start(self):
        for svc in self.requested:
            if svc == "postgres":
                self._start_postgres()
            elif svc == "redis":
                self._start_redis()

    def _start_postgres(self):
        _emit_progress(type="phase", phase="starting_services", message="Starting disposable PostgreSQL instance")
        pg_bin = _find_pg_bin()
        if not pg_bin:
            raise RuntimeError("Disposable PostgreSQL requested, but initdb/pg_ctl are not installed in the runner image.")
        self._pg_bin = pg_bin
        shutil.rmtree(self._pg_data, ignore_errors=True)
        shutil.rmtree(self._pg_sock, ignore_errors=True)
        os.makedirs(self._pg_sock, exist_ok=True)
        pg_user = "rg_test"
        pg_db = "rg_test_db"
        pg_pass = "rg_ephemeral_" + os.urandom(8).hex()
        pg_port = _pick_ephemeral_port()
        pg_env = {**self.base_env, "PATH": f"{pg_bin}:{self.base_env.get('PATH', '/usr/bin:/bin')}"}
        init_res = subprocess.run(
            [os.path.join(pg_bin, "initdb"), "-D", self._pg_data, "-U", pg_user, "--auth=trust", "--encoding=UTF8", "--no-locale"],
            env=pg_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
        )
        if init_res.returncode != 0:
            out = init_res.stdout.decode("utf-8", "replace")[-2048:]
            self.logs["postgres"] = out
            raise RuntimeError(f"PostgreSQL initdb failed (exit {init_res.returncode}): {out[-400:]}")
        start_res = subprocess.run(
            [os.path.join(pg_bin, "pg_ctl"), "-D", self._pg_data, "-l", self._pg_log,
             "-o", f"-h 127.0.0.1 -p {pg_port} -k {self._pg_sock} -c listen_addresses=127.0.0.1 -c fsync=off -c synchronous_commit=off",
             "-w", "-t", "30", "start"],
            env=pg_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=45,
        )
        if start_res.returncode != 0:
            self._capture_pg_log()
            raise RuntimeError(f"PostgreSQL failed to start: {self.logs.get('postgres', '')[-400:]}")
        psql = os.path.join(pg_bin, "psql")
        for sql in (
            f"ALTER USER {pg_user} WITH PASSWORD '{pg_pass}';",
            f"CREATE DATABASE {pg_db} OWNER {pg_user};",
        ):
            sql_res = subprocess.run(
                [psql, "-h", "127.0.0.1", "-p", str(pg_port), "-U", pg_user, "-d", "postgres", "-v", "ON_ERROR_STOP=1", "-c", sql],
                env=pg_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15,
            )
            if sql_res.returncode != 0:
                self._capture_pg_log()
                out = sql_res.stdout.decode("utf-8", "replace")[-400:]
                raise RuntimeError(f"PostgreSQL setup SQL failed (exit {sql_res.returncode}): {out}")
        cid_res = subprocess.run(
            [psql, "-h", "127.0.0.1", "-p", str(pg_port), "-U", pg_user, "-d", "postgres", "-tA", "-c",
             "SELECT system_identifier::text FROM pg_control_system();"],
            env=pg_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15,
        )
        cluster_id = cid_res.stdout.decode("utf-8", "replace").strip() if cid_res.returncode == 0 else ""
        vec_res = subprocess.run(
            [psql, "-h", "127.0.0.1", "-p", str(pg_port), "-U", pg_user, "-d", pg_db, "-tA", "-c",
             "CREATE EXTENSION IF NOT EXISTS vector; SELECT 'ok';"],
            env=pg_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15,
        )
        pgvector_ok = vec_res.returncode == 0
        self.env_overrides.update({
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": str(pg_port),
            "POSTGRES_USER": pg_user,
            "POSTGRES_PASSWORD": pg_pass,
            "POSTGRES_DB": pg_db,
            "POSTGRES_MAINTENANCE_DB": "postgres",
            "DATABASE_URL": f"postgresql://{pg_user}:{pg_pass}@127.0.0.1:{pg_port}/{pg_db}",
        })
        if cluster_id.isdecimal():
            self.env_overrides["REMOTEGEAR_DISPOSABLE_PG_CLUSTER_ID"] = cluster_id
        self.status["postgres"] = {
            "ready": True,
            "host": "127.0.0.1",
            "port": pg_port,
            "database": pg_db,
            "cluster_id": cluster_id or None,
            "pgvector_enabled": pgvector_ok,
        }

    def _start_redis(self):
        _emit_progress(type="phase", phase="starting_services", message="Starting disposable Redis instance")
        redis_bin = shutil.which("redis-server")
        if not redis_bin:
            raise RuntimeError("Disposable Redis requested, but redis-server is not installed in the runner image.")
        port = _pick_ephemeral_port(avoid=frozenset({6379}))
        proc = subprocess.Popen(
            [redis_bin, "--bind", "127.0.0.1", "--port", str(port), "--save", "", "--appendonly", "no",
             "--dir", "/tmp", "--logfile", self._redis_log, "--protected-mode", "yes"],
            env=self.base_env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self._redis_proc = proc
        deadline = time.monotonic() + 15.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5) as conn:
                    conn.sendall(b"*1\r\n$4\r\nPING\r\n")
                    if b"PONG" in conn.recv(64):
                        ready = True
                        break
            except OSError:
                time.sleep(0.1)
        if not ready:
            self._capture_redis_log()
            raise RuntimeError(f"Disposable Redis failed to become ready on port {port}.")
        self.env_overrides["REDIS_URL"] = f"redis://127.0.0.1:{port}/0"
        self.status["redis"] = {"ready": True, "host": "127.0.0.1", "port": port}

    def _capture_pg_log(self):
        with contextlib.suppress(OSError):
            with open(self._pg_log, "r", encoding="utf-8", errors="replace") as fh:
                self.logs["postgres"] = fh.read()[-8192:]

    def _capture_redis_log(self):
        with contextlib.suppress(OSError):
            with open(self._redis_log, "r", encoding="utf-8", errors="replace") as fh:
                self.logs["redis"] = fh.read()[-4096:]

    def stop(self):
        if self._pg_bin and os.path.isdir(self._pg_data):
            with contextlib.suppress(Exception):
                subprocess.run(
                    [os.path.join(self._pg_bin, "pg_ctl"), "-D", self._pg_data, "-m", "immediate", "stop"],
                    env=self.base_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
                )
            self._capture_pg_log()
            shutil.rmtree(self._pg_data, ignore_errors=True)
            shutil.rmtree(self._pg_sock, ignore_errors=True)
        if self._redis_proc is not None:
            with contextlib.suppress(OSError):
                os.killpg(self._redis_proc.pid, signal.SIGKILL)
            with contextlib.suppress(Exception):
                self._redis_proc.wait(timeout=5)
            self._capture_redis_log()
            self._redis_proc = None


def _run_cmd(spec):
    report = {"harness": 1, "kind": spec.get("kind", "command"), "profile": spec.get("profile", ""), "extract": {"ok": False}}
    os.makedirs("/tmp/home", exist_ok=True)
    try:
        files, size, skipped = _extract(spec["limits"]["files"], spec["limits"]["bytes"])
        report["extract"] = {"ok": True, "members": files, "bytes": size, "skipped_unsafe_links": skipped[:20],
                             "skipped_unsafe_link_count": len(skipped)}
    except Exception as exc:
        report["error"] = {"stage": "extract", "message": f"{type(exc).__name__}: {exc}"[:400]}
        return report

    py_exe = _resolve_python_executable(spec)
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": "/tmp/home", "TMPDIR": "/tmp",
           "LANG": "C.UTF-8", "CI": "1", "NO_COLOR": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}
    _prepend_env_site_paths(env)
    src_dir = os.path.join(WORK, "src")
    py_parts = []
    if os.path.isdir(ENV_SITE):
        py_parts.append(ENV_SITE)
    if os.path.isdir(src_dir):
        py_parts.append(src_dir)
    py_parts.append(WORK)
    env["PYTHONPATH"] = ":".join(py_parts)

    if os.path.isdir("/tmp/build-cache"):
        env["XDG_CACHE_HOME"] = "/tmp/build-cache"
        env["MYPY_CACHE_DIR"] = "/tmp/build-cache/mypy"
        env["RUFF_CACHE_DIR"] = "/tmp/build-cache/ruff"
        for sub in ("mypy", "ruff", "next"):
            with contextlib.suppress(OSError):
                os.makedirs(f"/tmp/build-cache/{sub}", exist_ok=True)

    rel_cwd = spec.get("cwd") or "."
    run_cwd = os.path.realpath(os.path.join(WORK, rel_cwd))
    work_real = os.path.realpath(WORK)
    if run_cwd != work_real and not run_cwd.startswith(work_real + os.sep):
        report["error"] = {"stage": "validation", "message": "Working directory escapes workspace root."}
        return report
    if not os.path.isdir(run_cwd):
        report["error"] = {"stage": "startup", "message": f"Working directory does not exist in tree: {rel_cwd}"}
        return report

    env_nm = _link_node_modules(WORK, run_cwd, spec.get("node_deps_subdir"))
    if env_nm:
        env["NODE_PATH"] = env_nm
        env["PATH"] = f"{env_nm}/.bin:" + env["PATH"]

    if isinstance(spec.get("env"), dict):
        for k, v in spec["env"].items():
            if isinstance(k, str) and isinstance(v, str):
                if k == "PYTHONPATH":
                    env["PYTHONPATH"] = f"{v}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else v
                else:
                    env[k] = v

    services = _DisposableServices(spec.get("services") or (), env)
    started = time.monotonic()
    deadline = started + float(spec["timeout"])
    build_dir = os.path.join(run_cwd, "dist")
    prior_outputs = {}
    if spec.get("profile") == "python-build":
        if spec.get("default_build_command"):
            build_dir = tempfile.mkdtemp(prefix="rg-python-build-")
            spec["argv"] = [*spec["argv"], "--outdir", build_dir]
        else:
            prior_outputs = _python_build_files(build_dir)

    raw_steps = spec.get("steps") or []
    if raw_steps:
        step_specs = raw_steps
    else:
        step_specs = [{"name": "command", "argv": spec["argv"], "cwd": rel_cwd, "env": {}, "continue_on_error": False}]

    combined_log, stdout_log, stderr_log = _Log(), _Log(), _Log()
    report["argv"] = _apply_python_executable(spec["argv"], py_exe)
    report["cwd"] = rel_cwd
    report["executed_env_keys"] = sorted(set(env.keys()) | set(services.env_overrides.keys()))
    step_results = []
    final_exit = 0
    timed_out = False

    stop_heartbeat = threading.Event()

    def heartbeat():
        while not stop_heartbeat.wait(4.0):
            _emit_progress(type="heartbeat", elapsed_seconds=round(time.monotonic() - started, 1))

    hb = threading.Thread(target=heartbeat, daemon=True)
    hb.start()

    try:
        try:
            services.start()
        except Exception as exc:
            report["services"] = services.status
            report["service_logs"] = services.logs
            report["error"] = {"stage": "service_startup", "message": str(exc)[:400]}
            return report

        env.update(services.env_overrides)
        if isinstance(spec.get("service_env_aliases"), dict):
            for alias_key, src_key in spec["service_env_aliases"].items():
                if isinstance(alias_key, str) and isinstance(src_key, str) and src_key in services.env_overrides:
                    env[alias_key] = services.env_overrides[src_key]
        if services.status:
            report["services"] = services.status

        for idx, st in enumerate(step_specs):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            st_cwd_rel = st.get("cwd") or rel_cwd
            st_cwd = os.path.realpath(os.path.join(WORK, st_cwd_rel))
            if st_cwd != work_real and not st_cwd.startswith(work_real + os.sep):
                report["error"] = {"stage": "validation", "message": f"Step {idx} working directory escapes workspace root."}
                return report
            if not os.path.isdir(st_cwd):
                report["error"] = {"stage": "startup", "message": f"Step {idx} working directory does not exist in tree: {st_cwd_rel}"}
                return report
            _link_node_modules(WORK, st_cwd, spec.get("node_deps_subdir"))
            st_env = dict(env)
            if isinstance(st.get("env"), dict):
                for k, v in st["env"].items():
                    if isinstance(k, str) and isinstance(v, str):
                        if k == "PYTHONPATH":
                            st_env["PYTHONPATH"] = f"{v}:{st_env['PYTHONPATH']}" if st_env.get("PYTHONPATH") else v
                        else:
                            st_env[k] = v
            st_argv = _apply_python_executable(st["argv"], py_exe)
            st_name = st.get("name") or f"step-{idx + 1}"
            st_started = time.monotonic()
            _emit_progress(type="phase", phase="executing", message=f"Running {spec.get('profile') or 'command'}: {st_name}")
            if len(step_specs) > 1:
                header_line = f"\n=== [{idx + 1}/{len(step_specs)}] {st_name}: {' '.join(st_argv)} ===\n".encode("utf-8", "replace")
                combined_log.feed(header_line)
            try:
                proc = subprocess.Popen(
                    st_argv, cwd=st_cwd, env=st_env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                )
            except OSError as exc:
                if len(step_specs) == 1:
                    report["error"] = {"stage": "spawn", "message": str(exc)[:400]}
                    return report
                step_results.append({
                    "index": idx, "name": st_name, "argv": st_argv, "cwd": st_cwd_rel,
                    "exit_code": 127, "duration_seconds": 0.0, "ok": False, "error": str(exc)[:300],
                })
                final_exit = 127
                if not st.get("continue_on_error"):
                    break
                continue

            st_out_tail = bytearray()
            st_err_tail = bytearray()

            def _pump_stream(stream, target_log, step_buf):
                for chunk in iter(lambda: stream.read(8192), b""):
                    target_log.feed(chunk)
                    combined_log.feed(chunk)
                    step_buf.extend(chunk)
                    if len(step_buf) > 4096:
                        del step_buf[:-4096]

            t_out = threading.Thread(target=_pump_stream, args=(proc.stdout, stdout_log, st_out_tail), daemon=True)
            t_err = threading.Thread(target=_pump_stream, args=(proc.stderr, stderr_log, st_err_tail), daemon=True)
            t_out.start()
            t_err.start()
            st_timed_out = False
            try:
                proc.wait(timeout=max(0.1, remaining))
            except subprocess.TimeoutExpired:
                st_timed_out = True
                timed_out = True
            finally:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            t_out.join(timeout=5)
            t_err.join(timeout=5)
            st_dur = round(time.monotonic() - st_started, 3)
            st_code = proc.returncode
            step_results.append({
                "index": idx,
                "name": st_name,
                "argv": st_argv,
                "cwd": st_cwd_rel,
                "exit_code": st_code,
                "timed_out": st_timed_out,
                "duration_seconds": st_dur,
                "ok": (st_code == 0 and not st_timed_out),
                "stdout_tail": st_out_tail.decode("utf-8", "replace")[-2048:],
                "stderr_tail": st_err_tail.decode("utf-8", "replace")[-2048:],
            })
            if st_code != 0 and final_exit == 0:
                final_exit = st_code
            if st_timed_out or (st_code != 0 and not st.get("continue_on_error")):
                break
    finally:
        stop_heartbeat.set()
        hb.join(timeout=1)
        services.stop()
        if services.logs:
            report["service_logs"] = services.logs

    rendered_log = combined_log.render()
    diagnostics = _parse_diagnostics(rendered_log.get("tail", "") + "\n" + rendered_log.get("head", ""))
    report["executed_env_keys"] = sorted(env.keys())
    report.update({
        "exit": final_exit,
        "timed_out": timed_out,
        "duration_seconds": round(time.monotonic() - started, 3),
        "log": rendered_log,
        "stdout": stdout_log.render(),
        "stderr": stderr_log.render(),
        "diagnostics": diagnostics,
        "diagnostics_count": len(diagnostics),
    })
    if spec.get("profile") == "python-build" and final_exit == 0 and not timed_out:
        report["build_artifacts"] = _inspect_python_build_outputs(
            build_dir, prior_outputs, py_exe, env, combined_log, deadline, spec.get("verify_import"),
        )
        report["log"] = combined_log.render()
        report["duration_seconds"] = round(time.monotonic() - started, 3)
    if spec.get("profile") == "python-build":
        report["build_command_exit"] = final_exit
        artifacts = report.get("build_artifacts") or []
        has_wheel = any(item["kind"] == "wheel" for item in artifacts)
        if final_exit == 0 and not timed_out:
            verified = bool(artifacts) and all(
                item["artifact_valid"] and (
                    item["kind"] == "sdist" or (
                        item["isolated_install_ok"] and (not spec.get("verify_import") or item.get("import_ok") is True)
                    )
                )
                for item in artifacts
            )
            report["build_verification_ok"] = verified and (has_wheel or not spec.get("verify_import"))
            if not report["build_verification_ok"]:
                report["exit"] = 1
    if raw_steps:
        report["steps"] = step_results
        report["steps_total"] = len(step_specs)
        report["steps_executed"] = len(step_results)
        report["steps_passed"] = sum(1 for s in step_results if s["ok"])
    return report


def _python_build_files(dist_dir: str) -> dict[str, tuple[int, int, int]]:
    files = {}
    if os.path.isdir(dist_dir) and not os.path.islink(dist_dir):
        for name in os.listdir(dist_dir):
            path = os.path.join(dist_dir, name)
            if name.endswith((".whl", ".tar.gz")) and not os.path.islink(path) and os.path.isfile(path):
                info = os.stat(path)
                files[name] = (info.st_ino, info.st_size, info.st_mtime_ns)
    return files


_WHEEL_IMPORT_CHECK = """
import importlib, pathlib, sys
target, module, deps = sys.argv[1:]
sys.path[:0] = [target, deps]
loaded = importlib.import_module(module)
origin = getattr(loaded, "__file__", None)
paths = [origin] if origin else getattr(loaded, "__path__", ())
if not any(pathlib.Path(p).resolve().is_relative_to(target) for p in paths):
    raise SystemExit("Requested module did not load from the new wheel.")
"""


def _inspect_python_build_outputs(
    dist_dir: str, prior_outputs: dict, py_exe: str, env: dict[str, str],
    combined_log: _Log, deadline: float, verify_import: str | None,
) -> list[dict]:
    """Verify newly generated distributions and install wheels offline into empty targets."""
    import email.parser
    import hashlib
    import zipfile

    outputs = _python_build_files(dist_dir)
    names = sorted(name for name, info in outputs.items() if prior_outputs.get(name) != info)
    if not names or len(names) > 16:
        combined_log.feed(b"Python build must produce between 1 and 16 new distribution archives.\n")
        return []
    artifacts: list[dict] = []
    smoke_env = {k: env[k] for k in ("PATH", "HOME", "LANG", "TMPDIR") if k in env}
    smoke_env["PIP_CONFIG_FILE"] = os.devnull

    def check(argv, cwd):
        result = subprocess.run(
            [py_exe, "-I", *argv], cwd=cwd, env=smoke_env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=max(0.01, min(60, deadline - time.monotonic())),
        )
        combined_log.feed((result.stdout or b"")[-4096:])
        return result.returncode == 0

    for fname in names:
        fpath = os.path.join(dist_dir, fname)
        wheel = fname.endswith(".whl")
        item: dict = {"name": fname, "kind": "wheel" if wheel else "sdist", "artifact_valid": False}
        artifacts.append(item)
        if wheel:
            item.update(offline_install_ok=False, installed_metadata_ok=False, isolated_install_ok=False)
        try:
            with open(fpath, "rb") as fh:
                item["sha256"] = hashlib.file_digest(fh, "sha256").hexdigest()
            item["size_bytes"] = outputs[fname][1]
            metadata = None
            if wheel:
                with zipfile.ZipFile(fpath, "r") as zf:
                    meta_names = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
                    if len(meta_names) == 1 and zf.getinfo(meta_names[0]).file_size <= 1024 * 1024:
                        metadata = zf.read(meta_names[0])
            else:
                with tarfile.open(fpath, "r:gz") as archive:
                    members = [m for m in archive if re.fullmatch(r"[^/]+/PKG-INFO", m.name) and m.isfile()]
                    if len(members) == 1 and members[0].size <= 1024 * 1024:
                        with archive.extractfile(members[0]) as info:
                            metadata = info.read()
            if not metadata:
                continue
            parsed = email.parser.BytesParser().parsebytes(metadata)
            name, version = parsed.get("Name"), parsed.get("Version")
            if not name or not version:
                continue
            item.update(package_name=name, version=version, artifact_valid=True)
            if not wheel:
                continue
            with tempfile.TemporaryDirectory(prefix="rg-wheel-smoke-") as target:
                item["offline_install_ok"] = check(
                    ["-m", "pip", "install", "--no-deps", "--no-index", "--target", target, fpath], target,
                )
                if not item["offline_install_ok"]:
                    continue
                from importlib.metadata import distributions
                installed = list(distributions(path=[target]))
                metadata_ok = len(installed) == 1 and installed[0].name == name and installed[0].version == version
                item.update(installed_metadata_ok=metadata_ok, isolated_install_ok=metadata_ok)
                if metadata_ok:
                    item["installed_version"] = installed[0].version
                    if verify_import:
                        item["import_ok"] = check(["-c", _WHEEL_IMPORT_CHECK, target, verify_import, ENV_SITE], target)
        except (OSError, ValueError, EOFError, RuntimeError, tarfile.TarError,
                zipfile.BadZipFile, subprocess.TimeoutExpired) as exc:
            combined_log.feed(f"Python build verification for {fname}: {type(exc).__name__}\n".encode())
    return artifacts


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text) if text else ""


def _parse_playwright_json(data: dict, selector: str) -> dict:
    """Check the full JSON report before reducing it to bounded response details."""
    stat_keys = ("expected", "unexpected", "skipped", "flaky")
    stats = data["stats"]
    if any(type(stats[key]) is not int or stats[key] < 0 for key in stat_keys):
        raise ValueError("invalid Playwright summary counts")
    root = data["config"]["rootDir"]
    if not os.path.isabs(root):
        raise ValueError("Playwright report rootDir must be absolute")
    suites, raw_errors = data["suites"], data["errors"]
    if not isinstance(suites, list) or not isinstance(raw_errors, list):
        raise ValueError("invalid Playwright suites or errors")
    wanted_path, _, wanted_title = selector.partition("::")
    counts = dict.fromkeys(("collected", "executed", "passed", "failed", "skipped", "flaky",
                            "incomplete", "timed_out", "errors"), 0)
    counts["errors"] = len(raw_errors)
    statuses = collections.Counter()
    specs = set()
    tests = []
    matched = executed = 0

    def visit_suite(suite: dict) -> None:
        nonlocal matched, executed
        for spec in suite.get("specs", []):
            title = spec["title"]
            filename = spec["file"]
            if not isinstance(title, str) or not title or not isinstance(filename, str) or not filename:
                raise ValueError("invalid Playwright spec identity")
            file_path = os.path.relpath(os.path.join(root, filename), WORK)
            selected = file_path == wanted_path and (not wanted_title or title == wanted_title)
            specs.add(file_path)
            project_tests = spec["tests"]
            if not isinstance(project_tests, list) or not project_tests:
                raise ValueError("Playwright spec lacks project results")
            for test in project_tests:
                status = test["status"]
                results = test["results"]
                if status not in stat_keys or not isinstance(results, list):
                    raise ValueError("invalid Playwright test result")
                attempts = [result["status"] for result in results]
                if any(state not in {"passed", "failed", "skipped", "timedOut", "interrupted"} for state in attempts):
                    raise ValueError("invalid Playwright attempt status")
                latest = results[-1] if results else {}
                last = attempts[-1] if attempts else None
                counts["collected"] += 1
                statuses[status] += 1
                if selected:
                    matched += 1
                if last in {"passed", "failed", "timedOut"}:
                    counts["executed"] += 1
                    if selected:
                        executed += 1
                if not results or "interrupted" in attempts:
                    outcome = "incomplete"
                elif last == "timedOut":
                    outcome = "timed_out"
                elif status == "unexpected":
                    outcome = "failed"
                elif status == "flaky":
                    outcome = "flaky"
                elif status == "skipped" and last == "skipped":
                    outcome = "skipped"
                elif status == "expected" and last == "passed":
                    outcome = "passed"
                else:
                    outcome = "incomplete"
                counts[outcome] += 1
                if len(tests) < MAX_TESTS:
                    error = latest.get("error") or next(iter(latest.get("errors") or []), {})
                    tests.append({"id": f"{file_path}::{title}", "title": title, "file": file_path,
                                  "outcome": outcome, "status": last,
                                  "duration_seconds": round(_num(latest.get("duration"), 1e6) / 1000.0, 3),
                                  "error": _strip_ansi(error.get("message", ""))[:500] if error else None})
        for child in suite.get("suites", []):
            visit_suite(child)

    for suite in suites:
        visit_suite(suite)
    if any(statuses[key] != stats[key] for key in stat_keys):
        raise ValueError("Playwright summary disagrees with the project results")

    return {
        "counts": counts, "specs": sorted(specs)[:20], "tests": tests, "tests_total": counts["collected"],
        "selector_coverage": [{"selector": selector, "collected": matched, "executed": executed}],
        "errors": [_strip_ansi(error["message"])[:400] for error in raw_errors[:10]],
    }


def _run_playwright_spec(spec):
    report = {"harness": 1, "kind": "playwright_spec", "profile": spec.get("profile", "playwright-spec"), "extract": {"ok": False}}
    os.makedirs("/tmp/home", exist_ok=True)
    try:
        files, size, skipped = _extract(spec["limits"]["files"], spec["limits"]["bytes"])
        report["extract"] = {"ok": True, "members": files, "bytes": size, "skipped_unsafe_links": skipped[:20],
                             "skipped_unsafe_link_count": len(skipped)}
    except Exception as exc:
        report["error"] = {"stage": "extract", "message": f"{type(exc).__name__}: {exc}"[:400]}
        return report

    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": "/tmp/home",
        "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
        "CI": "1",
        "NO_COLOR": "1",
        "PLAYWRIGHT_BROWSERS_PATH": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "/ms-playwright"),
        "NODE_PATH": "/usr/local/lib/node_modules",
        "NODE_ENV": "test",
        "npm_config_offline": "true",
    }
    if os.path.exists(ENV_SITE):
        env["PYTHONPATH"] = ENV_SITE
    _prepend_env_site_paths(env)

    # Write .pth into user site packages so even if run_notes_qa.py pops PYTHONPATH,
    # child Python processes (uvicorn, openai_stub) can import from ENV_SITE and WORK
    py_ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    user_site = f"/tmp/home/.local/lib/{py_ver}/site-packages"
    os.makedirs(user_site, exist_ok=True)
    with open(os.path.join(user_site, "remotegear_paths.pth"), "w") as pth_file:
        pth_file.write(f"{ENV_SITE}\n{WORK}\n")

    # Link global node_modules into WORK if node_modules is not in WORK
    if not os.path.exists(os.path.join(WORK, "node_modules")) and os.path.isdir("/usr/local/lib/node_modules"):
        try:
            os.symlink("/usr/local/lib/node_modules", os.path.join(WORK, "node_modules"))
        except OSError:
            pass

    pw_cfg = spec.get("playwright_spec") or {}
    launcher_rel = pw_cfg.get("launcher")
    config_rel = pw_cfg.get("config")
    if not config_rel:
        configs = [name for name in pw_cfg.get("config_candidates", ()) if os.path.isfile(os.path.join(WORK, name))]
        if len(configs) != 1:
            report["error"] = {"stage": "configuration", "message":
                "No root Playwright config found. Ask the operator to set the repository's config path."
                if not configs else "Multiple root Playwright configs found. Ask the operator to choose the config in policy."}
            return report
        config_rel = configs[0]
    for label, path in (("config", config_rel), ("launcher", launcher_rel)):
        if path and not _playwright_source_file(path):
            report["error"] = {"stage": "configuration", "message":
                f"Playwright {label} is missing or not a regular file in the tested tree: {path}. Check the repository policy."}
            return report

    cli = "/usr/local/lib/node_modules/@playwright/test/cli.js"
    if not os.path.isfile(cli):
        report["error"] = {"stage": "dependency", "message":
            "The runner image lacks @playwright/test. Ask the operator to verify the installed runner tooling."}
        return report

    # Write Playwright reporter script
    reporter_path = "/tmp/remotegear_reporter.js"
    try:
        with open(reporter_path, "w", encoding="utf-8") as rf:
            rf.write(_REMOTEGEAR_REPORTER_JS)
    except OSError:
        pass

    report_dir = "/tmp/playwright-results"
    os.makedirs(report_dir, exist_ok=True)
    report_json = os.path.join(report_dir, "report.json")
    env["PLAYWRIGHT_JSON_OUTPUT_FILE"] = report_json
    env["NOTES_QA_OUTPUT_DIR"] = report_dir

    argv = [sys.executable, os.path.join(WORK, launcher_rel)] if launcher_rel else ["node", cli, "test"]
    parsed_selectors = pw_cfg.get("parsed_selectors") or []
    selectors = spec.get("selectors") or []
    if len(parsed_selectors) != 1 or len(selectors) != 1:
        report["error"] = {"stage": "collection", "message": "Playwright requires exactly one selector."}
        return report
    sel = parsed_selectors[0]
    if not _playwright_source_file(sel["spec_path"]):
        report["error"] = {"stage": "collection", "message":
            f"Spec is missing or not a regular file in the tested tree: {sel['spec_path']}. Use workspace_read to find a policy-authorized path."}
        return report
    argv.extend([f"--config={os.path.join(WORK, config_rel)}", "/" + re.escape(sel["spec_path"]) + "$"])
    title = sel.get("test_title")
    if title:
        escaped_title = re.sub(r"([.*+?^${}()|[\]\\])", r"\\\1", title)
        argv += ["-g", f"(?:^| ){escaped_title}$"]
    argv.append(f"--reporter={reporter_path},json")

    log, started = _Log(), time.monotonic()
    report["argv"] = argv
    _emit_progress(type="phase", phase="starting_app", message="Starting application server")
    try:
        proc = subprocess.Popen(argv, cwd=WORK, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as exc:
        report["error"] = {"stage": "spawn", "message": str(exc)[:400]}
        return report

    launched_browser = [False]
    tap = _ProgressTap(log)

    def pump():
        for chunk in iter(lambda: proc.stdout.read1(8192), b""):
            tap.feed(chunk)
            if not launched_browser[0]:
                chunk_lower = chunk.lower()
                if (b"ready at http" in chunk_lower or b"running at http" in chunk_lower or
                        b"scratch server is ready" in chunk_lower or b"application ready" in chunk_lower or
                        b"server ready" in chunk_lower):
                    launched_browser[0] = True
                    _emit_progress(type="phase", phase="launching_browser", message="Application server ready, launching Playwright")
        tap.close()

    stop_heartbeat = threading.Event()

    def heartbeat():
        while not stop_heartbeat.wait(4.0):
            _emit_progress(type="heartbeat", elapsed_seconds=round(time.monotonic() - started, 1))

    hb = threading.Thread(target=heartbeat, daemon=True)
    hb.start()

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    timed_out = False
    try:
        proc.wait(timeout=spec["timeout"])
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    proc.wait()
    stop_heartbeat.set()
    hb.join(timeout=1)
    reader.join(timeout=5)
    _emit_progress(type="phase", phase="finalizing", message="Finalizing test report")

    rendered_log = log.render()
    log_text = rendered_log.get("tail", "") + "\n" + rendered_log.get("head", "")

    # Find server log if created by run_notes_qa.py
    server_log = ""
    for s_log in glob.glob("/tmp/odysseus-notes-qa-*/server.log"):
        try:
            with open(s_log, "r", errors="replace") as f:
                server_log = f.read()[-8192:]
        except OSError:
            pass

    report.update({
        "exit": proc.returncode,
        "timed_out": timed_out,
        "duration_seconds": round(time.monotonic() - started, 3),
        "log": rendered_log,
        "server_log": server_log if server_log else None,
        "config": config_rel,
    })

    # Parse JSON report
    if os.path.isfile(report_json):
        try:
            with open(report_json, "r", encoding="utf-8") as f:
                pw_data = json.load(f)
            report["playwright"] = _parse_playwright_json(pw_data, selectors[0])
            if report["playwright"]["counts"]["errors"] and _playwright_missing_dependency(
                "\n".join(report["playwright"]["errors"])
            ):
                report["error"] = {"stage": "dependency", "message":
                    "A Playwright dependency is unavailable in the isolated runner. See the run log for the missing dependency."}
        except Exception as exc:
            report["error"] = {"stage": "malformed_report", "message": f"Malformed Playwright report: {exc}"}
    else:
        # Check why report.json was not generated
        if "Scratch server exited during startup" in log_text or "did not become ready" in log_text:
            report["error"] = {"stage": "startup", "message": "Application server failed during startup or readiness wait."}
        elif _playwright_missing_dependency(log_text):
            report["error"] = {"stage": "dependency", "message":
                "A Playwright dependency is unavailable in the isolated runner. See the run log and ask the operator to approve the required dependencies."}
        elif timed_out:
            pass
        else:
            report["error"] = {"stage": "missing_report", "message": f"Playwright launcher exited with status {proc.returncode} without a JSON report."}

    return report


def _playwright_source_file(path):
    source = os.path.join(WORK, path)
    return os.path.realpath(source) == source and os.path.isfile(source)


def _playwright_missing_dependency(log):
    return any(marker in log for marker in ("No module named", "Cannot find module", "Cannot find package", "Executable doesn't exist"))


def main(argv):
    with open(os.path.join(INPUT, "job.json"), "r", encoding="utf-8") as handle:
        spec = json.load(handle)
    if argv[1:2] == ["prep"]:
        report = _prep(spec)
    elif argv[1:2] == ["prep-node"]:
        report = _prep_node(spec)
    elif spec.get("kind") == "node_test":
        report = _run_node(spec)
    elif spec.get("kind") == "playwright_spec":
        report = _run_playwright_spec(spec)
    elif spec.get("kind") == "syntax":
        report = _run_syntax(spec)
    elif spec.get("kind") == "docs_validate":
        report = _run_docs_validate(spec)
    elif spec.get("kind") in {"linter", "typechecker", "builder", "c_test", "repo_task", "sandbox_exec"}:
        report = _run_cmd(spec)
    else:
        report = _run_tests(spec)
    if isinstance(report, dict) and "artifacts" not in report:
        _attach_log_artifact(report)
    sys.stdout.write("\n" + MARK + json.dumps(report, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
