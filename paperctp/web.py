"""Read-only embedded WebUI and JSON API powered by aiohttp."""

from __future__ import annotations

from decimal import Decimal
import logging
from pathlib import Path

from aiohttp import web

from .exchange import LIVE, ZERO
from .market import SPLIT_EXCHANGES, Position

STATIC_DIR = Path(__file__).resolve().parent / "static"
logger = logging.getLogger("paperctp.web")

OFFSET_NAMES = {
    "0": "open",
    "1": "close",
    "3": "close_today",
    "4": "close_yesterday",
}

ORDER_STATUS_LABELS = {
    "0": "全成",
    "1": "部成挂单",
    "2": "部成撤单",
    "3": "挂单中",
    "4": "未成已撤",
    "5": "已撤单",
    "a": "已提交",
    "b": "条件未触发",
    "c": "已触发",
}

PRICE_TYPE_NAMES = {
    "1": "any_price",
    "2": "limit",
    "4": "last_price",
}

TIF_NAMES = {
    "1": "IOC",
    "3": "GFD",
}

CONDITION_SYMBOLS = {
    "1": "",
    "5": ">",
    "6": ">=",
    "7": "<",
    "8": "<=",
}

HISTORY_EVENT_LABELS = {
    "init": "开户基线",
    "trade": "成交",
    "tick": "行情盯市",
    "day_roll": "日切结算",
    "deposit": "入金",
    "withdraw": "出金",
    "reset": "资金重置",
}


def _fmt_money(value: Decimal) -> str:
    return format(value, ".2f")


def _fmt_price(value: Decimal | None) -> str | None:
    if value is None:
        return None
    text = format(value.normalize(), "f")
    return "0" if text == "-0" else text


def _fmt_avg(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value, ".2f")


def _position_metrics(exchange, symbol: str, side: str, pos: Position):
    if not pos.volume or pos.basis is None:
        return ZERO, ZERO, ZERO, ZERO
    instrument = exchange.instruments[symbol]
    units = pos.volume * instrument.multiplier
    pos_cost = pos.basis * units
    open_basis = pos.open_basis if pos.open_basis is not None else pos.basis
    open_cost = open_basis * units
    use_margin = pos_cost * instrument.margin_rate
    mark = exchange.marks.get(symbol, pos.basis)
    profit = (mark - pos.basis) * units * (1 if side == "2" else -1)
    return pos_cost, open_cost, use_margin, profit


def _serialize_positions(exchange, account) -> list[dict]:
    rows = []
    positions = account.positions
    pairs = sorted({(symbol, side) for symbol, side, _ in positions})
    for symbol, side in pairs:
        instrument = exchange.instruments[symbol]
        venue = instrument.exchange
        today = positions.get((symbol, side, "1"), Position())
        yesterday = positions.get((symbol, side, "2"), Position())
        td_metrics = _position_metrics(exchange, symbol, side, today)
        yd_metrics = _position_metrics(exchange, symbol, side, yesterday)
        mark = exchange.marks.get(symbol)
        side_name = "long" if side == "2" else "short"

        if venue in SPLIT_EXCHANGES:
            buckets = (
                ("today", today.volume, 0, today.frozen, today.basis,
                 today.open_basis if today.open_basis is not None else today.basis, td_metrics),
                ("yesterday", 0, yesterday.volume, yesterday.frozen, yesterday.basis,
                 yesterday.open_basis if yesterday.open_basis is not None else yesterday.basis, yd_metrics),
            )
        else:
            total = today.volume + yesterday.volume
            merged = tuple(a + b for a, b in zip(td_metrics, yd_metrics))
            units = total * instrument.multiplier
            avg_basis = (merged[0] / units) if units else None
            avg_open = (merged[1] / units) if units else None
            buckets = (
                ("combined", today.volume, yesterday.volume, today.frozen + yesterday.frozen,
                 avg_basis, avg_open, merged),
            )

        for bucket_type, td_vol, yd_vol, frozen, basis, open_basis, metrics in buckets:
            volume = td_vol + yd_vol
            if not volume:
                continue
            pos_cost, open_cost, use_margin, profit = metrics
            effective_mark = mark if mark is not None else basis
            rows.append({
                "symbol": symbol,
                "exchange": venue,
                "side": side_name,
                "position_date": bucket_type,
                "volume": volume,
                "today": td_vol,
                "yesterday": yd_vol,
                "frozen": frozen,
                "closable": max(volume - frozen, 0),
                "multiplier": instrument.multiplier,
                "basis": _fmt_avg(basis),
                "open_basis": _fmt_avg(open_basis),
                "mark": _fmt_price(effective_mark),
                "position_cost": _fmt_money(pos_cost),
                "open_cost": _fmt_money(open_cost),
                "use_margin": _fmt_money(use_margin),
                "position_profit": _fmt_money(profit),
            })
    return rows


