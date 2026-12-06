# MCP Client Compatibility, Approvals, and Authentication

Status words are exact: **VERIFIED** (exercised directly in automated tests), **NOT TESTED** (no live access from the local development environment), **DOCUMENTED** (derived from published third-party documentation, not verified live).

## 1. Compatibility Matrix

| Client / Transport | Protocol | Tool Discovery (33 tools) | Native Image Blocks | Auth Mode | Status |
| --- | --- | --- | --- | --- | --- |
| FastMCP reference client (in-process) | MCP | 33 / 33 | Verified (unit/spec) | N/A | **VERIFIED** (`tests/test_tool_annotations.py`, `tests/test_qualification_scenarios.py`) |
| Streamable HTTP MCP client (`StreamableHttpTransport`) | HTTP `/mcp` (stateless JSON) | 33 / 33 | Supported (`artifact_get`) | Bearer (`401` on missing/invalid token) & GitHub OAuth | **VERIFIED** (`tests/test_auth.py`, `tests/test_qualification_scenarios.py`) |
| Local stdio MCP client (`remotegear --transport stdio` / `anvi-remotegear-mcp`) | stdio JSON-RPC | 33 / 33 (clean stdout, notes on stderr) | Supported | Local GitHub credential (`gh` / `GITHUB_TOKEN`) | **VERIFIED** (`tests/test_local_launcher.py`, `tests/test_qualification_scenarios.py`) |
| Claude Code (local stdio) | stdio via `anvi-remotegear-mcp` | Expected 33 / 33 | Fallback `artifact_get(mode="base64")` available | Local `gh` token | **NOT TESTED** live in this release cycle |
| Codex (local stdio) | stdio via `anvi-remotegear-mcp` | Expected 33 / 33 | Fallback `artifact_get(mode="base64")` available | Local `gh` token | **NOT TESTED** live in this release cycle |
| Antigravity (local stdio / HTTP) | stdio or Streamable HTTP | Expected 33 / 33 | Fallback `artifact_get(mode="base64")` available | Local `gh` token or Bearer/OAuth | **NOT TESTED** live in this release cycle |
| ChatGPT custom MCP connector | Remote Streamable HTTP | Prior build exposed 30 of 31 (`test_run_list` missing in connector cache) | Client-dependent | GitHub OAuth (documented) | **NOT TESTED** live; see RG-203 note below |
| Perplexity MCP connector | Remote Streamable HTTP | Client-dependent | Client-dependent | Client-dependent | **NOT TESTED** live |

### RG-203 Investigation Note: `test_run_list` and Connector Discovery

Earlier real-agent observations against OdyTor reported 31 server-registered tools with 30 visible in the ChatGPT connector (`test_run_list` omitted). Auditing `test_run_list` in `remotegear/server.py` confirms:

- Its JSON schema is 644 bytes total, standard primitive fields only (`repo`, `status`, `limit`), with valid boolean MCP annotations (`readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, `openWorldHint: false`).
- Both FastMCP in-process, Streamable HTTP, and stdio clients discover all 33 tools including `test_run_list` without error.
- The 30-of-31 observation is consistent with connector-side tool catalog caching or an older deployed revision (`b2ec13db`) rather than a server schema defect. Operators migrating hosted deployments should refresh or re-register the MCP connector after cutover and confirm all 33 tools appear.

## 2. Tool Categories and Approval Behavior

RemoteGear classifies all 33 tools into four categories and refuses to weaken MCP annotations to bypass client consent prompts:

1. **Observation (16 tools)**: `readOnlyHint: true`, `destructiveHint: false`. Safe for automatic execution in clients that honor MCP read-only hints.
2. **Workspace-local preparation (5 tools)**: `workspace_create`, `workspace_edit`, `workspace_manage`, `publish_plan`, `pr_body_plan`. Mutate only disposable server-side Git object workspaces or read-only plans; zero GitHub writes.
3. **Isolated execution (7 tools)**: `test_run`, `test_cancel`, `workspace_run`, `browser_run`, `browser_close`, `validation_campaign`, `campaign_cancel`. Consume runner container resources and remain `readOnlyHint: false`.
4. **External mutation (5 tools)**: `quick_fix`, `pr_rebase`, `ci_control`, `publish_apply`, `pr_body_apply`. Modify GitHub state and remain `readOnlyHint: false`, `destructiveHint: true` (or non-idempotent) with explicit confirmation gates.

### Reducing Friction Without Weakening Security

- **Batching**: `workspace_edit(operation="batch")` applies multiple heterogeneous edits in a single call and version bump; `workspace_read(paths=[...])` reads multiple files in one turn; `pr_triage` inventories up to 30 PRs in one read-only call.
- **Completion waiting**: `workspace_run` and `test_run` accept `wait_seconds` (up to 45s) with `wait_mode="completion"`, returning fast syntax/docs/lint results in a single round-trip.
- **Scoped workspaces**: Creating a workspace without `"publish"` in `operations` keeps all iterative engineering strictly disposable; external publication remains gated behind `publish_plan`, `REMOTEGEAR_WORKSPACE_ALLOW_PUBLISH_APPLY`, and `publish_apply`.

## 3. Authentication

- **GitHub API credentials**: Server-held PATs or OAuth tokens stay strictly on the control plane, scoped per repository and allowlist, and are never forwarded to MCP clients, runner containers, logs, or tool responses.
- **Client-to-RemoteGear auth**: Remote HTTP mode supports GitHub OAuth (with `REMOTEGEAR_ALLOWED_GITHUB_USERS`) or a static bearer token (`REMOTEGEAR_AUTH_TOKEN`). Never expose an unauthenticated public endpoint for an instance capable of executing code or accessing GitHub credentials.
