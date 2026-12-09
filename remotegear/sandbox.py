"""Runner: accepts one validated job on stdin, executes it in a rootless container, returns JSON.

It is deployed on a dedicated runner host that holds no GitHub credentials. It exposes no
shell or arbitrary command: only profile-defined pytest invocations over a source artifact.
Standard library only.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import select
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from remotegear import dep_cache
from remotegear.envvars import EnvConflictError, default_state_dir, lookup, with_prefix
from remotegear.procs import run_bounded
from remotegear import browser_spec
from remotegear.profile import (BROWSER_PROFILE, ENV_DIR, INPUT_DIR, NODE_PROFILE, PROFILE_NAME, PROFILE_VERSION, PROFILES, REGISTRY,
                              WORK_DIR, ProfileError, _validate_https_host, build_argv, build_node_argv, is_forbidden_ip,
                              is_job_id, is_repo, requirements_digest, validate_node_selectors, validate_requirements,
                              validate_selector, validate_selectors)

SCHEMA = 1
MARK = "REMOTEGEAR_HARNESS_RESULT:"
LEGACY_MARKS = ("ODYTOR_HARNESS_RESULT:",)
PROGRESS_PREFIX = "REMOTEGEAR_PROGRESS:"
LEGACY_PROGRESS_PREFIXES = ("ODYTOR_PROGRESS:",)
MAX_HEADER_BYTES = 1024 * 1024
MAX_REPORT_BYTES = 4 * 1024 * 1024
MAX_ARTIFACT_REPORT_BYTES = 40 * 1024 * 1024  # profiles that return artifacts (base64) in their report
_PIN_DIGEST = re.compile(r"[^@\s]+@sha256:([0-9a-f]{64})")
_PIN_ID = re.compile(r"(?:sha256:)?([0-9a-f]{64})")
_MIB = 1024 * 1024
# Container name prefix (gp-) and label keys are runtime identifiers of existing runner hosts; they are not branding.
LABEL_ROOT, LABEL_WORKSPACE = "git-plus.root", "git-plus.workspace"


class SetupError(Exception):
    def __init__(self, stage: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.stage, self.message, self.detail = stage, message, detail or {}


class Interrupted(BaseException):
    """SIGTERM/SIGHUP: unwind through every finally so containers and workspaces are removed."""


@dataclass(frozen=True)
class RunnerConfig:
    image: str
    root: Path
    engine: str = "podman"
    cpus: float = 2.0
    memory_mib: int = 4096
    pids: int = 512
    work_mib: int = 1024
    tmp_mib: int = 512
    max_timeout: int = 600
    max_source_bytes: int = 256 * _MIB
    prep_timeout: int = 900
    frame_timeout: int = 600
    max_queued: int = 5
    queue_wait: int = 900
    pip_index_url: str | None = None
    env_ttl_days: float = 7.0
    env_budget_bytes: int = 10 * 1024 * _MIB
    min_free_bytes: int = 2 * 1024 * _MIB

    @classmethod
    def load(cls, environ=None) -> RunnerConfig:
        env = os.environ if environ is None else environ

        def setting(name: str) -> str:
            try:
                return (lookup(f"RUNNER_{name}", env) or "").strip()
            except EnvConflictError as exc:
                raise SetupError("config", str(exc)) from exc

        def number(name: str, default, low, high, cast=int):
            raw = setting(name)
            try:
                value = cast(raw) if raw else default
            except ValueError:
                value = None
            if value is None or not low <= value <= high:
                raise SetupError("config", f"REMOTEGEAR_RUNNER_{name} must be between {low} and {high}.")
            return value

        image = setting("IMAGE")
        if not (_PIN_DIGEST.fullmatch(image) or _PIN_ID.fullmatch(image)):
            raise SetupError("config", "REMOTEGEAR_RUNNER_IMAGE must be pinned by digest (name@sha256:... or an image ID).")
        home = env.get("HOME") or "/var/lib/remotegear-runner"
        state = f"{home}/.local/state"
        root = Path(setting("ROOT") or default_state_dir(state, "remotegear-runner", ("odytor-runner", "git-plus-runner")).rstrip("/"))
        return cls(
            image=image, root=root,
            cpus=number("CPUS", 2.0, 0.5, 16.0, float), memory_mib=number("MEMORY_MIB", 4096, 256, 65536),
            pids=number("PIDS", 512, 32, 8192), work_mib=number("WORK_MIB", 1024, 64, 16384),
            tmp_mib=number("TMP_MIB", 512, 16, 8192), max_timeout=number("MAX_TIMEOUT", 600, 10, 3600),
            max_source_bytes=number("MAX_SOURCE_MIB", 256, 1, 4096) * _MIB,
            prep_timeout=number("PREP_TIMEOUT", 900, 30, 7200), frame_timeout=number("FRAME_TIMEOUT", 600, 10, 3600),
            max_queued=number("MAX_QUEUED", 5, 0, 50), queue_wait=number("QUEUE_WAIT", 900, 1, 7200),
            pip_index_url=setting("PIP_INDEX_URL") or None,
            env_ttl_days=number("ENV_TTL_DAYS", 7.0, 0.01, 365.0, float),
            env_budget_bytes=number("ENV_BUDGET_MIB", 10240, 1, 4194304) * _MIB,
            min_free_bytes=number("MIN_FREE_MIB", 2048, 1, 4194304) * _MIB)


@dataclass(frozen=True)
class ImageInfo:
    ref: str
    image_id: str
    digest: str | None
    platform: str
    python: str
    available_pythons: tuple[dict[str, str], ...] = ()


def load_config_file(path: str) -> dict[str, str]:
    """Read runner assignments (REMOTEGEAR_RUNNER_*, or legacy ODYTOR_RUNNER_* / GIT_PLUS_RUNNER_*) from a root-owned file.

    Anything else, or a writable file, is refused. Keys are returned under their REMOTEGEAR_ names; the same setting
    under multiple spellings with different values is refused.
    """
    info = os.stat(path)
    if info.st_uid != 0 or info.st_mode & 0o022:
        raise SetupError("config", "The runner configuration file must be owned by root and not group/world writable.")
    raw: dict[str, str] = {}
    for number, line in enumerate(Path(path).read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"(?:REMOTEGEAR|ODYTOR|GIT_PLUS)_RUNNER_[A-Z_]+", key.strip()):
            raise SetupError("config", f"Invalid runner configuration line {number}.")
        raw[key.strip()] = value.strip().strip("'\"")
    try:
        return with_prefix(raw, "RUNNER_")
    except EnvConflictError as exc:
        raise SetupError("config", str(exc)) from exc


def _runtime_config() -> RunnerConfig:
    """Process environment, overlaid by the optional root-owned file named by REMOTEGEAR_RUNNER_CONFIG."""
    try:
        path = lookup("RUNNER_CONFIG")
    except EnvConflictError as exc:
        raise SetupError("config", str(exc)) from exc
    if not path:
        return RunnerConfig.load()
    try:
        # file values take precedence over the process environment, as before; a same-setting conflict across
        # spellings is resolved by lookup() inside RunnerConfig.load
        env = {k: v for k, v in os.environ.items() if not k.startswith(("REMOTEGEAR_RUNNER_", "ODYTOR_RUNNER_", "GIT_PLUS_RUNNER_"))}
        return RunnerConfig.load({**env, **with_prefix(os.environ, "RUNNER_"), **load_config_file(path)})
    except OSError as exc:
        raise SetupError("config", f"Cannot read the runner configuration file: {exc.strerror}.") from exc


def _engine(cfg: RunnerConfig, *args: str, timeout: float = 60, max_stdout: int = 65536):
    env = {k: os.environ[k] for k in ("PATH", "HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LANG") if k in os.environ}
    return run_bounded([cfg.engine, *args], env=env, timeout=timeout, max_stdout=max_stdout)


_DISCOVER_PYTHONS_SCRIPT = (
    "import glob,json,os,platform,shutil,subprocess\n"
    "seen={}\n"
    "cands=[shutil.which('python'),shutil.which('python3')]\n"
    "for p in sorted(glob.glob('/usr/bin/python3.*')+glob.glob('/usr/local/bin/python3.*')+glob.glob('/opt/python/*/bin/python3*')):\n"
    "    cands.append(p)\n"
    "out=[]\n"
    "for c in cands:\n"
    "    if not c or not os.path.isfile(c) or not os.access(c,os.X_OK):\n"
    "        continue\n"
    "    rp=os.path.realpath(c)\n"
    "    if rp in seen:\n"
    "        continue\n"
    "    try:\n"
    "        r=subprocess.run([c,'-c','import platform;print(platform.python_version())'],capture_output=True,text=True,timeout=5)\n"
    "        v=r.stdout.strip()\n"
    "        if r.returncode==0 and v.startswith('3.'):\n"
    "            seen[rp]=v\n"
    "            out.append({'version':v,'path':c,'realpath':rp})\n"
    "    except Exception:\n"
    "        pass\n"
    "print(json.dumps({'default':platform.python_version(),'pythons':out}))\n"
)


def resolve_image(cfg: RunnerConfig) -> ImageInfo:
    result = _engine(cfg, "image", "inspect", "--format",
                     "{{.Id}}|{{.Digest}}|{{.Architecture}}|{{.Os}}|{{json .RepoDigests}}", cfg.image)
    if result.returncode != 0:
        raise SetupError("image", "The pinned runner image is not available locally; load it by digest.",
                         {"stderr": result.stderr_tail.decode("utf-8", "replace")[-300:]})
    image_id, digest, arch, os_name, repo_digests = result.stdout.decode().strip().split("|", 4)
    known = {digest, *[d.split("@")[-1] for d in json.loads(repo_digests or "[]")]}
    pin = _PIN_DIGEST.fullmatch(cfg.image)
    if pin:
        if f"sha256:{pin[1]}" not in known:
            raise SetupError("image", "The local image does not match the pinned digest.")
    elif _PIN_ID.fullmatch(cfg.image)[1] != image_id.removeprefix("sha256:"):
        raise SetupError("image", "The local image does not match the pinned image ID.")
    image_id = image_id.removeprefix("sha256:")
    cache = cfg.root / f"image-{image_id}-v2.json"
    try:
        cached = json.loads(cache.read_text())
        python = cached["python"]
        pythons = tuple(cached.get("pythons") or ())
    except (OSError, ValueError, KeyError):
        probe = _engine(cfg, "run", "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
                        "--security-opt=no-new-privileges", "--user", "65534:65534", "--entrypoint", "python", image_id,
                        "-c", _DISCOVER_PYTHONS_SCRIPT, timeout=60)
        raw_out = probe.stdout.decode().strip()
        try:
            parsed = json.loads(raw_out.splitlines()[-1]) if raw_out else {}
        except ValueError:
            parsed = {}
        python = str(parsed.get("default") or "")
        pythons = tuple(
            {"version": str(p["version"]), "path": str(p["path"])}
            for p in (parsed.get("pythons") or [])
            if isinstance(p, dict) and re.fullmatch(r"3\.\d+\.\d+", str(p.get("version") or "")) and isinstance(p.get("path"), str)
        )
        if probe.returncode != 0 or not re.fullmatch(r"3\.\d+\.\d+", python):
            raise SetupError("image", "The runner image has no usable Python interpreter.")
        cfg.root.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"python": python, "pythons": list(pythons)}))
    return ImageInfo(cfg.image, image_id, digest or None, f"{os_name}/{arch}", python, pythons)


def _select_python(image: ImageInfo, *, required_python: str = "", requested_python: str = "") -> tuple[str, str]:
    """Select an approved preinstalled Python interpreter matching repository/policy requirements."""
    from remotegear.profile import python_version_matches

    candidates = list(image.available_pythons) or [{"version": image.python, "path": "python"}]

    def _matches(ver: str) -> bool:
        if required_python and not python_version_matches(ver, required_python):
            return False
        if requested_python:
            req = requested_python.strip()
            if req and req != "auto":
                spec = f"=={req}.*" if re.fullmatch(r"3\.\d+", req) else (f"=={req}" if re.fullmatch(r"3\.\d+\.\d+", req) else req)
                if not python_version_matches(ver, spec):
                    return False
        return True

    matching = [c for c in candidates if _matches(c["version"])]
    if not matching:
        available = [c["version"] for c in candidates]
        raise SetupError(
            "runtime_incompatible",
            f"No preinstalled Python interpreter satisfies required='{required_python or 'any'}' "
            f"requested='{requested_python or 'default'}' (available: {', '.join(available)}).",
            {
                "required_python": required_python or None,
                "requested_python": requested_python or None,
                "available_pythons": candidates,
            },
        )
    # Prefer the image default when it matches; otherwise pick the highest matching preinstalled version.
    for c in matching:
        if c["version"] == image.python:
            return c["version"], c["path"]
    best = max(matching, key=lambda c: tuple(int(x) for x in c["version"].split(".")[:3]))
    return best["version"], best["path"]


def _write(path: Path, data: bytes | str, mode: int = 0o644) -> None:
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    os.chmod(path, mode)


def _effective_limits(cfg: RunnerConfig, job: dict) -> dict:
    """Profile-specific container resource limits (RG-306), strictly capped by runner host ceilings."""
    kind = job.get("kind", "pytest")
    if kind in {"syntax", "linter", "docs_validate"}:
        mem = min(cfg.memory_mib, 512)
        cpus = min(cfg.cpus, 1.0)
        pids = min(cfg.pids, 128)
        work = min(cfg.work_mib, 512)
        tier = "lightweight"
    elif kind in {"builder", "c_test", "browser", "playwright_spec"}:
        mem, cpus, pids, work = cfg.memory_mib, cfg.cpus, cfg.pids, cfg.work_mib
        tier = "heavy"
    else:
        mem, cpus, pids, work = cfg.memory_mib, cfg.cpus, cfg.pids, cfg.work_mib
        tier = "standard"
    requested_mem = job.get("memory_mib")
    if type(requested_mem) is int and requested_mem >= 128:
        mem = min(requested_mem, cfg.memory_mib)
    return {"tier": tier, "memory_mib": mem, "cpus": cpus, "pids": pids, "work_mib": work, "tmp_mib": cfg.tmp_mib}


def _container_args(cfg: RunnerConfig, name: str, image: ImageInfo, *, test: bool, mounts: list[str], workspace: str,
                    timeout: int, memory_mib: int, tmpfs: list[str], env: dict[str, str], command: list[str],
                    cpus: float | None = None, pids: int | None = None) -> list[str]:
    eff_cpus = cfg.cpus if cpus is None else min(cpus, cfg.cpus)
    eff_pids = cfg.pids if pids is None else min(pids, cfg.pids)
    args = [cfg.engine, "run", "--rm", "--name", name, "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", f"--pids-limit={eff_pids}", f"--memory={memory_mib}m",
            f"--memory-swap={memory_mib}m", f"--cpus={eff_cpus}", "--ulimit=nofile=4096:4096", "--ulimit=core=0",
            f"--timeout={timeout}", f"--label={LABEL_ROOT}={_root_tag(cfg.root)}", f"--label={LABEL_WORKSPACE}={workspace}",
            "--entrypoint", "python", "--workdir", WORK_DIR if test else "/tmp"]
    if test:
        args += ["--user", "65534:65534"]
    for mount in mounts:
        args += ["-v", mount]
    for spec in tmpfs:
        args += ["--tmpfs", spec]
    for key, value in env.items():
        args += ["-e", f"{key}={value}"]
    return args + [image.image_id, *command]


def _resolve_validated_endpoints(host: str, port: int) -> list[tuple[int, int, int, tuple]]:
    """Resolve `host` on the runner host and reject if any returned IP is forbidden or non-global."""
    if not host or "%" in host:
        raise PermissionError("Invalid hostname.")
    try:
        ipaddress.ip_address(host)
        raise PermissionError("IP literals are not permitted.")
    except ValueError:
        pass
    try:
        socket.inet_aton(host)
        raise PermissionError("Numeric IPv4 literals are not permitted.")
    except OSError:
        pass
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise PermissionError(f"DNS resolution failed for '{host}'.") from exc
    if not infos:
        raise PermissionError(f"DNS returned no addresses for '{host}'.")
    validated: list[tuple[int, int, int, tuple]] = []
    for family, socktype, proto, _canon, sockaddr in infos:
        addr = sockaddr[0]
        if "%" in addr:
            raise PermissionError("Scoped IPv6 addresses are not permitted.")
        ip = ipaddress.ip_address(addr)
        if is_forbidden_ip(ip):
            raise PermissionError(f"Host '{host}' resolved to forbidden IP '{addr}'.")
        validated.append((family, socktype, proto, sockaddr))
    validated.sort(key=lambda item: 0 if item[0] == socket.AF_INET else 1)
    return validated


class _EgressAllowlistProxy:
    """Host-side HTTP CONNECT allowlist proxy bound to a Unix socket for --network=none dependency prep."""

    def __init__(self, sock_path: Path, allowed_hosts: frozenset[str], allowed_ports: frozenset[int] = frozenset({443})) -> None:
        self.sock_path = sock_path
        self.allowed_hosts = frozenset(h.lower().rstrip(".") for h in allowed_hosts if h)
        self.allowed_ports = allowed_ports
        self._stop = threading.Event()
        self._srv: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._workers: list[threading.Thread] = []
        self._lock = threading.Lock()

    def __enter__(self) -> _EgressAllowlistProxy:
        self.sock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        os.chmod(self.sock_path.parent, 0o755)
        self.sock_path.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.sock_path))
        os.chmod(self.sock_path, 0o600)
        srv.listen(64)
        srv.settimeout(0.5)
        self._srv = srv
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        if self._srv is not None:
            with contextlib.suppress(OSError):
                self._srv.close()
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=3)
        with self._lock:
            workers = list(self._workers)
        for t in workers:
            t.join(timeout=2)
        with contextlib.suppress(OSError):
            self.sock_path.unlink(missing_ok=True)

    def _accept_loop(self) -> None:
        assert self._srv is not None
        while not self._stop.is_set():
            try:
                client, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_client, args=(client,), daemon=True)
            with self._lock:
                self._workers = [w for w in self._workers if w.is_alive()]
                self._workers.append(t)
            t.start()

    def _connect_allowed(self, host: str, port: int) -> socket.socket:
        norm = host.lower().rstrip(".")
        if port not in self.allowed_ports or norm not in self.allowed_hosts:
            raise PermissionError(f"Destination '{norm}:{port}' is not in the egress allowlist.")
        endpoints = _resolve_validated_endpoints(norm, port)
        last_exc: OSError | None = None
        for family, socktype, proto, sockaddr in endpoints:
            sock = socket.socket(family, socktype, proto)
            try:
                sock.settimeout(15)
                sock.connect(sockaddr)
                sock.settimeout(None)
                return sock
            except OSError as exc:
                last_exc = exc
                sock.close()
        raise last_exc or OSError(f"Could not connect to '{norm}:{port}'.")

    def _handle_client(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            client.settimeout(10)
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                chunk = client.recv(4096)
                if not chunk:
                    return
                buf.extend(chunk)
                if len(buf) > 8192:
                    client.sendall(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
                    return
            head, _, tail = bytes(buf).partition(b"\r\n\r\n")
            req_line = head.split(b"\r\n", 1)[0].decode("ascii", "replace")
            parts = req_line.split(" ")
            if len(parts) != 3 or parts[0].upper() != "CONNECT" or not parts[2].startswith("HTTP/1."):
                client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return
            target = parts[1]
            if "[" in target or "]" in target or any(ord(c) <= 0x20 for c in target):
                client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return
            host, sep, port_str = target.rpartition(":")
            if not sep or not host or not port_str.isdigit():
                client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return
            upstream = self._connect_allowed(host, int(port_str))
            client.settimeout(None)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if tail:
                upstream.sendall(tail)
            self._relay(client, upstream)
        except PermissionError:
            with contextlib.suppress(OSError):
                client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
        except OSError:
            with contextlib.suppress(OSError):
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
        finally:
            with contextlib.suppress(OSError):
                client.close()
            if upstream is not None:
                with contextlib.suppress(OSError):
                    upstream.close()

    def _relay(self, a: socket.socket, b: socket.socket) -> None:
        sockets = [a, b]
        while not self._stop.is_set():
            readable, _, exceptional = select.select(sockets, [], sockets, 0.5)
            if exceptional:
                break
            for src in readable:
                dst = b if src is a else a
                data = src.recv(65536)
                if not data:
                    return
                dst.sendall(data)


def _parse_report(stdout: bytes) -> dict | None:
    for line in reversed(stdout.decode("utf-8", "replace").splitlines()):
        for mark in (MARK, *LEGACY_MARKS):
            if line.startswith(mark):
                try:
                    value = json.loads(line[len(mark):])
                except ValueError:
                    return None
                return value if isinstance(value, dict) else None
    return None


def _kill_container(cfg: RunnerConfig, name: str) -> None:
    try:
        _engine(cfg, "rm", "-f", "-t", "0", name, timeout=30)
    except Exception:
        pass


def _forward_stderr_progress(line: str) -> None:
    for prefix in (PROGRESS_PREFIX, *LEGACY_PROGRESS_PREFIXES):
        if line.startswith(prefix):
            sys.stderr.write(PROGRESS_PREFIX + line[len(prefix):] + "\n")
            sys.stderr.flush()
            return


def _run_container(cfg: RunnerConfig, name: str, args: list[str], timeout: float, *,
                   max_stdout: int = MAX_REPORT_BYTES) -> tuple[object, float]:
    started = time.monotonic()
    env = {k: os.environ[k] for k in ("PATH", "HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LANG") if k in os.environ}
    try:
        result = run_bounded(args, env=env, timeout=timeout, max_stdout=max_stdout,
                             on_stderr_line=_forward_stderr_progress)
    finally:
        _kill_container(cfg, name)
    return result, round(time.monotonic() - started, 3)


def _oom_from_outcome(result) -> bool:
    stderr = result.stderr_tail.decode("utf-8", "replace").lower() if getattr(result, "stderr_tail", None) else ""
    return getattr(result, "returncode", None) in (137, -9) or "oom" in stderr or "out of memory" in stderr


def _prepare(
    cfg: RunnerConfig,
    job_id: str,
    image: ImageInfo,
    requirements: str,
    job_dir: Path,
    *,
    python_exe: str = "python",
    python_ver: str = "",
    only_binary: bool = True,
    allowed_sdist_packages: tuple[str, ...] | list[str] = (),
    sdist_build_requirements: str = "",
    manager: str = "auto",
    require_pytest: bool = True,
    cache_key: str = "",
    spec_sha: str = "",
    manifest_identity: dict | None = None,
):
    def build(tmp: Path) -> dict:
        sys.stderr.write(PROGRESS_PREFIX + json.dumps({"type": "phase", "phase": "preparing_dependencies", "message": "Preparing Python dependency environment"}) + "\n")
        sys.stderr.flush()
        prep = job_dir / "prep"
        prep.mkdir(mode=0o755)
        os.chmod(prep, 0o755)
        _write(prep / "requirements.txt", requirements)
        if sdist_build_requirements:
            _write(prep / "sdist-build-requirements.txt", sdist_build_requirements)
        _write(prep / "job.json", json.dumps({
            "timeout": cfg.prep_timeout,
            "python_executable": python_exe,
            "only_binary": bool(only_binary),
            "allowed_sdist_packages": list(allowed_sdist_packages),
            "manager": manager,
            "require_pytest": bool(require_pytest),
        }))
        _write(prep / "harness.py", Path(__file__).with_name("harness.py").read_bytes())
        env = {"PIP_INDEX_URL": cfg.pip_index_url} if cfg.pip_index_url else {}
        allowed_hosts = {"pypi.org", "files.pythonhosted.org"}
        if cfg.pip_index_url:
            try:
                pip_host = _validate_https_host(cfg.pip_index_url, label="REMOTEGEAR_RUNNER_PIP_INDEX_URL")
            except ProfileError as exc:
                raise dep_cache.EnvPreparationError(str(exc)) from exc
            allowed_hosts = {pip_host, "files.pythonhosted.org"}
        name = f"rg-prep-{job_dir.name[4:]}"
        with tempfile.TemporaryDirectory(prefix="rgpx-") as short_dir:
            proxy_dir = Path(short_dir)
            args = _container_args(cfg, name, image, test=False, workspace=job_dir.name,
                                   mounts=[f"{prep}:{INPUT_DIR}:ro", f"{tmp}:{ENV_DIR}:rw", f"{proxy_dir}:/proxy:rw"],
                                   timeout=cfg.prep_timeout + 60, memory_mib=cfg.memory_mib, env=env,
                                   tmpfs=[f"/tmp:rw,nosuid,nodev,exec,size={cfg.tmp_mib * 2}m"],
                                   command=[f"{INPUT_DIR}/harness.py", "prep"])
            with _EgressAllowlistProxy(proxy_dir / "egress.sock", frozenset(allowed_hosts)):
                result, _ = _run_container(cfg, name, args, cfg.prep_timeout + 90, max_stdout=MAX_ARTIFACT_REPORT_BYTES)
        report = _parse_report(result.stdout)
        if result.timed_out or report is None or report.get("exit") != 0:
            oom_killed = _oom_from_outcome(result)
            eng_err = result.stderr_tail.decode("utf-8", "replace")
            rep_tail = str((report or {}).get("output_tail") or "")
            raw_tail = rep_tail or eng_err
            log_obj = (report or {}).get("log")
            if not isinstance(log_obj, dict) and raw_tail:
                log_obj = {"head": raw_tail[:4096], "tail": raw_tail[-8192:], "total_bytes": len(raw_tail.encode("utf-8", "replace")), "truncated": False}
            detail = {
                "exit": (report or {}).get("exit", result.returncode),
                "timed_out": bool(result.timed_out or (report or {}).get("timed_out")),
                "oom_killed": oom_killed,
                "resource_exhausted": bool(oom_killed or "no space left on device" in (raw_tail + eng_err).lower()),
                "phase": (report or {}).get("phase") or "preparing_python_dependencies",
                "command": (report or {}).get("command") or [],
                "python": (report or {}).get("python") or python_ver or image.python,
                "interpreter_path": (report or {}).get("interpreter_path") or python_exe,
                "manager": (report or {}).get("manager") or manager,
                "cache_key": cache_key,
                "requirements_sha256": spec_sha,
                "manifest_identity": manifest_identity or {},
                "error_summary": (report or {}).get("error_summary") or "",
                "output_tail": raw_tail[-4096:],
                **({"log": log_obj} if isinstance(log_obj, dict) else {}),
                **({"artifacts": report["artifacts"]} if isinstance((report or {}).get("artifacts"), list) else {}),
            }
            msg = "Dependency preparation timed out." if detail["timed_out"] else (
                "Dependency preparation exceeded memory/resource limits." if detail["resource_exhausted"]
                else "Dependency preparation failed."
            )
            raise dep_cache.EnvPreparationError(msg, detail)
        return {
            "python": report.get("python"),
            "interpreter_path": report.get("interpreter_path") or python_exe,
            "manager": report.get("manager") or manager,
            "machine": report.get("machine"),
        }
    return build


def _prepare_node(cfg: RunnerConfig, job_id: str, image: ImageInfo, node_deps: dict, job_dir: Path,
                  *, cache_key: str = "", spec_sha: str = ""):
    def build(tmp: Path) -> dict:
        sys.stderr.write(PROGRESS_PREFIX + json.dumps({"type": "phase", "phase": "preparing_dependencies", "message": f"Preparing {node_deps['manager']} dependency environment"}) + "\n")
        sys.stderr.flush()
        prep = job_dir / "prep-node"
        prep.mkdir(mode=0o755)
        os.chmod(prep, 0o755)
        _write(prep / "package.json", node_deps["package_json"])
        _write(prep / node_deps["lockfile_name"], node_deps["lockfile"])
        _write(prep / "job.json", json.dumps({
            "timeout": cfg.prep_timeout,
            "manager": node_deps["manager"],
            "lockfile_name": node_deps["lockfile_name"],
            "allow_lifecycle_scripts": bool(node_deps.get("allow_lifecycle_scripts", False)),
            "registry_url": node_deps.get("registry_url"),
        }))
        _write(prep / "harness.py", Path(__file__).with_name("harness.py").read_bytes())
        reg_url = node_deps.get("registry_url")
        allowed_hosts = {_validate_https_host(reg_url, label="node-deps.registry_url")} if reg_url else {"registry.npmjs.org"}
        name = f"rg-prep-{job_dir.name[4:]}"
        with tempfile.TemporaryDirectory(prefix="rgpx-") as short_dir:
            proxy_dir = Path(short_dir)
            args = _container_args(cfg, name, image, test=False, workspace=job_dir.name,
                                   mounts=[f"{prep}:{INPUT_DIR}:ro", f"{tmp}:{ENV_DIR}:rw", f"{proxy_dir}:/proxy:rw"],
                                   timeout=cfg.prep_timeout + 60, memory_mib=cfg.memory_mib, env={},
                                   tmpfs=[f"/tmp:rw,nosuid,nodev,exec,size={cfg.tmp_mib * 2}m"],
                                   command=[f"{INPUT_DIR}/harness.py", "prep-node"])
            with _EgressAllowlistProxy(proxy_dir / "egress.sock", frozenset(allowed_hosts)):
                result, _ = _run_container(cfg, name, args, cfg.prep_timeout + 90, max_stdout=MAX_ARTIFACT_REPORT_BYTES)
        report = _parse_report(result.stdout)
        if result.timed_out or report is None or report.get("exit") != 0:
            oom_killed = _oom_from_outcome(result)
            eng_err = result.stderr_tail.decode("utf-8", "replace")
            rep_tail = str((report or {}).get("output_tail") or "")
            raw_tail = rep_tail or eng_err
            log_obj = (report or {}).get("log")
            if not isinstance(log_obj, dict) and raw_tail:
                log_obj = {"head": raw_tail[:4096], "tail": raw_tail[-8192:], "total_bytes": len(raw_tail.encode("utf-8", "replace")), "truncated": False}
            detail = {
                "exit": (report or {}).get("exit", result.returncode),
                "timed_out": bool(result.timed_out or (report or {}).get("timed_out")),
                "oom_killed": oom_killed,
                "resource_exhausted": bool(oom_killed or "no space left on device" in (raw_tail + eng_err).lower()),
                "phase": (report or {}).get("phase") or "preparing_node_dependencies",
                "command": (report or {}).get("command") or [],
                "manager": node_deps["manager"],
                "cache_key": cache_key,
                "requirements_sha256": spec_sha,
                "error_summary": (report or {}).get("error_summary") or "",
                "output_tail": raw_tail[-4096:],
                **({"log": log_obj} if isinstance(log_obj, dict) else {}),
                **({"artifacts": report["artifacts"]} if isinstance((report or {}).get("artifacts"), list) else {}),
            }
            raise dep_cache.EnvPreparationError(
                f"Node ({node_deps['manager']}) dependency preparation failed.",
                detail)
        return {"node": report.get("node"), "manager": node_deps["manager"], "machine": report.get("machine")}
    return build


class FdReader:
    """Blocking reads from a pipe with one overall deadline, so a stalled client cannot hold a workspace."""

    def __init__(self, fd: int, deadline_seconds: float) -> None:
        self.fd, self.deadline = fd, time.monotonic() + deadline_seconds

    def read(self, count: int) -> bytes:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or not select.select([self.fd], [], [], remaining)[0]:
            raise SetupError("frame", "Timed out waiting for the job frame.")
        return os.read(self.fd, min(count, _MIB))


def _read_exact(stream, count: int) -> bytes:
    data = bytearray()
    while len(data) < count:
        chunk = stream.read(count - len(data))
        if not chunk:
            raise SetupError("frame", "Truncated job frame.")
        data += chunk
    return bytes(data)


def read_job(stream, cfg: RunnerConfig, source: Path) -> dict:
    """Frame: 4-byte header length, JSON header, 8-byte artifact length, tar artifact."""
    size = int.from_bytes(_read_exact(stream, 4), "big")
    if not 0 < size <= MAX_HEADER_BYTES:
        raise SetupError("frame", "Invalid job header size.")
    try:
        header = json.loads(_read_exact(stream, size))
    except ValueError as exc:
        raise SetupError("frame", "Job header is not valid JSON.") from exc
    length = int.from_bytes(_read_exact(stream, 8), "big")
    if length > cfg.max_source_bytes:
        raise SetupError("validation", "Source artifact exceeds the runner limit.")
    if length:
        free = shutil.disk_usage(source.parent).free
        if free < cfg.min_free_bytes + length:
            raise SetupError("resources", "Insufficient free disk space to stage the source artifact.",
                             {"free_bytes": free, "minimum_free_bytes": cfg.min_free_bytes, "source_bytes": length})
    remaining = length
    with source.open("wb") as handle:
        while remaining:
            chunk = _read_exact(stream, min(remaining, _MIB))
            handle.write(chunk)
            remaining -= len(chunk)
    return header


def _validate_node_deps_header(raw: object) -> dict | None:
    if raw is None:
        return None
    from remotegear.profile import validate_node_deps_spec, validate_repo_path
    if not isinstance(raw, dict):
        raise ProfileError("Invalid node_deps specification.")
    spec = validate_node_deps_spec(
        raw.get("manager", ""),
        raw.get("package_json", ""),
        raw.get("lockfile", ""),
        registry_url=raw.get("registry_url"),
        allow_lifecycle_scripts=bool(raw.get("allow_lifecycle_scripts", False)),
    )
    subdir = raw.get("subdir")
    if subdir not in (None, "", "."):
        spec["subdir"] = validate_repo_path(subdir)
    return spec


def _validate_python_deps_header(raw: object) -> dict | None:
    from remotegear.profile import validate_sdist_package_list

    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ProfileError("Invalid python_deps specification.")
    source = raw.get("source", "policy")
    if source not in {"policy", "repo"}:
        raise ProfileError("python_deps.source must be 'policy' or 'repo'.")
    manager = raw.get("manager", "auto")
    if manager not in {"auto", "pip", "uv"}:
        raise ProfileError("python_deps.manager must be 'auto', 'pip', or 'uv'.")
    groups = raw.get("groups") or []
    extras = raw.get("extras") or []
    if not isinstance(groups, list) or any(not isinstance(g, str) or not g.strip() for g in groups):
        raise ProfileError("Invalid python_deps.groups.")
    if not isinstance(extras, list) or any(not isinstance(e, str) or not e.strip() for e in extras):
        raise ProfileError("Invalid python_deps.extras.")
    allow_sdist = bool(raw.get("allow_source_distributions", False))
    sdist_pkgs = validate_sdist_package_list(raw.get("allowed_sdist_packages"))
    if sdist_pkgs and not allow_sdist:
        raise ProfileError("python_deps.allowed_sdist_packages requires allow_source_distributions=true.")
    if "only_binary" in raw:
        only_bin = bool(raw["only_binary"])
        if not only_bin and not allow_sdist:
            raise ProfileError("python_deps.only_binary=false requires allow_source_distributions=true.")
    else:
        only_bin = not allow_sdist
    py_ver = raw.get("python_version")
    if py_ver is not None and (not isinstance(py_ver, str) or len(py_ver) > 40):
        raise ProfileError("Invalid python_deps.python_version.")
    req_py = raw.get("requires_python")
    if req_py is not None and (not isinstance(req_py, str) or len(req_py) > 64):
        raise ProfileError("Invalid python_deps.requires_python.")
    build_req_sha = str(raw.get("build_requirements_sha256") or "")
    sdist_reqs = ""
    if not only_bin:
        sdist_reqs = validate_requirements(
            raw.get("sdist_build_requirements"), require_pytest=False, require_hashes=True,
        )
    return {
        "source": source,
        "kind": str(raw.get("kind") or ("uv_lock" if source == "repo" else "requirements")),
        "groups": [g.strip() for g in groups],
        "extras": [e.strip() for e in extras],
        "only_binary": only_bin,
        "allow_source_distributions": allow_sdist,
        "allowed_sdist_packages": list(sdist_pkgs),
        "manager": manager,
        "python_version": py_ver.strip() if isinstance(py_ver, str) and py_ver.strip() else None,
        "requires_python": req_py.strip() if isinstance(req_py, str) and req_py.strip() else "",
        "require_pytest": bool(raw.get("require_pytest", True)),
        "build_requirements_sha256": build_req_sha,
        "sdist_build_requirements": sdist_reqs,
        "sha256": str(raw.get("sha256") or ""),
    }


def _extract_repo_uv_lock_deps(source_tar: Path, pd_cfg: dict, *, pip_index_url: str | None = None) -> dict:
    """Safely extract ONLY pyproject.toml and uv.lock from source.tar (regular files, bounded) and validate."""
    import tarfile
    from remotegear.profile import MAX_PYTHON_LOCKFILE_BYTES, MAX_REQUIREMENT_BYTES, validate_uv_lock_spec

    wanted = {"pyproject.toml": MAX_REQUIREMENT_BYTES, "uv.lock": MAX_PYTHON_LOCKFILE_BYTES}
    found: dict[str, str] = {}
    with tarfile.open(source_tar, "r:*") as tf:
        for member in tf:
            norm = member.name.lstrip("./")
            if norm not in wanted:
                continue
            if not member.isreg() or member.issym() or member.islnk():
                raise SetupError("validation", f"'{norm}' in source archive must be a regular file.")
            if member.size > wanted[norm]:
                raise SetupError("validation", f"'{norm}' exceeds the size limit.")
            fh = tf.extractfile(member)
            if fh is None:
                continue
            raw_bytes = fh.read(wanted[norm] + 1)
            if len(raw_bytes) > wanted[norm]:
                raise SetupError("validation", f"'{norm}' exceeds the size limit.")
            try:
                found[norm] = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise SetupError("validation", f"'{norm}' is not valid UTF-8.") from exc
            if len(found) == 2:
                break
    if "pyproject.toml" not in found or "uv.lock" not in found:
        raise SetupError("validation", "Repository python-deps source='repo' requires both pyproject.toml and uv.lock in the workspace tree.")
    try:
        return validate_uv_lock_spec(
            found["pyproject.toml"],
            found["uv.lock"],
            groups=tuple(pd_cfg.get("groups") or ()),
            extras=tuple(pd_cfg.get("extras") or ()),
            only_binary=pd_cfg.get("only_binary"),
            allow_source_distributions=bool(pd_cfg.get("allow_source_distributions", False)),
            allowed_sdist_packages=tuple(pd_cfg.get("allowed_sdist_packages") or ()),
            manager=pd_cfg.get("manager", "auto"),
            python_version=pd_cfg.get("python_version"),
            pip_index_url=pip_index_url,
            require_pytest=bool(pd_cfg.get("require_pytest", True)),
        )
    except ProfileError as exc:
        raise SetupError("validation", str(exc)) from exc


_BUILD_CACHE_KEY_RE = re.compile(r"^[0-9a-f]{32,64}$")


def _validate_build_cache_fields(header: dict, job: dict) -> None:
    bck = header.get("build_cache_key")
    if bck is not None:
        if not isinstance(bck, str) or not _BUILD_CACHE_KEY_RE.fullmatch(bck):
            raise ProfileError("Invalid build_cache_key.")
        job["build_cache_key"] = bck
        job["reset_build_cache"] = bool(header.get("reset_build_cache", False))


def validate_header(cfg: RunnerConfig, header: object) -> dict:
    """Re-validate a job from scratch: the runner never trusts that the control plane already did."""
    from remotegear.profile import (
        MAX_EXEC_STEPS,
        validate_argv_list,
        validate_env_vars,
        validate_pytest_extra_args,
        validate_repo_path,
        validate_service_env_aliases,
        validate_services,
    )
    try:
        if not isinstance(header, dict) or header.get("schema") != SCHEMA:
            raise ProfileError("Unsupported job schema.")
        if not is_job_id(header.get("job_id")) or not is_repo(header.get("repo")):
            raise ProfileError("Invalid job or repository identifier.")
        spec = REGISTRY.get(header.get("profile")) if isinstance(header.get("profile"), str) else None
        if spec is None or header.get("profile_version") != spec.version:
            raise ProfileError("Unsupported profile or profile version.")
        timeout = header.get("timeout_seconds")
        if type(timeout) is not int or not 1 <= timeout <= cfg.max_timeout:
            raise ProfileError("Timeout is outside the runner limit.")
        job = {"job_id": header["job_id"], "repo": header["repo"], "timeout": timeout, "profile": spec.name, "kind": spec.kind}
        _validate_build_cache_fields(header, job)
        job["reset_dep_cache"] = bool(header.get("reset_dep_cache", False))
        job["python_deps"] = _validate_python_deps_header(header.get("python_deps"))
        raw_pcfg = header.get("profile_cfg")
        if isinstance(raw_pcfg, dict):
            cleaned_pcfg: dict = {}
            if isinstance(raw_pcfg.get("tool"), str) and raw_pcfg["tool"] in {"mypy", "ty", "pyright", "ruff"}:
                cleaned_pcfg["tool"] = raw_pcfg["tool"]
            if "argv" in raw_pcfg and raw_pcfg["argv"]:
                cleaned_pcfg["argv"] = list(validate_argv_list(raw_pcfg["argv"]))
            if "needs_env" in raw_pcfg:
                cleaned_pcfg["needs_env"] = bool(raw_pcfg["needs_env"])
            if spec.kind == "builder" and "verify_import" in raw_pcfg:
                from remotegear.profile import validate_build_import
                cleaned_pcfg["verify_import"] = validate_build_import(raw_pcfg["verify_import"])
            job["profile_cfg"] = cleaned_pcfg
        if spec.kind == "browser":
            try:
                job["serve"] = browser_spec.validate_serve(header.get("serve"))
                job["scenario"] = browser_spec.validate_scenario(header.get("scenario"), max_steps=browser_spec.MAX_SESSION_STEPS)
            except browser_spec.SpecError as exc:
                raise ProfileError(str(exc)) from exc
            req = header.get("requirements")
            if req:
                job["requirements"] = validate_requirements(req, require_pytest=False)
            return job
        dirs = header.get("test_dirs")
        if not isinstance(dirs, list) or not dirs or not all(isinstance(d, str) for d in dirs):
            raise ProfileError("Invalid test directories.")
        if spec.kind == "node_test":
            job["selectors"] = validate_node_selectors(header.get("selectors"), tuple(dirs))
            job["requirements"], job["overlay_paths"] = "", ()
            job["node_deps"] = _validate_node_deps_header(header.get("node_deps"))
            cwd = header.get("cwd", ".")
            job["cwd"] = "." if cwd in (None, "", ".") else validate_repo_path(cwd)
            return job
        if spec.kind == "playwright_spec":
            from remotegear.profile import PLAYWRIGHT_CONFIG_NAMES, validate_playwright_spec_selectors
            pw_cfg = header.get("playwright_spec") if isinstance(header.get("playwright_spec"), dict) else {}
            selected, parsed = validate_playwright_spec_selectors(
                header.get("selectors"),
                allowed_specs=tuple(pw_cfg.get("specs") or ()),
                allowed_dirs=tuple(pw_cfg.get("spec_dirs") or ()),
                test_dirs=tuple(dirs),
            )
            job["selectors"] = list(selected)
            launcher = pw_cfg.get("launcher")
            config = pw_cfg.get("config")
            job["playwright_spec"] = {
                "launcher": validate_repo_path(launcher) if launcher is not None else None,
                "config": validate_repo_path(config) if config is not None else None,
                "config_candidates": PLAYWRIGHT_CONFIG_NAMES,
                "parsed_selectors": parsed,
            }
            req = header.get("requirements")
            job["requirements"] = validate_requirements(req, require_pytest=False) if req else ""
            job["node_deps"] = _validate_node_deps_header(header.get("node_deps"))
            job["overlay_paths"] = ()
            return job
        if spec.kind in ("linter", "typechecker", "builder", "c_test", "syntax", "docs_validate"):
            from remotegear.profile import validate_path_selectors
            job["selectors"] = validate_path_selectors(header.get("selectors"))
            req = header.get("requirements")
            job["requirements"] = validate_requirements(req, require_pytest=False) if req else ""
            job["node_deps"] = _validate_node_deps_header(header.get("node_deps"))
            cwd = header.get("cwd", ".")
            job["cwd"] = "." if cwd in (None, "", ".") else validate_repo_path(cwd)
            job["env"] = validate_env_vars(header.get("env"), allow_unlisted=True)
            job["overlay_paths"] = ()
            return job
        if spec.kind in ("repo_task", "sandbox_exec"):
            from remotegear.profile import MAX_INLINE_SCRIPT_BYTES
            job["argv"] = list(validate_argv_list(header.get("argv")))
            cwd = header.get("cwd", ".")
            job["cwd"] = "." if cwd in (None, "", ".") else validate_repo_path(cwd)
            job["env"] = validate_env_vars(header.get("env"), allow_unlisted=True)
            job["services"] = list(validate_services(header.get("services")))
            job["service_env_aliases"] = validate_service_env_aliases(header.get("service_env_aliases"))
            raw_steps = header.get("steps")
            if raw_steps is not None:
                if not isinstance(raw_steps, list) or len(raw_steps) > MAX_EXEC_STEPS:
                    raise ProfileError(f"steps must be a list of at most {MAX_EXEC_STEPS} entries.")
                cleaned_steps = []
                for idx, st in enumerate(raw_steps):
                    if not isinstance(st, dict):
                        raise ProfileError(f"steps[{idx}] must be an object.")
                    st_argv = list(validate_argv_list(st.get("argv")))
                    st_cwd = st.get("cwd", job["cwd"])
                    st_cwd_clean = "." if st_cwd in (None, "", ".") else validate_repo_path(st_cwd)
                    st_env = validate_env_vars(st.get("env"), allow_unlisted=True)
                    cleaned_steps.append({
                        "name": str(st.get("name") or f"step-{idx + 1}")[:64],
                        "argv": st_argv,
                        "cwd": st_cwd_clean,
                        "env": st_env,
                        "continue_on_error": bool(st.get("continue_on_error", False)),
                    })
                job["steps"] = cleaned_steps
            if spec.kind == "repo_task":
                tname = header.get("task_name")
                if not isinstance(tname, str) or not tname:
                    raise ProfileError("repo-task requires task_name.")
                job["task_name"] = tname[:64]
                mem = header.get("memory_mib")
                if mem is not None:
                    if type(mem) is not int or not 128 <= mem <= cfg.memory_mib:
                        raise ProfileError("Task memory_mib exceeds runner limit.")
                    job["memory_mib"] = mem
            else:
                script = header.get("script")
                if script is not None:
                    if (not isinstance(script, dict) or script.get("language") not in {"python", "node"}
                            or not isinstance(script.get("content"), str) or "\0" in script["content"]
                            or len(script["content"].encode("utf-8", errors="replace")) > MAX_INLINE_SCRIPT_BYTES):
                        raise ProfileError("Invalid inline script in sandbox-exec header.")
                    job["script"] = script
            req = header.get("requirements")
            job["requirements"] = validate_requirements(req, require_pytest=False) if req else ""
            job["node_deps"] = _validate_node_deps_header(header.get("node_deps"))
            job["selectors"] = ()
            job["overlay_paths"] = ()
            return job
        selectors = validate_selectors(header.get("selectors"), tuple(dirs))
        extra_args = validate_pytest_extra_args(header.get("extra_args"))
        job["extra_args"] = list(extra_args)
        job["env"] = validate_env_vars(header.get("env"), allow_unlisted=True) if header.get("env") else {}
        req_raw = header.get("requirements")
        if job["python_deps"] and job["python_deps"].get("source") == "repo" and not req_raw:
            requirements = ""
        else:
            requirements = validate_requirements(req_raw)
        overlay = header.get("overlay_paths", [])
        if not isinstance(overlay, list) or len(overlay) > 20:
            raise ProfileError("Invalid overlay path list.")
        job.update(selectors=selectors, requirements=requirements, overlay_paths=tuple(validate_selector(p, tuple(dirs)) for p in overlay))
    except ProfileError as exc:
        raise SetupError("validation", str(exc)) from exc
    return job


def _run_job(cfg: RunnerConfig, job: dict, image: ImageInfo, env: dep_cache.EnvHandle, source: Path,
             job_dir: Path, result: dict) -> None:
    run = job_dir / "run"
    run.mkdir(mode=0o755)
    os.chmod(run, 0o755)
    os.replace(source, run / "source.tar")
    os.chmod(run / "source.tar", 0o644)
    argv = build_argv(job["selectors"], extra_args=tuple(job.get("extra_args") or ()))
    job_spec = {
        "argv": argv, "selectors": list(job["selectors"]), "overlay_paths": list(job["overlay_paths"]),
        "timeout": job["timeout"], "limits": {"files": 200000, "bytes": cfg.work_mib * _MIB},
        **({"python_executable": job["python_executable"]} if job.get("python_executable") else {}),
        **({"env": dict(job["env"])} if job.get("env") else {}),
    }
    _write(run / "job.json", json.dumps(job_spec))
    for name in ("harness.py", "pytest_report.py"):
        _write(run / name, Path(__file__).with_name(name).read_bytes())
    eff = _effective_limits(cfg, job)
    name = f"rg-run-{job_dir.name[4:]}"
    args = _container_args(
        cfg, name, image, test=True, workspace=job_dir.name, mounts=[f"{run}:{INPUT_DIR}:ro", f"{env.path}:{ENV_DIR}:ro"],
        timeout=job["timeout"] + 60, memory_mib=eff["memory_mib"], cpus=eff["cpus"], pids=eff["pids"],
        tmpfs=[f"/tmp:rw,nosuid,nodev,exec,size={eff['tmp_mib']}m", f"{WORK_DIR}:rw,nosuid,nodev,exec,size={eff['work_mib']}m"],
        env={}, command=[f"{INPUT_DIR}/harness.py", "test"])
    sys.stderr.write(PROGRESS_PREFIX + json.dumps({"type": "phase", "phase": "provisioning", "message": "Provisioning sandbox container"}) + "\n")
    sys.stderr.flush()
    outcome, seconds = _run_container(cfg, name, args, job["timeout"] + 90)
    result["sandbox"] = {
        "engine_exit_code": outcome.returncode, "timed_out": outcome.timed_out, "output_overflow": outcome.overflowed,
        "container_seconds": seconds, "engine_stderr_tail": outcome.stderr_tail.decode("utf-8", "replace")[-1024:],
        "limits": {"tier": eff["tier"], "cpus": eff["cpus"], "memory_mib": eff["memory_mib"], "pids": eff["pids"], "network": "none",
                   "work_tmpfs_mib": eff["work_mib"], "tmp_tmpfs_mib": eff["tmp_mib"], "timeout_seconds": job["timeout"],
                   "user": "65534:65534", "root_filesystem": "read-only", "capabilities": "none"}}
    result["report"] = _parse_report(outcome.stdout)


_TOOLS_PROBE_VERSION = 4
_KNOWN_TOOL_KEYS = frozenset({
    "python", "ruff", "mypy", "ty", "pyright", "uv", "python-build",
    "node", "npm", "npx", "pnpm", "eslint", "tsc",
    "playwright", "playwright-test", "chromium",
    "cmake", "make", "ctest", "compiler", "clang",
    "postgres", "pgvector", "redis", "poppler",
})

_TOOLS_SCRIPT = (
    "import glob,importlib.util,json,os,shutil\n"
    "out={'python':True}\n"
    "out['ruff']=bool(shutil.which('ruff') or importlib.util.find_spec('ruff'))\n"
    "out['mypy']=bool(shutil.which('mypy') or importlib.util.find_spec('mypy'))\n"
    "out['ty']=bool(shutil.which('ty') or importlib.util.find_spec('ty'))\n"
    "out['pyright']=bool(shutil.which('pyright') or importlib.util.find_spec('pyright'))\n"
    "out['uv']=bool(shutil.which('uv'))\n"
    "out['python-build']=bool(importlib.util.find_spec('build'))\n"
    "out['node']=bool(shutil.which('node'))\n"
    "out['npm']=bool(shutil.which('npm'))\n"
    "out['npx']=bool(shutil.which('npx'))\n"
    "out['pnpm']=bool(shutil.which('pnpm'))\n"
    "out['eslint']=bool(shutil.which('eslint'))\n"
    "out['tsc']=bool(shutil.which('tsc'))\n"
    "out['playwright']=bool(importlib.util.find_spec('playwright'))\n"
    "out['playwright-test']=os.path.isfile('/usr/local/lib/node_modules/@playwright/test/package.json')\n"
    "out['chromium']=bool(glob.glob(os.environ.get('PLAYWRIGHT_BROWSERS_PATH','/ms-playwright')+'/chromium-*'))\n"
    "out['cmake']=bool(shutil.which('cmake'))\n"
    "out['make']=bool(shutil.which('make'))\n"
    "out['ctest']=bool(shutil.which('ctest'))\n"
    "out['compiler']=bool(shutil.which('gcc') or shutil.which('clang') or shutil.which('cc'))\n"
    "out['clang']=bool(shutil.which('clang'))\n"
    "out['postgres']=bool(shutil.which('initdb') or glob.glob('/usr/lib/postgresql/*/bin/initdb'))\n"
    "out['pgvector']=bool(glob.glob('/usr/share/postgresql/*/extension/vector.control'))\n"
    "out['redis']=bool(shutil.which('redis-server'))\n"
    "out['poppler']=bool(shutil.which('pdftoppm') or shutil.which('pdftotext'))\n"
    "print(json.dumps(out))\n")


def image_tools(cfg: RunnerConfig, image: ImageInfo) -> dict:
    """What the pinned image can actually run (observed once per image, then cached); never guessed from configuration."""
    cache = cfg.root / f"image-{image.image_id}-tools-v{_TOOLS_PROBE_VERSION}.json"
    try:
        observed = json.loads(cache.read_text())
        if isinstance(observed, dict) and _KNOWN_TOOL_KEYS <= set(observed):
            return observed
    except (OSError, ValueError):
        pass
    probe_run = _engine(cfg, "run", "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
                        "--security-opt=no-new-privileges", "--user", "65534:65534", "--entrypoint", "python", image.image_id,
                        "-c", _TOOLS_SCRIPT, timeout=60)
    try:
        tools = json.loads(probe_run.stdout.decode().strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"python": True, "node": False, "playwright": False, "chromium": False, "observed": False}
    tools = {k: bool(v) for k, v in tools.items() if k in _KNOWN_TOOL_KEYS}
    cfg.root.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(tools))
    return tools


def profile_availability(tools: dict) -> dict:
    result: dict = {}
    for name, spec in REGISTRY.items():
        unobserved = [t for t in spec.tools if t not in tools]
        missing = [t for t in spec.tools if t in tools and not tools[t]]
        if missing:
            installed: bool | None = False
        elif unobserved:
            installed = None
        else:
            installed = True
        row: dict = {"version": spec.version, "kind": spec.kind, "installed": installed, "missing_tools": missing}
        if unobserved:
            row["unobserved_tools"] = unobserved
        result[name] = row
    return result


_BUILD_CACHE_MAX_ENTRY_BYTES = 512 * _MIB


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for root_dir, _dirs, files in os.walk(path, followlinks=False):
        for fname in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root_dir, fname)).st_size
    return total


def _rmtree_cache_dir(cfg: RunnerConfig, target: Path) -> None:
    """Remove a build-cache directory, including files owned by rootless container subuids."""
    if not target.exists() and not target.is_symlink():
        return
    if target.is_symlink():
        target.unlink(missing_ok=True)
        return
    shutil.rmtree(target, ignore_errors=True)
    if target.exists():
        with contextlib.suppress(Exception):
            _engine(cfg, "unshare", "rm", "-rf", str(target), timeout=30)
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)


def _prepare_build_cache_dir(cfg: RunnerConfig, job: dict) -> Path | None:
    key = job.get("build_cache_key")
    if not key:
        return None
    _sweep_build_caches(cfg, keep=frozenset({key}))
    cache_root = cfg.root / "work-caches"
    cache_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(cache_root, 0o700)
    target = cache_root / key
    if target.is_symlink():
        target.unlink(missing_ok=True)
    if job.get("reset_build_cache") and target.exists():
        _rmtree_cache_dir(cfg, target)
    target.mkdir(parents=True, exist_ok=True, mode=0o777)
    with contextlib.suppress(OSError):
        os.chmod(target, 0o777)
        os.utime(target)
    return target


def _prune_oversized_build_cache(cfg: RunnerConfig, target: Path | None) -> None:
    if target is None or not target.is_dir():
        return
    with contextlib.suppress(OSError):
        if _dir_size_bytes(target) > _BUILD_CACHE_MAX_ENTRY_BYTES:
            _rmtree_cache_dir(cfg, target)


def _sweep_build_caches(cfg: RunnerConfig, *, keep: frozenset[str] = frozenset()) -> int:
    cache_root = cfg.root / "work-caches"
    if not cache_root.is_dir():
        return 0
    now = time.time()
    ttl = cfg.env_ttl_days * 86400
    budget_bytes = min(2 * 1024 * _MIB, max(256 * _MIB, cfg.env_budget_bytes // 2))
    removed = 0
    survivors: list[tuple[float, int, Path]] = []
    for entry in list(cache_root.iterdir()):
        if entry.is_symlink():
            entry.unlink(missing_ok=True)
            removed += 1
            continue
        if not entry.is_dir():
            continue
        with contextlib.suppress(OSError):
            mtime = entry.stat().st_mtime
            if entry.name not in keep and now - mtime > ttl:
                _rmtree_cache_dir(cfg, entry)
                removed += 1
                continue
            survivors.append((mtime, _dir_size_bytes(entry), entry))
    total = sum(sz for _, sz, _ in survivors)
    if total > budget_bytes:
        for _mtime, sz, entry in sorted(survivors, key=lambda item: item[0]):
            if total <= budget_bytes:
                break
            if entry.name in keep:
                continue
            _rmtree_cache_dir(cfg, entry)
            total -= sz
            removed += 1
    return removed


def _run_plain(cfg: RunnerConfig, job: dict, image: ImageInfo, source: Path, job_dir: Path, result: dict,
               env: dep_cache.EnvHandle | None = None, node_env: dep_cache.EnvHandle | None = None) -> None:
    """Node, browser, task, and command jobs: no network, only the validated invocation over the source tar."""
    run = job_dir / "run"
    run.mkdir(mode=0o755)
    os.chmod(run, 0o755)
    os.replace(source, run / "source.tar")
    os.chmod(run / "source.tar", 0o644)
    limits = {"files": 200000, "bytes": cfg.work_mib * _MIB}
    node_subdir = (job.get("node_deps") or {}).get("subdir") if isinstance(job.get("node_deps"), dict) else None
    py_exe = job.get("python_executable")
    if job["kind"] == "browser":
        serve = dict(job["serve"])
        if py_exe:
            serve["python_executable"] = py_exe
        spec = {"kind": "browser", "timeout": job["timeout"], "limits": limits, "serve": serve, "scenario": job["scenario"]}
        scripts, command, ceiling = ("harness.py", "browser_driver.py", "browser_spec.py"), [f"{INPUT_DIR}/browser_driver.py"], MAX_ARTIFACT_REPORT_BYTES
    elif job["kind"] == "node_test":
        spec = {"kind": "node_test", "argv": build_node_argv(job["selectors"]), "selectors": list(job["selectors"]), "timeout": job["timeout"],
                "cwd": job.get("cwd", "."), "node_deps_subdir": node_subdir, "limits": limits}
        scripts, command, ceiling = ("harness.py",), [f"{INPUT_DIR}/harness.py", "test"], MAX_REPORT_BYTES
    elif job["kind"] == "playwright_spec":
        spec = {"kind": "playwright_spec", "profile": job["profile"], "timeout": job["timeout"], "limits": limits,
                "selectors": list(job.get("selectors") or ()), "playwright_spec": job.get("playwright_spec", {}),
                "node_deps_subdir": node_subdir,
                **({"python_executable": py_exe} if py_exe else {})}
        scripts, command, ceiling = ("harness.py",), [f"{INPUT_DIR}/harness.py", "test"], MAX_REPORT_BYTES
    elif job["kind"] == "syntax":
        spec = {"kind": "syntax", "profile": job["profile"], "selectors": list(job.get("selectors") or ()),
                "timeout": job["timeout"], "limits": limits}
        scripts, command, ceiling = ("harness.py",), [f"{INPUT_DIR}/harness.py", "test"], MAX_REPORT_BYTES
    elif job["kind"] == "docs_validate":
        spec = {"kind": "docs_validate", "profile": job["profile"], "selectors": list(job.get("selectors") or ()),
                "timeout": job["timeout"], "limits": limits}
        scripts, command, ceiling = ("harness.py", "docs_validate.py"), [f"{INPUT_DIR}/harness.py", "test"], MAX_REPORT_BYTES
    elif job["kind"] in {"repo_task", "sandbox_exec"}:
        spec = {"kind": job["kind"], "profile": job["profile"], "argv": list(job["argv"]), "cwd": job.get("cwd", "."),
                "env": dict(job.get("env") or {}), "services": list(job.get("services") or ()),
                "service_env_aliases": dict(job.get("service_env_aliases") or {}),
                "node_deps_subdir": node_subdir, "timeout": job["timeout"], "limits": limits,
                **({"python_executable": py_exe} if py_exe else {})}
        if job.get("steps"):
            spec["steps"] = list(job["steps"])
        if job.get("task_name"):
            spec["task_name"] = job["task_name"]
        if job.get("script"):
            ext = ".py" if job["script"]["language"] == "python" else ".mjs"
            _write(run / f"repro_script{ext}", job["script"]["content"])
        scripts, command, ceiling = ("harness.py",), [f"{INPUT_DIR}/harness.py", "test"], MAX_REPORT_BYTES
    else:
        from remotegear.profile import build_profile_argv
        argv = build_profile_argv(job["profile"], tuple(job.get("selectors") or ()), prof_cfg=job.get("profile_cfg"))
        spec = {"kind": job["kind"], "profile": job["profile"], "argv": argv, "selectors": list(job.get("selectors") or ()),
                "cwd": job.get("cwd", "."), "env": dict(job.get("env") or {}),
                "node_deps_subdir": node_subdir, "timeout": job["timeout"], "limits": limits,
                **({"python_executable": py_exe} if py_exe else {})}
        if job["kind"] == "builder":
            profile_cfg = job.get("profile_cfg") or {}
            spec["verify_import"] = profile_cfg.get("verify_import")
            spec["default_build_command"] = not profile_cfg.get("argv")
        scripts, command, ceiling = ("harness.py",), [f"{INPUT_DIR}/harness.py", "test"], MAX_REPORT_BYTES
    _write(run / "job.json", json.dumps(spec))
    for name in scripts:
        _write(run / name, Path(__file__).with_name(name).read_bytes())
    eff = _effective_limits(cfg, job)
    name = f"rg-run-{job_dir.name[4:]}"
    mounts = [f"{run}:{INPUT_DIR}:ro"]
    if env is not None:
        mounts.append(f"{env.path}:{ENV_DIR}:ro")
    if node_env is not None:
        node_mount = "/opt/node_env" if env is not None else ENV_DIR
        mounts.append(f"{node_env.path}:{node_mount}:ro")
    build_cache_dir = _prepare_build_cache_dir(cfg, job)
    if build_cache_dir is not None:
        mounts.append(f"{build_cache_dir}:/tmp/build-cache:rw,nosuid,nodev,noexec")
    args = _container_args(
        cfg, name, image, test=True, workspace=job_dir.name, mounts=mounts, timeout=job["timeout"] + 60,
        memory_mib=eff["memory_mib"], cpus=eff["cpus"], pids=eff["pids"], env={},
        tmpfs=[f"/tmp:rw,nosuid,nodev,exec,size={eff['tmp_mib']}m",
               f"{WORK_DIR}:rw,nosuid,nodev,exec,size={eff['work_mib']}m"], command=command)
    sys.stderr.write(PROGRESS_PREFIX + json.dumps({"type": "phase", "phase": "provisioning", "message": "Provisioning sandbox container"}) + "\n")
    sys.stderr.flush()
    try:
        outcome, seconds = _run_container(cfg, name, args, job["timeout"] + 90, max_stdout=ceiling)
    finally:
        _prune_oversized_build_cache(cfg, build_cache_dir)
    result["sandbox"] = {
        "engine_exit_code": outcome.returncode, "timed_out": outcome.timed_out, "output_overflow": outcome.overflowed,
        "container_seconds": seconds, "engine_stderr_tail": outcome.stderr_tail.decode("utf-8", "replace")[-1024:],
        "limits": {"tier": eff["tier"], "cpus": eff["cpus"], "memory_mib": eff["memory_mib"], "pids": eff["pids"], "network": "none",
                   "work_tmpfs_mib": eff["work_mib"], "tmp_tmpfs_mib": eff["tmp_mib"], "timeout_seconds": job["timeout"],
                   "user": "65534:65534", "root_filesystem": "read-only", "capabilities": "none"}}
    result["report"] = _parse_report(outcome.stdout)


def _execution_contract_digest(cfg: RunnerConfig) -> str:
    digest = hashlib.sha256(json.dumps(asdict(cfg), sort_keys=True, default=str).encode())
    for name in ("sandbox.py", "harness.py", "profile.py", "dep_cache.py", "browser_driver.py", "browser_spec.py"):
        digest.update(hashlib.sha256(Path(__file__).with_name(name).read_bytes()).digest())
    return digest.hexdigest()


def execute(cfg: RunnerConfig, job: dict, source: Path, job_dir: Path) -> dict:
    image = resolve_image(cfg)
    reap_orphan_containers(cfg)
    _sweep_active(cfg)
    tools = image_tools(cfg, image)
    prof_cfg = job.get("profile_cfg") or {}
    needed = REGISTRY[job["profile"]].tools
    if job.get("node_deps") and job["profile"] in {"node-lint", "node-typecheck"}:
        # When locked node_deps are prepared, eslint/tsc can be supplied from /opt/env/node_modules/.bin.
        needed = tuple(t for t in needed if t not in {"eslint", "tsc"})
    if job["profile"] == "python-typecheck":
        tool = prof_cfg.get("tool", "mypy")
        if prof_cfg.get("needs_env") and (job.get("requirements") or job.get("python_deps")):
            needed = ("python",)
        elif tool in {"ty", "pyright", "mypy"}:
            needed = ("python", tool)
    elif job["profile"] == "python-lint" and prof_cfg.get("needs_env") and (job.get("requirements") or job.get("python_deps")):
        needed = ("python",)
    if not all(tools.get(t) for t in needed):
        raise SetupError("profile_unavailable", f"The runner image lacks the tools profile '{job['profile']}' needs.",
                         {"missing_tools": [t for t in needed if not tools.get(t)]})
    req_services = list(job.get("services") or ())
    if job["kind"] == "browser" and isinstance(job.get("serve"), dict):
        req_services.extend(job["serve"].get("services") or ())
    missing_svcs = [s for s in dict.fromkeys(req_services) if not tools.get(s)]
    if missing_svcs:
        raise SetupError("service_unavailable", f"The runner image lacks requested disposable service(s): {', '.join(missing_svcs)}.",
                         {"missing_tools": missing_svcs, "requested_services": list(dict.fromkeys(req_services))})

    py_deps = dict(job.get("python_deps") or {})
    if py_deps.get("source") == "repo" and not job.get("requirements"):
        uv_spec = _extract_repo_uv_lock_deps(source, py_deps, pip_index_url=cfg.pip_index_url)
        job["requirements"] = uv_spec["exported_requirements"]
        py_deps["requires_python"] = uv_spec.get("requires_python", "")
        py_deps["sha256"] = uv_spec["sha256"]

    req_py_spec = py_deps.get("requires_python") or ""
    req_py_ver = py_deps.get("python_version") or ""
    selected_py_ver, selected_py_path = _select_python(image, required_python=req_py_spec, requested_python=req_py_ver)
    job["python_executable"] = selected_py_path

    result: dict = {"schema": SCHEMA, "job_id": job["job_id"],
                    "runner": {"image": image.ref, "image_id": image.image_id, "image_digest": image.digest,
                               "execution_contract_sha256": _execution_contract_digest(cfg),
                               "platform": image.platform, "python": selected_py_ver,
                               "interpreter_path": selected_py_path,
                               "available_pythons": list(image.available_pythons),
                               "engine": cfg.engine}}
    node_deps = job.get("node_deps")
    has_py = bool(job.get("requirements"))
    has_node = bool(node_deps)

    if not has_py and not has_node:
        _run_plain(cfg, job, image, source, job_dir, result)
        return result

    keep_keys: set[str] = set()
    py_identity = None
    py_spec_sha = ""
    allow_sdist = bool(py_deps.get("allow_source_distributions", False))
    allowed_sdist = list(py_deps.get("allowed_sdist_packages") or ())
    only_binary = bool(py_deps.get("only_binary", not allow_sdist))
    py_manager = py_deps.get("manager", "auto")
    if py_manager == "auto":
        effective_py_mgr = "uv" if tools.get("uv") else "pip"
    else:
        effective_py_mgr = py_manager
    manifest_identity = {
        "source": py_deps.get("source", "policy"),
        "kind": py_deps.get("kind", "requirements"),
        "groups": list(py_deps.get("groups") or ()),
        "extras": list(py_deps.get("extras") or ()),
        "requires_python": req_py_spec or None,
        "only_binary": only_binary,
        "allow_source_distributions": allow_sdist,
        "allowed_sdist_packages": allowed_sdist,
        "manager": effective_py_mgr,
    }
    if py_deps.get("build_requirements_sha256"):
        manifest_identity["build_requirements_sha256"] = py_deps["build_requirements_sha256"]
    if has_py:
        sdist_reqs = py_deps.get("sdist_build_requirements", "")
        if not only_binary:
            try:
                validate_requirements(job["requirements"], require_pytest=False, require_hashes=True)
            except ProfileError as exc:
                raise SetupError("dependency_resolution", str(exc)) from exc
            manifest_identity["sdist_build_requirements_sha256"] = requirements_digest(sdist_reqs)
        py_spec_sha = py_deps.get("sha256") or requirements_digest(job["requirements"])
        contract_mat = json.dumps({
            "only_binary": only_binary,
            "allow_source_distributions": allow_sdist,
            "allowed_sdist_packages": allowed_sdist,
            "build_requirements_sha256": py_deps.get("build_requirements_sha256") or "",
            **({"sdist_build_requirements_sha256": manifest_identity["sdist_build_requirements_sha256"]}
               if not only_binary else {}),
            "manager": effective_py_mgr,
            "pip_index_url": cfg.pip_index_url or "",
            "groups": manifest_identity["groups"],
            "extras": manifest_identity["extras"],
        }, sort_keys=True, separators=(",", ":"))
        contract_sha = hashlib.sha256(contract_mat.encode("utf-8")).hexdigest()
        py_identity = dep_cache.EnvIdentity(
            job["repo"], py_spec_sha, selected_py_ver, image.image_id, PROFILE_VERSION, image.platform,
            interpreter_path="" if selected_py_path == "python" and not image.available_pythons else selected_py_path,
            contract_sha256=contract_sha,
        )
        keep_keys.add(py_identity.key())

    node_identity = None
    node_spec_sha = ""
    if has_node:
        mgr = node_deps["manager"]
        if not tools.get(mgr):
            raise SetupError("profile_unavailable", f"The runner image lacks '{mgr}' for Node dependency preparation.",
                             {"missing_tools": [mgr]})
        node_spec_sha = node_deps["sha256"]
        node_identity = dep_cache.EnvIdentity(job["repo"], node_spec_sha, selected_py_ver, image.image_id, PROFILE_VERSION, image.platform,
                                              ecosystem="node", manager=mgr)
        keep_keys.add(node_identity.key())

    try:
        result["storage"] = dep_cache.collect(cfg.root, ttl_seconds=cfg.env_ttl_days * 86400,
                                              budget_bytes=cfg.env_budget_bytes, min_free_bytes=cfg.min_free_bytes,
                                              keep=frozenset(keep_keys))
    except dep_cache.ResourceUnavailable as exc:
        raise SetupError("resources", exc.args[0], exc.detail) from exc

    force_rebuild = bool(job.get("reset_dep_cache", False))
    try:
        with contextlib.ExitStack() as stack:
            py_env = None
            node_env = None
            if py_identity is not None:
                py_env = stack.enter_context(
                    dep_cache.acquire(
                        cfg.root, py_identity,
                        _prepare(
                            cfg, job["job_id"], image, job["requirements"], job_dir,
                            python_exe=selected_py_path, python_ver=selected_py_ver,
                            only_binary=only_binary, allowed_sdist_packages=allowed_sdist,
                            sdist_build_requirements=sdist_reqs,
                            manager=effective_py_mgr,
                            require_pytest=(job["kind"] == "pytest" and bool(py_deps.get("require_pytest", True))),
                            cache_key=py_identity.key(), spec_sha=py_spec_sha,
                            manifest_identity=manifest_identity,
                        ),
                        force_rebuild=force_rebuild,
                    )
                )
                stats = dep_cache.bump_stats(cfg.root, **{"misses" if py_env.cache_status == "miss" else "hits": 1})
                result["environment"] = {
                    "cache_key": py_env.key, "cache_status": py_env.cache_status, "requirements_sha256": py_spec_sha,
                    "ecosystem": "python", "manager": effective_py_mgr, "python": selected_py_ver,
                    "interpreter_path": selected_py_path, "manifest_identity": manifest_identity,
                    "prepare_seconds": py_env.prepare_seconds, "prepared_at": py_env.prepared_at,
                    "size_bytes": py_env.size_bytes,
                }
                result["cache_totals"] = {k: int(v) for k, v in stats.items()}
            if node_identity is not None:
                node_env = stack.enter_context(
                    dep_cache.acquire(
                        cfg.root, node_identity,
                        _prepare_node(cfg, job["job_id"], image, node_deps, job_dir,
                                      cache_key=node_identity.key(), spec_sha=node_spec_sha),
                        force_rebuild=force_rebuild,
                    )
                )
                stats = dep_cache.bump_stats(cfg.root, **{"misses" if node_env.cache_status == "miss" else "hits": 1})
                node_env_info = {
                    "cache_key": node_env.key, "cache_status": node_env.cache_status, "requirements_sha256": node_spec_sha,
                    "ecosystem": "node", "manager": node_deps["manager"],
                    "lifecycle_scripts_allowed": bool(node_deps.get("allow_lifecycle_scripts", False)),
                    "prepare_seconds": node_env.prepare_seconds, "prepared_at": node_env.prepared_at,
                    "size_bytes": node_env.size_bytes,
                }
                if "environment" in result:
                    result["environment"]["node_environment"] = node_env_info
                else:
                    result["environment"] = node_env_info
                result["cache_totals"] = {k: int(v) for k, v in stats.items()}

            if job["kind"] == "pytest" and py_env is not None:
                _run_job(cfg, job, image, py_env, source, job_dir, result)
            else:
                _run_plain(cfg, job, image, source, job_dir, result, env=py_env, node_env=node_env)
    except dep_cache.EnvPreparationError as exc:
        dep_cache.bump_stats(cfg.root, prepare_failures=1)
        detail = dict(exc.detail)
        detail["_runner"] = result["runner"]
        detail["_storage"] = result.get("storage") or {}
        if py_identity is not None and "environment" not in result:
            detail["attempted_cache_key"] = py_identity.key()
            detail["_environment"] = {
                "cache_key": "", "cache_status": "failed", "requirements_sha256": py_spec_sha,
                "ecosystem": "python", "manager": effective_py_mgr, "python": selected_py_ver,
                "interpreter_path": selected_py_path, "manifest_identity": manifest_identity,
            }
        raise SetupError("prepare", exc.args[0], detail) from exc
    return result


def _root_tag(root: Path) -> str:
    return hashlib.sha256(str(root).encode()).hexdigest()[:16]


def _lock_free(path: Path) -> bool:
    """True when no live runner holds this workspace lock (or the lock file is gone)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def _remove_stale_ticket(path: Path) -> None:
    try:
        if time.time() - path.stat().st_mtime > 2:  # a newly created ticket may not be locked yet
            path.unlink(missing_ok=True)
    except FileNotFoundError:
        pass  # a finishing or disconnected job deleted its ticket during the scan