def _serialize_quote(symbol: str, inst, quote) -> dict:
    return {
        "symbol": symbol,
        "exchange": inst.exchange,
        "product": inst.product,
        "tick": _fmt_price(inst.tick),
        "multiplier": inst.multiplier,
        "bid": _fmt_price(quote.bid),
        "ask": _fmt_price(quote.ask),
        "last": _fmt_price(quote.last),
        "lower": _fmt_price(quote.lower),
        "upper": _fmt_price(quote.upper),
        "bid_volume": quote.bid_volume,
        "ask_volume": quote.ask_volume,
        "time": quote.time,
    }


def build_quotes(exchange, *, query: str | None = None, limit: int = 200) -> dict:
    """Build a filtered, bounded read-only quote list for the WebUI quotes tab."""
    needle = (query or "").strip().lower()
    total = len(exchange.quotes)
    matched = 0
    quotes = []
    for symbol, quote in sorted(exchange.quotes.items()):
        inst = exchange.instruments[symbol]
        if needle and (
            needle not in symbol.lower()
            and needle not in inst.exchange.lower()
            and needle not in inst.product.lower()
        ):
            continue
        matched += 1
        if len(quotes) < limit:
            quotes.append(_serialize_quote(symbol, inst, quote))
    return {
        "trading_day": exchange.day,
        "total": total,
        "matched": matched,
        "quotes": quotes,
    }


def build_snapshot(exchange, server_stats, *, include_quotes: bool = True) -> dict:
    """Build a complete, read-only JSON-serializable snapshot of simulator state."""
    uptime_sec, client_count = server_stats()
    active_orders = sum(len(bucket) for bucket in exchange.active_orders.values())
    total_orders = sum(len(account.orders) for account in exchange.accounts.values())
    total_trades = sum(len(account.trades) for account in exchange.accounts.values())

    quotes = None
    if include_quotes:
        quotes = [
            _serialize_quote(symbol, exchange.instruments[symbol], quote)
            for symbol, quote in sorted(exchange.quotes.items())
        ]

    accounts = []
    for (broker, user), account in sorted(exchange.accounts.items()):
        (balance, available, margin, frozen_margin, commission,
         close_profit, position_profit, frozen_commission, pre_balance) = account.funds(exchange)
        day_pnl = balance - pre_balance
        day_pnl_pct = (day_pnl / pre_balance * Decimal(100)) if pre_balance > 0 else ZERO
        total_margin = margin + frozen_margin
        if balance > 0:
            risk_ratio = total_margin / balance
        else:
            risk_ratio = Decimal(1) if total_margin > 0 else ZERO

        positions = _serialize_positions(exchange, account)
        acct_active = sum(1 for order in account.orders.values() if order.status in LIVE)
        accounts.append({
            "broker": broker,
            "user": user,
            "funds": {
                "balance": _fmt_money(balance),
                "available": _fmt_money(available),
                "margin": _fmt_money(margin),
                "frozen_margin": _fmt_money(frozen_margin),
                "commission": _fmt_money(commission),
                "close_profit": _fmt_money(close_profit),
                "position_profit": _fmt_money(position_profit),
                "frozen_commission": _fmt_money(frozen_commission),
                "pre_balance": _fmt_money(pre_balance),
                "day_pnl": _fmt_money(day_pnl),
                "day_pnl_pct": _fmt_money(day_pnl_pct),
                "risk_ratio": format(risk_ratio, ".4f"),
                "risk_ratio_pct": _fmt_money(risk_ratio * Decimal(100)),
            },
            "positions": positions,
            "counts": {
                "positions": len(positions),
                "position_lots": sum(p["volume"] for p in positions),
                "active_orders": acct_active,
                "orders": len(account.orders),
                "trades": len(account.trades),
                "settlements": len(account.settlements),
            },
        })

    payload = {
        "server": {
            "trading_day": exchange.day,
            "uptime_sec": uptime_sec,
            "clients": client_count,
            "accounts": len(exchange.accounts),
            "active_orders": active_orders,
            "orders": total_orders,
            "trades": total_trades,
            "quotes": len(exchange.quotes),
            "replay_cursor": exchange.cursor,
            "replay_total": len(exchange.replay),
            "revision": exchange.revision,
            "mark_on_roll": exchange.market.mark_on_roll,
        },
        "accounts": accounts,
    }
    if include_quotes:
        payload["quotes"] = quotes
    return payload


