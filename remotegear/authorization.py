"""Shared authorization policy semantics and honest consent disclosure for external mutations.

Agent-supplied boolean flags (such as user_authorized=True, allow_history_rewrite=True,
authorize_dispatch_semantics=True, or user_authorized_fork_approval=True) act as explicit
policy gates and intent declarations, NOT independently verifiable proof of human consent.
Real authorization boundaries are enforced by MCP client approval UX, GitHub repository
permissions, branch protection rules, and server deployment policy.
"""
from __future__ import annotations

from typing import Any

from remotegear.errors import SecurityError

AUTHORIZATION_MODEL: dict[str, Any] = {
    "model": "policy_gate_and_declared_intent",
    "agent_flags_are_proof_of_human_consent": False,
    "revision_pinning_is_proof_of_human_consent": False,
    "enforced_by": [
        "mcp_client_approval_ui",
        "github_repository_permissions",
        "github_branch_protection",
        "server_deployment_policy",
        "exact_revision_and_digest_guards",
    ],
    "note": (
        "Agent-supplied authorization flags (user_authorized, allow_history_rewrite, etc.) and revision pins "
        "do not independently prove human consent. Operators must rely on MCP client approval prompts, GitHub "
        "permissions, branch protection, and deployment opt-in flags for external mutation control."
    ),
}


def require_user_authorization(user_authorized: Any, *, operation: str, detail: str = "") -> None:
    """Enforce explicit user_authorized=True gate before any guarded publication or external mutation."""
    if user_authorized is not True:
        extra = f" {detail}" if detail else ""
        raise SecurityError(
            f"{operation} writes to GitHub and requires explicit user approval. "
            f"Pass user_authorized=true only after the user approved this exact plan.{extra}",
            {"required": "user_authorized", "authorization_model": AUTHORIZATION_MODEL["model"]},
        )


def mutation_authorization_metadata(*, flag_name: str = "user_authorized", revision_guarded: bool = True) -> dict[str, Any]:
    """Compact authorization provenance attached to external mutation plans and receipts."""
    return {
        "flag_checked": flag_name,
        "revision_guarded": revision_guarded,
        "agent_flag_is_independent_human_proof": False,
    }
