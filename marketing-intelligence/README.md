# SafeNestT Marketing Intelligence

The Marketing control center reads data from connected accounts in your workspace. Open **Overview** for KPI cards and trends, **Posts** for sortable recent TikTok posts, or **Connected accounts** to authorize providers and check the last successful dashboard or MCP read. Platform and date-range filters carry across Overview, Posts, and Google Analytics. Connected accounts uses the same platform filter. Snapshots and lifetime engagement are labeled with their basis.

See [AUDIT.md](../AUDIT.md) for coverage and [TikTok approvals](docs/TIKTOK-TODO.md) for the app review checklist. Ads and publishing require separate permissions and implementation.

## Local verification

From the repository root:

```sh
cd marketing-intelligence
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r auth_service/requirements.lock
python -m pip install pytest fastmcp==4.2.6 mcp==2.3.0 \
  'marketing-data-hub @ git+https://github.com/Bhargava-R-dev/marketing-data-hub.git@d894835cb64b8a7667ae3f7fb7a205f0f4352b62'
PYTHONPATH=. python scripts/offline_pytest.py -q tests
python -m compileall -q auth_service gateway marketing tests
python -m pip install playwright
python -m playwright install chromium
PYTHONPATH=. python -m pytest -q tests/browser_dashboard.py
```

For an isolated HTTPS deployment, set values using [.env.example](.env.example) and a private environment file. Configure the scoped PostgreSQL role and [rollout schema](database/migrations/013_production_rollout.sql) on a disposable or already provisioned staging database. Use a service-owned directory with mode 0700 for `MI_SOURCE_STORE` and a persistent private 32-byte URL-safe Base64 encryption key. Keep OAuth client files out of source control. Start the app behind a local HTTPS reverse proxy with:

```sh
python -m uvicorn auth_service.app:app --host 127.0.0.1 --port 8080 --no-access-log
```

Configure the proxy to omit OAuth callback query strings from access logs. TikTok Login Kit redirects to `/oauth/tiktok/callback` on the configured host. Use the sandbox client and a sandbox test user for the first real connection.

## OpenSEO connection (read-only)

MIA can connect an OpenSEO API key per workspace from **Connected accounts → OpenSEO**. The key is verified against `GET /api/me`, encrypted in the existing private source store with the workspace-bound token encryption key, and never returned to the browser. Only workspace owners and administrators can connect or disconnect it. The default API base is `https://api.openseo.gg/api`; self-hosted installs may set `MI_OPENSEO_API_BASE_URL` to their own HTTPS `/api` endpoint (plain HTTP is allowed only for localhost development).

The first integration exposes project listing, saved-keyword reads, and Search Console performance reads. Keyword research is **estimate-only**: MIA forces `dryRun=1` and does not expose a paid execution route. A separate explicit approval and spend-ceiling workflow is required before paid research can be run. The API key is stored per workspace, and every project ID is checked against the connected OpenSEO account before data is returned.

## MCP authentication and tools

The production endpoint after deployment is [https://marketing.safenestt.com/mcp](https://marketing.safenestt.com/mcp). Use the staging HTTPS origin to verify before publishing. The endpoint uses Streamable HTTP, OAuth 2.1 discovery, dynamic client registration, PKCE S256, and the `marketing:read` scope. Sign in to SafeNestT Marketing, select a workspace you manage, and click **Authorize read access**. Each grant is bound to a user, workspace, client, and resource URL. The server records tool outcomes and limits each workspace to 500 tool calls per UTC day and each client in a workspace to 200.

| Tool | Example prompt |
| --- | --- |
| `list_connected_accounts` | “Which TikTok accounts can this workspace access, and when did they last sync?” |
| `get_account_overview` | “Summarize the connected SafeNestT TikTok account and identify the measurement basis.” |
| `get_metrics` | “Show my connected Google Analytics sessions and views for the last 28 completed days.” |
| `get_top_posts` | “Rank my TikTok posts published in the last seven completed UTC days by lifetime views.” |
| `list_openseo_projects` | “List the SEO projects connected to this MIA workspace.” |
| `get_openseo_search_performance` | “Show Search Console performance for this OpenSEO project.” |
| `get_openseo_saved_keywords` | “Show the saved SEO keywords for this OpenSEO project.” |

Call the accounts tool first to discover platform IDs and account IDs. Only TikTok currently provides individual post data. The connector has no publishing or scheduling tools.

### Claude and ChatGPT

- **Claude:** Open **Settings → Connectors → Add custom connector**, enter the remote HTTPS MCP URL, connect, and approve the workspace grant. Organization-managed access may require an admin. [Claude remote connector documentation](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)
- **Claude Code:** From `marketing-intelligence`, run `claude --plugin-dir ./plugins/claude-code`. Use `/mcp` to authenticate the bundled HTTP server. For staging, run `claude mcp add --transport http safenestt-marketing-stage https://marketing-stage.safenestt.com/mcp`. [Claude Code MCP documentation](https://code.claude.com/docs/en/mcp)
- **ChatGPT:** Package the manifests with `(cd plugins/chatgpt && zip -q ../../safenestt-marketing-plugin.zip plugin.json mcp.json)`. Use the developer portal to add or update the plugin, complete the OAuth connection and test privately. A public listing requires submission and review. [OpenAI plugin packaging](https://developers.openai.com/plugins/build/plugins) · [Submission](https://developers.openai.com/plugins/deploy/submission)

### MCP Inspector

With dependencies installed, run the following from `marketing-intelligence`. This uses an ephemeral local bearer and fixture provider data to test the real MCP tool registration and transport without contacting a provider.

```sh
(
  export MI_INSPECTOR_FIXTURE_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
  export MI_APP_ORIGIN=http://127.0.0.1:8778
  export MI_MCP_RESOURCE="$MI_APP_ORIGIN/mcp"
  PYTHONPATH=. python -m tests.fixtures.inspector_server &
  inspector_server_pid=$!
  trap 'kill "$inspector_server_pid" 2>/dev/null || true' EXIT
  for attempt in $(seq 1 40); do
    curl -s -o /dev/null http://127.0.0.1:8778/mcp && break
    sleep 0.25
  done
  npx --yes @modelcontextprotocol/inspector@2.17.0 --cli "$MI_MCP_RESOURCE" --transport http \
    --method tools/list --header "Authorization: Bearer $MI_INSPECTOR_FIXTURE_TOKEN"
  npx --yes @modelcontextprotocol/inspector@2.17.0 --cli "$MI_MCP_RESOURCE" --transport http \
    --method tools/call --tool-name list_connected_accounts \
    --header "Authorization: Bearer $MI_INSPECTOR_FIXTURE_TOKEN"
)
```

After a staging deployment, use Inspector's web client over Streamable HTTP and complete OAuth with a staging account. Verify that missing or revoked grants return HTTP 401, then list accounts, request metrics, and confirm the tool audit. Repeat in Claude and ChatGPT using the actual staging endpoint before submission.
