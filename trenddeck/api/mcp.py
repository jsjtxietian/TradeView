"""Streamable HTTP MCP transport, sharing services with the FastAPI dashboard."""

from __future__ import annotations

import hmac
import json
import os
from functools import partial
from typing import Annotated, Any

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from trenddeck import queries
from trenddeck.setups import queries as setup_queries
from trenddeck.setups.model import MODEL_VERSION


def env_list(name: str) -> list[str]:
    return [value.strip() for value in os.environ.get(name, "").split(",") if value.strip()]


def get_mcp_token() -> str:
    """Read private configuration loaded from .env or the process environment."""
    return os.environ.get("TRENDDECK_MCP_TOKEN", "").strip()


def create_mcp_server() -> FastMCP:
    server = FastMCP(
        "TrendDeck",
        instructions=(
            "US-stock daily changes, market breadth, and causal setup reports powered by a "
            "local Massive full-US-market SQLite store (with Tiingo fallback and live quotes). "
            "Start with get_daily_changes for SPY/QQQ/IWM regimes & 25d distribution days, "
            "3-layer marketBreadth (allMarket, sp500, ndx100), sectorLeadership ETFs, and "
            "watchlist changes; follow next_offset to read the entire watchlist. "
            "When asked to discover new leaders outside the watchlist, call "
            "get_setup_rankings(universe='market') or universe='sp500'/'ndx100' (cached per "
            "session for fast follow-ups; use actionable_only=true for ready/confirmed setups), "
            "then call get_setup_report(symbol, include_chart=true) for geometry, rs_rating "
            "(1-99 US-market percentile), exit_risk, and PNG chart — works for any US ticker "
            "in the Massive store with zero Tiingo calls. "
            "Use get_symbol_report for detailed multi-window indicators, notes, holdings and "
            "paginated OHLCV (read-only by default; only set refresh=true when fresh Tiingo "
            "data is explicitly needed). "
            "Use get_realtime_quote only for immediate intraday price questions (Tiingo). "
            "Use add_watchlist_symbol/remove_watchlist_symbol to manage the user's interest "
            "watchlist; use get_watchlist to inspect groups and manual holdings. "
            "Setup scores are heuristic, not win probabilities; inspect status, market_regime, "
            "marketBreadth, and coverage. Always state as_of_session. No brokerage access, "
            "news, earnings calendar or fundamentals — search externally for earnings dates "
            "and catalysts before recommending entries. Returns are fractions; 0.05 means 5%."
        ),
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        max_request_body_size=65536,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", *env_list("TRENDDECK_MCP_ALLOWED_HOSTS")],
            allowed_origins=[
                "http://127.0.0.1:*",
                "http://localhost:*",
                *env_list("TRENDDECK_MCP_ALLOWED_ORIGINS"),
            ],
        ),
    )
    _register_read_tools(server)
    _register_state_tools(server)
    return server


