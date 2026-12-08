"""Runtime capability discovery: what this deployment can actually do, with evidence for each claim.

Each capability separates six distinct facts so a caller never mistakes one for another:
  implemented  the feature exists in this RemoteGear build
  configured   the operator provided what it needs (runner command, policy, ...)
  installed    the required executables were observed on the runner (or True for control-plane features; None if unprobed)
  operational  observed working just now (a live probe), or None when it has not been observed
  authorized   the calling principal may use it (repository allowlist, execution policy)
  qualified    qualified for the requested repository (authorized, installed, and operational is not False; None if no repo)

Nothing here executes repository code, and nothing secret is reported: no tokens, credentials, hostnames,
filesystem paths or runner command lines.
"""
from __future__ import annotations

import functools
import os
import subprocess
from pathlib import Path
from typing import Any

from remotegear import __version__
from remotegear.authorization import AUTHORIZATION_MODEL
from remotegear.config import Settings
from remotegear import browser_spec
from remotegear.profile import BROWSER_PROFILE, PLAYWRIGHT_SPEC_PROFILE, REGISTRY, RepoPolicy
from remotegear.run_tests import DIRECT_PROFILES
from remotegear.sandbox import profile_availability

# Tools that cannot work without a configured runner; the server registers them either way and explains why.
RUNNER_TOOLS = ("test_run", "test_result", "test_run_list", "workspace_run", "test_cancel", "browser_run", "validation_campaign")
WORKSPACE_TOOLS = ("workspace_create", "workspace_read", "workspace_search", "workspace_edit", "workspace_diff",
                   "workspace_history", "workspace_run", "workspace_manage", "workspace_list", "workspace_status",
                   "publish_plan", "publish_apply", "validation_campaign")
TOOL_CATEGORIES: dict[str, tuple[str, ...]] = {
    "observation": (
        "pr_evidence", "pr_triage", "ci_diagnose", "pr_conflicts", "pr_rebase_preview",
        "test_run_list", "test_result", "workspace_read", "workspace_search", "workspace_diff",
        "workspace_history", "workspace_list", "workspace_status", "campaign_status",
        "artifact_get", "remotegear_capabilities",
    ),
    "workspace_local": (
        "workspace_create", "workspace_edit", "workspace_manage", "browser_close",
        "publish_plan", "pr_body_plan",
    ),
    "isolated_execution": (
        "test_run", "workspace_run", "browser_run", "validation_campaign",
        "test_cancel", "campaign_cancel",
    ),
    "external_mutation": (
        "quick_fix", "pr_rebase", "ci_control", "publish_apply", "pr_body_apply",
    ),
}
RUNNER_PROTOCOL = 1


@functools.lru_cache(maxsize=1)
def source_revision() -> dict[str, Any]:
    """Build identity: operator-stamped values win; files win; a development checkout falls back to its own git HEAD."""
    stamped = (
        os.environ.get("REMOTEGEAR_BUILD_REVISION")
        or os.environ.get("ODYTOR_BUILD_REVISION")
        or os.environ.get("GIT_COMMIT")
        or os.environ.get("SOURCE_SHA")
        or ""
    ).strip().lower()
    build_id = (
        os.environ.get("REMOTEGEAR_BUILD_ID")
        or os.environ.get("ODYTOR_BUILD_ID")
        or os.environ.get("BUILD_ID")
        or ""
    ).strip()[:64] or None
    build_time = (
        os.environ.get("REMOTEGEAR_BUILD_TIME")
        or os.environ.get("ODYTOR_BUILD_TIME")
        or os.environ.get("BUILD_TIME")
        or ""
    ).strip() or None
    image_digest = (
        os.environ.get("REMOTEGEAR_IMAGE_DIGEST")
        or os.environ.get("ODYTOR_IMAGE_DIGEST")
        or ""
    ).strip() or None

    if not stamped:
        for candidate_path in (
            Path("/etc/remotegear/DEPLOYED_SOURCE_SHA"),
            Path("/etc/odytor/DEPLOYED_SOURCE_SHA"),
            Path("/home/git-plus/DEPLOYED_SOURCE_SHA"),
            Path("/app/DEPLOYED_SOURCE_SHA"),
            Path(__file__).resolve().parent.parent / "DEPLOYED_SOURCE_SHA",
        ):
            try:
                if candidate_path.is_file():
                    content = candidate_path.read_text(encoding="utf-8").strip().lower()
                    if content:
                        stamped = content
                        break
            except OSError:
                pass

    if stamped:
        if 7 <= len(stamped) <= 40 and all(c in "0123456789abcdef" for c in stamped):
            info: dict[str, Any] = {"revision": stamped, "source": "build_stamp", "build_id": build_id}
            if build_time:
                info["build_time"] = build_time
            if image_digest:
                info["image_digest"] = image_digest
            return info

    root = Path(__file__).resolve().parent.parent
    if (root / ".git").exists():
        env = {"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        try:
            head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], env=env, capture_output=True, text=True, timeout=5)
            dirty = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"], env=env,
                                   capture_output=True, text=True, timeout=5)
            if head.returncode == 0 and len(head.stdout.strip()) == 40:
                info = {"revision": head.stdout.strip(), "source": "git_checkout", "build_id": build_id,
                        "working_tree_dirty": bool(dirty.stdout.strip())}
                if build_time:
                    info["build_time"] = build_time
                return info
        except (OSError, subprocess.SubprocessError):
            pass

    return {"revision": None, "source": "unknown", "build_id": build_id,
            "note": "No build stamp. Set REMOTEGEAR_BUILD_REVISION (40-hex commit) or provide DEPLOYED_SOURCE_SHA when building/deploying."}


