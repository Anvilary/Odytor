"""test_run / test_result: exact-revision preparation on the trusted side, execution elsewhere.

RemoteGear fetches, merges, applies the optional overlay and exports a credential-free tree
artifact. Only that artifact and a validated job description cross to the isolated runner.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import shutil
import time
from pathlib import Path
from typing import Any

from remotegear.config import RunSettings
from remotegear.errors import APIError, GitPlusError, RevisionMismatchError, SecurityError, ValidationError
from remotegear.git_workspace import GitWorkspace, pr_context, verify_context
from remotegear.github import GitHubClient, validate_repo, validate_sha
from remotegear.jobs import TERMINAL, JobService, QueuedJob, new_run_id
from remotegear.overlay import apply_overlay, validate_overlay
from remotegear.pr_conflicts import inspect_merge
from remotegear.profile import (BROWSER_PROFILE, MAX_PYTHON_LOCKFILE_BYTES, MAX_REQUIREMENT_BYTES,
                                NODE_PROFILE, PLAYWRIGHT_SPEC_PROFILE, PROFILE_NAME, PROFILES, REGISTRY,
                                REPO_TASK_PROFILE, SANDBOX_EXEC_PROFILE, ProfileError, RepoPolicy,
                                playwright_settings_for_path,
                                validate_node_selectors, validate_path_selectors, validate_playwright_spec_selectors,
                                validate_pytest_extra_args, validate_sandbox_exec_request, validate_selectors,
                                validate_task_request, validate_uv_lock_spec)

MODES = ("head", "prospective_merge")
SCHEMA = 1
MAX_SUBMIT_WAIT_SECONDS = 60.0
DIRECT_PROFILES = tuple(p for p in PROFILES if p not in {BROWSER_PROFILE, REPO_TASK_PROFILE, SANDBOX_EXEC_PROFILE})


def run_request_digest(**fields: Any) -> str:
    payload = json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _wait_after_submit(service: JobService, record: dict[str, Any], owner: str, *,
                       wait_seconds: float, wait_mode: str, workspaces: Any | None = None,
                       idempotent_replay: bool = False) -> dict[str, Any]:
    capped = max(0.0, min(float(wait_seconds or 0.0), MAX_SUBMIT_WAIT_SECONDS))
    progress = None
    waited = 0.0
    if capped > 0.0 and record.get("status") not in TERMINAL:
        started = time.monotonic()
        fresh, progress = service.get_progress_or_wait(
            record["run_id"], owner, wait_seconds=capped, after_event_id=0, max_events=50, wait_mode=wait_mode,
        )
        waited = round(time.monotonic() - started, 3)
        if fresh is not None:
            record = fresh
    currency = (
        _workspace_currency(record, workspaces)
        if (capped > 0.0 and workspaces is not None and hasattr(workspaces, "peek") and record.get("kind") in {"workspace", "browser"})
        else None
    )
    view = public_view(record, currency=currency, progress=progress)
    if capped > 0.0:
        view["wait"] = {
            "requested_seconds": capped,
            "mode": wait_mode,
            "waited_seconds": waited,
            "reached_terminal": record.get("status") in TERMINAL,
        }
    if idempotent_replay:
        view["idempotent_replay"] = True
    return view


def _iso(epoch: float | None) -> str | None:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat(timespec="seconds") if epoch else None


def _validate_request(repo: str, number: int, expected_head: str, profile: str, mode: str,
                      expected_base: str | None, policy: RepoPolicy | None) -> None:
    validate_repo(repo)
    validate_sha(expected_head, "expected_head")
    if type(number) is not int or number <= 0:
        raise ValidationError("PR number must be positive.")
    if profile not in PROFILES:
        raise ValidationError(f"Unknown test profile '{profile}'. Available: {', '.join(PROFILES)}.")
    if mode not in MODES:
        raise ValidationError(f"mode must be one of: {', '.join(MODES)}.")
    if mode == "prospective_merge":
        if expected_base is None:
            raise ValidationError("prospective_merge requires expected_base.")
        validate_sha(expected_base, "expected_base")
    elif expected_base is not None:
        raise ValidationError("expected_base is only valid with mode='prospective_merge'.")
    if policy is None:
        raise SecurityError("This repository has no maintainer test policy and cannot be tested.")
    if profile == BROWSER_PROFILE:
        raise ValidationError("Use browser_run(workspace_id, expected_version, steps), or validation_campaign with browser_scenario and profiles=[].")
    if profile == REPO_TASK_PROFILE:
        raise ValidationError("Use workspace_run(workspace_id, expected_version, profile='repo-task', task=<approved task>).")
    if profile == SANDBOX_EXEC_PROFILE:
        raise ValidationError("Use workspace_run(workspace_id, expected_version, profile='sandbox-exec', command=[...]) or provide script and script_language.")
    if profile not in policy.profiles:
        raise ValidationError(f"The maintainer policy for this repository enables: {', '.join(policy.profiles)}.")


def _require_pull_access(client: GitHubClient, repo: str) -> None:
    data = client.request("GET", f"repos/{repo}").json()
    if data.get("private") is False:
        return
    permissions = data.get("permissions") or {}
    if not any(permissions.get(level) is True for level in ("pull", "triage", "push", "maintain", "admin")):
        raise SecurityError("The authenticated GitHub user lacks read access to this repository.")


def submit_test_run(client: GitHubClient, repo: str, number: int, expected_head: str, *,
                    service: JobService, policies: dict[str, RepoPolicy], owner: str, cfg: RunSettings,
                    profile: str = PROFILE_NAME, selectors: Any = None, test_title: str | None = None, mode: str = "head",
                    expected_base: str | None = None, test_overlay: str | None = None,
                    wait_seconds: float = 0.0, wait_mode: str = "completion",
                    idempotency_key: str | None = None) -> dict[str, Any]:
    policy = policies.get(repo.strip().casefold())
    _validate_request(repo, number, expected_head, profile, mode, expected_base, policy)
    try:
        test_dirs, selected, profile_fields = execution_inputs(policy, profile, selectors, test_title)
    except ProfileError as exc:
        raise ValidationError(str(exc)) from exc
    summary = None
    if test_overlay is not None:
        if profile != PROFILE_NAME:
            raise ValidationError("test_overlay is for python-pytest. Use validation_campaign with overlay_patch for other profiles.")
        summary = validate_overlay(test_overlay, policy.test_dirs, max_bytes=cfg.max_overlay_bytes)
    expected_head = validate_sha(expected_head)
    expected_base = validate_sha(expected_base) if expected_base else None
    req_digest = run_request_digest(
        kind="test_run", repo=repo.strip().casefold(), number=number, expected_head=expected_head,
        expected_base=expected_base, profile=profile, selectors=list(selected), mode=mode,
        overlay_sha256=summary.sha256 if summary else None,
    )
    if idempotency_key:
        existing = service.find_by_idempotency_key(owner, repo, idempotency_key)
        if existing is not None:
            if existing.get("request_digest") != req_digest:
                raise ValidationError(
                    "This idempotency_key was already used for a different test_run request; use a new key.",
                    {"run_id": existing["run_id"], "classification": "idempotency_key_conflict"},
                )
            return _wait_after_submit(service, existing, owner, wait_seconds=wait_seconds, wait_mode=wait_mode, idempotent_replay=True)
    _require_pull_access(client, repo)
    context = pr_context(client, repo, number, expected_head)
    if context["state"] != "open" or context["merged"]:
        raise ValidationError("The pull request must be open to be tested.")
    service.reserve()
    run_id = new_run_id()
    reserved = True
    spool: Path | None = None
    try:
        spool = service.spool_dir(run_id)
        with GitWorkspace(client) as work:
            trees: dict[str, Any] = {}
            revisions: dict[str, Any] = {"head_sha": context["head_sha"], "head_repo": context["head_repo"],
                                         "head_ref": context["head_ref"], "base_ref": context["base_ref"]}
            if mode == "head":
                work.fetch(context["head_repo"], context["head_ref"], context["head_sha"], "head", depth=1)
                trees["pr_tree"] = work.git("rev-parse", f"{context['head_sha']}^{{tree}}").decode().strip()
                revisions.update(base_sha=context["base_sha"], base_sha_role="pr_api_snapshot_not_part_of_tested_tree")
                conflict = None
            else:
                work.fetch(context["head_repo"], context["head_ref"], context["head_sha"], "head")
                # The caller must name the live target-branch tip; GitHub's cached PR base snapshot is not consulted.
                work.fetch(context["base_repo"], context["base_ref"], expected_base, "base")
                merge = inspect_merge(work, expected_base, context["head_sha"], max_paths=20)
                revisions.update(base_sha=expected_base, base_sha_role="live_target_branch_tip",
                                 pr_api_base_snapshot=context["base_sha"])
                trees["pr_tree"] = work.git("rev-parse", f"{context['head_sha']}^{{tree}}").decode().strip()
                conflict = merge if merge["conflicting"] else None
                if not conflict:
                    trees["merge_tree"] = merge["merge_tree_sha"]
            overlay = {"supplied": False, "applied": False, "sha256": None, "paths": [], "patch_status": "none",
                       "committed": False, "pushed": False}
            now = service.clock()
            record: dict[str, Any] = {
                "schema": SCHEMA, "run_id": run_id, "owner": owner, "repo": repo, "pr": number, "mode": mode,
                "profile": profile, "profile_version": PROFILES[profile], "status": "queued",
                "requested": {"head": expected_head, "base": expected_base},
                "revisions": revisions, "trees": trees, "overlay": overlay, "selectors": list(selected),
                "test_dirs": list(test_dirs), "timeout_seconds": cfg.default_timeout,
                "requirements_sha256": dependency_digest(policy, profile_fields),
                "execution_policy_sha256": policy.execution_digest(),
                "idempotency_key": idempotency_key, "request_digest": req_digest,
                "timestamps": {"created_at": now, "started_at": None, "finished_at": None},
                "expires_at": now + cfg.retention_hours * 3600, "result": None}
            if conflict:
                record["status"] = "merge_conflict"
                record["result"] = {"status": "merge_conflict", "failure": {
                    "kind": "merge_conflict", "message": "The exact head and base cannot be merged; no tests were run."},
                    "conflict": {"total_conflicting_paths": conflict["total_conflicting_paths"],
                                 "paths": [c["path"] for c in conflict["conflicts"]],
                                 "paths_complete": conflict["paths_complete"]}}
                record["timestamps"]["finished_at"] = now
                service.store.save(record)
                return public_view(record)
            effective = trees.get("merge_tree") or trees["pr_tree"]
            if summary:
                effective = apply_overlay(work, effective, summary, test_overlay)
                overlay.update(supplied=True, applied=True, sha256=summary.sha256, bytes=summary.patch_bytes,
                               paths=list(summary.files), new_paths=list(summary.new_files),
                               test_paths=list(summary.test_files), added_lines=summary.added_lines,
                               removed_lines=summary.removed_lines, patch_status="applied_cleanly",
                               base_tree=trees.get("merge_tree") or trees["pr_tree"])
            trees["effective_tree"] = effective
            record["artifact"] = work.export_tree(effective, spool / "source.tar", max_bytes=cfg.max_source_bytes,
                                                  exclude_prefixes=policy.source_exclude_prefixes)
            verify_context(client, repo, number, context)
        _apply_repo_python_deps_from_tar(spool / "source.tar", profile_fields)
        record["requirements_sha256"] = dependency_digest(policy, profile_fields)
        if "playwright_spec" in profile_fields:
            record["playwright_spec"] = profile_fields["playwright_spec"]
        header = {"schema": 1, "job_id": run_id, "repo": repo, "profile": profile, "profile_version": PROFILES[profile],
                  "test_dirs": list(test_dirs), "selectors": list(selected),
                  "overlay_paths": list(summary.test_files) if summary else [],
                  "timeout_seconds": cfg.default_timeout, **profile_fields}
        service.enqueue(record, QueuedJob(run_id, spool, header, cfg.default_timeout))
        reserved = False
        return _wait_after_submit(service, record, owner, wait_seconds=wait_seconds, wait_mode=wait_mode)
    finally:
        if reserved:
            if spool is not None:
                shutil.rmtree(spool, ignore_errors=True)
            service.release()


def workspace_playwright_selectors(policy: RepoPolicy, selectors: Any, test_title: str | None = None):
    table = policy.extra.get(PLAYWRIGHT_SPEC_PROFILE, {})
    specs = table.get("specs", ())
    if selectors is None or selectors == []:
        default = table.get("default_spec")
        if default is None:
            raise ProfileError("Select one Playwright spec from workspace_read(file_kind='playwright'), or ask the operator to set default_spec.")
        selectors = [default]
    canonical, parsed = validate_playwright_spec_selectors(selectors, allowed_specs=specs,
                                              allowed_dirs=table.get("spec_dirs", ()), test_dirs=policy.test_dirs)
    if test_title is None:
        return canonical, parsed
    if not isinstance(test_title, str) or not test_title.strip():
        raise ProfileError("test_title must be a non-empty literal title.")
    if parsed[0]["test_title"] is not None:
        raise ProfileError("Supply the title with test_title or in the selector using '::', once.")
    return validate_playwright_spec_selectors(
        [f"{canonical[0]}::{test_title}"], allowed_specs=specs,
        allowed_dirs=table.get("spec_dirs", ()), test_dirs=policy.test_dirs,
    )


def _python_deps_header(policy: RepoPolicy) -> dict[str, Any] | None:
    pd = policy.extra.get("python-deps")
    if not isinstance(pd, dict):
        return None
    return {
        k: pd[k]
        for k in ("source", "kind", "groups", "extras", "only_binary",
                  "allow_source_distributions", "allowed_sdist_packages",
                  "manager", "python_version", "requires_python", "require_pytest",
                  "build_requirements_sha256", "sdist_build_requirements", "sha256")
        if k in pd
    }


def _resolve_repo_python_deps(source_tar: Path, py_deps: dict[str, Any]) -> None:
    """Resolve and validate repository pyproject.toml + uv.lock into exported requirements before queueing."""
    import tarfile

    wanted = {"pyproject.toml": MAX_REQUIREMENT_BYTES, "uv.lock": MAX_PYTHON_LOCKFILE_BYTES}
    found: dict[str, str] = {}
    with tarfile.open(source_tar, "r:*") as tf:
        for member in tf:
            norm = member.name.lstrip("./")
            if norm not in wanted:
                continue
            if not member.isreg() or member.issym() or member.islnk():
                raise ValidationError(f"'{norm}' in source archive must be a regular file.")
            if member.size > wanted[norm]:
                raise ValidationError(f"'{norm}' exceeds the size limit.")
            fh = tf.extractfile(member)
            if fh is None:
                continue
            raw_bytes = fh.read(wanted[norm] + 1)
            if len(raw_bytes) > wanted[norm]:
                raise ValidationError(f"'{norm}' exceeds the size limit.")
            try:
                found[norm] = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValidationError(f"'{norm}' is not valid UTF-8.") from exc
            if len(found) == 2:
                break
    if "pyproject.toml" not in found or "uv.lock" not in found:
        raise ValidationError("Repository python-deps source='repo' requires both pyproject.toml and uv.lock in the workspace tree.")
    try:
        spec = validate_uv_lock_spec(
            found["pyproject.toml"],
            found["uv.lock"],
            groups=tuple(py_deps.get("groups") or ()),
            extras=tuple(py_deps.get("extras") or ()),
            only_binary=py_deps.get("only_binary"),
            allow_source_distributions=bool(py_deps.get("allow_source_distributions", False)),
            allowed_sdist_packages=tuple(py_deps.get("allowed_sdist_packages") or ()),
            manager=str(py_deps.get("manager", "auto")),
            python_version=py_deps.get("python_version"),
            require_pytest=bool(py_deps.get("require_pytest", True)),
        )
    except ProfileError as exc:
        raise ValidationError(str(exc)) from exc
    py_deps["exported_requirements"] = spec["exported_requirements"]
    py_deps["requires_python"] = spec.get("requires_python", "")
    py_deps["sha256"] = spec["sha256"]


def _apply_repo_python_deps_from_tar(source_tar: Path, profile_fields: dict[str, Any]) -> None:
    py_deps = profile_fields.get("python_deps")
    if isinstance(py_deps, dict) and py_deps.get("source") == "repo" and not profile_fields.get("requirements"):
        _resolve_repo_python_deps(source_tar, py_deps)
        profile_fields["requirements"] = py_deps.pop("exported_requirements")


def execution_inputs(policy: RepoPolicy, profile: str, selectors: Any, test_title: str | None):
    """Resolve selectors and runner fields shared by PR and workspace execution."""
    spec = REGISTRY[profile]
    dirs = policy.test_dirs
    fields: dict[str, Any] = {"requirements": ""}
    py_deps = _python_deps_header(policy)
    if test_title is not None and profile != PLAYWRIGHT_SPEC_PROFILE:
        raise ProfileError("test_title is only supported by playwright-spec.")
    if spec.kind == "pytest":
        selected = validate_selectors(selectors, dirs)
        fields["requirements"] = policy.requirements
        if py_deps is not None:
            fields["python_deps"] = dict(py_deps)
        prof_cfg = policy.extra.get(profile)
        if isinstance(prof_cfg, dict) and prof_cfg.get("env"):
            fields["env"] = dict(prof_cfg["env"])
    elif spec.kind == "node_test":
        node_cfg = policy.extra.get(NODE_PROFILE, {})
        dirs = node_cfg.get("test_dirs", dirs)
        selected = validate_node_selectors(selectors, dirs)
        if node_cfg.get("cwd"):
            fields["cwd"] = node_cfg["cwd"]
    elif spec.kind == "playwright_spec":
        table = policy.extra.get(PLAYWRIGHT_SPEC_PROFILE, {})
        selected, parsed = workspace_playwright_selectors(policy, selectors, test_title)
        settings = playwright_settings_for_path(table, parsed[0]["spec_path"])
        fields["playwright_spec"] = {
            "launcher": settings.get("launcher"), "config": settings.get("config"),
            "specs": list(table.get("specs", ())), "spec_dirs": list(table.get("spec_dirs", ())),
            "parsed_selectors": parsed,
        }
        if settings.get("needs_env"):
            fields["requirements"] = policy.requirements
            if py_deps is not None:
                fields["python_deps"] = dict(py_deps)
    else:
        selected = validate_path_selectors(selectors)
        prof_cfg = policy.extra.get(profile)
        if isinstance(prof_cfg, dict):
            cleaned_pcfg = {
                k: prof_cfg[k]
                for k in ("tool", "argv", "needs_env", "allow_extra_args", "cwd", "env", "verify_import")
                if k in prof_cfg
            }
            if cleaned_pcfg:
                fields["profile_cfg"] = cleaned_pcfg
            if prof_cfg.get("cwd"):
                fields["cwd"] = prof_cfg["cwd"]
            if prof_cfg.get("env"):
                fields["env"] = dict(prof_cfg["env"])
            if prof_cfg.get("build_requirements"):
                fields["requirements"] = prof_cfg["build_requirements"]
                fields["python_deps"] = {
                    "source": "policy",
                    "kind": "build_requirements",
                    "only_binary": bool(prof_cfg.get("only_binary", True)),
                    "allow_source_distributions": bool(prof_cfg.get("allow_source_distributions", False)),
                    "allowed_sdist_packages": list(prof_cfg.get("allowed_sdist_packages") or ()),
                    "manager": (py_deps or {}).get("manager", "auto"),
                    "python_version": (py_deps or {}).get("python_version"),
                    "require_pytest": False,
                    "build_requirements_sha256": prof_cfg["build_requirements_sha256"],
                    "sha256": prof_cfg["build_requirements_sha256"],
                }
                if prof_cfg.get("sdist_build_requirements"):
                    fields["python_deps"]["sdist_build_requirements"] = prof_cfg["sdist_build_requirements"]
            elif prof_cfg.get("needs_env"):
                if not policy.requirements and py_deps is None:
                    raise ProfileError(f"Profile '{profile}' sets needs_env=true, which requires approved Python dependencies.")
                fields["requirements"] = policy.requirements
                if py_deps is not None:
                    b_deps = dict(py_deps)
                    if profile == "python-build":
                        b_deps["require_pytest"] = False
                    fields["python_deps"] = b_deps
    if spec.runtime in {"node", "browser"} and "node-deps" in policy.extra:
        fields["node_deps"] = {k: v for k, v in policy.extra["node-deps"].items()
                               if k in {"manager", "package_json", "lockfile", "allow_lifecycle_scripts", "registry_url", "subdir"}}
    return dirs, selected, fields


def dependency_digest(policy: RepoPolicy, fields: dict[str, Any]) -> str:
    py_deps = fields.get("python_deps")
    if isinstance(py_deps, dict) and py_deps.get("sha256"):
        return str(py_deps["sha256"])
    if fields.get("requirements"):
        return policy.requirements_sha256
    if fields.get("node_deps"):
        return policy.extra["node-deps"]["sha256"]
    return ""


def list_test_runs(client: GitHubClient, repo: str, number: int, expected_head: str, *,
                   service: JobService, owner: str, limit: int = 10) -> dict[str, Any]:
    """Recover retained direct run identities without submitting execution."""
    validate_repo(repo)
    head = validate_sha(expected_head, "expected_head")
    _require_pull_access(client, repo)
    service.start()
    now = service.clock()
    matches = [record for record in service.store.records()
               if record.get("owner") == owner and record.get("repo", "").casefold() == repo.casefold()
               and record.get("pr") == number and record.get("mode") in MODES
               and (record.get("requested") or {}).get("head") == head
               and (record["status"] not in TERMINAL or record.get("expires_at", 0) > now)]
    matches.sort(key=lambda record: (record["timestamps"]["created_at"], record["run_id"]), reverse=True)
    runs = [{"run_id": record["run_id"], "status": record["status"], "mode": record["mode"],
             "profile": record["profile"], "requested_head": head, "requested_base": record["requested"].get("base"),
             "trees": record["trees"], "selectors": record["selectors"], "created_at": _iso(record["timestamps"]["created_at"]),
             "overlay_sha256": record["overlay"].get("sha256")} for record in matches[:limit]]
    return {"runs": runs, "has_more": len(matches) > limit}


def submit_workspace_run(repo: str, workspace_id: str, expected_version: int, *, workspaces: Any, service: JobService,
                         policies: dict[str, RepoPolicy], owner: str, cfg: RunSettings, profile: str = PROFILE_NAME,
                         selectors: Any = None, test_title: str | None = None, admitted_campaign: bool = False,
                         task: str | None = None, extra_args: list[str] | None = None,
                         command: list[str] | None = None, cwd: str | None = None,
                         script: str | None = None, script_language: str | None = None,
                         env: dict[str, str] | None = None, services: list[str] | None = None,
                         steps: list[dict[str, Any]] | None = None,
                         use_build_cache: bool = True, reset_build_cache: bool = False,
                         reset_dep_cache: bool = False,
                         timeout_seconds: int | None = None,
                         wait_seconds: float = 0.0, wait_mode: str = "completion",
                         idempotency_key: str | None = None) -> dict[str, Any]:
    """Queue an isolated run on the exact current tree of a workspace.

    The tree is exported while the workspace lock is held and the job carries only that tar, so a later edit can
    never change what runs. Nothing is fetched, committed, pushed or posted.
    """
    validate_repo(repo)
    policy = policies.get(repo.strip().casefold())
    if policy is None:
        raise SecurityError("This repository has no maintainer execution policy and cannot be executed.")
    if profile not in PROFILES:
        raise ValidationError(f"Unknown execution profile '{profile}'. Available: {', '.join(PROFILES)}.")
    spec = REGISTRY[profile]
    if spec.kind == "browser":
        raise ValidationError("Use browser_run(workspace_id, expected_version, steps), or validation_campaign with browser_scenario and profiles=[].")
    if profile not in policy.profiles:
        raise ValidationError(f"The maintainer policy for this repository enables: {', '.join(policy.profiles)}.")
    task_spec: dict[str, Any] | None = None
    exec_spec: dict[str, Any] | None = None
    run_timeout = cfg.default_timeout
    try:
        profile_fields: dict[str, Any] = {"requirements": ""}
        if profile in DIRECT_PROFILES:
            test_dirs, selected, profile_fields = execution_inputs(policy, profile, selectors, test_title)
            if extra_args is not None:
                if profile != PROFILE_NAME:
                    raise ProfileError("extra_args is only supported by python-pytest and repo-task.")
                prof_cfg = policy.extra.get(PROFILE_NAME, {})
                if isinstance(prof_cfg, dict) and not prof_cfg.get("allow_extra_args", True):
                    raise ProfileError("The maintainer policy for this repository disallows extra_args on python-pytest.")
                validated_extra = validate_pytest_extra_args(extra_args)
                if validated_extra:
                    profile_fields["extra_args"] = list(validated_extra)
        elif test_title is not None:
            raise ProfileError("test_title is only supported by playwright-spec.")
        elif spec.kind == "repo_task":
            test_dirs = policy.test_dirs
            task_spec = validate_task_request(policy, task, extra_args, max_timeout=cfg.max_timeout)
            run_timeout = task_spec["timeout_seconds"]
            selected = ()
        elif spec.kind == "sandbox_exec":
            test_dirs = policy.test_dirs
            exec_spec = validate_sandbox_exec_request(
                policy, command, cwd=cwd, script=script, script_language=script_language,
                env=env, services=services, steps=steps,
                timeout_seconds=timeout_seconds, max_runner_timeout=cfg.max_timeout,
            )
            run_timeout = exec_spec["timeout_seconds"]
            selected = ()
    except ProfileError as exc:
        raise ValidationError(str(exc)) from exc
    current = workspaces.get(workspace_id, owner, operation="execute")
    if current["repo"].casefold() != repo.casefold():
        raise ValidationError("Unknown workspace_id.")
    req_digest = run_request_digest(
        kind="workspace_run", repo=repo.strip().casefold(), workspace_id=workspace_id,
        expected_version=expected_version, profile=profile, selectors=list(selected),
        test_title=test_title, task=task, extra_args=extra_args, command=command,
        cwd=cwd, script=script, script_language=script_language, env=env, services=services,
        steps=steps, timeout_seconds=timeout_seconds,
    )
    if idempotency_key:
        existing = service.find_by_idempotency_key(owner, repo, idempotency_key)
        if existing is not None:
            if existing.get("request_digest") != req_digest:
                raise ValidationError(
                    "This idempotency_key was already used for a different workspace_run request; use a new key.",
                    {"run_id": existing["run_id"], "classification": "idempotency_key_conflict"},
                )
            return _wait_after_submit(service, existing, owner, wait_seconds=wait_seconds, wait_mode=wait_mode,
                                      workspaces=workspaces, idempotent_replay=True)
    service.reserve(admitted_campaign=admitted_campaign)
    run_id = new_run_id()
    reserved = True
    spool: Path | None = None
    try:
        spool = service.spool_dir(run_id)
        snap_kwargs: dict[str, Any] = {"expected_version": expected_version, "destination": spool / "source.tar",
                                       "max_bytes": cfg.max_source_bytes, "attach_run": run_id}
        if policy.source_exclude_prefixes:
            snap_kwargs["exclude_prefixes"] = policy.source_exclude_prefixes
        taken = workspaces.snapshot(workspace_id, owner, **snap_kwargs)
        ws = taken["record"]
        now = service.clock()
        task_execution = task_spec or exec_spec
        if task_execution and task_execution["needs_env"]:
            if not policy.requirements and "python-deps" not in policy.extra:
                raise ValidationError("This profile or task requires approved Python requirements in the repository policy.")
            profile_fields["requirements"] = policy.requirements
            py_deps = _python_deps_header(policy)
            if py_deps is not None:
                profile_fields["python_deps"] = dict(py_deps)
        if task_execution and task_execution["needs_node_env"]:
            node_deps = policy.extra.get("node-deps")
            if not node_deps:
                raise ValidationError("This task or command requires an approved [node-deps] table in the repository policy.")
            profile_fields["node_deps"] = {k: v for k, v in node_deps.items()
                                           if k in {"manager", "package_json", "lockfile", "allow_lifecycle_scripts", "registry_url", "subdir"}}
        _apply_repo_python_deps_from_tar(spool / "source.tar", profile_fields)
        record: dict[str, Any] = {
            "schema": SCHEMA, "kind": "workspace", "run_id": run_id, "owner": owner, "repo": repo, "pr": ws["pr"], "mode": "workspace",
            "profile": profile, "profile_version": PROFILES[profile], "status": "queued",
            "requested": {"head": None, "base": None},
            "revisions": {"workspace_id": workspace_id, "workspace_version": ws["version"], "source": ws["source"]},
            "trees": {"source_tree": ws["source_tree"], "effective_tree": ws["tree"]},
            "overlay": {"supplied": False, "applied": False, "sha256": None, "paths": [], "patch_status": "none",
                        "committed": False, "pushed": False},
            "selectors": list(selected), "test_dirs": list(test_dirs), "timeout_seconds": run_timeout,
            "requirements_sha256": dependency_digest(policy, profile_fields),
            "execution_policy_sha256": policy.execution_digest(),
            "artifact": taken["artifact"],
            "idempotency_key": idempotency_key, "request_digest": req_digest,
            "timestamps": {"created_at": now, "started_at": None, "finished_at": None},
            "expires_at": now + cfg.retention_hours * 3600, "result": None}
        header: dict[str, Any] = {
            "schema": 1, "job_id": run_id, "repo": repo, "profile": profile, "profile_version": PROFILES[profile],
            "test_dirs": list(test_dirs), "selectors": list(selected), "overlay_paths": [],
            "timeout_seconds": run_timeout, **profile_fields,
        }
        if reset_dep_cache:
            header["reset_dep_cache"] = True
        if use_build_cache:
            bck = hashlib.sha256(f"{owner}\0{repo.casefold()}\0{workspace_id}".encode("utf-8")).hexdigest()[:40]
            header["build_cache_key"] = bck
            if reset_build_cache:
                header["reset_build_cache"] = True
        if task_spec is not None:
            header["task_name"] = task_spec["name"]
            header["argv"] = task_spec["argv"]
            header["cwd"] = task_spec["cwd"]
            if task_spec.get("env"):
                header["env"] = task_spec["env"]
            if task_spec.get("services"):
                header["services"] = list(task_spec["services"])
            if task_spec.get("service_env_aliases"):
                header["service_env_aliases"] = dict(task_spec["service_env_aliases"])
            if task_spec.get("steps"):
                header["steps"] = task_spec["steps"]
            if task_spec.get("memory_mib") is not None:
                header["memory_mib"] = task_spec["memory_mib"]
            record["task"] = {"name": task_spec["name"], "argv": task_spec["argv"], "cwd": task_spec["cwd"],
                              "services": list(task_spec.get("services") or ())}
        if exec_spec is not None:
            header["argv"] = exec_spec["argv"]
            header["cwd"] = exec_spec["cwd"]
            if exec_spec.get("env"):
                header["env"] = exec_spec["env"]
            if exec_spec.get("services"):
                header["services"] = list(exec_spec["services"])
            if exec_spec.get("service_env_aliases"):
                header["service_env_aliases"] = dict(exec_spec["service_env_aliases"])
            if exec_spec.get("steps"):
                header["steps"] = exec_spec["steps"]
            if exec_spec.get("script") is not None:
                header["script"] = exec_spec["script"]
            record["sandbox_exec"] = {"argv": exec_spec["argv"], "cwd": exec_spec["cwd"],
                                      "has_script": exec_spec.get("script") is not None,
                                      "services": list(exec_spec.get("services") or ()),
                                      "steps_count": len(exec_spec.get("steps") or ())}
        if "playwright_spec" in profile_fields:
            record["playwright_spec"] = profile_fields["playwright_spec"]
        service.enqueue(record, QueuedJob(run_id, spool, header, run_timeout))
        reserved = False
        return _wait_after_submit(service, record, owner, wait_seconds=wait_seconds, wait_mode=wait_mode, workspaces=workspaces)
    finally:
        if reserved:
            if spool is not None:
                shutil.rmtree(spool, ignore_errors=True)
            service.release()


def cancel_test_run(run_id: str, *, service: JobService, owner: str) -> dict[str, Any]:
    """Cancel queued or running work. A running job's sandbox is torn down by the runner when the connection drops."""
    record = service.get(run_id)
    if record is None or record["owner"] != owner:
        raise ValidationError("Unknown run_id.")
    if record["status"] in TERMINAL:
        return {"run_id": run_id, "outcome": "already_finished", "status": record["status"]}
    outcome = service.cancel(run_id)
    latest = service.store.load(run_id) or record
    return {"run_id": run_id, "outcome": outcome, "status": latest["status"],
            "note": "A running job stops once its sandbox is torn down; poll test_result for status 'canceled'."
            if outcome == "canceling" else None}


