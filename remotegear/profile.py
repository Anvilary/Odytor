"""Maintainer-defined test profile, shared by RemoteGear and the runner (standard library only)."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PROFILE_NAME = "python-pytest"
PROFILE_VERSION = "1"
NODE_PROFILE = "node-test"
BROWSER_PROFILE = "browser-playwright"
PLAYWRIGHT_SPEC_PROFILE = "playwright-spec"

PYTHON_LINT_PROFILE = "python-lint"
PYTHON_TYPECHECK_PROFILE = "python-typecheck"
PYTHON_BUILD_PROFILE = "python-build"
PYTHON_SYNTAX_PROFILE = "python-syntax"
NODE_LINT_PROFILE = "node-lint"
NODE_TYPECHECK_PROFILE = "node-typecheck"
NODE_BUILD_PROFILE = "node-build"
NODE_SYNTAX_PROFILE = "node-syntax"
CMAKE_BUILD_PROFILE = "cmake-build"
MAKE_BUILD_PROFILE = "make-build"
C_TEST_PROFILE = "c-test"
DOCS_VALIDATE_PROFILE = "docs-validate"
REPO_TASK_PROFILE = "repo-task"
SANDBOX_EXEC_PROFILE = "sandbox-exec"


@dataclass(frozen=True)
class ProfileSpec:
    """What a profile is, fixed by the trusted code and never by a repository file.

    `tools` are what the pinned runner image must provide for the profile to be installed on a runner.
    Every profile runs with no network, a read-only root, no capabilities and an unprivileged user; the
    only network any profile ever gets is the dependency-preparation container of `needs_env` profiles.
    """
    name: str
    version: str
    kind: str                 # pytest | node_test | browser | linter | typechecker | builder | c_test
    runtime: str              # python | node | browser | c
    summary: str
    tools: tuple[str, ...]
    needs_env: bool = False
    produces_artifacts: bool = False
    commands: tuple[str, ...] = ()
    run_network: str = "none"


REGISTRY: dict[str, ProfileSpec] = {
    PROFILE_NAME: ProfileSpec(
        PROFILE_NAME, PROFILE_VERSION, "pytest", "python", "pytest on an exact tree with maintainer-approved pinned requirements",
        ("python",), needs_env=True, commands=("pytest",)),
    PYTHON_LINT_PROFILE: ProfileSpec(
        PYTHON_LINT_PROFILE, "1", "linter", "python", "Python code analysis and linting (ruff check)",
        ("python", "ruff"), commands=("ruff", "lint")),
    PYTHON_TYPECHECK_PROFILE: ProfileSpec(
        PYTHON_TYPECHECK_PROFILE, "1", "typechecker", "python", "Python static type checking (mypy)",
        ("python", "mypy"), commands=("mypy", "typecheck")),
    PYTHON_BUILD_PROFILE: ProfileSpec(
        PYTHON_BUILD_PROFILE, "1", "builder", "python", "Python package build verification (python -m build)",
        ("python", "python-build"), commands=("build",)),
    PYTHON_SYNTAX_PROFILE: ProfileSpec(
        PYTHON_SYNTAX_PROFILE, "1", "syntax", "python", "Lightweight Python syntax check (py_compile; executes no repo code)",
        ("python",), commands=("py_compile",)),
    NODE_PROFILE: ProfileSpec(
        NODE_PROFILE, "1", "node_test", "node", "node --test (TAP) on repository test files, no dependency installation",
        ("node",), commands=("node --test",)),
    NODE_LINT_PROFILE: ProfileSpec(
        NODE_LINT_PROFILE, "1", "linter", "node", "JavaScript/TypeScript code analysis (eslint)",
        ("node", "npx", "eslint"), commands=("eslint", "lint")),
    NODE_TYPECHECK_PROFILE: ProfileSpec(
        NODE_TYPECHECK_PROFILE, "1", "typechecker", "node", "TypeScript static type checking (tsc --noEmit)",
        ("node", "npx", "tsc"), commands=("tsc", "typecheck")),
    NODE_BUILD_PROFILE: ProfileSpec(
        NODE_BUILD_PROFILE, "1", "builder", "node", "Node/JavaScript build verification (npm run build)",
        ("node", "npm"), commands=("build",)),
    NODE_SYNTAX_PROFILE: ProfileSpec(
        NODE_SYNTAX_PROFILE, "1", "syntax", "node", "Lightweight JavaScript syntax check (node --check; executes no repo code)",
        ("node",), commands=("node --check",)),
    CMAKE_BUILD_PROFILE: ProfileSpec(
        CMAKE_BUILD_PROFILE, "1", "builder", "c", "C/C++ CMake configuration and build",
        ("cmake", "make", "compiler"), commands=("cmake", "make")),
    MAKE_BUILD_PROFILE: ProfileSpec(
        MAKE_BUILD_PROFILE, "1", "builder", "c", "C/C++ Make build",
        ("make", "compiler"), commands=("make",)),
    C_TEST_PROFILE: ProfileSpec(
        C_TEST_PROFILE, "1", "c_test", "c", "C/C++ test execution (ctest or make test)",
        ("make", "compiler", "ctest"), commands=("ctest", "test")),
    DOCS_VALIDATE_PROFILE: ProfileSpec(
        DOCS_VALIDATE_PROFILE, "1", "docs_validate", "python",
        "Deterministic Markdown structural validation (fences, relative links, local assets, GitHub alerts, collapsible sections, heading anchors)",
        ("python",), commands=("docs-validate",)),
    REPO_TASK_PROFILE: ProfileSpec(
        REPO_TASK_PROFILE, "1", "repo_task", "polyglot",
        "Maintainer-defined repository execution task with typed argv and bounded resources",
        ("python",), commands=("task",)),
    SANDBOX_EXEC_PROFILE: ProfileSpec(
        SANDBOX_EXEC_PROFILE, "1", "sandbox_exec", "polyglot",
        "Policy-enabled isolated sandbox command or reproducer script execution (disabled unless explicitly enabled)",
        ("python",), commands=("exec",)),
    BROWSER_PROFILE: ProfileSpec(
        BROWSER_PROFILE, "1", "browser", "browser", "Chromium against an application served inside the sandbox; scripted steps, assertions, screenshots, traces",
        ("python", "playwright", "chromium"), produces_artifacts=True,
        commands=("goto", "click", "fill", "type", "press", "select", "check", "uncheck", "hover", "wait_for", "wait_ms", "screenshot",
                  "snapshot", "assert_visible", "assert_hidden", "assert_text", "assert_count", "assert_requests", "wait_requests")),
    PLAYWRIGHT_SPEC_PROFILE: ProfileSpec(
        PLAYWRIGHT_SPEC_PROFILE, "1", "playwright_spec", "browser",
        "Repository-owned Playwright end-to-end specs against an isolated in-sandbox app",
        ("python", "node", "playwright-test", "chromium"), needs_env=True, produces_artifacts=False,
        commands=("playwright", "test")),
}
PROFILES = {name: spec.version for name, spec in REGISTRY.items()}

MAX_SELECTORS = 20
MAX_SELECTOR_BYTES = 512
MAX_REQUIREMENT_LINES = 500
MAX_REQUIREMENT_BYTES = 65536

WORK_DIR = "/work"
ENV_DIR = "/opt/env"
INPUT_DIR = "/in"

_PATH_COMPONENT = r"[A-Za-z0-9_][A-Za-z0-9_.+@-]*"
_SELECTOR_PATH = re.compile(rf"{_PATH_COMPONENT}(?:/{_PATH_COMPONENT})*")
_SPEC_FILE = re.compile(r".+\.(?:spec|test)\.(?:mjs|cjs|js|ts)")
PLAYWRIGHT_CONFIG_NAMES = tuple(f"playwright.config.{ext}" for ext in ("ts", "js", "mts", "mjs", "cts", "cjs"))
_TITLE_DISALLOWED = re.compile(r"[\x00-\x1f\x7f;&|`$<>\r\n]")
# Printable ASCII only, so parametrized IDs work but control characters never reach argv.
_NODE_ID = re.compile(r"[\x20-\x5b\x5d-\x7e]+")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_JOB_ID = re.compile(r"test-[0-9a-f]{32}")


class ProfileError(ValueError):
    """A request violates the maintainer-defined profile."""


def validate_repo_path(path: object) -> str:
    """Validate a safe repository-relative path without traversal or option syntax."""
    if not isinstance(path, str) or not path.strip():
        raise ProfileError("Path must be a non-empty string.")
    p = path.strip().rstrip("/")
    if p.startswith("-"):
        raise ProfileError("Path cannot start with a dash.")
    if _SELECTOR_PATH.fullmatch(p) is None or any(part in {".", ".."} for part in p.split("/")):
        raise ProfileError(f"Invalid repository path: {path!r}")
    return p


def validate_playwright_spec_selector(
    selector: object,
    allowed_specs: tuple[str, ...] = (),
    allowed_dirs: tuple[str, ...] = (),
    test_dirs: tuple[str, ...] = (),
) -> tuple[str, dict[str, Any]]:
    """Accept repository-relative Playwright spec paths and optional literal test titles.

    Syntax: '<spec_path>' or '<spec_path>::<test_title>'
    """
    if not isinstance(selector, str) or not selector.strip():
        raise ProfileError("Playwright spec selector must be a non-empty string.")
    if len(selector.encode("utf-8", errors="replace")) > MAX_SELECTOR_BYTES:
        raise ProfileError("Selector exceeds the length limit.")
    path_part, sep, title_part = selector.partition("::")
    path_part = path_part.strip()
    if not path_part:
        raise ProfileError("Spec path cannot be empty.")
    if path_part.startswith("-"):
        raise ProfileError("Spec path cannot start with a dash.")
    if _SELECTOR_PATH.fullmatch(path_part) is None or any(part in {".", ".."} for part in path_part.split("/")):
        raise ProfileError("Spec path must be a repository-relative path without traversal.")
    if not _SPEC_FILE.fullmatch(path_part):
        raise ProfileError(f"Spec path must end with .spec.mjs, .spec.js, .test.mjs, etc.: {path_part!r}")

    roots = tuple(allowed_dirs) or (() if allowed_specs else tuple(test_dirs))
    if (allowed_specs or roots) and path_part not in allowed_specs and not any(
        path_part.startswith(root + "/") for root in roots
    ):
        raise ProfileError(f"Spec path {path_part!r} is outside the maintainer-approved specs and directories.")

    title = None
    if sep:
        title_part = title_part.strip()
        if not title_part:
            raise ProfileError("Test title cannot be empty when '::' is used.")
        if title_part.startswith("-"):
            raise ProfileError("Test title cannot start with a dash.")
        if len(title_part.encode("utf-8", errors="replace")) > 256:
            raise ProfileError("Test title exceeds 256 bytes.")
        if _TITLE_DISALLOWED.search(title_part):
            raise ProfileError("Test title contains invalid characters or shell metacharacters.")
        title = title_part

    canonical = f"{path_part}::{title}" if title else path_part
    parsed = {"spec_path": path_part, "test_title": title}
    return canonical, parsed


def validate_playwright_spec_selectors(
    selectors: object,
    allowed_specs: tuple[str, ...] = (),
    allowed_dirs: tuple[str, ...] = (),
    test_dirs: tuple[str, ...] = (),
) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    if selectors is None or (isinstance(selectors, (list, tuple)) and not selectors):
        if len(allowed_specs) != 1:
            raise ProfileError("Select one Playwright spec explicitly unless the policy defines a single default spec.")
        selectors = allowed_specs
    if not isinstance(selectors, (list, tuple)):
        raise ProfileError("selectors must be a list of spec selectors or omitted.")
    if len(selectors) != 1:
        raise ProfileError("Playwright spec runs support one selector. Submit each spec or title in its own run.")
    canonical, parsed = validate_playwright_spec_selector(
        selectors[0], allowed_specs=allowed_specs, allowed_dirs=allowed_dirs, test_dirs=test_dirs,
    )
    return (canonical,), [parsed]


def playwright_settings_for_path(settings: dict, path: str) -> dict:
    """Resolve the longest matching operator-configured suite directory."""
    suites = settings.get("suites", {})
    directory = max((root for root in suites if path.startswith(root + "/")), key=len, default=None)
    return suites[directory] if directory else settings


def is_job_id(value: object) -> bool:
    return isinstance(value, str) and _JOB_ID.fullmatch(value) is not None


def is_repo(value: object) -> bool:
    return (isinstance(value, str) and _REPO.fullmatch(value) is not None
            and not any(part in {".", ".."} for part in value.split("/")))


def validate_selector(selector: object, test_dirs: tuple[str, ...]) -> str:
    """Accept only repository-relative pytest paths and node IDs below the test roots."""
    if not isinstance(selector, str) or not selector:
        raise ProfileError("Selectors must be non-empty strings.")
    if len(selector.encode("utf-8", errors="replace")) > MAX_SELECTOR_BYTES:
        raise ProfileError("Selector exceeds the length limit.")
    path, sep, node = selector.partition("::")
    if not sep and path.endswith("/"):
        path = path[:-1]
    if _SELECTOR_PATH.fullmatch(path) is None or any(part in {".", ".."} for part in path.split("/")):
        raise ProfileError("Selectors must be repository-relative paths without traversal or options.")
    if sep and (not path.endswith(".py") or _NODE_ID.fullmatch(node) is None
                or any(not segment for segment in node.split("::"))):
        raise ProfileError("Invalid pytest node identifier.")
    if not any(path == root or path.startswith(root + "/") for root in test_dirs):
        raise ProfileError("Selector is outside the configured test directories.")
    return selector


def validate_selectors(selectors: object, test_dirs: tuple[str, ...]) -> tuple[str, ...]:
    if selectors is None:
        return tuple(test_dirs)
    if not isinstance(selectors, (list, tuple)) or not selectors:
        raise ProfileError("selectors must be a non-empty list or omitted.")
    if len(selectors) > MAX_SELECTORS:
        raise ProfileError(f"At most {MAX_SELECTORS} selectors are allowed.")
    cleaned = tuple(dict.fromkeys(validate_selector(item, test_dirs) for item in selectors))
    return cleaned


_NODE_FILE = re.compile(r".+\.(?:mjs|cjs|js)")


def validate_node_selector(selector: object, test_dirs: tuple[str, ...]) -> str:
    """A repository-relative test file or directory below the test roots; node has no node-id syntax here."""
    if not isinstance(selector, str) or not selector:
        raise ProfileError("Selectors must be non-empty strings.")
    if len(selector.encode("utf-8", errors="replace")) > MAX_SELECTOR_BYTES:
        raise ProfileError("Selector exceeds the length limit.")
    path = selector[:-1] if selector.endswith("/") else selector
    if _SELECTOR_PATH.fullmatch(path) is None or any(part in {".", ".."} for part in path.split("/")):
        raise ProfileError("Selectors must be repository-relative paths without traversal or options.")
    if "." in path.rsplit("/", 1)[-1] and not _NODE_FILE.fullmatch(path):
        raise ProfileError("node-test selectors are .mjs, .cjs or .js files, or directories.")
    if not any(path == root or path.startswith(root + "/") for root in test_dirs):
        raise ProfileError("Selector is outside the configured test directories.")
    return selector


def validate_node_selectors(selectors: object, test_dirs: tuple[str, ...]) -> tuple[str, ...]:
    if selectors is None:
        return tuple(test_dirs)
    if not isinstance(selectors, (list, tuple)) or not selectors:
        raise ProfileError("selectors must be a non-empty list or omitted.")
    if len(selectors) > MAX_SELECTORS:
        raise ProfileError(f"At most {MAX_SELECTORS} selectors are allowed.")
    return tuple(dict.fromkeys(validate_node_selector(item, test_dirs) for item in selectors))


def build_node_argv(selectors: tuple[str, ...]) -> list[str]:
    """The only node invocation the profile permits.

    Node 22 treats a positional argument as a module or glob, never as a directory, so a directory selector becomes
    the three conventional test-file globs below it. Validated selectors contain no glob metacharacters and cannot
    start with '-', so a selector can neither inject a pattern nor an option.
    """
    patterns: list[str] = []
    for selector in selectors:
        path = selector.rstrip("/")
        if _NODE_FILE.fullmatch(path):
            patterns.append(path)
        else:
            patterns += [f"{path}/**/*.test.mjs", f"{path}/**/*.test.js", f"{path}/**/*.test.cjs"]
    return ["node", "--test", "--test-reporter=tap", *patterns]


def selector_matches(selector: str, nodeid: str) -> bool:
    """Whether a collected pytest node ID is covered by a validated selector."""
    if "::" not in selector and not selector.endswith(".py"):
        return nodeid.startswith(selector.rstrip("/") + "/")
    return nodeid == selector or nodeid.startswith((selector + "::", selector + "["))


def build_argv(selectors: tuple[str, ...]) -> list[str]:
    """The only pytest invocation the profile permits; callers contribute selectors alone."""
    return ["python", "-m", "pytest", "-p", "no:cacheprovider", "-p", "pytest_report",
            "-o", "addopts=", f"--rootdir={WORK_DIR}", "--color=no", "--tb=short", "-q",
            "--", *selectors]


def validate_path_selectors(selectors: object) -> tuple[str, ...]:
    if selectors is None:
        return ()
    if not isinstance(selectors, (list, tuple)):
        raise ProfileError("selectors must be a list of paths or omitted.")
    if len(selectors) > MAX_SELECTORS:
        raise ProfileError(f"At most {MAX_SELECTORS} selectors are allowed.")
    cleaned = []
    for s in selectors:
        if not isinstance(s, str) or not s.strip():
            raise ProfileError("Selectors must be non-empty strings.")
        p = s.strip().rstrip("/")
        if _SELECTOR_PATH.fullmatch(p) is None or any(part in {".", ".."} for part in p.split("/")):
            raise ProfileError(f"Invalid selector path: {s!r}")
        cleaned.append(p)
    return tuple(dict.fromkeys(cleaned))


_TASK_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,47}$")
_EXEC_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,63}$")
_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_ARG_DISALLOWED = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_BRANCH_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.-]+)*/$")
_BRANCH_PATTERN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.*?/-]{0,127}$")
MAX_TASK_ARGV = 40
MAX_EXTRA_ARGS = 20
MAX_ARG_BYTES = 512
MAX_INLINE_SCRIPT_BYTES = 32768
MAX_NODE_LOCKFILE_BYTES = 4 * 1024 * 1024
MAX_ENV_VARS = 32
MAX_ENV_VALUE_BYTES = 1024
MAX_EXEC_STEPS = 16

SUPPORTED_SERVICES: tuple[str, ...] = ("postgres", "redis")
SERVICE_ENV_EXPORTS: frozenset[str] = frozenset({
    "DATABASE_URL", "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER",
    "POSTGRES_PASSWORD", "POSTGRES_DB", "POSTGRES_MAINTENANCE_DB",
    "REMOTEGEAR_DISPOSABLE_PG_CLUSTER_ID", "REDIS_URL",
})
MAX_SOURCE_EXCLUDE_PREFIXES = 32

COMMAND_FAMILIES: dict[str, tuple[str, ...]] = {
    "python": ("python3", "python", "pytest", "ruff", "mypy", "black"),
    "node": ("node", "npm", "npx", "pnpm", "tsx", "tsc", "eslint"),
    "build": ("make", "cmake", "ctest", "gcc", "clang", "cc"),
    "db": ("psql", "pg_isready", "pg_dump", "redis-cli"),
}

from remotegear.envvars import ALL_PREFIXES as _ENV_ALL_PREFIXES

_FORBIDDEN_ENV_KEYS = frozenset({
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "LD_DEBUG",
    "PATH", "HOME", "TMPDIR", "SHELL", "IFS", "BASH_ENV", "ENV", "CDPATH",
    "PYTHONSTARTUP", "PYTHONHOME", "PYTHONEXECUTABLE", "PYTHONUSERBASE",
    "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS", "NODE_PATH",
    "XDG_CACHE_HOME", "MYPY_CACHE_DIR", "RUFF_CACHE_DIR",
    "PERL5OPT", "RUBYOPT",
    "GIT_SSH_COMMAND", "GIT_EXEC_PATH", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "GITHUB_TOKEN", "GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
})
_FORBIDDEN_ENV_PREFIXES = ("DYLD_", *_ENV_ALL_PREFIXES)


def expand_command_families(executables: list[str] | tuple[str, ...] = (),
                            families: list[str] | tuple[str, ...] = ()) -> tuple[str, ...]:
    """Expand curated command family names alongside explicit executable names."""
    out: list[str] = []
    for fam in families:
        if not isinstance(fam, str) or fam not in COMMAND_FAMILIES:
            raise ProfileError(f"Unknown command family {fam!r}. Allowed: {', '.join(sorted(COMMAND_FAMILIES))}.")
        out.extend(COMMAND_FAMILIES[fam])
    for exe in executables:
        if not isinstance(exe, str) or not _EXEC_NAME.fullmatch(exe):
            raise ProfileError(f"Invalid executable name: {exe!r}.")
        out.append(exe)
    return tuple(dict.fromkeys(out))


def validate_env_vars(env: object, *, allowed_keys: tuple[str, ...] | None = None,
                      allow_unlisted: bool = False) -> dict[str, str]:
    """Validate a bounded map of non-privileged environment variables for sandbox execution."""
    if env is None:
        return {}
    if not isinstance(env, dict):
        raise ProfileError("env must be a JSON object mapping string keys to string values.")
    if len(env) > MAX_ENV_VARS:
        raise ProfileError(f"At most {MAX_ENV_VARS} environment variables are allowed.")
    allowed_set = set(allowed_keys) if allowed_keys is not None else None
    cleaned: dict[str, str] = {}
    for k, v in env.items():
        if not isinstance(k, str) or not _ENV_KEY_RE.fullmatch(k):
            raise ProfileError(f"Invalid environment variable name: {k!r}.")
        if k in _FORBIDDEN_ENV_KEYS or any(k.startswith(p) for p in _FORBIDDEN_ENV_PREFIXES):
            raise ProfileError(f"Environment variable '{k}' is forbidden by sandbox security policy.")
        if allowed_set is not None and not allow_unlisted and k not in allowed_set:
            raise ProfileError(f"Environment variable '{k}' is not permitted by repository policy.")
        if not isinstance(v, str) or "\0" in v or "\n" in v or "\r" in v or len(v.encode("utf-8", errors="replace")) > MAX_ENV_VALUE_BYTES:
            raise ProfileError(f"Invalid value for environment variable '{k}' (must be single-line UTF-8, <= {MAX_ENV_VALUE_BYTES} bytes).")
        cleaned[k] = v
    return cleaned


def validate_services(services: object, *, allowed_services: tuple[str, ...] = SUPPORTED_SERVICES) -> tuple[str, ...]:
    """Validate requested disposable in-sandbox services (e.g. postgres, redis)."""
    if services is None:
        return ()
    if not isinstance(services, (list, tuple)):
        raise ProfileError("services must be a list of service names.")
    out: list[str] = []
    for item in services:
        if not isinstance(item, str) or item not in SUPPORTED_SERVICES:
            raise ProfileError(f"Unsupported service {item!r}. Supported: {', '.join(SUPPORTED_SERVICES)}.")
        if item not in allowed_services:
            raise ProfileError(f"Service '{item}' is not permitted by repository policy. Allowed: {', '.join(allowed_services) or 'none'}.")
        out.append(item)
    return tuple(dict.fromkeys(out))


def validate_service_env_aliases(aliases: object) -> dict[str, str]:
    """Validate policy-defined aliases mapping target env names to known disposable service exports."""
    if aliases is None:
        return {}
    if not isinstance(aliases, dict) or len(aliases) > 16:
        raise ProfileError("service_env_aliases must be a mapping of at most 16 entries.")
    cleaned: dict[str, str] = {}
    for target_key, source_key in aliases.items():
        if not isinstance(target_key, str) or not _ENV_KEY_RE.fullmatch(target_key):
            raise ProfileError(f"Invalid service_env_aliases target key: {target_key!r}.")
        if target_key in _FORBIDDEN_ENV_KEYS or any(target_key.startswith(p) for p in _FORBIDDEN_ENV_PREFIXES):
            raise ProfileError(f"service_env_aliases target key '{target_key}' is forbidden by sandbox security policy.")
        if not isinstance(source_key, str) or source_key not in SERVICE_ENV_EXPORTS:
            raise ProfileError(
                f"service_env_aliases source '{source_key}' is not a known service export. "
                f"Allowed: {', '.join(sorted(SERVICE_ENV_EXPORTS))}."
            )
        cleaned[target_key] = source_key
    return cleaned


def validate_source_exclude_prefixes(prefixes: object, *, test_dirs: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Validate policy-defined repo-relative prefixes excluded from runner source tarballs."""
    if prefixes is None:
        return ()
    if not isinstance(prefixes, (list, tuple)) or len(prefixes) > MAX_SOURCE_EXCLUDE_PREFIXES:
        raise ProfileError(f"source_exclude_prefixes must be a list of at most {MAX_SOURCE_EXCLUDE_PREFIXES} repo-relative paths.")
    cleaned: list[str] = []
    for raw in prefixes:
        if not isinstance(raw, str) or not raw.strip():
            raise ProfileError("Each source_exclude_prefixes entry must be a non-empty repo-relative path.")
        norm = validate_repo_path(raw.strip().rstrip("/"))
        for td in test_dirs:
            td_norm = td.rstrip("/")
            if td_norm == norm or td_norm.startswith(norm + "/"):
                raise ProfileError(f"source_exclude_prefixes entry '{norm}' must not exclude configured test_dir '{td_norm}'.")
        cleaned.append(norm)
    return tuple(dict.fromkeys(cleaned))