def _serialize_history_rows(rows) -> list[dict]:
    return [
        {
            "ts": ts,
            "trading_day": day,
            "event": event,
            "event_label": HISTORY_EVENT_LABELS.get(event, event),
            "balance": balance,
            "available": available,
            "margin": margin,
            "close_profit": close_profit,
            "position_profit": position_profit,
            "commission": commission,
        }
        for ts, day, event, balance, available, margin, close_profit, position_profit, commission in rows
    ]


def build_history(exchange, broker: str, user: str, *, limit: int = 500, day: str | None = None) -> dict | None:
    """Build read-only historical equity series for one registered account."""
    rows = exchange.get_equity_history((broker, user), limit=limit, day=day)
    if rows is None:
        return None
    return {
        "broker": broker,
        "user": user,
        "trading_day": exchange.day,
        "points": _serialize_history_rows(rows),
    }


def build_activity(exchange, broker: str, user: str) -> dict | None:
    """Build read-only intraday orders, trades, historical settlements, and equity history."""
    account = exchange.accounts.get((broker, user))
    if account is None:
        return None

    orders = []
    for order in reversed(list(account.orders.values())):
        order_type = "FOK" if order.volume_condition == "3" else TIF_NAMES.get(order.tif, order.tif)
        orders.append({
            "symbol": order.symbol,
            "exchange": order.exchange,
            "ref": order.ref,
            "sysid": order.sysid,
            "direction": "buy" if order.direction == "0" else "sell",
            "offset": OFFSET_NAMES.get(order.offset, order.offset),
            "price": order.price,
            "volume": order.volume,
            "traded": order.traded,
            "remaining": order.remaining,
            "status": order.status,
            "status_label": ORDER_STATUS_LABELS.get(order.status, order.status),
            "submit_status": order.submit_status,
            "price_type": PRICE_TYPE_NAMES.get(order.price_type, order.price_type),
            "tif": order_type,
            "condition": CONDITION_SYMBOLS.get(order.condition, order.condition),
            "stop_price": order.stop_price,
            "front_id": order.front_id,
            "session_id": order.session,
            "time": order.time,
            "day": order.day,
            "is_live": order.status in LIVE,
        })

    trades = []
    for row in reversed(account.trades):
        symbol, venue, ref, sysid, trade_id, direction, offset, price, volume, trade_time, day = row
        trades.append({
            "symbol": symbol,
            "exchange": venue,
            "ref": ref,
            "sysid": sysid,
            "trade_id": trade_id,
            "direction": "buy" if direction == "0" else "sell",
            "offset": OFFSET_NAMES.get(offset, offset),
            "price": price,
            "volume": int(volume),
            "time": trade_time,
            "day": day,
        })

    settlements = []
    for entry in reversed(account.settlements):
        (day, balance, available, margin, frozen_margin, commission,
         close_profit, position_profit, frozen_commission, pre_balance, variation) = entry
        settlements.append({
            "trading_day": day,
            "pre_balance": _fmt_money(pre_balance),
            "balance": _fmt_money(balance),
            "available": _fmt_money(available),
            "margin": _fmt_money(margin),
            "commission": _fmt_money(commission),
            "close_profit": _fmt_money(close_profit),
            "position_profit": _fmt_money(position_profit),
            "variation": _fmt_money(variation),
        })

    history_rows = exchange.get_equity_history((broker, user), limit=500) or []
    return {
        "broker": broker,
        "user": user,
        "trading_day": exchange.day,
        "orders": orders,
        "trades": trades,
        "settlements": settlements,
        "history": _serialize_history_rows(history_rows),
    }