def _capability(
    name: str,
    *,
    implemented: bool = True,
    installed: bool | None,
    configured: bool,
    operational: bool | None,
    authorized: bool | None,
    qualified: bool | None = None,
    reason: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    available = (
        implemented
        and configured
        and installed is not False
        and operational is not False
        and authorized is not False
    )
    row = {
        "name": name,
        "implemented": implemented,
        "configured": configured,
        "installed": installed,
        "operational": operational,
        "authorized": authorized,
        "qualified": qualified,
        "available": available,
    }
    if not available:
        row["reason"] = reason or (
            "not configured" if not configured
            else "not installed" if installed is False
            else "not operational" if operational is False
            else "not authorized"
        )
    row.update(extra)
    return row


def describe(
    cfg: Settings,
    *,
    policies: dict[str, RepoPolicy],
    service: Any | None,
    remote: bool,
    principal: str | None,
    repo: str | None = None,
    probe: bool = False,
    operations: tuple[str, ...] = (),
    workspaces_enabled: bool = False,
    runner_facts: dict[str, Any] | None = None,
    detailed: bool = False,
) -> dict[str, Any]:
    """Assemble the capability report. `runner_facts` is supplied only when the caller requested a live probe."""
    runs = cfg.testing
    repo_key = repo.strip().casefold() if repo else None
    repo_allowed = cfg.is_repo_allowed(repo) if repo else None
    policy = policies.get(repo_key) if repo_key and repo_allowed else None
    if runs is None:
        runner_state: dict[str, Any] = {"state": "not_configured"}
    elif runner_facts is not None:
        runner_state = runner_facts
    else:
        runner_state = {"state": "not_probed", "hint": "Pass probe_runner=true to observe the runner now."}
    operational = None if runs is None else (runner_state.get("state") == "ok" if runner_facts is not None else None)
    facts = runner_state.get("facts") or {}
    # Derive accurate profile availability from raw observed image tools when available so an older runner
    # image probe that only checked python/node never misreports ruff/mypy/eslint/tsc as installed.
    raw_tools = (facts.get("image") or {}).get("tools") if isinstance(facts.get("image"), dict) else None
    if isinstance(raw_tools, dict):
        runner_profiles = profile_availability(raw_tools)
    else:
        runner_profiles = facts.get("profiles") if isinstance(facts.get("profiles"), dict) else {}

    runner_installed = (
        True if (runner_facts is not None and runner_state.get("state") == "ok")
        else False if (runner_facts is not None and runner_state.get("state") != "ok")
        else None
    )
    exec_authorized = None if repo is None else bool(repo_allowed and policy is not None)
    exec_qualified = (
        None if repo is None else (
            bool(exec_authorized) and (operational is True) if runner_facts is not None else (False if not exec_authorized else None)
        )
    )
    execution = _capability(
        "isolated_execution", implemented=True, installed=runner_installed if runner_facts is not None else True,
        configured=runs is not None, operational=operational, authorized=exec_authorized, qualified=exec_qualified,
        reason=("Isolated execution is not configured on this server (REMOTEGEAR_TEST_RUNNER_COMMAND, REMOTEGEAR_TEST_POLICIES)."
                if runs is None else
                (f"Repository '{repo}' is not permitted by this server." if repo_allowed is False else
                 f"Repository '{repo}' has no maintainer execution policy." if repo and policy is None else
                 "The runner did not pass its live probe." if operational is False else None)),
        runner=runner_state)
    ws_authorized = None if repo is None else bool(repo_allowed)
    workspace = _capability(
        "workspaces", implemented=True, installed=True, configured=workspaces_enabled, operational=None,
        authorized=ws_authorized, qualified=(None if repo is None else bool(workspaces_enabled and ws_authorized)),
        reason=("Workspaces are disabled on this server (REMOTEGEAR_WORKSPACES=off)." if not workspaces_enabled else
                f"Repository '{repo}' is not permitted by this server." if repo_allowed is False else None),
        executes_code=False, tools=[t for t in WORKSPACE_TOOLS if t in operations and t != "workspace_run"])

    profiles = []
    browser_settings = policy.extra.get(BROWSER_PROFILE, {}) if policy else {}
    app_configured = bool(browser_settings.get("serve"))
    for name, spec in sorted(REGISTRY.items()):
        seen = runner_profiles.get(name) if isinstance(runner_profiles.get(name), dict) else {}
        installed_on_runner = seen.get("installed") if "installed" in seen else None
        missing_tools = seen.get("missing_tools", []) if "installed" in seen else None
        unobserved_tools = seen.get("unobserved_tools") if "unobserved_tools" in seen else None
        enabled_for_repo = None if policy is None else (name in policy.profiles)
        prof_qualified = (
            None if repo is None else (
                False if (not repo_allowed or not enabled_for_repo or installed_on_runner is False or operational is False)
                else (True if (enabled_for_repo and installed_on_runner is True and operational is True) else None)
            )
        )
        if detailed:
            row: dict[str, Any] = {
                "name": name, "version": spec.version, "kind": spec.kind, "runtime": spec.runtime,
                "summary": spec.summary, "commands": list(spec.commands),
                "network": "none (sandbox runs --network=none; dependency preparation runs --network=none via host-side CONNECT allowlist proxy)" if spec.needs_env else "none",
                "needs_tools": list(spec.tools),
                "implemented": True,
                "installed_on_runner": installed_on_runner,
                "missing_tools": missing_tools,
                "enabled_for_repo": enabled_for_repo,
                "qualified_for_repo": prof_qualified,
            }
            if unobserved_tools:
                row["unobserved_tools"] = unobserved_tools
        else:
            row = {
                "name": name, "kind": spec.kind, "runtime": spec.runtime,
                "installed_on_runner": installed_on_runner,
                "enabled_for_repo": enabled_for_repo,
                "qualified_for_repo": prof_qualified,
            }
            if missing_tools:
                row["missing_tools"] = missing_tools
            if unobserved_tools:
                row["unobserved_tools"] = unobserved_tools
        if name in DIRECT_PROFILES:
            row["routes"] = ["test_run", "workspace_run", "validation_campaign"]
        elif name == BROWSER_PROFILE:
            row["routes"] = ["browser_run", "validation_campaign.browser_scenario"]
            if enabled_for_repo:
                row["application_launch_configured"] = app_configured
                row["application_profiles"] = sorted(browser_settings.get("profiles", {}))
                if not app_configured:
                    row["qualified_for_repo"] = False
        else:
            row["routes"] = ["workspace_run"]
        if name == PLAYWRIGHT_SPEC_PROFILE and enabled_for_repo:
            table = policy.extra.get(name, {})
            row["tree_verification"] = "Use workspace_read(file_kind='playwright') on the exact workspace tree."
            row["default_spec"] = table.get("default_spec")
            row["config"] = table.get("config")
            row["launcher"] = table.get("launcher")
            if prof_qualified is True:
                row["qualified_for_repo"] = None
        profiles.append(row)

    browser_installed = (runner_profiles.get(BROWSER_PROFILE) or {}).get("installed") if runner_profiles else None
    browser_auth = None if repo is None else bool(repo_allowed and policy is not None and BROWSER_PROFILE in policy.profiles)
    browser_op = (browser_installed if (runner_facts is not None and runner_state.get("state") == "ok") else None)
    browser = _capability(
        "browser", implemented=True, installed=browser_installed if runner_facts is not None else True,
        configured=runs is not None and (repo is None or app_configured),
        operational=browser_op, authorized=browser_auth,
        qualified=(None if repo is None else (False if (browser_auth is False or not app_configured or browser_installed is False) else (True if (browser_auth and browser_op is True) else None))),
        reason=("The isolated runner is not configured." if runs is None else
                f"The maintainer policy does not enable browser-playwright for '{repo}'." if policy is not None and BROWSER_PROFILE not in policy.profiles else
                "The repository has no configured application launch." if browser_auth and not app_configured else
                "The runner image lacks Chromium or Playwright." if browser_installed is False else None),
        engine="chromium", executes_code=True, isolation="container: no network, read-only root, no capabilities",
        policy_source=policy.repo if policy else None,
        **({"limits": {"max_new_steps": browser_spec.MAX_STEPS, "max_session_steps": browser_spec.MAX_SESSION_STEPS,
                       "max_screenshots_per_run": browser_spec.MAX_SCREENSHOTS, "max_mocks": browser_spec.MAX_MOCKS},
            "video": {"opt_in": True, "format": "video/webm", "delivery": "base64_chunks", "unsupported": ["inline playback"]},
            "not_implemented": ["unrestricted JavaScript evaluation", "file upload and download", "external origins"]} if detailed else {}))

    pub_apply_enabled = workspaces_enabled and bool(getattr(getattr(cfg, "workspaces", None), "allow_publish_apply", False))
    pub_auth = None if repo is None else bool(repo_allowed)
    publication = _capability(
        "publication", implemented=True, installed=True, configured=pub_apply_enabled, operational=None,
        authorized=pub_auth, qualified=(None if repo is None else bool(pub_apply_enabled and pub_auth)),
        reason=("Workspaces are disabled on this server." if not workspaces_enabled else
                "Publication apply is disabled on this server deployment (publish_plan is available for review)." if not pub_apply_enabled else
                f"Repository '{repo}' is not permitted by this server." if repo_allowed is False else None),
        writes_to_github=pub_apply_enabled,
        **({"requires": ["a pr_head or branch workspace with the 'publish' operation in its scope",
                         "publish_plan, then explicit user authorization, then publish_apply"],
            "guarantees": ["one additive commit on a PR head or newly created branch", "no force push, merge, approval or comment",
                           "plan bound to exact tree, patch digest and expected head/base",
                           "uncertain outcomes are reconciled against the remote before any retry"]} if detailed else {}))

    no_runner = runs is None
    unavailable = [{"name": n, "reason": "isolated runner not configured"} for n in RUNNER_TOOLS if no_runner and n in operations]
    unavailable += [{"name": n, "reason": "workspaces are disabled"} for n in WORKSPACE_TOOLS
                    if not workspaces_enabled and n in operations and n != "workspace_run"]

    report: dict[str, Any] = {
        "remotegear": {"product": "RemoteGear", "version": __version__, "license": "AGPL-3.0-or-later", **source_revision()},
        "transport": "remote" if remote else "local_stdio",
        "detail_level": "detailed" if detailed else "compact",
        "caller": {"principal": principal, "repository": repo, "repository_permitted": repo_allowed,
                   "test_policy_present": None if repo is None else policy is not None},
        "operations": sorted(operations),
        "operations_unavailable": unavailable,
        "capabilities": [execution, workspace, browser, publication],
        "execution_profiles": profiles,
        "runner_protocol": RUNNER_PROTOCOL,
        "limits": {
            "response_bytes": cfg.max_response_bytes,
            "diff": {"default_lines": cfg.default_max_diff_lines, "default_bytes": cfg.default_max_diff_bytes},
            "quick_fix": {"max_files": cfg.quick_fix_max_files, "max_changed_lines": cfg.quick_fix_max_changed_lines,
                          "max_patch_bytes": cfg.quick_fix_max_patch_bytes},
            "progress_and_waiting": {
                "max_wait_seconds": 60.0,
                "default_wait_seconds": 0.0,
                "event_log_capacity": 500,
                "max_waiters_per_run": 20,
                "replayable_event_log": True,
            },
            **({"runs": {"max_queued": runs.max_queued, "default_timeout_seconds": runs.default_timeout,
                         "max_timeout_seconds": runs.max_timeout, "retention_hours": runs.retention_hours,
                         "max_source_mib": runs.max_source_bytes // (1024 * 1024), "max_overlay_bytes": runs.max_overlay_bytes},
                "runner": facts.get("limits")} if runs is not None else {})},
        "health": ({"queue_depth": service.queue_depth()} if service is not None else {}),
    }
    if detailed:
        op_set = set(operations)
        report["tool_categories"] = {cat: [t for t in names if t in op_set] for cat, names in TOOL_CATEGORIES.items()}
        report["authorization_model"] = AUTHORIZATION_MODEL
        report["artifact_formats"] = {
            "native_image": ["image/png", "image/jpeg", "image/webp"],
            "text_window": ["text/plain"],
            "base64_chunks": ["application/zip (Playwright traces)", "video/webm (browser recordings)", "other binary"],
            "never_rendered": ["text/html", "image/svg+xml", "scripts"],
        }
        report["known_unavailable"] = []
    else:
        report["hint"] = "Pass detailed=true for full profile commands, tool categories, artifact formats, and authorization model."
    return report