def validate_argv_list(argv: object, *, max_items: int = MAX_TASK_ARGV) -> tuple[str, ...]:
    if not isinstance(argv, (list, tuple)) or not argv or len(argv) > max_items:
        raise ProfileError(f"argv must be a non-empty list of at most {max_items} strings.")
    cleaned: list[str] = []
    for idx, item in enumerate(argv):
        if not isinstance(item, str) or not item:
            raise ProfileError("Every argv element must be a non-empty string.")
        if len(item.encode("utf-8", errors="replace")) > MAX_ARG_BYTES or _ARG_DISALLOWED.search(item):
            raise ProfileError("argv element contains invalid characters or exceeds the length limit.")
        if idx == 0 and not _EXEC_NAME.fullmatch(item):
            raise ProfileError(f"Executable name must be a plain command name without path separators: {item!r}")
        cleaned.append(item)
    return tuple(cleaned)


def validate_task_request(policy: RepoPolicy, task_name: object, extra_args: object = None,
                          *, max_timeout: int = 600) -> dict:
    """Validate a maintainer-defined task execution request against the trusted policy."""
    tasks = policy.extra.get("tasks") if isinstance(policy.extra.get("tasks"), dict) else {}
    if not tasks:
        raise ProfileError("This repository policy defines no execution tasks.")
    if not isinstance(task_name, str) or task_name not in tasks:
        raise ProfileError(f"Unknown task {task_name!r}. Defined tasks: {', '.join(sorted(tasks))}.")
    cfg = tasks[task_name]
    argv = list(cfg["argv"])
    if extra_args is not None:
        if not cfg.get("allow_extra_args"):
            raise ProfileError(f"Task '{task_name}' does not accept extra arguments.")
        if not isinstance(extra_args, (list, tuple)) or len(extra_args) > cfg.get("max_extra_args", MAX_EXTRA_ARGS):
            raise ProfileError(f"Task '{task_name}' accepts at most {cfg.get('max_extra_args', MAX_EXTRA_ARGS)} extra arguments.")
        for arg in extra_args:
            if not isinstance(arg, str) or not arg or len(arg.encode("utf-8", errors="replace")) > MAX_ARG_BYTES or _ARG_DISALLOWED.search(arg):
                raise ProfileError("Invalid extra argument for repository task.")
            argv.append(arg)
    timeout = min(int(cfg.get("timeout_seconds") or max_timeout), max_timeout)
    return {
        "name": task_name,
        "argv": argv,
        "cwd": cfg.get("cwd", "."),
        "timeout_seconds": timeout,
        "memory_mib": cfg.get("memory_mib"),
        "needs_env": bool(cfg.get("needs_env")),
        "needs_node_env": bool(cfg.get("needs_node_env")),
        "env": dict(cfg.get("env") or {}),
        "services": tuple(cfg.get("services") or ()),
        "service_env_aliases": dict(cfg.get("service_env_aliases") or {}),
        "steps": [dict(s) for s in (cfg.get("steps") or ())],
        "description": cfg.get("description", ""),
    }


