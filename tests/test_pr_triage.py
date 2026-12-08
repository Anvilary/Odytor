"""Tests for RG-501 bounded batch PR triage inventory."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from remotegear.errors import APIError, SecurityError
from remotegear.github import GitHubClient
from remotegear.pr_triage import triage_pull_requests


def test_rg501_graphql_batch_triage_prioritizes_fields_and_discloses_mergeability_uncertainty():
    client = MagicMock()
    client.graphql.return_value = {
        "repository": {
            "defaultBranchRef": {"name": "main", "target": {"oid": "9" * 40}},
            "pullRequests": {
                "totalCount": 25,
                "pageInfo": {"hasNextPage": True, "endCursor": "cursor-abc"},
                "nodes": [
                    {
                        "number": 42, "title": "Fix parser crash", "url": "https://github.com/org/repo/pull/42",
                        "state": "OPEN", "isDraft": False,
                        "createdAt": "2026-12-01T10:00:00Z", "updatedAt": "2026-12-06T12:00:00Z",
                        "author": {"login": "alice"},
                        "headRefName": "fix/parser", "headRefOid": "a" * 40,
                        "baseRefName": "main", "baseRefOid": "b" * 40,
                        "mergeable": "UNKNOWN", "mergeStateStatus": "BEHIND",
                        "reviewDecision": "CHANGES_REQUESTED",
                        "changedFiles": 3, "additions": 45, "deletions": 12,
                        "files": {"totalCount": 3, "nodes": [{"path": "src/parser.py"}, {"path": "tests/test_parser.py"}, {"path": "README.md"}]},
                        "reviewThreads": {"totalCount": 2, "nodes": [{"isResolved": False}, {"isResolved": True}]},
                        "commits": {"nodes": [{"commit": {"statusCheckRollup": {
                            "state": "FAILURE",
                            "contexts": {"totalCount": 2, "nodes": [
                                {"__typename": "CheckRun", "name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"},
                                {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
                            ]},
                        }}}]},
                    },
                    {
                        "number": 43, "title": "WIP refactor", "url": "https://github.com/org/repo/pull/43",
                        "state": "OPEN", "isDraft": True,
                        "createdAt": "2026-12-02T10:00:00Z", "updatedAt": "2026-12-05T12:00:00Z",
                        "author": {"login": "bob"},
                        "headRefName": "wip/refactor", "headRefOid": "c" * 40,
                        "baseRefName": "main", "baseRefOid": "b" * 40,
                        "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY",
                        "reviewDecision": None,
                        "changedFiles": 1, "additions": 5, "deletions": 2,
                        "files": {"totalCount": 1, "nodes": [{"path": "src/util.py"}]},
                        "reviewThreads": {"totalCount": 0, "nodes": []},
                        "commits": {"nodes": []},
                    },
                ],
            },
        }
    }

    res = triage_pull_requests(client, "org/repo", state="open", limit=10)
    assert res["source"] == "graphql"
    assert res["default_branch"] == "main" and res["default_branch_tip"] == "9" * 40
    assert res["total_count"] == 25 and res["count"] == 2
    assert res["has_more"] is True and res["next_cursor"] == "cursor-abc"
    assert res["live_merge_simulations_performed"] is False

    pr42 = res["pull_requests"][0]
    assert pr42["number"] == 42 and pr42["head_sha"] == "a" * 40
    assert pr42["changed_paths"] == ["src/parser.py", "tests/test_parser.py", "README.md"]
    assert pr42["changed_paths_complete"] is True
    assert pr42["review_summary"]["decision"] == "changes_requested"
    assert pr42["review_summary"]["unresolved_threads_sampled"] == 1
    assert pr42["ci_summary"]["failing"] == 1 and pr42["ci_summary"]["passing"] == 1
    assert pr42["mergeability"]["live_base_verified"] is False
    assert pr42["mergeability"]["uncertain"] is True

    # Filter drafts only
    drafts = triage_pull_requests(client, "org/repo", draft_filter="draft", limit=10)
    assert [p["number"] for p in drafts["pull_requests"]] == [43]


def test_rg501_rest_fallback_works_when_graphql_unavailable():
    client = MagicMock()
    client.graphql.side_effect = APIError("GraphQL disabled", status_code=403)
    client.request.return_value = SimpleNamespace(json=lambda: [
        {
            "number": 7, "title": "Docs update", "html_url": "https://github.com/org/repo/pull/7",
            "user": {"login": "carol"}, "state": "open", "draft": False,
            "head": {"sha": "1" * 40, "ref": "docs"}, "base": {"sha": "2" * 40, "ref": "main"},
            "created_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-05T00:00:00Z",
        }
    ])
    client.get_pr_files.return_value = [{"filename": "README.md"}]
    client.get_check_runs.return_value = {"total_count": 1, "check_runs": [{"status": "completed", "conclusion": "success"}]}

    res = triage_pull_requests(client, "org/repo", limit=5)
    assert res["source"] == "rest_fallback"
    assert res["count"] == 1
    pr7 = res["pull_requests"][0]
    assert pr7["changed_paths"] == ["README.md"]
    assert pr7["ci_summary"]["state"] == "success"
    assert pr7["mergeability"]["uncertain"] is True
    assert pr7["mergeability"]["live_base_verified"] is False


def test_rg501_scoped_pat_allows_triage_only_on_authorized_repo():
    client = GitHubClient(token="ghp_" + "x" * 36, restricted_repo="org/allowed", principal="alice")
    # Allowed repo passes scoped GraphQL check
    client._check_scoped_request(
        "https://api.github.com/graphql",
        {"query": "query($owner: String!, $repo: String!) { repository(owner: $owner, name: $repo) { pullRequests(first: 5) { nodes { number } } } }",
         "variables": {"owner": "org", "repo": "allowed"}},
        "POST",
    )
    # Other repo is refused
    with pytest.raises(SecurityError):
        client._check_scoped_request(
            "https://api.github.com/graphql",
            {"query": "query($owner: String!, $repo: String!) { repository(owner: $owner, name: $repo) { pullRequests(first: 5) { nodes { number } } } }",
             "variables": {"owner": "org", "repo": "other"}},
            "POST",
        )