def reap_orphan_containers(cfg: RunnerConfig, *, strict: bool = False) -> list[str]:
    """Remove containers whose runner is gone (SIGKILL, crash, lost SSH session) instead of waiting for their hard timeout."""
    listing = _engine(cfg, "ps", "-a", "--filter", f"label={LABEL_ROOT}={_root_tag(cfg.root)}", "--format",
                      '{{.Names}} {{index .Labels "' + LABEL_WORKSPACE + '"}}')
    if listing.returncode != 0:
        if strict:
            raise SetupError("engine", "Could not list runner containers.", {"stderr": listing.stderr_tail.decode("utf-8", "replace")[-300:]})
        return []
    reaped = []
    for line in listing.stdout.decode("utf-8", "replace").splitlines():
        name, _, workspace = line.partition(" ")
        if not re.fullmatch(r"(?:rg|gp)-(?:run|prep)-[0-9]+-[0-9a-f]{8}", name) or not re.fullmatch(r"job-[0-9]+-[0-9a-f]{8}", workspace):
            continue
        if _lock_free(cfg.root / "jobs" / workspace / ".lock"):
            _kill_container(cfg, name)
            reaped.append(name)
    return reaped


@contextlib.contextmanager
def _single_flight(cfg: RunnerConfig, job_id: str):
    """One execution per job id: a replayed submission is rejected without touching the first one's containers."""
    active = cfg.root / "active"
    active.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = active / f"{job_id}.lock"
    guard = active / ".guard"
    with dep_cache._flock(guard, exclusive=True, wait=None):
        fd = dep_cache._try_lock(path, exclusive=True)
    if fd is None:
        raise SetupError("duplicate", "A job with this id is already running on the runner.")
    try:
        yield
    finally:
        try:
            with dep_cache._flock(guard, exclusive=True, wait=None):
                path.unlink(missing_ok=True)
        finally:
            os.close(fd)