def validate_sandbox_exec_request(
    policy: RepoPolicy,
    command: object = None,
    *,
    cwd: object = None,
    script: object = None,
    script_language: object = None,
    timeout_seconds: object = None,
    env: object = None,
    services: object = None,
    steps: object = None,
    max_runner_timeout: int = 600,
) -> dict:
    """Validate a policy-enabled general isolated execution request (RG-303)."""
    cfg = policy.extra.get(SANDBOX_EXEC_PROFILE)
    if not isinstance(cfg, dict) or cfg.get("enabled") is not True:
        raise ProfileError("General isolated execution (sandbox-exec) is disabled by maintainer policy for this repository.")
    allowed_execs = tuple(cfg.get("allowed_executables") or ())
    if not allowed_execs:
        raise ProfileError("sandbox-exec policy defines no allowed executables.")
    max_t = min(int(cfg.get("max_timeout_seconds", 120)), max_runner_timeout)
    if timeout_seconds is None:
        timeout = max_t
    else:
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= max_t:
            raise ProfileError(f"timeout_seconds for sandbox-exec must be an integer between 1 and {max_t}.")
        timeout = timeout_seconds

    rel_cwd = "."
    if cwd is not None and cwd != "" and cwd != ".":
        rel_cwd = validate_repo_path(cwd)

    policy_env = dict(cfg.get("env") or {})
    allowed_env_keys = tuple(cfg.get("allowed_env_keys") or ())
    allow_caller_env = bool(cfg.get("allow_caller_env", False))
    caller_env = validate_env_vars(
        env,
        allowed_keys=allowed_env_keys if not allow_caller_env else None,
        allow_unlisted=allow_caller_env,
    )
    merged_env = {**policy_env, **caller_env}

    allowed_services = tuple(cfg.get("allow_services") or ())
    validated_services = validate_services(services, allowed_services=allowed_services)

    provided_modes = sum(x is not None for x in (command, script, steps))
    if provided_modes == 0:
        raise ProfileError("Provide one of command, script, or steps for sandbox-exec.")
    if provided_modes > 1:
        raise ProfileError("Provide only one of command, script, or steps, not multiple.")

    inline_script: dict | None = None
    validated_steps: list[dict[str, Any]] = []
    if script is not None:
        if not cfg.get("allow_inline_script", True):
            raise ProfileError("Inline reproducer scripts are disabled by policy for this repository.")
        if not isinstance(script, str) or not script.strip() or "\0" in script:
            raise ProfileError("script must be non-empty UTF-8 text without NUL bytes.")
        if len(script.encode("utf-8", errors="replace")) > MAX_INLINE_SCRIPT_BYTES:
            raise ProfileError(f"Inline script exceeds the {MAX_INLINE_SCRIPT_BYTES}-byte limit.")
        lang = (script_language or "python").strip().lower() if isinstance(script_language, str) else "python"
        if lang not in {"python", "node"}:
            raise ProfileError("script_language must be 'python' or 'node'.")
        exe = "python3" if lang == "python" else "node"
        if exe not in allowed_execs and (lang == "python" and "python" not in allowed_execs):
            raise ProfileError(f"Executable '{exe}' is not permitted by sandbox-exec policy.")
        if exe not in allowed_execs and lang == "python":
            exe = "python"
        argv = [exe, f"{INPUT_DIR}/repro_script" + (".py" if lang == "python" else ".mjs")]
        inline_script = {"language": lang, "content": script}
    elif steps is not None:
        if not isinstance(steps, (list, tuple)) or not steps or len(steps) > MAX_EXEC_STEPS:
            raise ProfileError(f"steps must be a non-empty list of at most {MAX_EXEC_STEPS} step objects.")
        for idx, raw_step in enumerate(steps):
            if not isinstance(raw_step, dict):
                raise ProfileError(f"steps[{idx}] must be an object with 'command'.")
            s_argv = validate_argv_list(raw_step.get("command"), max_items=MAX_TASK_ARGV)
            if s_argv[0] not in allowed_execs:
                raise ProfileError(f"steps[{idx}]: executable {s_argv[0]!r} is not permitted by sandbox-exec policy.")
            s_cwd = raw_step.get("cwd", rel_cwd)
            s_cwd_clean = "." if s_cwd in (None, "", ".") else validate_repo_path(s_cwd)
            s_env = validate_env_vars(
                raw_step.get("env"),
                allowed_keys=allowed_env_keys if not allow_caller_env else None,
                allow_unlisted=allow_caller_env,
            )
            s_name = str(raw_step.get("name") or f"step-{idx + 1}")[:64]
            validated_steps.append({
                "name": s_name,
                "argv": list(s_argv),
                "cwd": s_cwd_clean,
                "env": s_env,
                "continue_on_error": bool(raw_step.get("continue_on_error", False)),
            })
        argv = list(validated_steps[0]["argv"])
    else:
        argv_t = validate_argv_list(command, max_items=MAX_TASK_ARGV)
        if argv_t[0] not in allowed_execs:
            raise ProfileError(f"Executable {argv_t[0]!r} is not permitted by sandbox-exec policy. Allowed: {', '.join(allowed_execs)}.")
        argv = list(argv_t)

    return {
        "argv": argv,
        "cwd": rel_cwd,
        "timeout_seconds": timeout,
        "script": inline_script,
        "env": merged_env,
        "services": validated_services,
        "service_env_aliases": dict(cfg.get("service_env_aliases") or {}),
        "steps": validated_steps,
        "needs_env": bool(cfg.get("needs_env")),
        "needs_node_env": bool(cfg.get("needs_node_env")),
    }