def _currency(client: GitHubClient, record: dict[str, Any]) -> dict[str, Any]:
    """Compare the tested head with the PR now; also proves the caller can still read the PR."""
    try:
        pr = client.get_pr(record["repo"], record["pr"])
    except APIError as exc:
        raise SecurityError("Repository access could not be verified; the result is withheld.") from exc
    head = ((pr.get("head") or {}).get("sha") or "").lower()
    tested = record["revisions"]["head_sha"]
    return {"checked": True, "pr_state": "merged" if pr.get("merged") else pr.get("state"),
            "tested_head_is_current_pr_head": head == tested, "current_pr_head": head}


def _workspace_currency(record: dict[str, Any], workspaces: Any | None) -> dict[str, Any]:
    """Compare the tested tree with the workspace now; a closed or expired workspace is reported, not guessed."""
    ref = record["revisions"]
    out: dict[str, Any] = {"checked": workspaces is not None, "workspace_id": ref["workspace_id"],
                           "tested_version": ref["workspace_version"], "tested_tree": record["trees"]["effective_tree"]}
    if workspaces is None:
        return out
    live = workspaces.peek(ref["workspace_id"], record["owner"])
    if live is None:
        return {**out, "workspace_state": "closed_or_expired", "tested_tree_is_current_workspace_tree": None}
    return {**out, "workspace_state": "open", "current_version": live["version"], "current_tree": live["tree"],
            "tested_tree_is_current_workspace_tree": live["tree"] == record["trees"]["effective_tree"]}


