"""Bounded, read-only batch PR triage inventory (RG-501).

Separates inexpensive batch inventory (one GraphQL query or bounded REST listing) from expensive
exact live-base merge simulations (`pr_conflicts(merge_target='live_tip')`). Never assumes or
creates a shared local Git mirror.
"""
from __future__ import annotations

from typing import Any, Literal

from remotegear.errors import APIError, ValidationError
from remotegear.github import GitHubClient, validate_repo

MAX_TRIAGE_LIMIT = 30
MAX_PATHS_PER_PR = 30

_TRIAGE_QUERY = """
query($owner: String!, $repo: String!, $first: Int!, $after: String, $states: [PullRequestState!], $baseRefName: String) {
  repository(owner: $owner, name: $repo) {
    defaultBranchRef {
      name
      target { oid }
    }
    pullRequests(first: $first, after: $after, states: $states, baseRefName: $baseRefName, orderBy: {field: UPDATED_AT, direction: DESC}) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        title
        url
        state
        isDraft
        createdAt
        updatedAt
        author { login }
        headRefName
        headRefOid
        baseRefName
        baseRefOid
        mergeable
        mergeStateStatus
        reviewDecision
        changedFiles
        additions
        deletions
        files(first: 30) {
          totalCount
          nodes { path }
        }
        reviewThreads(first: 20) {
          totalCount
          nodes { isResolved }
        }
        commits(last: 1) {
          nodes {
            commit {
              statusCheckRollup {
                state
                contexts(first: 30) {
                  totalCount
                  nodes {
                    __typename
                    ... on CheckRun { name status conclusion }
                    ... on StatusContext { context state }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


def _summarize_ci_graphql(node: dict[str, Any]) -> dict[str, Any]:
    commits = ((node.get("commits") or {}).get("nodes") or [])
    rollup = (((commits[-1] or {}).get("commit") or {}).get("statusCheckRollup") if commits else None)
    if not isinstance(rollup, dict):
        return {"state": "none", "total": 0, "passing": 0, "failing": 0, "pending": 0, "complete": True}
    contexts_obj = rollup.get("contexts") or {}
    nodes = contexts_obj.get("nodes") or []
    total = int(contexts_obj.get("totalCount") or len(nodes))
    passing = failing = pending = 0
    for item in nodes:
        if not isinstance(item, dict):
            continue
        typename = item.get("__typename")
        if typename == "CheckRun":
            status = (item.get("status") or "").upper()
            conc = (item.get("conclusion") or "").upper()
            if status != "COMPLETED":
                pending += 1
            elif conc in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
                passing += 1
            else:
                failing += 1
        elif typename == "StatusContext":
            st = (item.get("state") or "").upper()
            if st == "SUCCESS":
                passing += 1
            elif st in {"PENDING", "EXPECTED"}:
                pending += 1
            else:
                failing += 1
    raw_state = (rollup.get("state") or "UNKNOWN").lower()
    return {
        "state": raw_state,
        "total": total,
        "passing": passing,
        "failing": failing,
        "pending": pending,
        "complete": total <= len(nodes),
    }


def _mergeability_from_graphql(mergeable: Any, merge_state_status: Any) -> dict[str, Any]:
    m = str(mergeable or "UNKNOWN").upper()
    ms = str(merge_state_status or "UNKNOWN").upper()
    uncertain = m == "UNKNOWN" or ms in {"UNKNOWN", "BEHIND", "UNSTABLE"}
    note = (
        "GitHub mergeability is cached/asynchronous and does not prove a clean merge against the live target tip; "
        "run pr_conflicts(merge_target='live_tip') for exact conflict inspection."
    )
    return {
        "github_mergeable": m.lower(),
        "merge_state_status": ms.lower(),
        "live_base_verified": False,
        "uncertain": uncertain,
        "note": note,
    }


def _triage_via_rest(
    client: GitHubClient,
    repo: str,
    *,
    state: str,
    base: str | None,
    draft_filter: str,
    limit: int,
    page: int,
    include_changed_paths: bool,
    include_ci_summary: bool,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "state": state, "sort": "updated", "direction": "desc",
        "per_page": min(limit, MAX_TRIAGE_LIMIT), "page": page,
    }
    if base:
        params["base"] = base
    raw_prs = client.request("GET", f"repos/{repo}/pulls", params=params).json()
    if not isinstance(raw_prs, list):
        raise APIError("Unexpected PR listing payload from GitHub REST API.")

    items: list[dict[str, Any]] = []
    for pr in raw_prs:
        if not isinstance(pr, dict):
            continue
        is_draft = bool(pr.get("draft"))
        if draft_filter == "draft" and not is_draft:
            continue
        if draft_filter == "ready" and is_draft:
            continue
        head = pr.get("head") or {}
        base_obj = pr.get("base") or {}
        head_sha = (head.get("sha") or "").lower()
        row: dict[str, Any] = {
            "number": pr.get("number"),
            "title": (pr.get("title") or "")[:200],
            "url": pr.get("html_url"),
            "author": (pr.get("user") or {}).get("login"),
            "state": pr.get("state"),
            "draft": is_draft,
            "head_sha": head_sha,
            "head_ref": head.get("ref"),
            "base_ref": base_obj.get("ref"),
            "base_sha": (base_obj.get("sha") or "").lower(),
            "created_at": pr.get("created_at"),
            "updated_at": pr.get("updated_at"),
            "mergeability": {
                "github_mergeable": "unknown",
                "merge_state_status": "unknown",
                "live_base_verified": False,
                "uncertain": True,
                "note": "REST list endpoint omits mergeability; run pr_conflicts(merge_target='live_tip') for exact conflict inspection.",
            },
        }
        if include_changed_paths and isinstance(pr.get("number"), int):
            try:
                files = client.get_pr_files(repo, pr["number"], per_page=MAX_PATHS_PER_PR, page=1)
                paths = [f.get("filename") for f in files if isinstance(f, dict) and f.get("filename")]
                row["changed_paths"] = paths[:MAX_PATHS_PER_PR]
                row["changed_paths_complete"] = len(files) < MAX_PATHS_PER_PR
            except APIError:
                row["changed_paths"] = []
                row["changed_paths_complete"] = False
        if include_ci_summary and head_sha:
            try:
                checks = client.get_check_runs(repo, head_sha)
                runs = checks.get("check_runs") or []
                passing = sum(1 for r in runs if r.get("status") == "completed" and r.get("conclusion") in {"success", "neutral", "skipped"})
                failing = sum(1 for r in runs if r.get("status") == "completed" and r.get("conclusion") not in {"success", "neutral", "skipped", None})
                pending = sum(1 for r in runs if r.get("status") != "completed")
                st = "failure" if failing else ("pending" if pending else ("success" if passing else "none"))
                row["ci_summary"] = {
                    "state": st, "total": int(checks.get("total_count", len(runs))),
                    "passing": passing, "failing": failing, "pending": pending,
                    "complete": int(checks.get("total_count", len(runs))) <= len(runs),
                }
            except APIError:
                row["ci_summary"] = {"state": "unavailable", "complete": False}
        items.append(row)
        if len(items) >= limit:
            break

    return {
        "repo": repo,
        "source": "rest_fallback",
        "state_filter": state,
        "base_filter": base,
        "draft_filter": draft_filter,
        "page": page,
        "count": len(items),
        "has_more": len(raw_prs) >= limit,
        "pull_requests": items,
        "live_merge_simulations_performed": False,
        "note": "Inexpensive batch inventory only; run pr_conflicts(merge_target='live_tip') for exact live-base conflict checks.",
    }


def triage_pull_requests(
    client: GitHubClient,
    repo: str,
    *,
    state: Literal["open", "closed", "all"] = "open",
    base: str | None = None,
    draft_filter: Literal["all", "draft", "ready"] = "all",
    limit: int = 15,
    cursor: str | None = None,
    page: int = 1,
    include_changed_paths: bool = True,
    include_ci_summary: bool = True,
    include_review_summary: bool = True,
) -> dict[str, Any]:
    """Return a bounded, read-only batch inventory of pull requests for maintenance triage."""
    owner, name = validate_repo(repo)
    if state not in {"open", "closed", "all"}:
        raise ValidationError("state must be one of: open, closed, all.")
    if draft_filter not in {"all", "draft", "ready"}:
        raise ValidationError("draft_filter must be one of: all, draft, ready.")
    cap = min(max(int(limit), 1), MAX_TRIAGE_LIMIT)
    gql_states = ["OPEN"] if state == "open" else (["CLOSED", "MERGED"] if state == "closed" else ["OPEN", "CLOSED", "MERGED"])

    try:
        data = client.graphql(_TRIAGE_QUERY, {
            "owner": owner,
            "repo": name,
            "first": cap,
            "after": cursor,
            "states": gql_states,
            "baseRefName": base,
        })
        repo_node = data.get("repository") if isinstance(data, dict) else None
        pr_conn = (repo_node or {}).get("pullRequests") if isinstance(repo_node, dict) else None
        if not isinstance(pr_conn, dict) or not isinstance(pr_conn.get("nodes"), list):
            raise APIError("GraphQL pullRequests data unavailable.")
    except (APIError, AttributeError):
        return _triage_via_rest(
            client, repo, state=state, base=base, draft_filter=draft_filter,
            limit=cap, page=max(int(page), 1),
            include_changed_paths=include_changed_paths, include_ci_summary=include_ci_summary,
        )

    default_ref = (repo_node.get("defaultBranchRef") or {})
    default_branch = default_ref.get("name")
    default_tip = ((default_ref.get("target") or {}).get("oid") or "").lower() or None

    items: list[dict[str, Any]] = []
    for node in pr_conn.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        is_draft = bool(node.get("isDraft"))
        if draft_filter == "draft" and not is_draft:
            continue
        if draft_filter == "ready" and is_draft:
            continue
        row: dict[str, Any] = {
            "number": node.get("number"),
            "title": (node.get("title") or "")[:200],
            "url": node.get("url"),
            "author": (node.get("author") or {}).get("login"),
            "state": (node.get("state") or "").lower(),
            "draft": is_draft,
            "head_sha": (node.get("headRefOid") or "").lower(),
            "head_ref": node.get("headRefName"),
            "base_ref": node.get("baseRefName"),
            "base_sha": (node.get("baseRefOid") or "").lower(),
            "changed_files_count": int(node.get("changedFiles") or 0),
            "additions": int(node.get("additions") or 0),
            "deletions": int(node.get("deletions") or 0),
            "created_at": node.get("createdAt"),
            "updated_at": node.get("updatedAt"),
            "mergeability": _mergeability_from_graphql(node.get("mergeable"), node.get("mergeStateStatus")),
        }
        if include_changed_paths:
            f_conn = node.get("files") or {}
            f_nodes = f_conn.get("nodes") or []
            f_total = int(f_conn.get("totalCount") or len(f_nodes))
            row["changed_paths"] = [fn.get("path") for fn in f_nodes if isinstance(fn, dict) and fn.get("path")][:MAX_PATHS_PER_PR]
            row["changed_paths_complete"] = f_total <= len(f_nodes)
        if include_review_summary:
            t_conn = node.get("reviewThreads") or {}
            t_nodes = t_conn.get("nodes") or []
            t_total = int(t_conn.get("totalCount") or len(t_nodes))
            unresolved = sum(1 for t in t_nodes if isinstance(t, dict) and not t.get("isResolved"))
            row["review_summary"] = {
                "decision": (node.get("reviewDecision") or "none").lower(),
                "unresolved_threads_sampled": unresolved,
                "threads_total": t_total,
                "threads_complete": t_total <= len(t_nodes),
            }
        if include_ci_summary:
            row["ci_summary"] = _summarize_ci_graphql(node)
        items.append(row)

    page_info = pr_conn.get("pageInfo") or {}
    return {
        "repo": repo,
        "source": "graphql",
        "default_branch": default_branch,
        "default_branch_tip": default_tip,
        "state_filter": state,
        "base_filter": base,
        "draft_filter": draft_filter,
        "total_count": int(pr_conn.get("totalCount") or len(items)),
        "count": len(items),
        "has_more": bool(page_info.get("hasNextPage")),
        "next_cursor": page_info.get("endCursor") if page_info.get("hasNextPage") else None,
        "pull_requests": items,
        "live_merge_simulations_performed": False,
        "note": "Batch inventory uses GitHub-reported metadata (never executes repo code or live-base Git merges). Use pr_conflicts(merge_target='live_tip') for exact conflict inspection.",
    }
