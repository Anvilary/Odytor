# RemoteGear Deployment and Integration Guide

RemoteGear can be operated in two primary modes:
1. **Local stdio mode:** For desktop agent CLIs (Claude Code, Codex, Antigravity CLI, Agent Hub).
2. **Hosted Streamable HTTP mode:** For web-based agents and services (ChatGPT custom MCP server, automated pipelines).

---

## Local Stdio Deployment

Local stdio mode is the simplest way to run RemoteGear alongside desktop coding assistants.

### Requirements
- Python 3.11 or newer
- Git 2.38 or newer
- GitHub CLI (`gh`) logged in with appropriate repository scopes (`repo`, `workflow`)

### Quick Setup

1. **Clone and install:**
   ```bash
   git clone --branch feat/remotegear-v0.1.0 https://github.com/Anvilary/RemoteGear.git
   cd RemoteGear
   python3 -m venv .venv
   .venv/bin/pip install -e '.[dev]'
   ```

2. **Verify CLI installation:**
   ```bash
   .venv/bin/remotegear --version
   ```

3. **Configure local launcher:**
   A stdio launcher is provided in `deploy/local/anvi-remotegear-mcp`. It automatically extracts the caller's session token from the GitHub CLI without storing secrets on disk, and leaves `REMOTEGEAR_WORKSPACE_ALLOW_PUBLISH_APPLY` off by default unless explicitly exported by the operator. Customize `ALLOWED_REPOSITORIES` in your installed copy:
   ```bash
   cp deploy/local/anvi-remotegear-mcp ~/.local/bin/anvi-remotegear-mcp
   chmod +x ~/.local/bin/anvi-remotegear-mcp
   ```

4. **Register with Agent Hub or MCP Clients:**

   **Claude Code configuration (`~/.claude.json`):**
   ```json
   {
     "mcpServers": {
       "remotegear": {
         "command": "/home/YOUR_USER/.local/bin/anvi-remotegear-mcp"
       }
     }
   }
   ```

   **Direct stdio launch without launcher:**
   ```bash
   export GITHUB_TOKEN="ghp_your_personal_access_token"
   export REMOTEGEAR_ALLOWED_REPOSITORIES="owner/repo,owner/other"
   .venv/bin/remotegear --transport stdio
   ```

---

## Hosted Streamable HTTP Deployment

Hosted deployment exposes the Model Context Protocol over HTTP using the Streamable HTTP transport specification. This allows clients like ChatGPT to connect remotely.

### Architecture

```text
[Internet Client / ChatGPT]
            |
            v  HTTPS (TLS termination)
   [Nginx / Cloudflare Tunnel]
            |
            v  Streamable HTTP (localhost:8000)
    [RemoteGear Server Container]
            |
            +--> GitHub REST & GraphQL API
            |
            +--> [SSH with forced command] --> [Isolated Runner VM]
```

### GitHub OAuth Setup for ChatGPT

1. Register or update your GitHub OAuth App:
   - **Application Name:** RemoteGear MCP Server
   - **Homepage URL:** `https://remotegear.example.com`
   - **Authorization callback URL:** `https://remotegear.example.com/auth/callback`

2. Configure environment variables in `.env`:
   ```dotenv
   REMOTEGEAR_PUBLIC_URL=https://remotegear.example.com
   REMOTEGEAR_GITHUB_CLIENT_ID=your_github_client_id
   REMOTEGEAR_GITHUB_CLIENT_SECRET=your_github_client_secret
   REMOTEGEAR_OAUTH_SIGNING_KEY=generate_random_secret_at_least_32_bytes
   REMOTEGEAR_ALLOWED_GITHUB_USERS=authorized_username
   REMOTEGEAR_ALLOWED_REPOSITORIES=owner/repo1,owner/repo2
   ```

3. Run RemoteGear under a dedicated, unprivileged system user or container:
   ```bash
   .venv/bin/remotegear --transport streamable-http --host 127.0.0.1 --port 8000
   ```

4. Configure your reverse proxy (Nginx or Cloudflare Tunnel) to forward:
   - `/mcp` (must preserve streaming responses and disable buffering: `proxy_buffering off`)
   - `/auth/*` (OAuth flow routes)
   - `/.well-known/*` (OAuth discovery endpoints)

5. In ChatGPT:
   - Go to Settings -> Connected apps or Custom MCP servers.
   - Enter `https://remotegear.example.com/mcp`.
   - Select OAuth authentication and complete consent.

---

## Authentication Modes

