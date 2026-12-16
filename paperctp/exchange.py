"""Shared matching, accounting and optional durable state for the paper front."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import operator
import sqlite3
import time

from .market import Instrument, MAX_INT, SPLIT_EXCHANGES, Position, parse_quote, trading_day

ZERO = Decimal(0)
BJ_TZ = timezone(timedelta(hours=8))
HISTORY_LIMIT_MEMORY = 2000
QUEUED = ("1", "3")
LIVE = (*QUEUED, "b")
LAST_PRICE_TRIGGERS = {"5": operator.gt, "6": operator.ge, "7": operator.lt, "8": operator.le}


class RequestError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def require(condition, code, message):
    if not condition:
        raise RequestError(code, message)


def clock_time():
    return datetime.now(BJ_TZ).strftime("%H:%M:%S")


def load_replay(path, market):
    events = []
    with open(path, encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line, parse_float=Decimal)
                day = trading_day(row["trading_day"])
                kind = row["type"]
                if kind == "DAY":
                    events.append((kind, day, None, None))
                elif kind == "TICK":
                    symbol = row["symbol"]
                    events.append((kind, day, symbol, parse_quote(symbol, market.instruments[symbol], row)))
                else:
                    raise ValueError("Expected DAY or TICK")
            except (ValueError, TypeError, KeyError) as error:
                raise ValueError(f"Replay line {number}: {error}") from error
    return events


@dataclass
class Order:
    symbol: str
    exchange: str
    ref: str
    sysid: str
    direction: str
    offset: str
    price: str
    volume: int
    request: str
    time: str
    day: str
    session: str
    price_type: str = "2"
    tif: str = "3"
    volume_condition: str = "1"
    traded: int = 0
    status: str = "3"
    reserved: list = field(default_factory=list)
    margin_unit: Decimal = ZERO
    condition: str = "1"
    stop_price: str = "0"
    priority: int = 0
    front_id: str = "1"
    submit_status: str = "3"

    @property
    def remaining(self):
        return self.volume - self.traded

    @property
    def open_side(self):
        return "2" if self.direction == "0" else "3"

    def row(self):
        return (self.symbol, self.exchange, self.ref, self.sysid, self.direction,
                self.offset, self.price, str(self.volume), str(self.traded), self.status,
                self.request, self.time, self.day, self.session, self.price_type, self.tif,
                self.volume_condition, self.condition, self.stop_price, self.front_id,
                self.submit_status)

    def submitted_row(self):
        return (self.symbol, self.exchange, self.ref, "", self.direction,
                self.offset, self.price, str(self.volume), "0", "a",
                self.request, self.time, self.day, self.session, self.price_type, self.tif,
                self.volume_condition, self.condition, self.stop_price, self.front_id, "0")


@dataclass
class Account:
    cash: Decimal
    positions: dict
    orders: dict = field(default_factory=dict)
    trades: list = field(default_factory=list)
    commission: Decimal = ZERO
    close_profit: Decimal = ZERO
    pre_balance: Decimal = ZERO
    settlements: list = field(default_factory=list)
    equity_history: list = field(default_factory=list)

    def funds(self, exchange):
        margin = profit = frozen_margin = frozen_fee = ZERO
        for (symbol, side, _), position in self.positions.items():
            if not position.volume or position.basis is None:
                continue
            instrument = exchange.instruments[symbol]
            notional_units = position.volume * instrument.multiplier
            margin += position.basis * notional_units * instrument.margin_rate
            mark = exchange.marks.get(symbol, position.basis)
            profit += (mark - position.basis) * notional_units * (1 if side == "2" else -1)
        for order in self.orders.values():
            if order.status in LIVE:
                instrument = exchange.instruments[order.symbol]
                frozen_margin += order.margin_unit * order.remaining
                frozen_fee += self.order_fee(instrument, order)
        balance = self.cash + profit
        return (balance, balance - margin - frozen_margin - frozen_fee, margin, frozen_margin,
                self.commission, self.close_profit, profit, frozen_fee, self.pre_balance)

    @staticmethod
    def order_fee(instrument, order):
        if order.offset == "0":
            return order.remaining * instrument.open_fee
        return sum(size * instrument.fee(order.offset, key[2]) for key, size in order.reserved)

    def release(self, order, ioc=False):
        for key, size in order.reserved:
            self.positions[key].frozen -= size
        order.reserved.clear()
        order.status = ("2" if order.traded else "4") if ioc else "5"

    def reserve(self, order):
        side = "3" if order.direction == "0" else "2"
        dates = {"3": ("1",), "4": ("2",)}.get(order.offset, ("2", "1"))
        if order.offset == "1" and order.exchange in SPLIT_EXCHANGES:
            dates = ("2",)
        needed = order.volume
        for date in dates:
            key = (order.symbol, side, date)
            position = self.positions.get(key)
            if position:
                size = min(needed, position.volume - position.frozen)
                if size:
                    order.reserved.append((key, size))
                    needed -= size
        require(not needed, "6", "Insufficient available position")
        for key, size in order.reserved:
            self.positions[key].frozen += size

    def find_by_ref(self, front_id, session_id, ref_int):
        for order in self.orders.values():
            if order.front_id == front_id and order.session == session_id and int(order.ref) == ref_int:
                return order
        return None

    def max_order_ref(self):
        return max((int(order.ref) for order in self.orders.values()), default=0)

    def fill(self, order, instrument, price, size):
        order.traded += size
        order.status = "0" if not order.remaining else "1"
        profit = ZERO
        if order.offset == "0":
            position = self.positions.setdefault((order.symbol, order.open_side, "1"), Position())
            cost = (position.basis if position.basis is not None else price) * position.volume
            prev_open = position.open_basis if position.open_basis is not None else (
                position.basis if position.basis is not None else price)
            open_cost = prev_open * position.volume
            position.volume += size
            position.basis = (cost + price * size) / position.volume
            position.open_basis = (open_cost + price * size) / position.volume
            fee = size * instrument.open_fee
        else:
            fee = ZERO
            remaining = []
            for key, reserved in order.reserved:
                consumed = min(size, reserved)
                position = self.positions[key]
                basis = position.basis if position.basis is not None else price
                profit += (price - basis) * consumed * instrument.multiplier * (1 if key[1] == "2" else -1)
                fee += consumed * instrument.fee(order.offset, key[2])
                position.volume -= consumed
                position.frozen -= consumed
                size -= consumed
                if reserved > consumed:
                    remaining.append((key, reserved - consumed))
            order.reserved = remaining
        self.cash += profit - fee
        self.close_profit += profit
        self.commission += fee


class Exchange:
    def __init__(self, market, state_path=None, replay=()):
        self.market = market
        self.instruments = market.instruments
        self.quotes = {symbol: replace(quote) for symbol, quote in market.quotes.items()}
        self.marks = {symbol: quote.last for symbol, quote in self.quotes.items()}
        self.initial_marks = dict(self.marks)
        for (symbol, side, _), seed in market.positions.items():
            if seed.volume and seed.basis is None and symbol not in self.initial_marks:
                raise ValueError(f"Starting position {symbol} ({side}) requires an explicit price or initial quote")
        self.accounts = {}
        self.active_orders = {}
        if market.day is None and replay and replay[0][0] == "DAY":
            raise ValueError("Replay starting with DAY requires an explicit trading_day")
        first_tick_day = replay[0][1] if replay and replay[0][0] == "TICK" else None
        self._explicit_day = market.day is not None or first_tick_day is not None
        self.day = market.day or first_tick_day or datetime.now(BJ_TZ).strftime("%Y%m%d")
        self.initial_day = self.day
        self._restored = False
        self.next_session = self.next_system = self.next_trade = self.next_priority = 1
        self.replay = replay
        self.cursor = 0
        self.events = []
        self._pending_history = []
        self.state_path = state_path
        self.revision = 0
        self.config = hashlib.sha256(
            repr((market.starting_cash, market.mark_on_roll, market.positions, market.accounts, replay)).encode()
        ).hexdigest()
        self._db = None
        self._last_snapshot = None
        self._last_quote_persist = time.monotonic()
        self._quotes_dirty = False
        if state_path is None:
            self.validate_replay()
            self._seed_accounts()
        else:
            self._open_state()

    def upsert_instruments(self, items: dict[str, Instrument]) -> int:
        updated = 0
        for symbol, inst in items.items():
            if symbol in self.market.configured_instruments:
                continue
            override = self.market.product_overrides.get(inst.product)
            if override:
                inst = replace(inst, **override)
            if self.instruments.get(symbol) != inst:
                self.instruments[symbol] = inst
                updated += 1
        return updated

    def _seed_accounts(self):
        for identity in self.market.accounts:
            self.account(identity)

    def _init_history_schema(self, db):
        db.execute(
            "CREATE TABLE IF NOT EXISTS account_history ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "ts INTEGER NOT NULL, "
            "trading_day TEXT NOT NULL, "
            "broker TEXT NOT NULL, "
            "user_id TEXT NOT NULL, "
            "event TEXT NOT NULL, "
            "balance TEXT NOT NULL, "
            "available TEXT NOT NULL, "
            "margin TEXT NOT NULL, "
            "close_profit TEXT NOT NULL, "
            "position_profit TEXT NOT NULL, "
            "commission TEXT NOT NULL)"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_account_history_acct "
            "ON account_history (broker, user_id, id)"
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_account_history_acct_day "
            "ON account_history (broker, user_id, trading_day, id)"
        )

    def _load_last_history_points(self, db):
        for identity, account in self.accounts.items():
            row = db.execute(
                "SELECT ts, trading_day, event, balance, available, margin, "
                "close_profit, position_profit, commission "
                "FROM account_history WHERE broker=? AND user_id=? ORDER BY id DESC LIMIT 1",
                identity,
            ).fetchone()
            if row is not None:
                account.equity_history = [row]
            else:
                account.equity_history = []

    def _flush_history(self, db):
        if self._pending_history:
            db.executemany(
                "INSERT INTO account_history "
                "(broker, user_id, ts, trading_day, event, balance, available, margin, "
                "close_profit, position_profit, commission) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self._pending_history,
            )

    def _open_state(self):
        db = sqlite3.connect(self.state_path, isolation_level=None)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS paper_state "
                       "(id INTEGER PRIMARY KEY CHECK (id=1), revision INTEGER, payload TEXT)")
            self._init_history_schema(db)
            saved = db.execute("SELECT revision, payload FROM paper_state").fetchone()
            if saved is not None:
                self.revision, payload = saved
                self.restore(payload)
                self._restored = True
                self._load_last_history_points(db)
                for identity, account in self.accounts.items():
                    if not account.equity_history:
                        self.record_equity(identity, "init", force=True)
                self._flush_history(db)
            self.validate_replay()
            if saved is None:
                self._seed_accounts()
                payload = self.snapshot()
                db.execute("INSERT INTO paper_state VALUES (1, 0, ?)", (payload,))
                self._flush_history(db)
            db.execute("COMMIT")
            self._pending_history.clear()
            self._last_snapshot = payload
            self._db = db
        except Exception:
            self._pending_history.clear()
            if db.in_transaction:
                db.execute("ROLLBACK")
            db.close()
            raise

    def close(self):
        if self._db is not None:
            self._db.close()
            self._db = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def validate_replay(self):
        day = self.initial_day
        for index, (kind, event_day, _, _) in enumerate(self.replay, 1):
            if kind == "DAY" and event_day > day:
                day = event_day
            elif kind != "TICK" or event_day != day:
                raise ValueError(f"Replay event {index} has invalid trading day {event_day} (active {day})")

    def account(self, identity):
        if identity not in self.accounts:
            positions = {}
            for (symbol, side, date), seed in self.market.positions.items():
                if seed.volume:
                    date = date if self.day == self.initial_day else "2"
                    key = (symbol, side, date)
                    basis = seed.basis if seed.basis is not None else self.initial_marks.get(symbol)
                    open_basis = seed.open_basis if seed.open_basis is not None else basis
                    self.merge(positions.setdefault(key, Position()), seed.volume, basis, open_basis)
            seeded_cash = self.market.accounts.get(identity)
            cash = seeded_cash if seeded_cash is not None else self.market.starting_cash
            self.accounts[identity] = Account(cash, positions, pre_balance=cash)
            self.record_equity(identity, "init", force=True)
        return self.accounts[identity]

    def deposit(self, identity, amount):
        account = self.accounts.get(identity)
        require(account is not None, "4", "Account not found")
        require(amount > 0, "1", "Deposit amount must be positive")
        account.cash += amount
        account.pre_balance += amount
        self.record_equity(identity, "deposit", force=True)
        return amount, account.funds(self)

    def withdraw(self, identity, amount):
        account = self.accounts.get(identity)
        require(account is not None, "4", "Account not found")
        require(amount > 0, "1", "Withdraw amount must be positive")
        available = account.funds(self)[1]
        require(available >= amount, "6", "Insufficient available funds")
        account.cash -= amount
        account.pre_balance -= amount
        self.record_equity(identity, "withdraw", force=True)
        return -amount, account.funds(self)

    def reset_funds(self, identity, amount=None):
        account = self.accounts.get(identity)
        require(account is not None, "4", "Account not found")
        if amount is None:
            seeded_cash = self.market.accounts.get(identity)
            target = seeded_cash if seeded_cash is not None else self.market.starting_cash
        else:
            require(amount >= 0, "1", "Target balance must be non-negative")
            target = amount
        balance, _, margin, frozen_margin, _, _, _, frozen_fee, _ = account.funds(self)
        required = margin + frozen_margin + frozen_fee
        require(target >= required, "6", "Target balance below required margin")
        delta = target - balance
        account.cash += delta
        account.pre_balance += delta
        self.record_equity(identity, "reset", force=True)
        return delta, account.funds(self)

    def record_equity(self, identity, event, *, force=False, min_interval=0):
        account = self.accounts[identity]
        balance, available, margin, _, commission, close_profit, position_profit, _, _ = account.funds(self)
        bal_str = format(balance, ".2f")
        now_ts = int(time.time())
        if not force and account.equity_history:
            last = account.equity_history[-1]
            if last[1] == self.day and last[3] == bal_str:
                return
            if min_interval > 0 and last[1] == self.day and (now_ts - last[0]) < min_interval:
                return
        row = (
            now_ts,
            self.day,
            event,
            bal_str,
            format(available, ".2f"),
            format(margin, ".2f"),
            format(close_profit, ".2f"),
            format(position_profit, ".2f"),
            format(commission, ".2f"),
        )
        if self._db is not None:
            account.equity_history = [row]
        else:
            account.equity_history.append(row)
            if len(account.equity_history) > HISTORY_LIMIT_MEMORY:
                del account.equity_history[:-HISTORY_LIMIT_MEMORY]
        self._pending_history.append((identity[0], identity[1], *row))

    def get_equity_history(self, identity, *, limit=500, day=None):
        if identity not in self.accounts:
            return None
        if self._db is not None:
            where = "broker=? AND user_id=?"
            params = list(identity)
            if day:
                where += " AND trading_day=?"
                params.append(day)
            total = self._db.execute(
                f"SELECT COUNT(*) FROM account_history WHERE {where}",
                params,
            ).fetchone()[0]
            if not total:
                return []
            if not limit or limit < 2 or total <= limit:
                return self._db.execute(
                    "SELECT ts, trading_day, event, balance, available, margin, "
                    "close_profit, position_profit, commission "
                    f"FROM account_history WHERE {where} ORDER BY id ASC",
                    params,
                ).fetchall()
            max_idx = total - 1
            buckets = limit - 1
            return self._db.execute(
                "WITH numbered AS ("
                "SELECT id, ts, trading_day, event, balance, available, margin, "
                "close_profit, position_profit, commission, "
                "ROW_NUMBER() OVER (ORDER BY id ASC) - 1 AS rn "
                f"FROM account_history WHERE {where}"
                ") "
                "SELECT ts, trading_day, event, balance, available, margin, "
                "close_profit, position_profit, commission "
                "FROM numbered "
                "WHERE rn = 0 OR rn = ? OR ((rn * ?) / ?) > (((rn - 1) * ?) / ?) "
                "ORDER BY id ASC",
                (*params, max_idx, buckets, max_idx, buckets, max_idx),
            ).fetchall()
        rows = list(self.accounts[identity].equity_history)
        if day:
            rows = [row for row in rows if row[1] == day]
        if limit and limit >= 2 and len(rows) > limit:
            step = (len(rows) - 1) / (limit - 1)
            indices = [round(i * step) for i in range(limit - 1)] + [len(rows) - 1]
            rows = [rows[idx] for idx in indices]
        return rows

    @staticmethod
    def merge(position, size, basis, open_basis=None):
        if open_basis is None:
            open_basis = basis
        if not position.volume or position.basis is None:
            position.basis = basis
        elif basis is not None:
            position.basis = (position.basis * position.volume + basis * size) / (position.volume + size)
        if not position.volume or position.open_basis is None:
            position.open_basis = open_basis
        elif open_basis is not None:
            position.open_basis = (position.open_basis * position.volume + open_basis * size) / (position.volume + size)
        position.volume += size

    def notify(self, identity, kind, record):
        self.events.append((identity, kind, record))

    def track_order(self, identity, order):
        self.active_orders.setdefault(order.symbol, {})[(identity, order.sysid)] = order

    def release_order(self, identity, order, ioc=False):
        self.accounts[identity].release(order, ioc=ioc)
        self._untrack_order(identity, order)

    def _untrack_order(self, identity, order):
        bucket = self.active_orders.get(order.symbol)
        if bucket is not None:
            bucket.pop((identity, order.sysid), None)
            if not bucket:
                del self.active_orders[order.symbol]

    def match(self, symbol):
        live = self.active_orders.get(symbol)
        if not live:
            return
        quote = self.quotes.get(symbol)
        instrument = self.instruments[symbol]
        if quote is not None:
            self.activate_conditions(symbol, quote.last)
        candidates = []
        for (identity, _), order in live.items():
            if order.status not in QUEUED:
                continue
            if order.price_type == "2":
                fill_price = Decimal(order.price)
            elif quote is None:
                continue
            elif order.price_type == "1":
                opposite = quote.ask if order.direction == "0" else quote.bid
                fill_price = opposite if opposite is not None else quote.last
            else:
                fill_price = quote.last
            if quote is not None and not (quote.lower <= fill_price <= quote.upper):
                continue
            candidates.append((order.price_type != "1", order.priority, identity, order, fill_price))
        for _, _, identity, order, fill_price in sorted(candidates):
            size = order.remaining
            account = self.accounts[identity]
            mark = quote.last if quote is not None else self.marks.get(symbol, fill_price)
            if order.offset == "0":
                held = sum(account.positions.get((symbol, order.open_side, date), Position()).volume
                           for date in ("1", "2"))
                margin = fill_price * instrument.multiplier * instrument.margin_rate
                sign = 1 if order.direction == "0" else -1
                variation = (mark - fill_price) * instrument.multiplier * sign
                available = account.funds(self)[1]
                if held + size > MAX_INT or available + (order.margin_unit - margin + variation) * size < 0:
                    self.release_order(identity, order, ioc=order.tif == "1")
                    self.notify(identity, "ORDER", order.row())
                    continue
            account.fill(order, instrument, fill_price, size)
            if order.status not in LIVE:
                self._untrack_order(identity, order)
            trade_time = quote.time if quote is not None else order.time
            trade = (symbol, order.exchange, order.ref, order.sysid, str(self.next_trade), order.direction,
                     order.offset, format(fill_price, "f"), str(size), trade_time, self.day)
            self.next_trade += 1
            account.trades.append(trade)
            self.record_equity(identity, "trade", force=True)
            self.notify(identity, "TRADE", trade)
            self.notify(identity, "ORDER", order.row())

    def queue_order(self, order):
        order.priority = self.next_priority
        self.next_priority += 1
        order.status = "3"

    def activate_conditions(self, symbol, last):
        live = self.active_orders.get(symbol)
        if not live:
            return
        triggered = []
        for (identity, _), order in live.items():
            if (order.status == "b"
                    and LAST_PRICE_TRIGGERS[order.condition](last, Decimal(order.stop_price))):
                triggered.append((int(order.sysid), identity, order))
        for _, identity, order in sorted(triggered):
            self.queue_order(order)
            self.notify(identity, "ORDER", order.row())

    def tick(self, day, symbol, quote):
        require(day == self.day, "1", "Tick trading day does not match active trading day")
        self.quotes[symbol] = replace(quote)
        self.marks[symbol] = quote.last
        for account in self.accounts.values():
            for (name, _, _), position in account.positions.items():
                if name == symbol and position.volume and position.basis is None:
                    position.basis = quote.last
        self.match(symbol)
        for identity, account in self.accounts.items():
            if any(name == symbol and pos.volume for (name, _, _), pos in account.positions.items()):
                self.record_equity(identity, "tick", force=False)

    def apply_market_batch(self, ticks, *, auto_roll=False, seed=False, persist_interval=30.0,
                           history_interval=15.0, force_persist=False):
        """Apply a batch of (day, symbol, quote) ticks from an external feed with throttled persistence."""
        self.events.clear()
        self._pending_history.clear()
        had_dirty = self._quotes_dirty and self._last_snapshot is not None
        saved_quotes = dict(self.quotes) if had_dirty else None
        saved_marks = dict(self.marks) if had_dirty else None
        try:
            if auto_roll and ticks:
                max_day = max((day for day, _, _ in ticks if day), default="")
                if max_day > self.day and self.cursor == len(self.replay):
                    if seed and not self._restored and not self._explicit_day and not self.accounts:
                        self.day = max_day
                        self.initial_day = max_day
                    else:
                        self.roll(max_day)
                        self.notify(None, "DAY", (self.day,))

            touched_symbols = set()
            for day, symbol, quote in ticks:
                if symbol not in self.instruments:
                    continue
                if not seed:
                    if not auto_roll and day != self.day:
                        continue
                    if auto_roll and day and day < self.day:
                        continue
                self.quotes[symbol] = replace(quote)
                self.marks[symbol] = quote.last
                touched_symbols.add(symbol)
                for account in self.accounts.values():
                    for (name, _, _), position in account.positions.items():
                        if name == symbol and position.volume and position.basis is None:
                            position.basis = quote.last
                if not seed and symbol in self.active_orders:
                    self.match(symbol)

            if touched_symbols and self.accounts:
                for identity, account in self.accounts.items():
                    if any(name in touched_symbols and pos.volume for (name, _, _), pos in account.positions.items()):
                        self.record_equity(identity, "tick", force=False, min_interval=history_interval)

            events = tuple(self.events)
            now = time.monotonic()
            should_persist = force_persist or bool(events or self._pending_history) or (
                bool(touched_symbols) and (now - self._last_quote_persist) >= persist_interval
            )
            if should_persist and self._db is not None:
                self.persist()
                self._last_quote_persist = now
            else:
                if touched_symbols and self._db is not None:
                    self._quotes_dirty = True
                self._pending_history.clear()
            return events
        except Exception:
            self.events.clear()
            self._pending_history.clear()
            if self._last_snapshot is not None:
                self.restore(self._last_snapshot)
                if had_dirty:
                    self.quotes = saved_quotes
                    self.marks = saved_marks
                    self._quotes_dirty = True
                if self._db is not None:
                    self._load_last_history_points(self._db)
            raise

    def roll(self, day, *, from_replay=False):
        require(day > self.day, "1", "Trading day must move forward")
        if not from_replay and self.cursor < len(self.replay):
            next_kind, next_day, _, _ = self.replay[self.cursor]
            require(next_kind == "DAY" and day < next_day,
                    "1", "Manual trading day roll conflicts with pending replay events")
        for identity, account in self.accounts.items():
            for order in account.orders.values():
                if order.status in LIVE:
                    account.release(order)
                    self.notify(identity, "ORDER", order.row())
            funds = account.funds(self)
            variation = funds[6] if self.market.mark_on_roll else ZERO
            account.settlements.append((self.day, *funds, variation))
            self.record_equity(identity, "day_roll", force=True)
            account.pre_balance = funds[0]
            account.cash += variation
            positions = {}
            for (symbol, side, _), position in account.positions.items():
                if position.volume:
                    open_basis = position.open_basis if position.open_basis is not None else position.basis
                    basis = position.basis
                    if self.market.mark_on_roll:
                        basis = self.marks.get(symbol, basis)
                    self.merge(positions.setdefault((symbol, side, "2"), Position()),
                               position.volume, basis, open_basis)
            account.positions = positions
            account.orders.clear()
            account.trades.clear()
            account.commission = account.close_profit = ZERO
        self.active_orders.clear()
        self.day = day
        self.quotes.clear()

    def step(self):
        if self.cursor == len(self.replay):
            return False
        kind, day, symbol, quote = self.replay[self.cursor]
        if kind == "DAY":
            self.roll(day, from_replay=True)
        else:
            self.tick(day, symbol, quote)
        self.cursor += 1
        return True

    @contextmanager
    def transaction(self, mutating):
        self.events.clear()
        self._pending_history.clear()
        had_dirty = mutating and self._quotes_dirty and self._last_snapshot is not None
        saved_quotes = dict(self.quotes) if had_dirty else None
        saved_marks = dict(self.marks) if had_dirty else None
        try:
            yield
            if mutating and self._db is not None:
                self.persist()
            else:
                self._pending_history.clear()
        except Exception:
            self.events.clear()
            self._pending_history.clear()
            if mutating and self._last_snapshot is not None:
                self.restore(self._last_snapshot)
                if had_dirty:
                    self.quotes = saved_quotes
                    self.marks = saved_marks
                    self._quotes_dirty = True
                if self._db is not None:
                    self._load_last_history_points(self._db)
            raise

    def snapshot(self):
        accounts = []
        referenced = set(self.quotes)
        for identity, account in self.accounts.items():
            for (symbol, _, _), pos in account.positions.items():
                if pos.volume:
                    referenced.add(symbol)
            for order in account.orders.values():
                referenced.add(order.symbol)
            accounts.append((identity, account.cash, account.commission, account.close_profit,
                             account.pre_balance, [(key, asdict(pos)) for key, pos in account.positions.items()],
                             [asdict(order) for order in account.orders.values()], account.trades,
                             account.settlements))
        saved_instruments = {
            symbol: asdict(self.instruments[symbol])
            for symbol in sorted(referenced)
            if symbol in self.instruments
        }
        return json.dumps({"version": 2, "config": self.config, "day": self.day,
                           "initial_day": self.initial_day, "cursor": self.cursor,
                           "ids": [self.next_session, self.next_system, self.next_trade, self.next_priority],
                           "instruments": saved_instruments,
                           "quotes": {symbol: asdict(quote) for symbol, quote in self.quotes.items()},
                           "marks": self.marks, "initial_marks": self.initial_marks,
                           "accounts": accounts}, default=lambda value: format(value, "f"))

    def restore(self, payload):
        state = json.loads(payload)
        if state["version"] != 2 or state["config"] != self.config:
            raise ValueError("State file requires the original market and replay configuration")
        self.day, self.initial_day, self.cursor = state["day"], state["initial_day"], state["cursor"]
        self.next_session, self.next_system, self.next_trade, self.next_priority = state["ids"]
        for symbol, row in state.get("instruments", {}).items():
            if symbol not in self.instruments:
                self.instruments[symbol] = Instrument(
                    row["exchange"], row["product"], Decimal(row["tick"]), int(row["multiplier"]),
                    Decimal(row["margin_rate"]), Decimal(row["open_fee"]), Decimal(row["close_fee"]),
                    Decimal(row["close_today_fee"]) if row.get("close_today_fee") is not None else None,
                )
        self.quotes = {symbol: parse_quote(symbol, self.instruments[symbol], row)
                       for symbol, row in state["quotes"].items() if symbol in self.instruments}
        self.marks = {symbol: Decimal(price) for symbol, price in state["marks"].items()}
        self.initial_marks = {symbol: Decimal(price) for symbol, price in state.get("initial_marks", {}).items()}
        self.accounts = {}
        self.active_orders = {}
        for identity, cash, fee, profit, pre_balance, positions, orders, trades, settlements in state["accounts"]:
            identity_key = tuple(identity)
            account = Account(Decimal(cash), {}, commission=Decimal(fee), close_profit=Decimal(profit),
                              pre_balance=Decimal(pre_balance))
            for key, row in positions:
                if row["basis"] is not None:
                    row["basis"] = Decimal(row["basis"])
                if row.get("open_basis") is not None:
                    row["open_basis"] = Decimal(row["open_basis"])
                account.positions[tuple(key)] = Position(**row)
            for row in orders:
                row["margin_unit"] = Decimal(row["margin_unit"])
                row["reserved"] = [(tuple(key), size) for key, size in row["reserved"]]
                order = Order(**row)
                account.orders[order.sysid] = order
                if order.status in LIVE:
                    self.track_order(identity_key, order)
            account.trades = [tuple(trade) for trade in trades]
            account.settlements = [(day, *(Decimal(amount) for amount in amounts))
                                   for day, *amounts in settlements]
            self.accounts[identity_key] = account

    def persist(self):
        if self._db is None:
            return
        payload = self.snapshot()
        try:
            self._db.execute("BEGIN IMMEDIATE")
            updated = self._db.execute("UPDATE paper_state SET revision=revision+1, payload=? "
                                       "WHERE id=1 AND revision=?", (payload, self.revision))
            if updated.rowcount != 1:
                raise sqlite3.OperationalError("Paper state changed in another server")
            self._flush_history(self._db)
            self._db.execute("COMMIT")
        except Exception:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        self._pending_history.clear()
        self._quotes_dirty = False
        self.revision += 1
        self._last_snapshot = payload

    def flush_if_dirty(self):
        if self._quotes_dirty and self._db is not None:
            self.persist()
            self._last_quote_persist = time.monotonic()