def build_profile_argv(profile: str, selectors: tuple[str, ...]) -> list[str]:
    """Build the command argv for a given profile and validated selectors."""
    if profile == PROFILE_NAME:
        return build_argv(selectors)
    if profile == NODE_PROFILE:
        return build_node_argv(selectors)
    if profile == PYTHON_LINT_PROFILE:
        return ["python3", "-m", "ruff", "check", *(selectors if selectors else (".",))]
    if profile == PYTHON_TYPECHECK_PROFILE:
        return ["python3", "-m", "mypy", *(selectors if selectors else (".",))]
    if profile == PYTHON_BUILD_PROFILE:
        return ["python3", "-m", "build", "--no-isolation"]
    if profile == NODE_LINT_PROFILE:
        return ["npx", "--no-install", "eslint", *(selectors if selectors else (".",))]
    if profile == NODE_TYPECHECK_PROFILE:
        return ["npx", "--no-install", "tsc", "--noEmit"]
    if profile == NODE_BUILD_PROFILE:
        return ["npm", "run", "build"]
    if profile == CMAKE_BUILD_PROFILE:
        return ["sh", "-c", "cmake -B build -S . && cmake --build build"]
    if profile == MAKE_BUILD_PROFILE:
        return ["make"]
    if profile == C_TEST_PROFILE:
        return ["sh", "-c", "if [ -d build ]; then ctest --test-dir build --output-on-failure; else make test; fi"]
    raise ProfileError(f"Unknown execution profile: {profile}")


_REQUIREMENT = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?:\[[A-Za-z0-9._,-]+\])?==[A-Za-z0-9][A-Za-z0-9._+!*-]*")
_MARKER = re.compile(r"[A-Za-z0-9._<>=!~'\" ()-]+")
_HASHES = re.compile(r"(?:\s*--hash=sha256:[0-9a-f]{64})*")