def _register_read_tools(server: FastMCP) -> None:
    """Tools that never modify files; a read may still call an external provider."""
    read_only = ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
    )
    live_read = ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=False, openWorldHint=True
    )

    @server.tool(annotations=read_only)
    async def get_setup_report(
        symbol: str,
        as_of: str | None = None,
        model_version: str = MODEL_VERSION,
        include_details: bool = False,
        setup_type: str = "base",
        include_chart: bool = False,
    ) -> Annotated[CallToolResult, dict[str, Any]]:
        """Return entry-quality score, actionable levels, Weinstein stage_context,
        stateless exit_risk facts, Chinese reasons and Markdown scoring conditions.
        Schema 2 is compact by default and includes name, asset_type, actionable, close,
        pivot, distance_to_pivot, invalidation_level, risk_to_structure, pattern,
        trend_phase, leadership, rs_rating, rs_new_high_before_price, market_regime,
        stage_context and exit_risk for base setups.
        include_details adds full diagnostics under details. Local store only (Massive
        SQLite first, Tiingo CSV fallback); as_of is an inclusive YYYY-MM-DD cutoff.
        The score evaluates entry conditions, not profit or an exit policy.
        setup_type='pullback' observes the first repair base after a deep correction:
        returns stages/evidence with score=null, separately from the default base score.
        include_chart adds a native PNG image with OHLCV, moving averages, 50-day
        volume MA, relative strength vs SPY (when available) and the same report's
        base/confirmation/breakout markers. Default false; no chart files or URLs.
        chart metadata stays in structuredContent; image bytes do not.
        """
        report = await anyio.to_thread.run_sync(
            partial(
                setup_queries.get_setup_report,
                symbol,
                as_of,
                model_version,
                include_details,
                setup_type,
                include_chart,
            )
        )
        image = None
        if include_chart:
            image = ImageContent(type="image", mimeType="image/png", data=report["chart"].pop("data"))
        content = [TextContent(type="text", text=json.dumps(report, ensure_ascii=False))]
        if image is not None:
            content.append(image)
        return CallToolResult(content=content, structuredContent=report)

    @server.tool(annotations=read_only)
    async def get_setup_rankings(
        as_of: str | None = None,
        symbols: Annotated[list[str], Field(max_length=200)] | None = None,
        universe: str = "watchlist",
        actionable_only: bool = False,
        limit: Annotated[int, Field(ge=1, le=100)] = 30,
        offset: Annotated[int, Field(ge=0, le=10000)] = 0,
        model_version: str = MODEL_VERSION,
        include_details: bool = False,
        setup_type: str = "base",
    ) -> dict[str, Any]:
        """Rank current watchlist, universe='cache', universe='market' (top 300 liquid
        CS/ADRC/non-leveraged ETFs from local Massive SQLite: RS >= 70 ranked by RS for
        base, or top 300 by 20-day dollar volume for pullback; excludes buyout
        flatliners), universe='sp500', or universe='ndx100' on a common cached SPY
        session. Market/index scans compute 1-99 cross-sectional RS ratings across the
        liquid US universe and are cached per session for fast pagination/filtering.
        Explicit symbols override universe membership. Missing/stale/short histories are
        reported in coverage. Historical membership is current, not point-in-time.
        Schema 2 returns top-level market_regime, symbol/name/asset_type/rank/score/
        status/actionable/pattern/rs_rating/rs_new_high_before_price/close/pivot/
        invalidation_level/risk_to_structure/Chinese reasons plus shared Markdown
        scoring conditions. include_details adds full per-item diagnostics under details.
        actionable_only selects ready/confirmed breakouts with qualified prior-advance
        leadership and structural risk.
        No network, model inference, refresh or writes. Follow next_offset for more rows.
        setup_type='pullback' orders by observation stage then symbol, not a quality
        score. score is null; inspect actionable, rs_rating, pullback and reasons.
        """
        return await anyio.to_thread.run_sync(
            partial(
                setup_queries.get_setup_rankings,
                as_of,
                symbols,
                universe,
                actionable_only,
                limit,
                offset,
                model_version,
                include_details,
                setup_type,
            )
        )

    @server.tool(annotations=read_only)
    async def get_watchlist() -> dict[str, Any]:
        """Current saved watchlist and groups (IDs, names and symbols), plus each
        watchlist stock's manual holding flag, cost basis and shares. Uses defaults
        only when no watchlist file exists; a saved empty list remains empty.
        Does not require SPY or stock price caches and never fetches or writes data.
        Use the returned group IDs for add_watchlist_symbol(group_id=...).
        """
        return await anyio.to_thread.run_sync(queries.get_watchlist)

    @server.tool(annotations=read_only)
    async def get_daily_changes(
        session_date: str | None = None,
        symbols: Annotated[list[str], Field(max_length=200)] | None = None,
        include_unchanged: bool = True,
        limit: Annotated[int, Field(ge=1, le=100)] = 30,
        offset: Annotated[int, Field(ge=0, le=10000)] = 0,
    ) -> dict[str, Any]:
        """Current watchlist's daily changes, SPY/QQQ/IWM index regimes & 25-day
        distribution day counts, 3-layer marketBreadth (allMarket, sp500, ndx100),
        watchlist breadth, locally cached sector/theme ETF leadership vs SPY,
        1-99 US-market rsRating, and latest saved alerts per stock.
        Defaults to the latest cached SPY session and includes unchanged stocks.
        symbols filters the current watchlist; omitted, null or [] means the full watchlist.
        Holdings outside the watchlist are excluded.
        session_date is an optional cached SPY date (YYYY-MM-DD).
        Holdings sort first. Follow next_offset; coverage lists missing/stale stocks
        with their alerts. latestAlerts includes all messages at the latest saved
        timestamp, which may differ from session_date. Never refreshes or writes data.
        """
        return await anyio.to_thread.run_sync(
            partial(queries.get_daily_changes, session_date, symbols, include_unchanged, limit, offset)
        )

    @server.tool(annotations=live_read)
    async def get_realtime_quote(symbol: str) -> dict[str, Any]:
        """Current US-equity reference quote. Prefers Tiingo's beta consolidated feed
        across exchanges, ATS and OTC sources, then falls back to IEX when unavailable.
        Returns price, previous-close change, intraday OHLC, provider-session volume,
        timestamps and quote age. Consolidated lq* bid/ask fields are derived liquidity
        estimates, not actual NBBO. This always calls the provider, tries configured API
        keys in order, and never writes caches or portfolio data. Use for immediate price
        questions, not daily reports or historical conclusions.
        """
        return await anyio.to_thread.run_sync(partial(queries.get_realtime_quote, symbol))