def public_view(record: dict[str, Any], currency: dict[str, Any] | None = None,
                progress: dict[str, Any] | None = None, max_log_bytes: int = 65536,
                failures_only: bool = False) -> dict[str, Any]:
    workspace_run = record.get("kind") in {"workspace", "browser"}
    ts = record["timestamps"]
    result = record.get("result") or {}
    status = record["status"]
    tested_source = "workspace_tree" if workspace_run else (
        "prospective_merge_tree" if record["mode"] == "prospective_merge" else "unmodified_pr_tree")
    if status == "merge_conflict":
        tested_source = None
    elif record["overlay"].get("applied") and not workspace_run:
        tested_source = ("reviewer_overlay_applied_to_prospective_merge_tree" if record["mode"] == "prospective_merge"
                         else "reviewer_overlay_applied_to_pr_tree")
    view: dict[str, Any] = {
        "run_id": record["run_id"], "status": status, "repo": record["repo"], "pr": record["pr"],
        "mode": record["mode"], "profile": record["profile"], "profile_version": record["profile_version"],
        "requested_head": record["requested"]["head"], "requested_base": record["requested"]["base"],
        "verified": record["revisions"], "trees": record["trees"], "overlay": record["overlay"],
        "selectors": record["selectors"],
        "timing": {"created_at": _iso(ts["created_at"]), "started_at": _iso(ts.get("started_at")),
                   "finished_at": _iso(ts.get("finished_at")), "duration_seconds": ts.get("duration_seconds"),
                   "queue_delay_seconds": (round(ts["started_at"] - ts["created_at"], 3) if ts.get("started_at") else None),
                   "result_expires_at": _iso(record.get("expires_at"))},
        "artifact": record.get("artifact"),
        "tests_ran_against": tested_source,
        "github_mutations": "none",
    }
    if workspace_run:
        view["kind"] = record["kind"]
        view["workspace"] = {**record["revisions"], "tested_tree": record["trees"]["effective_tree"],
                             "source_tree": record["trees"]["source_tree"]}
    if status in TERMINAL:
        view.update({k: result.get(k) for k in ("failure", "counts", "tests", "tests_total", "tests_truncated",
                                                  "selector_coverage", "overlay_coverage", "log", "stdout", "stderr",
                                                  "execution", "runner", "environment", "reports", "conflict", "storage",
                                                  "steps", "steps_total", "steps_executed", "steps_passed",
                                                  "replayed_steps", "browser", "serve", "console", "page_errors", "page_errors_total",
                                                  "network", "snapshots", "events", "artifacts", "playwright", "server_log",
                                                  "services", "service_logs",
                                                  "diagnostics", "diagnostics_summary", "docs_validation") if k in result})
        if failures_only and isinstance(view.get("tests"), list):
            view["tests"] = [t for t in view["tests"] if isinstance(t, dict) and t.get("outcome") in {"failed", "error", "incomplete", "timed_out", "xpassed"}]
            view["failures_only"] = True
        for log_field in ("log", "stdout", "stderr"):
            if log_field in view and isinstance(view[log_field], dict):
                raw_log = view[log_field]
                head = (raw_log.get("head") or "").encode("utf-8", "replace")
                tail = (raw_log.get("tail") or "").encode("utf-8", "replace")
                if len(head) + len(tail) > max_log_bytes:
                    tail = tail[-max_log_bytes:] if max_log_bytes else b""
                    view[log_field] = {
                        **raw_log,
                        "head": head[:max_log_bytes - len(tail)].decode("utf-8", "ignore"),
                        "tail": tail.decode("utf-8", "ignore"),
                        "truncated": True,
                    }
        view["green"] = status == "passed"
        failure_kind = (result.get("failure") or {}).get("kind")
        view["structured_outcomes_complete"] = (
            status in {"passed", "failed", "completed", "no_tests_executed", "no_tests_collected"}
            and result.get("counts") is not None
            and failure_kind not in {"incomplete_run", "killed_by_signal", "collection_failure", "unexpected_exit"}
            and not result.get("tests_truncated")
        )
        view["evidence_complete"] = view["structured_outcomes_complete"]
        if isinstance(view.get("log"), dict):
            view["log_complete"] = not view["log"].get("truncated")
    else:
        view["green"] = False
        view["evidence_complete"] = False
        if progress is not None:
            view["phase"] = progress.get("phase", status)
            view["active_tests"] = progress.get("active_tests", [])
            view["live_counts"] = progress.get("counts", {})
            view["last_heartbeat_ago_seconds"] = progress.get("last_heartbeat_ago_seconds")
            view["last_progress_ago_seconds"] = progress.get("last_progress_ago_seconds")
            view["events"] = progress.get("events", [])
            view["next_cursor"] = progress.get("next_cursor")
            view["has_more"] = progress.get("has_more", False)
            view["latest_event_id"] = progress.get("latest_event_id", 0)
            view["events_remaining"] = progress.get("events_remaining", 0)
            view["cursor_gap"] = progress.get("cursor_gap", False)
            view["cursor_expired"] = progress.get("cursor_expired", False)
    if progress is not None:
        view["live_progress"] = progress
    if currency is not None:
        view["currency"] = currency
    return view


