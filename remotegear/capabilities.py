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
from remotegear.profile import (BROWSER_PROFILE, PLAYWRIGHT_SPEC_PROFILE, REGISTRY, REPO_TASK_PROFILE,
                                SANDBOX_EXEC_PROFILE, RepoPolicy)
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
    source_tree: str | None = None,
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
    raw_image = facts.get("image") if isinstance(facts.get("image"), dict) else {}
    build_identity = source_revision()
    current_provenance = {
        "source_tree": source_tree,
        "control_plane_revision": build_identity["revision"] if not build_identity.get("working_tree_dirty") else None,
        "execution_policy_sha256": policy.execution_digest() if policy else None,
        "runner_image_id": raw_image.get("full_id") if operational else None,
        "runner_contract_sha256": facts.get("execution_contract_sha256") if operational else None,
    }
    raw_tools = raw_image.get("tools") if isinstance(raw_image.get("tools"), dict) else None
    raw_pythons = list(raw_image.get("pythons") or ()) if isinstance(raw_image.get("pythons"), list) else None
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
    has_python_deps = bool(
        policy and (
            policy.requirements
            or "python-deps" in policy.extra
            or (isinstance(policy.extra.get("python-build"), dict) and policy.extra["python-build"].get("build_requirements"))
        )
    )
    for name, spec in sorted(REGISTRY.items()):
        seen = runner_profiles.get(name) if isinstance(runner_profiles.get(name), dict) else {}
        installed_on_runner = seen.get("installed") if "installed" in seen else None
        missing_tools = seen.get("missing_tools", []) if "installed" in seen else None
        unobserved_tools = seen.get("unobserved_tools") if "unobserved_tools" in seen else None
        if policy is not None and isinstance(raw_tools, dict):
            prof_cfg = policy.extra.get(name) if isinstance(policy.extra.get(name), dict) else {}
            override_tools: tuple[str, ...] | None = None
            if name == "python-typecheck":
                if prof_cfg.get("needs_env") and has_python_deps:
                    override_tools = ("python",)
                elif prof_cfg.get("tool") in {"ty", "pyright", "mypy"}:
                    override_tools = ("python", str(prof_cfg["tool"]))
            elif name == "python-lint" and prof_cfg.get("needs_env") and has_python_deps:
                override_tools = ("python",)
            elif name == "python-build" and prof_cfg.get("needs_env") and has_python_deps:
                override_tools = ("python",)
            if override_tools is not None:
                unobserved_tools = [t for t in override_tools if t not in raw_tools] or None
                missing_tools = [t for t in override_tools if t in raw_tools and not raw_tools[t]]
                installed_on_runner = False if missing_tools else (None if unobserved_tools else True)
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
        if repo is not None and prof_qualified is False:
            if not repo_allowed:
                row["blocked_reason"] = "repo_not_allowed"
                if detailed:
                    row["remediation"] = f"Add '{repo}' to REMOTEGEAR_ALLOWED_REPOSITORIES."
            elif not enabled_for_repo:
                row["blocked_reason"] = "disabled_by_policy"
                if detailed:
                    row["remediation"] = f"Enable '{name}' under [repos.\"{repo}\"] in REMOTEGEAR_TEST_POLICIES."
            elif name == BROWSER_PROFILE and not app_configured:
                row["blocked_reason"] = "unconfigured_launcher"
                if detailed:
                    row["remediation"] = f"Configure [repos.\"{repo}\".browser-playwright] serve/launcher settings in policy.toml."
            elif installed_on_runner is False:
                row["blocked_reason"] = "missing_runtime_tool"
                if detailed:
                    row["remediation"] = f"Install missing runner tools ({', '.join(missing_tools or ())}) in the runner image."
            elif operational is False:
                row["blocked_reason"] = "runner_not_operational"
                if detailed:
                    row["remediation"] = "Inspect runner health with remotegear-runner check."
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

    ws_cfg = cfg.workspaces
    ws_pol = dict(policy.extra.get("workspace", {})) if policy else {}
    pub_pol = dict(policy.extra.get("publish", {})) if policy else {}
    effective_ws_limits = None
    if ws_cfg is not None:
        effective_ws_limits = {
            "ttl_hours": ws_pol.get("ttl_hours", ws_cfg.ttl_hours),
            "max_ttl_hours": ws_pol.get("max_ttl_hours", ws_cfg.max_ttl_hours),
            "protected_ttl_hours": ws_pol.get("protected_ttl_hours", ws_cfg.protected_ttl_hours),
            "protected_max_ttl_hours": ws_pol.get("protected_max_ttl_hours", ws_cfg.protected_max_ttl_hours),
            "max_protected_per_owner": ws_cfg.max_protected_per_owner,
            "recovery_retention_hours": ws_pol.get("recovery_retention_hours", ws_cfg.recovery_retention_hours),
            "max_workspace_mib": ws_pol.get("max_workspace_mib", ws_cfg.max_workspace_bytes // (1024 * 1024)),
            "max_file_bytes": ws_pol.get("max_file_bytes", ws_cfg.max_file_bytes),
            "max_changed_files": ws_pol.get("max_changed_files", ws_cfg.max_changed_files),
            "max_checkpoints": ws_pol.get("max_checkpoints", ws_cfg.max_checkpoints),
            "max_runs": ws_pol.get("max_runs", ws_cfg.max_runs),
            "read_max_lines": ws_pol.get("read_max_lines", ws_cfg.read_max_lines),
            "read_max_bytes": ws_pol.get("read_max_bytes", ws_cfg.read_max_bytes),
            "search_max_results": ws_pol.get("search_max_results", ws_cfg.search_max_results),
        }
    effective_pub_limits = {
        "max_files": pub_pol.get("max_files", cfg.publish_max_files),
        "max_changed_lines": pub_pol.get("max_changed_lines", cfg.publish_max_changed_lines),
        "max_patch_bytes": pub_pol.get("max_patch_bytes", cfg.publish_max_patch_bytes),
        "allow_publish_apply": pub_apply_enabled,
        "allow_new_branch_publish": pub_pol.get("allow_new_branch_publish", True),
        "allow_existing_branch_publish": pub_pol.get("allow_existing_branch_publish", False),
        "allow_draft_pr": pub_pol.get("allow_draft_pr", True),
        "allowed_branch_prefixes": list(pub_pol.get("allowed_branch_prefixes", ())),
        "protected_branches": list(pub_pol.get("protected_branches", ())),
        "require_green_validation": pub_pol.get("require_green_validation", False),
    }

    service_tools = {
        "postgres": raw_tools.get("postgres") if isinstance(raw_tools, dict) else None,
        "pgvector": raw_tools.get("pgvector") if isinstance(raw_tools, dict) else None,
        "redis": raw_tools.get("redis") if isinstance(raw_tools, dict) else None,
    }

    def _readiness_row(status: str, reason: str | None = None, remediation: str | None = None) -> dict[str, Any]:
        row: dict[str, Any] = {"status": status}
        if reason and (detailed or status != "ready"):
            row["reason"] = reason
        if remediation and detailed:
            row["remediation"] = remediation
        return row

    def _repo_execution_evidence() -> dict[str, Any]:
        ev: dict[str, Any] = {
            "dep_env_prepared": None,
            "workflow_verified": None,
            "last_setup_error": None,
            "verified_profiles": [],
            "failed_profiles": [],
            "historical_verified_profiles": [],
            "latest_profile_evidence": {},
        }
        if service is None or not repo_allowed or not hasattr(service, "store"):
            return ev
        try:
            records = service.store.records()
        except Exception:
            return ev
        matching = [
            r for r in records
            if isinstance(r, dict)
            and r.get("repo", "").casefold() == repo.casefold()
            and r.get("owner") == principal
            and r.get("status") in {"passed", "failed", "completed", "setup_error", "timeout"}
            and r.get("profile") in REGISTRY
        ]
        matching.sort(key=lambda r: ((r.get("timestamps") or {}).get("created_at") or 0.0, r.get("run_id") or ""), reverse=True)
        historical = {r["profile"] for r in matching if r["status"] == "passed"}
        latest_by_profile = ev["latest_profile_evidence"]
        newest_for_scope: set[str] = set()
        can_verify = all(current_provenance.values())
        for rec in matching:
            st, prof = rec["status"], rec["profile"]
            res = rec.get("result") or {}
            runner = res.get("runner") or {}
            fail = res.get("failure") or {}
            fail_kind = fail.get("kind")
            provenance = {
                "source_tree": (rec.get("trees") or {}).get("effective_tree"),
                "control_plane_revision": rec.get("control_plane_revision"),
                "execution_policy_sha256": rec.get("execution_policy_sha256"),
                "runner_image_id": runner.get("image_id") or None,
                "runner_contract_sha256": runner.get("execution_contract_sha256"),
            }
            matches_scope = all(
                current_provenance[k] and provenance[k] == current_provenance[k]
                for k in ("source_tree", "control_plane_revision", "execution_policy_sha256")
            )
            latest = matches_scope and prof not in newest_for_scope
            current = bool(latest and can_verify and provenance == current_provenance)
            evidence = {
                "run_id": rec.get("run_id"), "status": st, "current": current,
                "requirements_sha256": rec.get("requirements_sha256") or None, **provenance,
                **({"failure": {"kind": fail_kind, "message": fail.get("message")}} if fail_kind else {}),
            }
            if latest or prof not in latest_by_profile:
                latest_by_profile[prof] = evidence
            if latest:
                newest_for_scope.add(prof)
                if st == "passed" and current:
                    ev["verified_profiles"].append(prof)
                elif current and st in {"setup_error", "failed", "timeout"}:
                    ev["failed_profiles"].append(prof)
            dependency_failure = st == "setup_error" and fail_kind in {
                "prepare", "dependency_installation", "dependency_resolution", "runtime_incompatible", "resource_exhausted",
            }
            if prof != "python-build" and ev["dep_env_prepared"] is None:
                # Without an exact tree, report failures as historical observations only.
                if dependency_failure and current:
                    ev["dep_env_prepared"] = False
                    ev["last_setup_error"] = {"run_id": rec.get("run_id"), "profile": prof,
                                              "kind": fail_kind, "message": fail.get("message")}
                elif ev["last_setup_error"] is None and dependency_failure:
                    ev["last_setup_error"] = {"run_id": rec.get("run_id"), "profile": prof,
                                              "kind": fail_kind, "message": fail.get("message"), "historical": True}
                elif current and (res.get("environment") or {}).get("cache_status") in {"miss", "hit", "hit_after_wait"}:
                    ev["dep_env_prepared"] = True
                    ev["last_setup_error"] = None
        ev["historical_verified_profiles"] = sorted(historical)
        ev["verified_profiles"].sort()
        ev["workflow_verified"] = bool(ev["verified_profiles"]) if newest_for_scope and can_verify else None
        return ev

    engineering_readiness = None
    repo_evidence = _repo_execution_evidence() if repo is not None else None
    if repo is not None:
        prof_by_name = {p["name"]: p for p in profiles}
        enabled_set = set(policy.profiles) if policy else set()
        se_cfg = policy.extra.get(SANDBOX_EXEC_PROFILE, {}) if policy else {}
        tasks_cfg = policy.extra.get("tasks", {}) if policy else {}
        allowed_svcs = set(se_cfg.get("allow_services") or ())
        for t in tasks_cfg.values():
            allowed_svcs.update(t.get("services") or ())

        def _check_profiles(names: tuple[str, ...], label: str) -> dict[str, Any]:
            if repo_allowed is False:
                return _readiness_row("not_authorized", f"Repository '{repo}' is not in REMOTEGEAR_ALLOWED_REPOSITORIES.",
                                      f"Add '{repo}' to REMOTEGEAR_ALLOWED_REPOSITORIES.")
            if runs is None:
                return _readiness_row("misconfigured", "Isolated runner is not configured.",
                                      "Configure REMOTEGEAR_TEST_RUNNER_COMMAND and REMOTEGEAR_TEST_POLICIES.")
            if policy is None:
                return _readiness_row("policy_disabled", f"No execution policy entry for '{repo}'.",
                                      f"Add [repos.\"{repo}\"] to REMOTEGEAR_TEST_POLICIES.")
            enabled = [n for n in names if n in enabled_set]
            if not enabled:
                return _readiness_row("policy_disabled", f"None of {', '.join(names)} are enabled in policy for '{repo}'.",
                                      f"Enable one or more of {', '.join(names)} under [repos.\"{repo}\"] in policy.toml.")
            if operational is False:
                return _readiness_row("misconfigured", "Runner failed live probe.", "Run remotegear-runner check on the runner host.")
            if runner_facts is None:
                return _readiness_row("unprobed", f"Policy enables {', '.join(enabled)}; pass probe_runner=true to verify runtime tools.")
            ready_profs = [n for n in enabled if prof_by_name.get(n, {}).get("qualified_for_repo") is True]
            if ready_profs:
                return _readiness_row("ready")
            missing = sorted({t for n in enabled for t in (prof_by_name.get(n, {}).get("missing_tools") or ())})
            return _readiness_row("missing_runtime", f"{label} enabled by policy but runner lacks tools: {', '.join(missing) or 'unknown'}.",
                                  "Rebuild/pin runner image with required tools (see deploy/runner/image/Containerfile.fullstack).")

        if repo_allowed is False:
            insp = edit_r = _readiness_row("not_authorized", f"Repository '{repo}' is not allowed.",
                                           f"Add '{repo}' to REMOTEGEAR_ALLOWED_REPOSITORIES.")
        elif not workspaces_enabled:
            insp = edit_r = _readiness_row("misconfigured", "Workspaces are disabled (REMOTEGEAR_WORKSPACES=off).",
                                           "Set REMOTEGEAR_WORKSPACES=on.")
        else:
            insp = edit_r = _readiness_row("ready")

        unit_profiles = ("python-pytest", "node-test", "c-test", "repo-task", "sandbox-exec")
        unit_r = _check_profiles(unit_profiles, "Unit testing")
        build_r = _check_profiles(("python-build", "node-build", "cmake-build", "make-build", "repo-task", "sandbox-exec"), "Building")
        if repo_allowed is False:
            integ_r = _readiness_row("not_authorized", f"Repository '{repo}' is not allowed.")
        elif runs is None:
            integ_r = _readiness_row("misconfigured", "Isolated runner is not configured.")
        elif policy is None or not allowed_svcs:
            integ_r = _readiness_row("policy_disabled", "No disposable database/cache services enabled in repository policy.",
                                     f"Add allow_services = [\"postgres\", \"redis\"] to [repos.\"{repo}\".sandbox-exec] or tasks.")
        elif runner_facts is None:
            integ_r = _readiness_row("unprobed", f"Policy permits services ({', '.join(sorted(allowed_svcs))}); pass probe_runner=true to confirm image support.")
        elif all(service_tools.get(s) for s in allowed_svcs):
            integ_r = _readiness_row("ready")
        else:
            missing_s = [s for s in sorted(allowed_svcs) if not service_tools.get(s)]
            integ_r = _readiness_row("missing_runtime", f"Runner image lacks service binaries: {', '.join(missing_s)}.",
                                     "Deploy Containerfile.fullstack with PostgreSQL 16 + pgvector and Redis.")

        if repo_allowed is False:
            launch_r = browser_r = _readiness_row("not_authorized", f"Repository '{repo}' is not allowed.")
        elif runs is None:
            launch_r = browser_r = _readiness_row("misconfigured", "Isolated runner is not configured.")
        elif policy is None or BROWSER_PROFILE not in enabled_set:
            launch_r = browser_r = _readiness_row("policy_disabled", "browser-playwright is not enabled for this repository.",
                                                  f"Configure [repos.\"{repo}\".browser-playwright] in policy.toml.")
        elif not app_configured:
            launch_r = browser_r = _readiness_row("misconfigured", "No application launch profile configured under browser-playwright.",
                                                  f"Add [repos.\"{repo}\".browser-playwright.profiles.<name>] with kind='command' or 'static'.")
        elif runner_facts is None:
            launch_r = browser_r = _readiness_row("unprobed", "Application launcher configured; pass probe_runner=true to verify Chromium/Playwright.")
        elif browser_installed is True and operational is True:
            launch_r = browser_r = _readiness_row("ready")
        else:
            launch_r = browser_r = _readiness_row("missing_runtime", "Runner image lacks Playwright or Chromium.",
                                                  "Use the Playwright-enabled runner image.")

        if repo_allowed is False:
            inc_pub_r = _readiness_row("not_authorized", f"Repository '{repo}' is not allowed.")
        elif not workspaces_enabled:
            inc_pub_r = _readiness_row("misconfigured", "Workspaces are disabled.")
        elif not pub_apply_enabled:
            inc_pub_r = _readiness_row("policy_disabled", "publish_apply is disabled on this server (publish_plan works).",
                                       "Set REMOTEGEAR_WORKSPACE_ALLOW_PUBLISH_APPLY=true on the server.")
        elif not effective_pub_limits["allow_existing_branch_publish"]:
            inc_pub_r = _readiness_row("policy_disabled", "Incremental append to existing feature branches is disabled by repository policy.",
                                       f"Set allow_existing_branch_publish = true and allowed_branch_prefixes under [repos.\"{repo}\".publish].")
        else:
            inc_pub_r = _readiness_row("ready")

        if repo_allowed is False:
            dep_r = _readiness_row("not_authorized", f"Repository '{repo}' is not allowed.")
        elif runs is None:
            dep_r = _readiness_row("misconfigured", "Isolated runner is not configured.")
        elif policy is None:
            dep_r = _readiness_row("policy_disabled", f"No execution policy entry for '{repo}'.")
        elif not has_python_deps and "node-deps" not in policy.extra:
            dep_r = _readiness_row("ready", "No Python or Node dependency preparation required by policy.")
        elif repo_evidence and repo_evidence["dep_env_prepared"] is False:
            err = repo_evidence["last_setup_error"]
            dep_r = _readiness_row(
                "setup_error",
                f"Configured dependency preparation failed on {err.get('run_id')} ({err.get('kind')}): {err.get('message')}",
                "Inspect prep.log / test_result or adjust [python-deps] / runtime requirements in policy.toml.",
            )
            dep_r["last_setup_error"] = err
        elif repo_evidence and repo_evidence["dep_env_prepared"] is True:
            dep_r = _readiness_row("ready")
            dep_r["env_prepared"] = True
        elif operational is False:
            dep_r = _readiness_row("misconfigured", "Runner failed live probe.")
        elif runner_facts is None:
            dep_r = _readiness_row("unprobed", "Dependency manifest configured; pass probe_runner=true or execute a run to verify preparation.")
        else:
            dep_r = _readiness_row("configured", "Dependency manifest configured and runner is operational, but environment has not yet been prepared cleanly in observed runs.")
            dep_r["env_prepared"] = False
        if repo_evidence and (last_error := repo_evidence["last_setup_error"]) and last_error.get("historical"):
            dep_r["last_setup_error"] = last_error

        if unit_r.get("status") == "ready" and repo_evidence is not None:
            unit_r["dep_env_prepared"] = repo_evidence["dep_env_prepared"]
            if set(unit_profiles).intersection(repo_evidence["verified_profiles"]):
                unit_r["workflow_verified"] = True
            elif set(unit_profiles).intersection(repo_evidence["failed_profiles"]):
                unit_r["workflow_verified"] = False
            else:
                unit_r["workflow_verified"] = None
            if repo_evidence["last_setup_error"] is not None:
                unit_r["last_setup_error"] = repo_evidence["last_setup_error"]
        if build_r.get("status") == "ready" and repo_evidence is not None:
            build_verified = "python-build" in repo_evidence["verified_profiles"]
            build_failed = "python-build" in repo_evidence.get("failed_profiles", ())
            build_r["workflow_verified"] = True if build_verified else (False if build_failed else None)

        engineering_readiness = {
            "code_inspection": insp,
            "editing": edit_r,
            "dependency_preparation": dep_r,
            "unit_testing": unit_r,
            "integration_testing": integ_r,
            "building": build_r,
            "application_launch": launch_r,
            "browser_testing": browser_r,
            "incremental_publication": inc_pub_r,
        }
        if repo_evidence is not None:
            engineering_readiness["verification_summary"] = {
                "configured_and_operational": unit_r.get("status") == "ready",
                "dep_env_prepared": repo_evidence["dep_env_prepared"],
                "workflow_verified": repo_evidence["workflow_verified"],
                "verified_profiles": repo_evidence["verified_profiles"],
                "historical_verified_profiles": repo_evidence["historical_verified_profiles"],
                "current_provenance": current_provenance,
                **({"latest_profile_evidence": repo_evidence["latest_profile_evidence"]} if detailed else {}),
            }

    include_full_limits = detailed or (repo is not None)
    report: dict[str, Any] = {
        "remotegear": {"product": "RemoteGear", "version": __version__, "license": "AGPL-3.0-or-later", **build_identity},
        "transport": "remote" if remote else "local_stdio",
        "detail_level": "detailed" if detailed else "compact",
        "caller": {"principal": principal, "repository": repo, "repository_permitted": repo_allowed,
                   "test_policy_present": None if repo is None else policy is not None},
        "operations": sorted(operations),
        "operations_unavailable": unavailable,
        "capabilities": [execution, workspace, browser, publication],
        "execution_profiles": profiles,
        **({"available_pythons": raw_pythons} if raw_pythons is not None else {}),
        **({"services": service_tools} if include_full_limits else {}),
        "runner_protocol": RUNNER_PROTOCOL,
        "limits": {
            "response_bytes": cfg.max_response_bytes,
            "diff": {"default_lines": cfg.default_max_diff_lines, "default_bytes": cfg.default_max_diff_bytes},
            "quick_fix": {"max_files": cfg.quick_fix_max_files, "max_changed_lines": cfg.quick_fix_max_changed_lines,
                          "max_patch_bytes": cfg.quick_fix_max_patch_bytes},
            **({"publish": effective_pub_limits} if include_full_limits else {}),
            **({"workspace": effective_ws_limits} if (include_full_limits and effective_ws_limits is not None) else {}),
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
    if engineering_readiness is not None:
        report["engineering_readiness"] = engineering_readiness
    if policy is not None:
        repo_exec_summary: dict[str, Any] = {
            "policy_matched": policy.repo,
            "tasks": sorted(policy.extra.get("tasks", {})),
            "sandbox_exec": {
                "enabled": SANDBOX_EXEC_PROFILE in policy.profiles,
                "allowed_executables": list((policy.extra.get(SANDBOX_EXEC_PROFILE) or {}).get("allowed_executables", ())),
                "allow_services": list((policy.extra.get(SANDBOX_EXEC_PROFILE) or {}).get("allow_services", ())),
            },
            "node_deps_configured": "node-deps" in policy.extra,
            "python_requirements_configured": has_python_deps,
            **(
                {
                    "python_deps": {
                        k: v for k, v in (policy.extra.get("python-deps") or {}).items()
                        if k in {
                            "source", "kind", "manager", "only_binary", "allow_source_distributions",
                            "allowed_sdist_packages", "groups", "extras", "python_version", "requires_python",
                        }
                    }
                }
                if "python-deps" in policy.extra
                else {}
            ),
            "build_requirements_configured": bool((policy.extra.get("python-build") or {}).get("build_requirements")),
            "application_launchers": sorted(browser_settings.get("profiles", {})) if app_configured else [],
            **({"source_exclude_prefixes": list(policy.source_exclude_prefixes)} if policy.source_exclude_prefixes else {}),
        }
        report["repository_policy"] = repo_exec_summary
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