def validate_requirements(text: object, *, require_pytest: bool = True) -> str:
    """Pinned PyPI requirements only: no URLs, paths, options, editables or includes."""
    if not isinstance(text, str) or "\0" in text:
        raise ProfileError("Requirements must be text.")
    if len(text.encode("utf-8", errors="replace")) > MAX_REQUIREMENT_BYTES:
        raise ProfileError("Requirements file is too large.")
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    if len(lines) > MAX_REQUIREMENT_LINES:
        raise ProfileError("Requirements file has too many lines.")
    kept: list[str] = []
    pins: list[list] = []  # [text, has_hash]
    for line in lines:
        body = line.strip()
        if not body or body.startswith("#"):
            continue
        body = body.removesuffix("\\").rstrip()
        if body.startswith("--hash=sha256:"):
            if _HASHES.fullmatch(body) is None or not pins:
                raise ProfileError("Invalid hash line in requirements.")
            pins[-1][1] = True
        else:
            requirement, _, marker = body.partition(";")
            hashes = ""
            for part in ("requirement", "marker"):  # hashes may follow either the pin or the environment marker
                text_ = requirement if part == "requirement" else marker
                at = text_.find("--hash")
                if at >= 0:
                    hashes = text_[at:]
                    if part == "requirement":
                        requirement = text_[:at]
                    else:
                        marker = text_[:at]
            if (_REQUIREMENT.fullmatch(requirement.strip()) is None
                    or (marker and _MARKER.fullmatch(marker.strip()) is None)
                    or (hashes and _HASHES.fullmatch(hashes) is None)):
                raise ProfileError(f"Unsupported requirement line: {body[:80]!r}. Only name==version pins are allowed.")
            pins.append([body, bool(hashes)])
        kept.append(line.rstrip())
    if any(has for _, has in pins) and not all(has for _, has in pins):
        missing = next(text for text, has in pins if not has)
        raise ProfileError(f"Hash-pinned requirements must hash every package; missing for {missing[:60]!r}.")
    if require_pytest and not any(re.match(r"\s*pytest(?:\[[^\]]*\])?==", line, re.I) for line in kept):
        raise ProfileError("The approved requirements must pin pytest.")
    return "\n".join(kept) + "\n"


def requirements_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RepoPolicy:
    """Maintainer policy for one repository; everything else is rejected."""
    repo: str
    profile: str
    test_dirs: tuple[str, ...]
    requirements: str
    requirements_sha256: str
    extra: dict = field(default_factory=dict)  # operator-defined per-profile settings: {"node-test": {...}, "browser-playwright": {...}}

    @property
    def profiles(self) -> tuple[str, ...]:
        """Every profile the maintainer enabled for this repository; nothing else may run."""
        return (self.profile, *[n for n in self.extra if n in PROFILES and n != self.profile])

    @property
    def source_exclude_prefixes(self) -> tuple[str, ...]:
        """Maintainer-configured repo-relative prefixes excluded from runner source exports."""
        return tuple(self.extra.get("source_exclude_prefixes") or ())


class RepoPolicies(dict[str, RepoPolicy]):
    """Resolve exact entries first, then an operator's browser-only owner policy."""

    def get(self, repo: str, default=None):
        if repo in self:
            return self[repo]
        if is_repo(repo):
            owner, _, _ = repo.partition("/")
            policy = super().get(owner + "/*")
            if policy is not None:
                return policy
        return default


_FORBIDDEN_NODE_SCHEMES = (
    "file:", "link:", "portal:", "workspace:", "git+", "git://", "ssh://",
    "http://", "github:", "gitlab:", "bitbucket:", "exec:", "patch:",
)
_NODE_URL_RE = re.compile(r"(?:https?|git\+https?|git\+ssh|ssh|git)://[^\s'\"<>)\]}]+", re.I)
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_FORBIDDEN_HOSTS = frozenset({
    "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback",
    "metadata", "metadata.google.internal", "metadata.azure.internal",
    "instance-data", "wpad", "isatap",
})
_FORBIDDEN_HOST_SUFFIXES = (
    ".local", ".internal", ".localhost", ".localdomain",
    ".arpa", ".lan", ".home", ".corp", ".intranet",
)
_FORBIDDEN_IPV4_NETS = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("100.64.0.0/10"),
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.0.0.0/24"),
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("198.18.0.0/15"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
    ipaddress.IPv4Network("224.0.0.0/4"),
    ipaddress.IPv4Network("240.0.0.0/4"),
)
_FORBIDDEN_IPV6_NETS = (
    ipaddress.IPv6Network("::/128"),
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("::/96"),
    ipaddress.IPv6Network("::ffff:0:0/96"),
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
    ipaddress.IPv6Network("100::/64"),
    ipaddress.IPv6Network("2001::/32"),
    ipaddress.IPv6Network("2001:2::/48"),
    ipaddress.IPv6Network("2001:db8::/32"),
    ipaddress.IPv6Network("2002::/16"),
    ipaddress.IPv6Network("fc00::/7"),
    ipaddress.IPv6Network("fe80::/10"),
    ipaddress.IPv6Network("fec0::/10"),
    ipaddress.IPv6Network("ff00::/8"),
)