@web.middleware
async def _readonly_middleware(request: web.Request, handler):
    if request.method not in ("GET", "HEAD"):
        return web.json_response(
            {"error": "Method not allowed (read-only WebUI)"},
            status=405,
            headers={"Allow": "GET, HEAD", "X-Content-Type-Options": "nosniff"},
        )
    response = await handler(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    return response


def create_web_app(exchange, server_stats) -> web.Application:
    """Create the read-only aiohttp web application bound to an Exchange instance."""
    app = web.Application(middlewares=[_readonly_middleware])

    async def index(_request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    async def snapshot(request: web.Request) -> web.Response:
        raw_quotes = request.query.get("quotes", "1").strip().lower()
        include_quotes = raw_quotes not in ("0", "false", "no")
        return web.json_response(
            build_snapshot(exchange, server_stats, include_quotes=include_quotes),
            headers={"Cache-Control": "no-store"},
        )

    async def quotes_endpoint(request: web.Request) -> web.Response:
        query = request.query.get("q") or None
        raw_limit = request.query.get("limit")
        limit = 200
        if raw_limit:
            try:
                limit = max(1, min(int(raw_limit), 2000))
            except ValueError:
                return web.json_response({"error": "Invalid limit parameter"}, status=400)
        return web.json_response(
            build_quotes(exchange, query=query, limit=limit),
            headers={"Cache-Control": "no-store"},
        )

    async def activity(request: web.Request) -> web.Response:
        broker = request.match_info["broker"]
        user = request.match_info["user"]
        payload = build_activity(exchange, broker, user)
        if payload is None:
            return web.json_response(
                {"error": f"Account not found: {broker}/{user}"},
                status=404,
                headers={"Cache-Control": "no-store"},
            )
        return web.json_response(payload, headers={"Cache-Control": "no-store"})

    async def history(request: web.Request) -> web.Response:
        broker = request.match_info["broker"]
        user = request.match_info["user"]
        day = request.query.get("day") or None
        raw_limit = request.query.get("limit")
        limit = 500
        if raw_limit:
            try:
                limit = max(2, min(int(raw_limit), 5000))
            except ValueError:
                return web.json_response({"error": "Invalid limit parameter"}, status=400)
        payload = build_history(exchange, broker, user, limit=limit, day=day)
        if payload is None:
            return web.json_response(
                {"error": f"Account not found: {broker}/{user}"},
                status=404,
                headers={"Cache-Control": "no-store"},
            )
        return web.json_response(payload, headers={"Cache-Control": "no-store"})

    app.router.add_get("/", index)
    app.router.add_get("/api/snapshot", snapshot)
    app.router.add_get("/api/quotes", quotes_endpoint)
    app.router.add_get("/api/accounts/{broker}/{user}/activity", activity)
    app.router.add_get("/api/accounts/{broker}/{user}/history", history)
    app.router.add_static("/static", STATIC_DIR)
    return app


class WebServer:
    """Lifecycle wrapper around an aiohttp AppRunner and TCPSite."""

    def __init__(self, runner: web.AppRunner, site: web.TCPSite, host: str, port: int):
        self._runner = runner
        self._site = site
        self.host = host
        self.port = port

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"

    async def close(self) -> None:
        await self._runner.cleanup()


async def start_web_server(exchange, server_stats, *, host: str, port: int) -> WebServer:
    """Start the read-only WebUI HTTP server on the current asyncio event loop."""
    app = create_web_app(exchange, server_stats)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        site = web.TCPSite(runner, host, port)
        await site.start()
        sockets = site._server.sockets  # noqa: SLF001 - resolve ephemeral port 0
        bound_host, bound_port = sockets[0].getsockname()[:2]
    except Exception:
        await runner.cleanup()
        raise
    logger.info("web_listening host=%s port=%d", bound_host, bound_port)
    return WebServer(runner, site, bound_host, bound_port)