def _register_state_tools(server: FastMCP) -> None:
    """Explicit mutations and the report's backwards-compatible opt-in refresh."""
    refreshable = ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
    )
    watchlist_add = ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
    )
    watchlist_remove = ToolAnnotations(
        readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False
    )

    @server.tool(annotations=refreshable)
    async def get_symbol_report(
        symbol: str,
        refresh: bool = False,
        as_of: str | None = None,
        history_limit: Annotated[int, Field(ge=1, le=500)] = 60,
        before: str | None = None,
    ) -> dict[str, Any]:
        """Detailed technical report for any stock: shared web analysis, trend checks,
        Weinstein stageContext, stateless exitRisk, multi-window buy/sell observations,
        1-99 US-market rsRating and RS versus cached SPY, notes, holdings, latest saved
        alerts, and OHLCV with MA20/50/150/200. No LLM report generation.
        By default refresh=false reads local storage only (Massive US-equity SQLite
        first, Tiingo CSV fallback). refresh=true fetches on-demand daily history from
        Tiingo into local CSV cache, bypasses cooldown, and reports upstream failures
        as errors; it does not change watchlists, notes or alerts. SPY is not separately
        refreshed; check benchmark_session for stale context.
        as_of is an inclusive YYYY-MM-DD analysis cutoff. history_limit is 1-500
        (default 60). Pass history.next_before as before to get older history pages,
        keeping as_of fixed and refresh=false; before affects history, not analysis.
        Dates describe available daily bars, not live quotes. Notes/holdings/alerts
        always reflect current saved entries, even when as_of is set.
        """
        return await anyio.to_thread.run_sync(
            partial(queries.get_symbol_report, symbol, refresh, as_of, history_limit, before)
        )

    @server.tool(annotations=watchlist_add)
    async def add_watchlist_symbol(symbol: str, group_id: str | None = None) -> dict[str, Any]:
        """Persist a stock in the shared web watchlist, appending if absent.
        Optional group_id must identify an existing group from get_watchlist; unknown
        IDs fail without changing the watchlist. Assigns the stock exclusively to that
        group, including stocks already in the watchlist. Omit/null keeps existing
        membership's groups; newly added stocks are ungrouped. Repeated identical
        operations succeed with changed=false. Never fetches data or changes notes/holdings.
        Returns the updated watchlist and groups; use get_symbol_report(refresh=true)
        to fetch daily data.
        """
        return await anyio.to_thread.run_sync(partial(queries.add_watchlist_symbol, symbol, group_id))

    @server.tool(annotations=watchlist_remove)
    async def remove_watchlist_symbol(symbol: str) -> dict[str, Any]:
        """Persist removal of a stock from the watchlist and every group.
        Missing membership succeeds with changed=false. Prunes alert comparison
        snapshots to the remaining watchlist, but preserves historical alerts, notes,
        holding flags, trade records and price caches. Does not fetch market data.
        Returns the updated watchlist and groups; the watchlist may become empty.
        """
        return await anyio.to_thread.run_sync(partial(queries.remove_watchlist_symbol, symbol))


class MCPAccessGuard:
    """Static bearer authentication for explicitly configured private MCP clients.

    No token means MCP is disabled; there is no built-in credential fallback.
    Host/Origin validation is additionally enforced by the MCP SDK.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/mcp":
            token = get_mcp_token()
            if not token:
                await JSONResponse(
                    {"error": "MCP is disabled. Configure TRENDDECK_MCP_TOKEN in the server's local/.env."},
                    status_code=503,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
                return
            scheme, _, supplied = Headers(scope=scope).get("authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.encode(), token.encode()):
                await JSONResponse(
                    {"error": "Invalid or missing MCP bearer token."},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Bearer realm="TrendDeck MCP"', "Cache-Control": "no-store"},
                )(scope, receive, send)
                return

            async def no_store(message: Any) -> None:
                if message["type"] == "http.response.start":
                    message["headers"] = [*message.get("headers", []), (b"cache-control", b"no-store")]
                await send(message)

            await self.app(scope, receive, no_store)
            return
        await self.app(scope, receive, send)


if __name__ == "__main__":
    # Print ready-to-copy client configuration; this command does not start a server.
    import json

    if not get_mcp_token():
        raise SystemExit("MCP token is not configured. Run: python scripts/configure-mcp.py")
    print('mcp_servers:\n  trenddeck:\n    url: "http://127.0.0.1:8000/mcp"\n    headers:')
    print("      Authorization: " + json.dumps("Bearer " + get_mcp_token()))