def is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True for any non-global, loopback, private, link-local, CGNAT, mapped, or NAT64 address."""
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
        return True
    if not ip.is_global:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _FORBIDDEN_IPV4_NETS)
    if ip.is_site_local:
        return True
    if any(ip in net for net in _FORBIDDEN_IPV6_NETS):
        return True
    if ip.ipv4_mapped is not None and is_forbidden_ip(ip.ipv4_mapped):
        return True
    if ip.sixtofour is not None and is_forbidden_ip(ip.sixtofour):
        return True
    if ip.teredo is not None and (is_forbidden_ip(ip.teredo[0]) or is_forbidden_ip(ip.teredo[1])):
        return True
    return False


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse canonical IPv4/IPv6 or alternative numeric IPv4 representations (hex, octal, integer, shorthand)."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except OSError:
        return None


def _validate_https_host(url: str, *, allowed_hosts: set[str] | None = None, label: str = "URL") -> str:
    if not isinstance(url, str) or not url or "\\" in url or any(ord(c) <= 0x20 or ord(c) == 0x7f for c in url):
        raise ProfileError(f"{label} must be a valid https:// URL without whitespace, backslashes, or control characters.")
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ProfileError(f"{label} must use https:// with a valid hostname: {url[:120]}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ProfileError(f"{label} must not embed credentials: {url[:120]}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ProfileError(f"{label} specifies an invalid port: {url[:120]}") from exc
    if port not in (None, 443):
        raise ProfileError(f"{label} must use standard HTTPS port 443: {url[:120]}")
    host = parsed.hostname.lower().rstrip(".")
    if not host or "%" in host:
        raise ProfileError(f"{label} must specify a valid hostname: {url[:120]}")
    ip = _parse_ip_literal(host)
    if ip is not None:
        if is_forbidden_ip(ip):
            raise ProfileError(f"{label} targets a forbidden IP address '{host}'.")
        raise ProfileError(f"{label} must use a trusted DNS hostname rather than an IP address '{host}'.")
    if host in _FORBIDDEN_HOSTS or host.endswith(_FORBIDDEN_HOST_SUFFIXES):
        raise ProfileError(f"{label} targets a forbidden local/internal host '{host}'.")
    labels = host.split(".")
    if (
        len(host) > 253
        or len(labels) < 2
        or any(_DNS_LABEL_RE.fullmatch(part) is None for part in labels)
        or not any(ch.isalpha() for ch in labels[-1])
    ):
        raise ProfileError(f"{label} host '{host}' is not a valid qualified DNS hostname.")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise ProfileError(f"{label} host '{host}' is not permitted by the trusted registry policy ({', '.join(sorted(allowed_hosts))}).")
    return host


def validate_node_deps_spec(
    manager: str,
    pkg_text: str,
    lock_text: str,
    *,
    registry_url: str | None = None,
    allow_lifecycle_scripts: bool = False,
) -> dict[str, Any]:
    """Validate approved Node package.json + lockfile on both control plane and runner."""
    if manager not in {"npm", "pnpm"}:
        raise ProfileError("node-deps manager must be 'npm' or 'pnpm'.")
    if not isinstance(pkg_text, str) or not pkg_text.strip() or not isinstance(lock_text, str) or not lock_text.strip():
        raise ProfileError("node-deps requires non-empty package.json and lockfile text.")
    if "\0" in pkg_text or "\0" in lock_text:
        raise ProfileError("node-deps files must not contain NUL bytes.")
    if len(pkg_text.encode("utf-8")) > 262144 or len(lock_text.encode("utf-8")) > MAX_NODE_LOCKFILE_BYTES:
        raise ProfileError("node-deps files exceed size limits.")

    allowed_hosts = {"registry.npmjs.org"}
    if registry_url is not None:
        if not isinstance(registry_url, str) or not registry_url.startswith("https://"):
            raise ProfileError("node-deps registry_url must be an HTTPS URL.")
        allowed_hosts = {_validate_https_host(registry_url, label="node-deps.registry_url")}

    try:
        pkg_obj = json.loads(pkg_text)
    except ValueError as exc:
        raise ProfileError("Approved package.json is not valid JSON.") from exc
    if not isinstance(pkg_obj, dict):
        raise ProfileError("Approved package.json must be a JSON object.")

    for section in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies", "overrides", "resolutions"):
        deps = pkg_obj.get(section)
        if not isinstance(deps, dict):
            continue
        for dep_name, raw_spec in deps.items():
            if not isinstance(raw_spec, str):
                continue
            low = raw_spec.strip().lower()
            if any(low.startswith(prefix) for prefix in _FORBIDDEN_NODE_SCHEMES) or ".." in raw_spec:
                raise ProfileError(f"Forbidden dependency specifier for '{dep_name}' in package.json: '{raw_spec[:80]}'.")
            if low.startswith("https://"):
                _validate_https_host(raw_spec.strip(), allowed_hosts=allowed_hosts, label=f"package.json dependency '{dep_name}'")

    if manager == "npm":
        try:
            lock_obj = json.loads(lock_text)
        except ValueError as exc:
            raise ProfileError("Approved package-lock.json is not valid JSON.") from exc
        if not isinstance(lock_obj, dict):
            raise ProfileError("Approved package-lock.json must be a JSON object.")

        def _walk_lock(node: Any) -> None:
            if isinstance(node, dict):
                if node.get("link") is True:
                    raise ProfileError("Local symlinked dependencies ('link: true') are forbidden in package-lock.json.")
                resolved = node.get("resolved")
                if isinstance(resolved, str) and resolved:
                    low = resolved.strip().lower()
                    if any(low.startswith(p) for p in _FORBIDDEN_NODE_SCHEMES) or ".." in resolved:
                        raise ProfileError(f"Forbidden resolved dependency source in package-lock.json: '{resolved[:100]}'.")
                    _validate_https_host(resolved.strip(), allowed_hosts=allowed_hosts, label="package-lock.json resolved URL")
                for v in node.values():
                    _walk_lock(v)
            elif isinstance(node, list):
                for item in node:
                    _walk_lock(item)

        _walk_lock(lock_obj)
    else:
        bad_pnpm_re = re.compile(r"(?<![A-Za-z0-9_-])(?:file:|link:|portal:|git\+|ssh://|git://|http://)", re.I)
        for line in lock_text.splitlines():
            stripped = line.strip()
            low = stripped.lower()
            if bad_pnpm_re.search(stripped):
                raise ProfileError(f"Forbidden dependency source in pnpm-lock.yaml: '{stripped[:100]}'.")
            if "tarball:" in low or "directory:" in low:
                if ".." in stripped:
                    raise ProfileError("Path traversal is forbidden in pnpm-lock.yaml.")
            for m in _NODE_URL_RE.finditer(stripped):
                _validate_https_host(m.group(0), allowed_hosts=allowed_hosts, label="pnpm-lock.yaml URL")

    lockfile_name = "pnpm-lock.yaml" if manager == "pnpm" else "package-lock.json"
    digest_material = f"{manager}\0{int(bool(allow_lifecycle_scripts))}\0{registry_url or ''}\0{pkg_text}\0{lock_text}"
    return {
        "manager": manager,
        "package_json": pkg_text,
        "lockfile": lock_text,
        "lockfile_name": lockfile_name,
        "allow_lifecycle_scripts": bool(allow_lifecycle_scripts),
        "registry_url": registry_url,
        "sha256": hashlib.sha256(digest_material.encode("utf-8")).hexdigest(),
    }


def load_policies(path: str | Path) -> RepoPolicies:
    """Parse the maintainer-controlled TOML policy file (keys are casefolded repositories)."""
    file = Path(path)
    with file.open("rb") as handle:
        data = tomllib.load(handle)
    templates = data.get("templates", {})
    repos = data.get("repos", {})
    if not isinstance(templates, dict) or not isinstance(repos, dict):
        raise ProfileError("Policy templates and repos must be TOML tables.")
    policies = RepoPolicies()
    for repo, raw_entry in sorted(repos.items(), key=lambda item: not item[0].endswith("/*")):
        owner_default = repo.endswith("/*") and is_repo(repo[:-1] + "placeholder")
        if not (is_repo(repo) or owner_default) or not isinstance(raw_entry, dict):
            raise ProfileError(f"Invalid repository policy '{repo}'.")
        if repo.casefold() in policies:
            raise ProfileError(f"Duplicate repository policy for {repo}.")
        entry = dict(raw_entry)
        template_name = entry.get("template")
        if template_name:
            if template_name not in templates or not isinstance(templates[template_name], dict):
                raise ProfileError(f"Unknown template '{template_name}' for {repo}.")
            entry = {**templates[template_name], **entry}
        inherited = None
        if "inherit_browser" in entry:
            if owner_default or type(entry["inherit_browser"]) is not bool:
                raise ProfileError(f"inherit_browser must be boolean and is only valid on exact repository policies ({repo}).")
            if entry["inherit_browser"]:
                inherited = dict.get(policies, repo.casefold().partition("/")[0] + "/*")
                if inherited is None:
                    raise ProfileError(f"No owner browser policy to inherit for {repo}.")
        profile = entry.get("profile", PROFILE_NAME)
        enabled = entry.get("profiles", [])
        if not isinstance(enabled, list) or any(not isinstance(p, str) or p not in PROFILES for p in enabled):
            raise ProfileError(f"Invalid enabled profiles for {repo}.")
        owner_exec_opt_in = entry.get("allow_owner_wildcard_execution", False)
        if "allow_owner_wildcard_execution" in entry:
            if not owner_default or type(owner_exec_opt_in) is not bool:
                raise ProfileError(f"allow_owner_wildcard_execution must be boolean and is only valid on owner policies ({repo}).")
        if owner_default and not owner_exec_opt_in and (
            set(entry) - {"template", "profile", "test_dirs", "profiles", BROWSER_PROFILE, PLAYWRIGHT_SPEC_PROFILE, "allow_owner_wildcard_execution"}
            or profile not in {BROWSER_PROFILE, PLAYWRIGHT_SPEC_PROFILE}
            or any(p not in {BROWSER_PROFILE, PLAYWRIGHT_SPEC_PROFILE} for p in enabled)
            or BROWSER_PROFILE in entry
            or any(k in entry.get(PLAYWRIGHT_SPEC_PROFILE, {}) for k in ("launcher", "needs_env", "suites"))
        ):
            raise ProfileError(
                f"Owner policy {repo} may only enable browser profiles without custom launchers or dependency preparation "
                f"(set allow_owner_wildcard_execution = true to explicitly opt in)."
            )
        if profile not in PROFILES:
            raise ProfileError(f"Unknown profile '{profile}' for {repo}.")
        dirs = entry.get("test_dirs", ["tests"])
        if not isinstance(dirs, list) or not dirs:
            raise ProfileError(f"test_dirs for {repo} must be a non-empty list.")
        roots = []
        for item in dirs:
            if not isinstance(item, str) or _SELECTOR_PATH.fullmatch(item.rstrip("/")) is None:
                raise ProfileError(f"Invalid test directory for {repo}.")
            roots.append(item.rstrip("/"))
        req_name = entry.get("requirements")
        if profile == PROFILE_NAME or req_name is not None:
            if not isinstance(req_name, str) or not req_name:
                raise ProfileError(f"{repo} requires an approved 'requirements' file.")
            req_path = (file.parent / req_name).resolve()
            if file.parent.resolve() not in req_path.parents:
                raise ProfileError("Requirements files must live beside the policy file.")
            try:
                needs_pytest = (profile == PROFILE_NAME) or (PROFILE_NAME in enabled)
                text = validate_requirements(req_path.read_text(encoding="utf-8"), require_pytest=needs_pytest)
            except (OSError, UnicodeError, ProfileError) as exc:
                raise ProfileError(f"Cannot load approved requirements for {repo} from {req_path.name} ({type(exc).__name__}). "
                                   "Check the file and package pins.") from exc
        else:
            text = ""  # a profile without Python dependencies has nothing to approve
        extra: dict = {}
        if "source_exclude_prefixes" in entry:
            extra["source_exclude_prefixes"] = validate_source_exclude_prefixes(
                entry["source_exclude_prefixes"], test_dirs=tuple(roots),
            )
        for p in enabled:
            if p != profile and p not in {SANDBOX_EXEC_PROFILE, REPO_TASK_PROFILE}:
                extra.setdefault(p, {})
        for p_name in PROFILES:
            if p_name in entry and p_name not in {NODE_PROFILE, BROWSER_PROFILE, PLAYWRIGHT_SPEC_PROFILE, SANDBOX_EXEC_PROFILE, REPO_TASK_PROFILE} and p_name != profile:
                val = entry[p_name]
                if isinstance(val, dict):
                    cleaned_p: dict = dict(val)
                    if "cwd" in cleaned_p and cleaned_p["cwd"] != ".":
                        cleaned_p["cwd"] = validate_repo_path(cleaned_p["cwd"])
                    if "env" in cleaned_p:
                        cleaned_p["env"] = validate_env_vars(cleaned_p["env"])
                    extra[p_name] = cleaned_p
                else:
                    extra[p_name] = {}
        if NODE_PROFILE in entry:
            table = entry[NODE_PROFILE]
            node_dirs = table.get("test_dirs", dirs) if isinstance(table, dict) else None
            if not isinstance(node_dirs, list) or not node_dirs or any(
                    not isinstance(d, str) or _SELECTOR_PATH.fullmatch(d.rstrip("/")) is None for d in node_dirs):
                raise ProfileError(f"Invalid {NODE_PROFILE} settings for {repo}.")
            node_extra: dict = {"test_dirs": tuple(d.rstrip("/") for d in node_dirs)}
            if isinstance(table, dict) and table.get("cwd") not in (None, "", "."):
                node_extra["cwd"] = validate_repo_path(table["cwd"])
            extra[NODE_PROFILE] = node_extra
        if BROWSER_PROFILE in entry:
            from remotegear.browser_spec import SpecError, validate_serve
            table = entry[BROWSER_PROFILE]
            try:
                if not isinstance(table, dict):
                    raise SpecError("the browser table must be an object.")
                app_profiles: dict[str, dict[str, Any]] = {}
                raw_profiles = table.get("profiles")
                if isinstance(raw_profiles, dict):
                    for prof_name, prof_cfg in raw_profiles.items():
                        if not isinstance(prof_name, str) or not prof_name:
                            raise SpecError("application launch profile names must be non-empty strings.")
                        prof_dict = dict(prof_cfg) if isinstance(prof_cfg, dict) else prof_cfg
                        if isinstance(prof_dict, dict):
                            prof_dict.setdefault("profile", prof_name)
                        app_profiles[prof_name] = validate_serve(prof_dict)
                default_serve = validate_serve(table) if table.get("kind") else (
                    app_profiles.get("default") or (next(iter(app_profiles.values())) if app_profiles else None)
                )
                if default_serve is None:
                    raise SpecError("no default serve policy or application launch profile defined.")
                if "default" not in app_profiles:
                    app_profiles["default"] = default_serve
                extra[BROWSER_PROFILE] = {"serve": default_serve, "profiles": app_profiles}
            except SpecError as exc:
                raise ProfileError(f"Invalid {BROWSER_PROFILE} settings for {repo}: {exc}") from exc
        if PLAYWRIGHT_SPEC_PROFILE in entry:
            table = entry[PLAYWRIGHT_SPEC_PROFILE]
            if not isinstance(table, dict):
                raise ProfileError(f"Invalid {PLAYWRIGHT_SPEC_PROFILE} settings for {repo}.")
            specs_val = table.get("specs", [])
            dirs_val = table.get("spec_dirs", [])
            launcher_val = table.get("launcher")
            config_val = table.get("config")
            try:
                if not isinstance(specs_val, list) or not isinstance(dirs_val, list):
                    raise ProfileError("specs and spec_dirs must be lists")
                dirs_ = tuple(validate_repo_path(d) for d in dirs_val)
                specs = tuple(validate_playwright_spec_selector(spec)[1]["spec_path"] for spec in specs_val)
                raw_suites = table.get("suites", {})
                if not isinstance(raw_suites, dict):
                    raise ProfileError("suites must be a table keyed by spec directory")
                suites = {}
                for root, suite in raw_suites.items():
                    if not isinstance(suite, dict) or set(suite) - {"config", "launcher", "needs_env"}:
                        raise ProfileError("each suite must specify a config and can specify launcher and needs_env")
                    suite_root = validate_repo_path(root)
                    if suite_root in suites:
                        raise ProfileError(f"duplicate suite directory {suite_root}")
                    suite_env = suite.get("needs_env", False)
                    if type(suite_env) is not bool or (suite_env and not text):
                        raise ProfileError("suite needs_env must be boolean and requires an approved requirements file when true")
                    suites[suite_root] = {
                        "config": validate_repo_path(suite.get("config")),
                        "launcher": validate_repo_path(suite["launcher"]) if "launcher" in suite else None,
                        "needs_env": suite_env,
                    }
                dirs_ += tuple(suites)
                default = table.get("default_spec", specs[0] if len(specs) == 1 else None)
                if default is not None:
                    default, _ = validate_playwright_spec_selector(default, specs, dirs_, tuple(roots))
                needs_env = table.get("needs_env", launcher_val is not None and bool(text))
                if type(needs_env) is not bool or (needs_env and not text):
                    raise ProfileError("needs_env must be boolean and requires an approved requirements file when true")
                if launcher_val is not None and config_val is None:
                    raise ProfileError("a custom launcher requires an explicit config path")
                extra[PLAYWRIGHT_SPEC_PROFILE] = {
                    "specs": specs, "spec_dirs": dirs_, "default_spec": default, "needs_env": needs_env, "suites": suites,
                    "launcher": validate_repo_path(launcher_val) if launcher_val is not None else None,
                    "config": validate_repo_path(config_val) if config_val is not None else None,
                }
            except ProfileError as exc:
                raise ProfileError(f"Invalid {PLAYWRIGHT_SPEC_PROFILE} settings for {repo}: {exc}.") from exc
        if "publish" in entry:
            pub = entry["publish"]
            allowed_pub_keys = {
                "exempt_paths", "allowed_paths", "max_files", "max_changed_lines", "max_patch_bytes",
                "allow_new_branch_publish", "allow_existing_branch_publish", "allow_draft_pr",
                "allow_sensitive_categories", "allowed_branch_prefixes", "protected_branches",
                "require_green_validation",
            }
            if not isinstance(pub, dict) or set(pub) - allowed_pub_keys:
                raise ProfileError(f"Invalid publish policy for {repo}.")
            exemptions = pub.get("exempt_paths", pub.get("allowed_paths", []))
            if not isinstance(exemptions, list) or len(exemptions) > 100:
                raise ProfileError(f"Publish exemptions for {repo} must be a list of up to 100 exact paths.")
            try:
                paths = tuple(validate_repo_path(path) for path in exemptions)
            except ProfileError as exc:
                raise ProfileError(f"Invalid publish exemption path for {repo}.") from exc
            pub_policy: dict = {"exempt_paths": paths}
            for key, ceiling in (("max_files", 500), ("max_changed_lines", 100000), ("max_patch_bytes", 16 * 1024 * 1024)):
                if key in pub:
                    val = pub[key]
                    if type(val) is not int or not 1 <= val <= ceiling:
                        raise ProfileError(f"Invalid publish.{key} for {repo}: must be 1..{ceiling}.")
                    pub_policy[key] = val
            for flag in ("allow_new_branch_publish", "allow_existing_branch_publish", "allow_draft_pr", "require_green_validation"):
                if flag in pub:
                    if type(pub[flag]) is not bool:
                        raise ProfileError(f"Invalid publish.{flag} for {repo}: must be boolean.")
                    pub_policy[flag] = pub[flag]
            if "allowed_branch_prefixes" in pub:
                prefixes = pub["allowed_branch_prefixes"]
                if not isinstance(prefixes, list) or len(prefixes) > 20 or any(
                    not isinstance(p, str) or not _BRANCH_PREFIX_RE.fullmatch(p) for p in prefixes
                ):
                    raise ProfileError(f"Invalid publish.allowed_branch_prefixes for {repo}: prefixes must end with '/' (e.g. 'feature/').")
                pub_policy["allowed_branch_prefixes"] = tuple(dict.fromkeys(prefixes))
            if "protected_branches" in pub:
                prot = pub["protected_branches"]
                if not isinstance(prot, list) or len(prot) > 50 or any(
                    not isinstance(p, str) or not _BRANCH_PATTERN_RE.fullmatch(p) for p in prot
                ):
                    raise ProfileError(f"Invalid publish.protected_branches for {repo}.")
                pub_policy["protected_branches"] = tuple(dict.fromkeys(prot))
            if "allow_sensitive_categories" in pub:
                cats = pub["allow_sensitive_categories"]
                valid_cats = {"dependency_manifests", "build_config", "ci_workflows", "deployment_scripts", "executable_files"}
                if not isinstance(cats, list) or any(not isinstance(c, str) or c not in valid_cats for c in cats):
                    raise ProfileError(f"Invalid publish.allow_sensitive_categories for {repo}.")
                pub_policy["allow_sensitive_categories"] = tuple(dict.fromkeys(cats))
            extra["publish"] = pub_policy
        if "workspace" in entry:
            ws_pol = entry["workspace"]
            ws_specs = {
                "ttl_hours": (0.1, 720.0, float),
                "max_ttl_hours": (0.1, 720.0, float),
                "protected_ttl_hours": (0.1, 720.0, float),
                "protected_max_ttl_hours": (0.1, 720.0, float),
                "max_workspace_mib": (8, 16384, int),
                "max_file_bytes": (1024, 16 * 1024 * 1024, int),
                "max_changed_files": (1, 5000, int),
                "max_checkpoints": (1, 500, int),
                "max_runs": (1, 2000, int),
                "read_max_lines": (50, 2000, int),
                "read_max_bytes": (4096, 262144, int),
                "search_max_results": (10, 500, int),
                "recovery_retention_hours": (1.0, 720.0, float),
            }
            if not isinstance(ws_pol, dict) or set(ws_pol) - set(ws_specs):
                raise ProfileError(f"Invalid workspace policy for {repo}.")
            cleaned_ws: dict = {}
            for k, (low, high, cast) in ws_specs.items():
                if k in ws_pol:
                    val = ws_pol[k]
                    if isinstance(val, bool) or not isinstance(val, (int, float)):
                        raise ProfileError(f"Invalid workspace.{k} for {repo}: must be between {low} and {high}.")
                    if cast is int and not isinstance(val, int):
                        raise ProfileError(f"Invalid workspace.{k} for {repo}: must be an integer between {low} and {high}.")
                    num = cast(val)
                    if not low <= num <= high:
                        raise ProfileError(f"Invalid workspace.{k} for {repo}: must be between {low} and {high}.")
                    cleaned_ws[k] = num
            extra["workspace"] = cleaned_ws
        if "tasks" in entry:
            raw_tasks = entry["tasks"]
            if not isinstance(raw_tasks, dict) or not raw_tasks:
                raise ProfileError(f"Invalid tasks table for {repo}.")
            parsed_tasks: dict[str, dict] = {}
            for t_name, t_cfg in raw_tasks.items():
                if not isinstance(t_name, str) or not _TASK_NAME.fullmatch(t_name) or not isinstance(t_cfg, dict):
                    raise ProfileError(f"Invalid task definition '{t_name}' for {repo}.")
                raw_steps = t_cfg.get("steps")
                parsed_steps: list[dict] = []
                if raw_steps is not None:
                    if not isinstance(raw_steps, list) or not raw_steps or len(raw_steps) > MAX_EXEC_STEPS:
                        raise ProfileError(f"Invalid steps for task '{t_name}' in {repo}.")
                    for idx, st in enumerate(raw_steps):
                        if not isinstance(st, dict):
                            raise ProfileError(f"Invalid step {idx} for task '{t_name}' in {repo}.")
                        st_argv = validate_argv_list(st.get("argv") or st.get("command"))
                        st_cwd = st.get("cwd", t_cfg.get("cwd", "."))
                        if st_cwd != ".":
                            st_cwd = validate_repo_path(st_cwd)
                        st_env = validate_env_vars(st.get("env"))
                        parsed_steps.append({
                            "name": str(st.get("name") or f"step-{idx + 1}")[:64],
                            "argv": list(st_argv),
                            "cwd": st_cwd,
                            "env": st_env,
                            "continue_on_error": bool(st.get("continue_on_error", False)),
                        })
                    argv = tuple(parsed_steps[0]["argv"])
                else:
                    argv = validate_argv_list(t_cfg.get("argv"))
                cwd_val = t_cfg.get("cwd", ".")
                if cwd_val != ".":
                    cwd_val = validate_repo_path(cwd_val)
                allow_extra = bool(t_cfg.get("allow_extra_args", False))
                max_extra = int(t_cfg.get("max_extra_args", MAX_EXTRA_ARGS))
                if not 0 <= max_extra <= MAX_EXTRA_ARGS:
                    raise ProfileError(f"Invalid max_extra_args for task '{t_name}' in {repo}.")
                t_timeout = t_cfg.get("timeout_seconds")
                if t_timeout is not None and (type(t_timeout) is not int or not 10 <= t_timeout <= 3600):
                    raise ProfileError(f"Invalid timeout_seconds for task '{t_name}' in {repo}.")
                t_mem = t_cfg.get("memory_mib")
                if t_mem is not None and (type(t_mem) is not int or not 128 <= t_mem <= 65536):
                    raise ProfileError(f"Invalid memory_mib for task '{t_name}' in {repo}.")
                t_env = validate_env_vars(t_cfg.get("env"))
                t_services = validate_services(t_cfg.get("services"))
                t_service_aliases = validate_service_env_aliases(t_cfg.get("service_env_aliases"))
                parsed_tasks[t_name] = {
                    "argv": argv,
                    "cwd": cwd_val,
                    "allow_extra_args": allow_extra,
                    "max_extra_args": max_extra,
                    "timeout_seconds": t_timeout,
                    "memory_mib": t_mem,
                    "needs_env": bool(t_cfg.get("needs_env", False)),
                    "needs_node_env": bool(t_cfg.get("needs_node_env", False)),
                    "env": t_env,
                    "services": t_services,
                    "service_env_aliases": t_service_aliases,
                    "steps": parsed_steps,
                    "description": str(t_cfg.get("description", ""))[:200],
                }
            extra["tasks"] = parsed_tasks
            extra.setdefault(REPO_TASK_PROFILE, {"tasks": tuple(sorted(parsed_tasks))})
        if SANDBOX_EXEC_PROFILE in entry:
            se = entry[SANDBOX_EXEC_PROFILE]
            if not isinstance(se, dict):
                raise ProfileError(f"Invalid {SANDBOX_EXEC_PROFILE} settings for {repo}.")
            se_enabled = se.get("enabled", False) is True
            raw_families = se.get("command_families", [])
            if not isinstance(raw_families, list):
                raise ProfileError(f"Invalid command_families for {SANDBOX_EXEC_PROFILE} in {repo}.")
            default_execs = [] if raw_families else ["python3", "python", "node"]
            raw_execs = se.get("allowed_executables", default_execs)
            if not isinstance(raw_execs, list):
                raise ProfileError(f"Invalid allowed_executables for {SANDBOX_EXEC_PROFILE} in {repo}.")
            expanded_execs = expand_command_families(raw_execs, raw_families)
            if not expanded_execs:
                raise ProfileError(f"Invalid allowed_executables for {SANDBOX_EXEC_PROFILE} in {repo}.")
            se_timeout = se.get("max_timeout_seconds", 120)
            if type(se_timeout) is not int or not 10 <= se_timeout <= 3600:
                raise ProfileError(f"Invalid max_timeout_seconds for {SANDBOX_EXEC_PROFILE} in {repo}.")
            se_env = validate_env_vars(se.get("env"))
            raw_env_keys = se.get("allowed_env_keys", [])
            if not isinstance(raw_env_keys, list) or any(
                not isinstance(k, str) or not _ENV_KEY_RE.fullmatch(k) or k in _FORBIDDEN_ENV_KEYS
                or any(k.startswith(p) for p in _FORBIDDEN_ENV_PREFIXES)
                for k in raw_env_keys
            ):
                raise ProfileError(f"Invalid allowed_env_keys for {SANDBOX_EXEC_PROFILE} in {repo}.")
            se_services = validate_services(se.get("allow_services"))
            se_service_aliases = validate_service_env_aliases(se.get("service_env_aliases"))
            if se_enabled:
                extra[SANDBOX_EXEC_PROFILE] = {
                    "enabled": True,
                    "allowed_executables": expanded_execs,
                    "command_families": tuple(dict.fromkeys(raw_families)),
                    "max_timeout_seconds": se_timeout,
                    "allow_inline_script": bool(se.get("allow_inline_script", True)),
                    "needs_env": bool(se.get("needs_env", False)),
                    "needs_node_env": bool(se.get("needs_node_env", False)),
                    "env": se_env,
                    "allowed_env_keys": tuple(dict.fromkeys(raw_env_keys)),
                    "allow_caller_env": bool(se.get("allow_caller_env", False)),
                    "allow_services": se_services,
                    "service_env_aliases": se_service_aliases,
                }
            else:
                extra.pop(SANDBOX_EXEC_PROFILE, None)
        if "node-deps" in entry:
            nd = entry["node-deps"]
            if not isinstance(nd, dict):
                raise ProfileError(f"Invalid node-deps policy for {repo}.")
            mgr = nd.get("manager", "npm")
            if mgr not in {"npm", "pnpm"}:
                raise ProfileError(f"node-deps.manager for {repo} must be 'npm' or 'pnpm'.")
            pkg_name = nd.get("package_json")
            lock_name = nd.get("lockfile")
            if not isinstance(pkg_name, str) or not pkg_name or not isinstance(lock_name, str) or not lock_name:
                raise ProfileError(f"node-deps for {repo} requires approved 'package_json' and 'lockfile' files beside policy.toml.")
            pkg_path = (file.parent / pkg_name).resolve()
            lock_path = (file.parent / lock_name).resolve()
            if file.parent.resolve() not in pkg_path.parents or file.parent.resolve() not in lock_path.parents:
                raise ProfileError("node-deps files must live beside the policy file.")
            try:
                pkg_text = pkg_path.read_text(encoding="utf-8")
                lock_text = lock_path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise ProfileError(f"Cannot load approved node-deps files for {repo}: {type(exc).__name__}") from exc
            if len(lock_text.encode("utf-8")) > MAX_NODE_LOCKFILE_BYTES or len(pkg_text.encode("utf-8")) > 262144:
                raise ProfileError(f"Approved node-deps files for {repo} exceed size limits.")
            allow_scripts = bool(nd.get("allow_lifecycle_scripts", False))
            reg_url = nd.get("registry_url")
            nd_spec = validate_node_deps_spec(
                mgr, pkg_text, lock_text, registry_url=reg_url, allow_lifecycle_scripts=allow_scripts,
            )
            subdir = nd.get("subdir")
            if subdir not in (None, "", "."):
                nd_spec["subdir"] = validate_repo_path(subdir)
            extra["node-deps"] = nd_spec
        if inherited is not None:
            for enabled_profile in inherited.profiles:
                if enabled_profile in {BROWSER_PROFILE, PLAYWRIGHT_SPEC_PROFILE}:
                    extra.setdefault(enabled_profile, inherited.extra.get(enabled_profile, {}))
        policies[repo.casefold()] = RepoPolicy(repo, profile, tuple(roots), text, requirements_digest(text), extra)
    return policies