def fetch_test_result(client: GitHubClient, repo: str, run_id: str, *, service: JobService, owner: str,
                      workspaces: Any | None = None, wait_seconds: float = 0.0, after_event_id: int = 0,
                      max_events: int = 50, max_log_bytes: int = 65536, wait_mode: str = "progress",
                      failures_only: bool = False) -> dict[str, Any]:
    record, progress = service.get_progress_or_wait(run_id, owner, wait_seconds=wait_seconds,
                                                    after_event_id=after_event_id,
                                                    max_events=max_events, wait_mode=wait_mode)
    # One indistinguishable error for unknown ids and other callers' runs.
    if record is None or record["owner"] != owner or record["repo"].casefold() != repo.casefold():
        raise ValidationError("Unknown run_id.")
    if record.get("kind") in {"workspace", "browser"}:
        return public_view(record, _workspace_currency(record, workspaces), progress=progress,
                           max_log_bytes=max_log_bytes, failures_only=failures_only)
    currency = _currency(client, record)
    if currency["pr_state"] in {"closed", "merged"}:
        grace = service.clock() + service.cfg.closed_grace_hours * 3600
        for item in service.store.records():
            if item["repo"].casefold() == repo.casefold() and item["pr"] == record["pr"]:
                service.mutate(item["run_id"], lambda r: r.__setitem__("expires_at", min(r["expires_at"], grace)))
        record = service.store.load(run_id) or record
    return public_view(record, currency, progress=progress, max_log_bytes=max_log_bytes, failures_only=failures_only)