@contextlib.contextmanager
def _admission(cfg: RunnerConfig, record: dict):
    """Host-wide admission: one job executes at a time, at most `max_queued` wait, in arrival order.

    Every runner process takes a ticket (a file it holds a lock on for its whole life). A job may run only when
    its ticket is the oldest live one, so tickets of crashed or disconnected processes drop out by themselves
    (the kernel releases their locks) and nobody starves behind them. Beyond `1 + max_queued` live tickets, or
    after `queue_wait` seconds of waiting, the job is refused with stage `busy` and nothing has run.
    """
    queue = cfg.root / "queue"
    queue.mkdir(parents=True, exist_ok=True, mode=0o700)
    ticket = queue / f"{time.time_ns():020d}-{os.getpid()}-{os.urandom(3).hex()}.ticket"
    fd = os.open(ticket, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)

    def live() -> list[Path]:
        found = []
        for entry in sorted(queue.glob("*.ticket")):
            if entry == ticket:
                found.append(entry)
            elif not _lock_free(entry):
                found.append(entry)
            else:
                _remove_stale_ticket(entry)
        return found

    started = time.monotonic()
    try:
        tickets = live()
        record["position_at_arrival"] = tickets.index(ticket)
        if len(tickets) > 1 + cfg.max_queued:
            raise SetupError("busy", "The runner queue is full; retry later.",
                             {"live_jobs": len(tickets) - 1, "max_queued": cfg.max_queued})
        while live()[0] != ticket:
            if time.monotonic() - started > cfg.queue_wait:
                raise SetupError("busy", "Timed out waiting for the runner; retry later.", {"waited_seconds": round(time.monotonic() - started)})
            time.sleep(0.25)
        record["waited_seconds"] = round(time.monotonic() - started, 3)
        yield
    finally:
        ticket.unlink(missing_ok=True)
        os.close(fd)


