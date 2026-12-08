"""Database-backed read-only MCP runtime with audience binding and full audit."""
from datetime import datetime, time, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import HTTPException
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field
from fastmcp.server.auth import AuthProvider, AccessToken
from fastmcp.server.dependencies import get_access_token
from mcp.types import ToolAnnotations

from auth_service.google_sources import Platform
from gateway.grants import resolve
from gateway.oauth_server import resource_url, issuer_url
from marketing.mcp_activity import append, history
from marketing.storage import list_drafts
from anyio import to_thread


Account = Annotated[str, Field(min_length=1, max_length=2048)]
DateRange = Annotated[int, Field(ge=1, le=90, description='Number of completed days ending yesterday')]
ResultLimit = Annotated[int, Field(ge=1, le=20)]
ProjectID = Annotated[str, Field(min_length=36, max_length=36)]
KeywordLimit = Annotated[int, Field(ge=1, le=100)]


def build(db, live_tools):
    def lookup(token):
        with db() as conn:
            return resolve(conn, token)

    class Auth(AuthProvider):
        async def verify_token(self, token):
            r = await to_thread.run_sync(lookup, token)
            if not r:
                return None
            user, workspace, client, expiry, audience, scopes = r
            if audience != resource_url() or 'marketing:read' not in scopes:
                return None
            return AccessToken(token=token, client_id=client, subject=user,
                               scopes=list(scopes), expires_at=expiry,
                               resource=resource_url(),
                               claims={'workspace': workspace, 'audience': audience, 'iss': resource_url().rsplit('/mcp', 1)[0]})

    s = FastMCP('SafeNestT Marketing Intelligence',
                auth=Auth(base_url=issuer_url(), resource_base_url=resource_url(),
                          required_scopes=['marketing:read']),
                mask_error_details=True, strict_input_validation=True)

    def execute(name, fn):
        token = get_access_token()
        if not token:
            raise PermissionError('Authentication required')
        with db() as c:
            r = resolve(c, token.token)
            if not r:
                raise PermissionError('Grant unavailable')
            user, workspace, client, _expiry, audience, scopes = r
            outcome = 'denied'
            if audience != resource_url() or 'marketing:read' not in scopes:
                failure = ToolError('Token audience or scope rejected')
            else:
                c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))', (workspace,))
                daily, client_calls = c.execute(
                    """SELECT count(*),count(*) FILTER(WHERE client_id=%s)
                       FROM mcp_activity WHERE workspace_id=%s
                       AND created_at>=date_trunc('day',now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'""",
                    (client, workspace),
                ).fetchone()
                if daily >= 500 or client_calls >= 200:
                    failure = ToolError('Daily limit reached')
                else:
                    try:
                        with c.transaction():
                            result = fn(c, user, workspace)
                    except HTTPException as exc:
                        outcome = 'denied' if exc.status_code in (401,403,404) else 'failed'
                        failure = ToolError(str(exc.detail))
                    except Exception:
                        outcome = 'failed'
                        failure = ToolError('Could not read marketing data')
                    else:
                        outcome = 'success'
                        failure = None
            append(c, user, workspace, client, name, outcome)
        if failure is not None:
            raise failure from None
        return result

    def accounts(user, workspace):
        return live_tools['accounts'](UUID(workspace), {'id': user})

    def read_metrics(user, workspace, platform, account_id, date_range):
        return live_tools['metrics'](UUID(workspace), platform, account_id, date_range, {'id': user})

    @s.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_campaigns():
        return execute('get_campaigns', lambda c, u, w: {
            'drafts': [x for x in list_drafts(c, u, w) if x['kind'] == 'campaign'],
        })

    @s.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_activity():
        return execute('get_activity', lambda c, u, w: {'activity': history(c, u, w)})

    @s.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def list_connections():
        """List saved marketing accounts in the authorized workspace."""
        return execute('list_connections', lambda c, u, w: {'connections': accounts(u, w)})

    @s.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def list_connected_accounts(platform: Platform | None = None) -> dict:
        """List connected accounts, provider IDs and last dashboard or MCP sync times."""
        return execute('list_connected_accounts', lambda c, u, w: {
            'accounts': [row for row in accounts(u, w) if platform is None or row['platform'] == platform],
        })

    @s.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_account_overview(platform: Platform, account_id: Account) -> dict:
        """Read a connected account's latest overview with its metric basis and sync time."""
        return execute('get_account_overview', lambda c, u, w: read_metrics(u, w, platform, account_id, 28))

    @s.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_metrics(platform: Platform, account_id: Account, date_range: DateRange = 28) -> dict:
        """Read live metrics for a saved account. Snapshot and lifetime metrics explicitly state their basis."""
        return execute('get_metrics', lambda c, u, w: read_metrics(u, w, platform, account_id, date_range))

    @s.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def list_openseo_projects() -> dict:
        """List SEO projects available to the OpenSEO connection in this workspace."""
        return execute('list_openseo_projects', lambda c, u, w: live_tools['openseo_projects'](w, u))

    @s.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_openseo_search_performance(project_id: ProjectID,
                                       date_range: Literal['last_7_days', 'last_28_days', 'last_3_months'] = 'last_28_days') -> dict:
        """Read Search Console performance for a project already owned by the workspace's OpenSEO account."""
        return execute('get_openseo_search_performance', lambda c, u, w: live_tools['openseo_search_performance'](w, u, project_id, date_range))

    @s.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_openseo_saved_keywords(project_id: ProjectID, limit: KeywordLimit = 50) -> dict:
        """Read saved SEO keywords for a project; this does not run or purchase keyword research."""
        return execute('get_openseo_saved_keywords', lambda c, u, w: live_tools['openseo_saved_keywords'](w, u, project_id, limit))

    @s.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def get_top_posts(platform: Literal['tiktok'], account_id: Account, date_range: DateRange = 28,
                      sort_by: Literal['view_count', 'like_count', 'comment_count', 'share_count'] = 'view_count',
                      limit: ResultLimit = 10) -> dict:
        """Rank recent TikTok public videos by lifetime engagement. Only TikTok currently provides posts."""
        def top(c, user, workspace):
            data = read_metrics(user, workspace, platform, account_id, date_range)
            today = datetime.combine(datetime.now(timezone.utc).date(), time.min, tzinfo=timezone.utc)
            start = (today - timedelta(days=date_range)).timestamp()
            rows = [row for row in data['videos'] if sort_by in row and start <= row.get('create_time', 0) < today.timestamp()]
            return {
                'posts': sorted(rows, key=lambda row: row[sort_by], reverse=True)[:limit],
                'basis': 'Lifetime engagement for videos from the latest public page, filtered by UTC publication date',
                'provider_has_more': data['has_more'],
            }

        return execute('get_top_posts', top)

    return s