| Mode | Target Use Case | Credential Handling | Accepted Token Scopes |
| --- | --- | --- | --- |
| **Local Stdio PAT** | Developer workstations, desktop agent CLIs | Token passed via `GITHUB_TOKEN` from `gh auth token` or shell environment | `repo`, `workflow` |
| **Hosted GitHub OAuth** | Remote multi-user or ChatGPT connections | FastMCP OAuth provider; caller signs in with their GitHub account | Caller-granted OAuth scopes |
| **Server-Held PAT** | Single-operator hosted deployment without full org OAuth grants | Token held in server environment; activated only for allowlisted user | `repo`, `workflow` |
| **Static Bearer Token** | Private service-to-service integration | Protected by `REMOTEGEAR_AUTH_TOKEN` header | Uses server `GITHUB_TOKEN` |

### Server-Held PAT Mode (Single-User Hosted)

When an OAuth app cannot receive organization permissions for private repositories, RemoteGear can use a server-held PAT strictly for a specific operator login:

```dotenv
REMOTEGEAR_ALLOWED_GITHUB_USERS=alice
REMOTEGEAR_ALLOWED_REPOSITORIES=my-org/my-repo
REMOTEGEAR_SERVER_PAT_LOGIN=alice
REMOTEGEAR_SERVER_PAT=ghp_secret_operator_pat
# Optional: restrict PAT to a single repository
REMOTEGEAR_SERVER_PAT_REPOSITORY=my-org/my-repo
```

Requests authenticated as `alice` access the repository using the PAT. Requests from other users or targeting other repositories are rejected.

---

## Configuration Reference

All settings can be configured via environment variables.

| Variable | Default | Purpose |
| --- | --- | --- |
| `REMOTEGEAR_ALLOWED_REPOSITORIES` | `""` | Comma-separated list of `owner/repo` targets permitted |
| `REMOTEGEAR_MAX_RESPONSE_BYTES` | `262144` (256 KiB) | Maximum MCP response payload before field truncation (16 KiB to 4 MiB) |
| `REMOTEGEAR_GITHUB_TIMEOUT` | `120` | Read timeout in seconds for GitHub API calls (10 to 600) |
| `REMOTEGEAR_DEFAULT_MAX_DIFF_LINES` | `500` | Default diff window line limit |
| `REMOTEGEAR_DEFAULT_MAX_DIFF_BYTES` | `1048576` (1 MiB) | Default diff window byte limit |
| `REMOTEGEAR_QUICK_FIX_MAX_FILES` | `10` | Maximum number of files permitted in a single quick fix patch (up to 50) |
| `REMOTEGEAR_QUICK_FIX_MAX_CHANGED_LINES`| `1000` | Maximum changed lines permitted in a quick fix patch (up to 5000) |
| `REMOTEGEAR_QUICK_FIX_MAX_PATCH_BYTES` | `262144` (256 KiB) | Maximum patch file size for quick fix (up to 1 MiB) |
| `REMOTEGEAR_PUBLIC_URL` | `""` | Canonical external HTTPS URL for OAuth discovery and callbacks |
| `REMOTEGEAR_ALLOWED_GITHUB_USERS` | `""` | Comma-separated list of allowed GitHub logins for OAuth mode |
| `REMOTEGEAR_AUTH_TOKEN` | `""` | Static bearer token secret for non-OAuth HTTP deployments |
| `REMOTEGEAR_TEST_RUNNER_COMMAND` | `""` | JSON argv array for invoking the isolated test runner |
| `REMOTEGEAR_TEST_POLICIES` | `""` | Path to repository test policies TOML file |
| `REMOTEGEAR_TEST_DATA_DIR` | `~/.local/state/odytor/tests` | Spool directory for retained test results |

## Remote engineering workspace: settings and staging preparation

New settings (all optional; defaults are safe). Workspaces, artifacts and sessions are stored beneath the RemoteGear state
directory unless overridden and **must be on a persistent volume in production**.