def _sweep_active(cfg: RunnerConfig) -> None:
    active = cfg.root / "active"
    active.mkdir(parents=True, mode=0o700, exist_ok=True)
    with dep_cache._flock(active / ".guard", exclusive=True, wait=None):
        for entry in active.glob("test-*.lock"):
            if _lock_free(entry):
                entry.unlink(missing_ok=True)


def probe(cfg: RunnerConfig) -> dict:
    """Read-only facts for capability discovery: executes no repository code and starts no job container.

    Everything here is observed, not configured: a missing or mismatched image, a non-rootless engine or
    undelegated cgroup limits show up as such. Host-identifying details (paths, hostnames) are never reported.
    """
    facts: dict = {"protocol": SCHEMA, "profiles": {n: {"version": v} for n, v in PROFILES.items()}, "engine": cfg.engine}
    info = _engine(cfg, "info", "--format", "{{.Host.Security.Rootless}}|{{json .Host.CgroupControllers}}")
    parts = info.stdout.decode().strip().split("|", 1) if info.returncode == 0 else []
    facts["engine_ok"] = len(parts) == 2
    facts["rootless"] = len(parts) == 2 and parts[0] == "true"
    try:
        controllers = set(json.loads(parts[1] or "[]")) if len(parts) == 2 else set()
    except ValueError:
        controllers = set()
    facts["cgroup_limits_delegated"] = {"cpu", "memory", "pids"} <= controllers
    try:
        image = resolve_image(cfg)
        facts["image"] = {
            "ok": True, "id": image.image_id[:12], "full_id": image.image_id, "platform": image.platform,
            "python": image.python,
            "pythons": [{"version": p["version"], "executable": p["path"]} for p in image.available_pythons],
        }
        tools = image_tools(cfg, image)
        facts["image"]["tools"] = tools
        facts["profiles"] = profile_availability(tools)
    except SetupError as exc:
        facts["image"] = {"ok": False, "reason": exc.message}
    try:
        cfg.root.mkdir(parents=True, exist_ok=True)
        facts["storage_ok"] = shutil.disk_usage(cfg.root).free >= cfg.min_free_bytes
        facts["cache"] = {"ready_keys": [e["key"] for e in dep_cache.inventory(cfg.root)][:200]}
    except OSError:
        facts["storage_ok"] = False
    facts["limits"] = {"cpus": cfg.cpus, "memory_mib": cfg.memory_mib, "pids": cfg.pids, "work_mib": cfg.work_mib,
                       "tmp_mib": cfg.tmp_mib, "max_timeout_seconds": cfg.max_timeout,
                       "max_source_mib": cfg.max_source_bytes // _MIB, "max_queued": cfg.max_queued}
    facts["execution_contract_sha256"] = _execution_contract_digest(cfg)
    facts["operational"] = bool(facts["engine_ok"] and facts["rootless"] and facts["cgroup_limits_delegated"]
                                and facts["image"]["ok"] and facts["storage_ok"])
    return facts


def check(cfg: RunnerConfig) -> dict:
    """Deployment self-test: rootless engine, pinned image, cgroup limits, storage and an isolated container."""
    report: dict = {"ok": False, "checks": {}}
    checks = report["checks"]
    info = _engine(cfg, "info", "--format", "{{.Host.Security.Rootless}}|{{json .Host.CgroupControllers}}|{{.Host.CgroupManager}}")
    parts = info.stdout.decode().strip().split("|", 2) if info.returncode == 0 else []
    checks["rootless"] = len(parts) == 3 and parts[0] == "true"
    controllers = set(json.loads(parts[1] or "[]")) if len(parts) == 3 else set()
    checks["cgroup_controllers"] = sorted(controllers)
    checks["cgroup_limits_delegated"] = {"cpu", "memory", "pids"} <= controllers
    image = resolve_image(cfg)
    checks["image"] = {"id": image.image_id, "digest": image.digest, "python": image.python, "platform": image.platform}
    cfg.root.mkdir(parents=True, exist_ok=True)
    checks["free_bytes"] = shutil.disk_usage(cfg.root).free
    checks["free_ok"] = checks["free_bytes"] >= cfg.min_free_bytes
    try:
        host_mib = next(int(line.split()[1]) // 1024 for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemTotal:"))
    except (OSError, StopIteration, ValueError):
        host_mib = 0
    checks["job_memory_mib"], checks["host_memory_mib"] = cfg.memory_mib, host_mib
    checks["job_memory_safe"] = bool(host_mib) and cfg.memory_mib <= host_mib * 0.75  # a job must not be able to exhaust the guest
    probe = _engine(cfg, "run", "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
                    "--security-opt=no-new-privileges", "--user", "65534:65534", f"--memory={cfg.memory_mib}m",
                    f"--cpus={cfg.cpus}", f"--pids-limit={cfg.pids}", "--entrypoint", "python", image.image_id, "-c",
                    "import os;print(os.getuid())", timeout=120)
    checks["isolated_container_runs"] = probe.returncode == 0 and probe.stdout.decode().strip() == "65534"
    if probe.returncode != 0:
        checks["isolated_container_error"] = probe.stderr_tail.decode("utf-8", "replace")[-300:]
    report["ok"] = bool(checks["rootless"] and checks["cgroup_limits_delegated"] and checks["free_ok"] and checks["job_memory_safe"]
                        and checks["isolated_container_runs"])
    return report


def gc(cfg: RunnerConfig) -> dict:
    """Scheduled housekeeping: the same reaping and eviction that precede every job, for idle periods."""
    reaped = reap_orphan_containers(cfg, strict=True)
    _sweep_active(cfg)
    for stale in list((cfg.root / "queue").glob("*.ticket")):
        if _lock_free(stale):
            _remove_stale_ticket(stale)
    try:
        report = dep_cache.collect(cfg.root, ttl_seconds=cfg.env_ttl_days * 86400, budget_bytes=cfg.env_budget_bytes,
                                   min_free_bytes=cfg.min_free_bytes)
    except dep_cache.ResourceUnavailable as exc:
        report = {"error": exc.args[0], **exc.detail}
    caches_removed = _sweep_build_caches(cfg)
    return {"orphan_containers_removed": reaped, "build_caches_removed": caches_removed, "storage": report}


def remove_workspace(job_dir: Path) -> dict:
    """Delete the disposable workspace and prove it is gone."""
    size = dep_cache.tree_size(job_dir) if job_dir.exists() else 0
    shutil.rmtree(job_dir, ignore_errors=True)
    return {"job_workspace_bytes": size, "job_workspace_removed": not job_dir.exists()}


def _handler(_signum, _frame):
    raise Interrupted()


def _watch_client(fd: int, armed: threading.Event) -> None:
    """The client keeps stdin open until it has read the result, so EOF means it is gone or gave up: unwind and clean up."""
    try:
        while os.read(fd, 65536):
            pass
    except OSError:
        pass
    if armed.is_set():
        os.kill(os.getpid(), signal.SIGTERM)


def _emit(result: dict) -> None:
    try:
        sys.stdout.write(json.dumps(result, separators=(",", ":")))
        sys.stdout.flush()
    except (BrokenPipeError, OSError):
        pass  # the client is gone; the workspace is already removed and RemoteGear records the loss


def _admin(command: str) -> int:
    try:
        cfg = _runtime_config()
        report = {"check": check, "gc": gc}[command](cfg)
    except SetupError as exc:
        report = {"ok": False, "error": {"stage": exc.stage, "message": exc.message}}
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("ok", "error" not in report) else 1


def main() -> int:
    if sys.argv[1:]:
        if sys.argv[1:] not in (["check"], ["gc"]):
            sys.stderr.write("usage: remotegear-runner [check|gc]   (no arguments: serve one job on stdin)\n")
            return 2
        return _admin(sys.argv[1])
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _handler)
    job_dir: Path | None = None
    lock_fd = None
    armed = threading.Event()
    try:
        try:
            cfg = _runtime_config()
            (cfg.root / "jobs").mkdir(parents=True, exist_ok=True, mode=0o700)
            job_dir = cfg.root / "jobs" / f"job-{os.getpid()}-{os.urandom(4).hex()}"
            job_dir.mkdir(mode=0o755)
            os.chmod(job_dir, 0o755)
            lock_fd = os.open(job_dir / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)  # a live job holds this; crash recovery sweeps unlocked workspaces
            source = job_dir / "source.tar"
            header = read_job(FdReader(0, cfg.frame_timeout), cfg, source)
            if isinstance(header, dict) and header.get("op") == "probe" and header.get("schema") == SCHEMA:
                _emit({"schema": SCHEMA, "probe": probe(cfg)})
                return 0
            job = validate_header(cfg, header)
            armed.set()
            threading.Thread(target=_watch_client, args=(0, armed), daemon=True).start()
            admission: dict = {}
            with _single_flight(cfg, job["job_id"]), _admission(cfg, admission):
                result = execute(cfg, job, source, job_dir)
                result["admission"] = admission
        except SetupError as exc:
            detail = dict(exc.detail)
            runner_ctx = detail.pop("_runner", None)
            env_ctx = detail.pop("_environment", None)
            storage_ctx = detail.pop("_storage", None)
            result = {"schema": SCHEMA, "setup_error": {"stage": exc.stage, "message": exc.message, "detail": detail}}
            if isinstance(runner_ctx, dict):
                result["runner"] = runner_ctx
            if isinstance(env_ctx, dict):
                result["environment"] = env_ctx
            if isinstance(storage_ctx, dict):
                result["storage"] = storage_ctx
        armed.clear()
        result["cleanup"] = remove_workspace(job_dir) if job_dir else {}
        _emit(result)
        return 0
    except Interrupted:
        return 143
    finally:
        armed.clear()
        if job_dir is not None:
            shutil.rmtree(job_dir, ignore_errors=True)
        if lock_fd is not None:
            os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
