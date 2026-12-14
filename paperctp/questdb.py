"""Sync futures instruments and live/latest market quotes from QuestDB."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
import math
import re
import time
import urllib.parse

import aiohttp

from .market import Instrument, MAX_INT, Quote, SYMBOL

logger = logging.getLogger("paperctp.questdb")
BJ_TZ = timezone(timedelta(hours=8))
EXCHANGE_RE = re.compile(r"[A-Z0-9]{1,8}")
ISO_TS_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z")
DAY_RE = re.compile(r"[0-9]{8}")

SQL_INSTRUMENTS = (
    "SELECT symbol, exchange_id, product_id, volume_multiple, price_tick, "
    "long_margin_ratio, short_margin_ratio, is_trading "
    "FROM ctp_instrument "
    "LATEST ON ts PARTITION BY symbol"
)

SQL_DAILY_LIMITS = (
    "SELECT symbol, lower_limit_price, upper_limit_price, pre_settlement_price "
    "FROM ctp_daily "
    "LATEST ON ts PARTITION BY symbol"
)

SQL_INITIAL_QUOTES = (
    "SELECT symbol, trading_day, last_price, bid_price1, bid_volume1, "
    "ask_price1, ask_volume1, ts, insert_at "
    "FROM ctp_tick "
    "WHERE ts >= dateadd('d', -14, now()) "
    "LATEST ON ts PARTITION BY symbol"
)


def _snap_to_tick(raw_value, tick: Decimal) -> Decimal | None:
    if raw_value is None or isinstance(raw_value, bool):
        return None
    if isinstance(raw_value, float) and (not math.isfinite(raw_value) or raw_value <= 0 or raw_value >= 1e300):
        return None
    try:
        value = Decimal(str(raw_value))
    except (InvalidOperation, ValueError):
        return None
    if value <= 0:
        return None
    snapped = (value / tick).to_integral_value(rounding=ROUND_HALF_UP) * tick
    return snapped if snapped > 0 else tick


def _safe_volume(raw_value) -> int:
    if raw_value is None or isinstance(raw_value, bool):
        return 0
    try:
        vol = int(raw_value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(vol, MAX_INT))


def _iso_to_bj_hms(ts_str: str | None) -> str:
    if not isinstance(ts_str, str) or not ts_str:
        return "00:00:00"
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        return dt.astimezone(BJ_TZ).strftime("%H:%M:%S")
    except ValueError:
        return "00:00:00"


def _parse_instrument_row(row) -> tuple[str, Instrument] | None:
    if len(row) < 8:
        return None
    symbol, exchange_id, product_id, mult_raw, tick_raw, long_mr, short_mr, is_trading = row[:8]
    if is_trading is False or is_trading == 0:
        return None
    if (not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol)
            or not isinstance(exchange_id, str) or not EXCHANGE_RE.fullmatch(exchange_id)
            or not isinstance(product_id, str) or not SYMBOL.fullmatch(product_id)):
        return None
    try:
        multiplier = int(mult_raw)
        tick = Decimal(str(tick_raw)).normalize()
    except (TypeError, ValueError, InvalidOperation):
        return None
    if multiplier < 1 or multiplier > MAX_INT or tick <= 0:
        return None

    margins = []
    for candidate in (long_mr, short_mr):
        if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
            if math.isfinite(candidate) and 0 < candidate <= 1.0:
                margins.append(Decimal(str(candidate)))
    margin_rate = max(margins) if margins else Decimal("0.1")

    return symbol, Instrument(
        exchange=exchange_id,
        product=product_id,
        tick=tick,
        multiplier=multiplier,
        margin_rate=margin_rate,
    )


def _build_quote(symbol: str, instrument: Instrument, row, daily_limits: dict) -> tuple[str, str, Quote] | None:
    if len(row) < 9:
        return None
    _, raw_day, last_raw, bid_raw, bid_vol_raw, ask_raw, ask_vol_raw, ts_raw, _ = row[:9]
    tick = instrument.tick
    last = _snap_to_tick(last_raw, tick)
    if last is None:
        return None
    bid = _snap_to_tick(bid_raw, tick)
    ask = _snap_to_tick(ask_raw, tick)
    if bid is not None and ask is not None and bid > ask:
        bid = ask = None
    bid_vol = _safe_volume(bid_vol_raw) if bid is not None else 0
    ask_vol = _safe_volume(ask_vol_raw) if ask is not None else 0

    limits = daily_limits.get(symbol)
    lower = _snap_to_tick(limits[0], tick) if limits else None
    upper = _snap_to_tick(limits[1], tick) if limits else None
    if lower is None:
        lower = _snap_to_tick(last * Decimal("0.85"), tick) or tick
    if upper is None:
        upper = _snap_to_tick(last * Decimal("1.15"), tick) or last

    present = [p for p in (last, bid, ask) if p is not None]
    lower = min(lower, *present)
    upper = max(upper, *present)

    day = raw_day if isinstance(raw_day, str) and DAY_RE.fullmatch(raw_day) else ""
    quote = Quote(
        bid=bid,
        ask=ask,
        last=last,
        lower=lower,
        upper=upper,
        bid_volume=bid_vol,
        ask_volume=ask_vol,
        time=_iso_to_bj_hms(ts_raw),
    )
    return day, symbol, quote


class QuestDBSync:
    """Pulls ctp_instrument, ctp_daily limits, and ctp_tick quotes from QuestDB into an Exchange."""

    def __init__(
        self,
        url: str,
        exchange,
        on_events=None,
        *,
        interval: float = 1.0,
        instrument_interval: float = 300.0,
        timeout: float = 10.0,
    ):
        self.url = url.rstrip("/")
        self.exchange = exchange
        self.on_events = on_events
        self.interval = max(0.2, float(interval))
        self.instrument_interval = max(10.0, float(instrument_interval))
        self.timeout = float(timeout)
        self._session: aiohttp.ClientSession | None = None
        self._task: asyncio.Task | None = None
        self._daily_limits: dict[str, tuple] = {}
        self._last_insert_at: str | None = None
        self._symbol_last_ts: dict[str, str] = {}
        self._last_meta_sync = 0.0
        self._initialized = False
        self._consecutive_errors = 0

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout))
        return self._session

    async def _query(self, sql: str) -> list:
        session = await self._ensure_session()
        query_url = f"{self.url}/exec?{urllib.parse.urlencode({'query': sql})}"
        async with session.get(query_url) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"QuestDB HTTP {resp.status}: {text[:200]}")
            data = await resp.json()
            return data.get("dataset") or []

    async def sync_metadata(self) -> tuple[int, int]:
        """Refresh instruments from ctp_instrument and price limits from ctp_daily."""
        inst_rows = await self._query(SQL_INSTRUMENTS)
        parsed: dict[str, Instrument] = {}
        for row in inst_rows:
            item = _parse_instrument_row(row)
            if item is not None:
                parsed[item[0]] = item[1]
        updated = self.exchange.upsert_instruments(parsed)

        daily_rows = await self._query(SQL_DAILY_LIMITS)
        limits = {}
        for row in daily_rows:
            if len(row) >= 3 and isinstance(row[0], str):
                limits[row[0]] = (row[1], row[2])
        self._daily_limits = limits
        self._last_meta_sync = time.monotonic()
        return len(parsed), updated

    async def sync_initial(self) -> tuple[int, int]:
        """Cold-load instruments, daily limits, and latest quotes from QuestDB."""
        inst_total, inst_updated = await self.sync_metadata()
        tick_rows = await self._query(SQL_INITIAL_QUOTES)
        ticks = []
        for row in tick_rows:
            symbol = row[0] if row else None
            if not isinstance(symbol, str) or symbol not in self.exchange.instruments:
                continue
            built = _build_quote(symbol, self.exchange.instruments[symbol], row, self._daily_limits)
            if built is not None:
                ticks.append(built)
            ts_val = row[7] if len(row) > 7 else None
            ins_val = row[8] if len(row) > 8 else None
            if isinstance(ts_val, str) and ISO_TS_RE.fullmatch(ts_val):
                if symbol not in self._symbol_last_ts or ts_val > self._symbol_last_ts[symbol]:
                    self._symbol_last_ts[symbol] = ts_val
            if isinstance(ins_val, str) and ISO_TS_RE.fullmatch(ins_val):
                if self._last_insert_at is None or ins_val > self._last_insert_at:
                    self._last_insert_at = ins_val

        if ticks:
            events = self.exchange.apply_market_batch(ticks, auto_roll=True, seed=True, force_persist=True)
            if events and self.on_events:
                self.on_events(events)
        self._initialized = True
        logger.info("questdb_initial url=%s instruments=%d updated=%d quotes=%d",
                    self.url, inst_total, inst_updated, len(ticks))
        return inst_total, len(ticks)

    async def poll_once(self) -> int:
        """Run one incremental poll cycle (active-order per-tick + general market snapshot)."""
        if not self._initialized:
            _, count = await self.sync_initial()
            return count

        if (time.monotonic() - self._last_meta_sync) >= self.instrument_interval:
            await self.sync_metadata()

        applied = 0

        # 1. Per-tick precision for symbols with active resting or conditional orders.
        active_symbols = [sym for sym in self.exchange.active_orders if SYMBOL.fullmatch(sym)][:20]
        active_set = set(active_symbols)
        for sym in active_symbols:
            prev_ts = self._symbol_last_ts.get(sym)
            if prev_ts and ISO_TS_RE.fullmatch(prev_ts):
                sql = (
                    "SELECT symbol, trading_day, last_price, bid_price1, bid_volume1, "
                    "ask_price1, ask_volume1, ts, insert_at "
                    f"FROM ctp_tick WHERE ts > '{prev_ts}' AND symbol = '{sym}' "
                    "ORDER BY ts ASC LIMIT 1000"
                )
            else:
                sql = (
                    "SELECT symbol, trading_day, last_price, bid_price1, bid_volume1, "
                    "ask_price1, ask_volume1, ts, insert_at "
                    f"FROM ctp_tick WHERE ts >= dateadd('m', -2, now()) AND symbol = '{sym}' "
                    "ORDER BY ts ASC LIMIT 1000"
                )
            rows = await self._query(sql)
            active_ticks = []
            for row in rows:
                symbol = row[0] if row else None
                ts_val = row[7] if len(row) > 7 else None
                if not isinstance(symbol, str) or symbol not in self.exchange.instruments:
                    continue
                if isinstance(ts_val, str) and ISO_TS_RE.fullmatch(ts_val):
                    cur_prev = self._symbol_last_ts.get(symbol)
                    if cur_prev and ts_val <= cur_prev:
                        continue
                    self._symbol_last_ts[symbol] = ts_val
                built = _build_quote(symbol, self.exchange.instruments[symbol], row, self._daily_limits)
                if built is not None:
                    active_ticks.append(built)
            if active_ticks:
                events = self.exchange.apply_market_batch(active_ticks, auto_roll=True, seed=False)
                applied += len(active_ticks)
                if events and self.on_events:
                    self.on_events(events)

        # 2. General market incremental latest snapshot (always ts-partition-pruned).
        if self._last_insert_at and ISO_TS_RE.fullmatch(self._last_insert_at):
            sql = (
                "SELECT symbol, trading_day, last_price, bid_price1, bid_volume1, "
                "ask_price1, ask_volume1, ts, insert_at "
                "FROM ctp_tick "
                f"WHERE ts >= dateadd('m', -3, now()) AND insert_at > '{self._last_insert_at}' "
                "LATEST ON ts PARTITION BY symbol"
            )
        else:
            sql = (
                "SELECT symbol, trading_day, last_price, bid_price1, bid_volume1, "
                "ask_price1, ask_volume1, ts, insert_at "
                "FROM ctp_tick "
                "WHERE ts >= dateadd('m', -3, now()) "
                "LATEST ON ts PARTITION BY symbol"
            )
        rows = await self._query(sql)
        general_ticks = []
        for row in rows:
            symbol = row[0] if row else None
            ts_val = row[7] if len(row) > 7 else None
            ins_val = row[8] if len(row) > 8 else None
            if isinstance(ins_val, str) and ISO_TS_RE.fullmatch(ins_val):
                if self._last_insert_at is None or ins_val > self._last_insert_at:
                    self._last_insert_at = ins_val
            if not isinstance(symbol, str) or symbol not in self.exchange.instruments or symbol in active_set:
                continue
            if isinstance(ts_val, str) and ISO_TS_RE.fullmatch(ts_val):
                prev_ts = self._symbol_last_ts.get(symbol)
                if prev_ts and ts_val <= prev_ts:
                    continue
                self._symbol_last_ts[symbol] = ts_val
            built = _build_quote(symbol, self.exchange.instruments[symbol], row, self._daily_limits)
            if built is not None:
                general_ticks.append(built)

        if general_ticks:
            events = self.exchange.apply_market_batch(general_ticks, auto_roll=True, seed=False)
            applied += len(general_ticks)
            if events and self.on_events:
                self.on_events(events)

        return applied

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="paperctp-questdb-sync")

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.interval)
                await self.poll_once()
                if self._consecutive_errors:
                    logger.info("questdb_recovered url=%s", self.url)
                    self._consecutive_errors = 0
            except asyncio.CancelledError:
                break
            except Exception as error:
                self._consecutive_errors += 1
                if self._consecutive_errors == 1 or self._consecutive_errors % 30 == 0:
                    logger.warning("questdb_poll_error url=%s count=%d err=%s",
                                   self.url, self._consecutive_errors, error)

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None
