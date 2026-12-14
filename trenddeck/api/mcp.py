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
from trenddeck.setups.risk import equity_stop_check


def env_list(name: str) -> list[str]:
    return [value.strip() for value in os.environ.get(name, "").split(",") if value.strip()]


def get_mcp_token() -> str:
    """Read private configuration loaded from .env or the process environment."""
    return os.environ.get("TRENDDECK_MCP_TOKEN", "").strip()


def create_mcp_server() -> FastMCP:
    server = FastMCP(
        "TrendDeck",
        instructions=(
            "US-stock daily changes, market style/choppiness thermometer, and causal setup reports powered by a "
            "local Massive full-US-market SQLite store (with Tiingo fallback and live quotes). "
            "Start with get_daily_changes for SPY/QQQ/IWM regimes, expiring distribution days, stalling days, "
            "FTD rally attempts, 3-layer marketBreadth + breakoutTraction (choppiness thermometer), sectorLeadership, "
            "and marketEnvironment (trend, style, buyEnvironment, sellPosture, suggestedTactics); follow next_offset "
            "to read the entire watchlist. "
            "When asked to discover new leaders outside the watchlist, call get_setup_rankings(universe='market') "
            "or universe='sp500'/'ndx100' with setup_type='base' (VCP/base breakouts — pair with your external "
            "market-cap lookup for small/mid-cap breakouts), 'trend_pullback' (Stage 2 MA10/20/50 turn-up pullbacks — "
            "pair with your external market-cap lookup for large-cap pullbacks), 'pullback' (deep >=15% repair bases — "
            "classic large-cap correction recovery), or 'ipo' (20-252d IPO primary bases); use actionable_only=true "
            "for confirmed primary signals. Ready and stabilizing are watch-only. "
            "Then call get_setup_report(symbol, include_chart=true) for geometry, tactical_pivot (handle/3-C cheat), "
            "base_stage, risk_in_atr, rs_rating (1-99), exit_risk (post-breakout violations, tennis ball vs egg, "
            "key reversal, churning, early-stage exception), dual-lens guidance (breakout_buyable vs pullback_buyable "
            "+ trend + sell_verdict), and PNG chart — works for any US ticker in the Massive store with zero Tiingo calls. "
            "Use get_symbol_report for detailed multi-window indicators, notes, holdings and "
            "paginated OHLCV (read-only by default; only set refresh=true when fresh Tiingo "
            "data is explicitly needed). "
            "Use get_realtime_quote only for immediate intraday price & projected EOD volume questions (Tiingo). "
            "Use add_watchlist_symbol/remove_watchlist_symbol to manage the user's interest "
            "watchlist; use get_watchlist to inspect groups and manual holdings. "
            "Setup scores are heuristic, not win probabilities; inspect status, marketEnvironment, "
            "guidance, exit_risk, and coverage. Always state as_of_session. No brokerage access, "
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
        entry_price: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None,
    ) -> Annotated[CallToolResult, dict[str, Any]]:
        """Return entry-quality score, actionable levels, tactical_pivot (handle/cheat),
        base_stage, risk_in_atr, Weinstein stage_context, stateless exit_risk (post-breakout
        violations, tennis ball action, key reversal, churning, early-stage exception),
        structured Chinese guidance (trend/buy/sell verdicts), reasons and Markdown conditions.
        setup_type accepts: 'base' (default VCP/base), 'trend_pullback' (Stage 2 MA10/20/50
        orderly pullback & turn-up), 'pullback' (deep >=15% correction repair base), or 'ipo'
        (20-252 bar IPO primary base). Non-'base' modes return score=null with stage/actionable
        evidence. include_details adds full diagnostics under details. include_chart adds a
        native PNG image with OHLCV, MAs, 50-day volume MA, relative strength vs SPY, and base
        markers. Local store only; as_of is an inclusive YYYY-MM-DD cutoff.
        price_volume gives advisory evidence on range contraction, turn volume and
        breakout progress. These observations do not override the setup status.
        stop_check compares CS/ADRC structure and remaining ATR room with an 8% stop. Supply split-adjusted
        entry_price for a close-only position check. Otherwise the close is a hypothetical
        reference. ETFs are excluded. No intraday execution or position is inferred.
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
        report["stop_check"] = equity_stop_check(report, entry_price)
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
        CS/ADRC/non-leveraged ETFs from local Massive SQLite), universe='sp500', or
        universe='ndx100' on a common cached SPY session.
        setup_type accepts 'base' (default, scored VCP/base breakouts), 'trend_pullback'
        (Stage 2 MA10/20/50 orderly pullbacks ranked by turn-up status then RS), 'pullback'
        (deep >=15% correction repair bases), or 'ipo' (20-252 session IPO primary bases).
        Explicit symbols override universe membership.
        Returns top-level market_regime, compact per-item fields (including entry_signal,
        early_entry_actionable, base_stage for 'base'), Chinese reasons and shared Markdown
        conditions. No network, refresh or writes. Follow next_offset.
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
        """Current watchlist's daily changes, SPY/QQQ/IWM index regimes, expiring 25-day
        distribution days, stalling days, FTD rally attempts, 3-layer marketBreadth +
        full-market breakoutTraction (choppiness thermometer), sectorLeadership ETFs vs SPY,
        unified marketEnvironment (trend, style, buyEnvironment, sellPosture, suggestedTactics),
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