| Variable | Default | Purpose |
|---|---|---|
| `REMOTEGEAR_WORKSPACES` | `on` | `off` disables workspace tools. |
| `REMOTEGEAR_WORKSPACE_DIR` | `$XDG_STATE_HOME/odytor/workspaces` | Workspace objects, state, browser sessions, publication plans. |
| `REMOTEGEAR_WORKSPACE_ALLOW_PUBLISH_APPLY` | `off` | Set to `on` or `true` to permit `publish_apply` and `pr_body_apply` writes (does not gate `quick_fix`, `pr_rebase`, or `ci_control`). |
| `REMOTEGEAR_WORKSPACE_TTL_HOURS`, `_MAX_TTL_HOURS`, `_MAX_PER_OWNER`, `_MAX_MIB`, `_MAX_TOTAL_MIB`, `_MAX_FILE_BYTES`, `_MAX_CHANGED_FILES`, `_MAX_CHECKPOINTS`, `_MAX_RUNS`, `_MIN_FREE_MIB` | see [workspaces](workspaces.md) | Hard caps. |
| `REMOTEGEAR_ARTIFACTS`, `REMOTEGEAR_ARTIFACT_DIR`, `_RETENTION_HOURS`, `_MAX_MIB`, `_MAX_IMAGE_BYTES`, `_MAX_OWNER_MIB`, `_MAX_TOTAL_MIB` | see [artifacts](artifacts.md) | Evidence storage. |
| `REMOTEGEAR_BUILD_REVISION` (40-hex), `REMOTEGEAR_BUILD_ID` | unset | Reported by `remotegear_capabilities` so the running revision can be verified. Stamp it when building the image. |

Maintainer policy (`REMOTEGEAR_TEST_POLICIES`) gains optional per-profile tables, for example:

```toml
[repos."owner/repo"]
profile = "python-pytest"
test_dirs = ["tests"]
requirements = "owner-repo.requirements.txt"
[repos."owner/repo".node-test]
test_dirs = ["tests"]
[repos."owner/repo".browser-playwright]
kind = "static"
root = "static"
port = 8765
ready_path = "/index.html"
```

### Browser policies and execution

The GitHub repository allowlist and the execution policy are checked independently. An operator can add
`[repos."owner/*"]` using the browser-only template in `deploy/policies/policy.toml`. A wildcard applies
only when there is no exact entry. An exact entry can explicitly set `inherit_browser = true` to take
missing browser profile settings from its owner policy. Its own profile settings take precedence.
Owner policies cannot grant custom application commands, custom spec launchers, dependency preparation,
general execution or publication authority. For a browser scenario, configure a static root or a named
application launch on the exact repository.

Use `workspace_read(file_kind="playwright")` on a pinned workspace to discover candidate specs,
configuration files and the policy launchers. It also reports whether each file is within the policy.
The inventory can include other frameworks' similarly named specs. Select an applicable file through
`test_run(profile="playwright-spec")` on an exact PR head or prospective merge, or through `workspace_run`
on an exact workspace version. Use `path::literal title` or the separate `test_title` argument to
select a test. Omit selectors if the policy sets `default_spec` or lists exactly one approved spec.
`validation_campaign` accepts up to eight Playwright selections for the same profile and stops at
the first unsuccessful run.

A repository with one conventional root Playwright configuration can use the runner's installed
Playwright CLI. Set `config` explicitly when the configuration is elsewhere or when multiple root
configs exist. An exact policy can use `[repos."owner/repo".playwright-spec.suites."tests/e2e/feature"]`
with its own `config`, optional `launcher` and optional `needs_env`. The most specific suite directory
controls the invocation for that spec. A custom Python launcher runs inside the isolated container and
must forward the supplied Playwright CLI options, including the config and reporter. A suite that
requires Python dependencies must explicitly enable approved requirements. Browser tests always run
without external network access.

Use `browser_run(workspace_id, expected_version, steps)` for scripted Chromium interactions, or
`validation_campaign(browser_scenario=[...], profiles=[])` for the same contract against a pinned PR.

### Staging deployment checks

1. Build the runner image from `deploy/runner/image/Containerfile` on or for the runner VM, load it, and set
   `REMOTEGEAR_RUNNER_IMAGE` (root-owned `runner.env`) to its digest. Run `remotegear-runner check` on the VM; it must report
   cpu, memory and pids cgroup limits delegated.
2. Update the runner wheel on the VM so it understands the probe frame and the new profiles (an older runner keeps
   serving pytest and is reported `probe_unsupported`).
3. Build from the exact commit fetched from `Anvilary/RemoteGear` and pass `--build-arg REMOTEGEAR_BUILD_REVISION=<commit>`.
   The Dockerfile records the source URL and revision. Mount a persistent volume for `REMOTEGEAR_WORKSPACE_DIR` and
   `REMOTEGEAR_ARTIFACT_DIR`. The Compose template uses the RemoteGear service and volume names for new installs.
   When upgrading, keep the installed Compose file's service, network and volume names and the existing public URL.
4. Add the browser and node tables to the production policy for repositories that should use them; add `publish` only
   where authoritative writes from workspaces are intended.
5. After starting, call `remotegear_capabilities(probe_runner=true)` and confirm the revision, runner `ok` state and profile
   `installed` flags before relying on any new tool.
