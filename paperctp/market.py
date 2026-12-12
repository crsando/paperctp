"""Load explicit local contract, quote and starting-position fixtures."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
import json
import re

MAX_INT = 2**31 - 1
PRICE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,8})?")
SYMBOL = re.compile(r"[A-Za-z0-9_.-]{1,80}")
ACCOUNT_ID = re.compile(r"[A-Za-z0-9_.:@-]{1,80}")
SPLIT_EXCHANGES = {"SHFE", "INE"}


def positive_price(value):
    text = format(value, "f") if isinstance(value, Decimal) else str(value)
    if not PRICE.fullmatch(text) or Decimal(text) <= 0:
        raise ValueError(f"Invalid price: {value}")
    return Decimal(text)


def quantity(value, minimum=0):
    if type(value) is not int or not minimum <= value <= MAX_INT:
        raise ValueError(f"Invalid quantity: {value}")
    return value


def trading_day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{8}", value):
        raise ValueError("Trading day must be YYYYMMDD")
    date(int(value[:4]), int(value[4:6]), int(value[6:]))
    return value


def nonnegative(value):
    text = format(value, "f") if isinstance(value, Decimal) else str(value)
    if not PRICE.fullmatch(text):
        raise ValueError(f"Invalid amount: {value}")
    return Decimal(text)


@dataclass(frozen=True)
class Instrument:
    exchange: str
    product: str
    tick: Decimal
    multiplier: int
    margin_rate: Decimal = Decimal("0.1")
    open_fee: Decimal = Decimal(0)
    close_fee: Decimal = Decimal(0)
    close_today_fee: Decimal | None = None

    def fee(self, offset, date=None):
        if offset == "0":
            return self.open_fee
        if date == "1" and self.close_today_fee is not None:
            return self.close_today_fee
        return self.close_fee


DEFAULT_INSTRUMENTS = {
    "rb2701": Instrument("SHFE", "rb", Decimal(1), 10),
    "cu2701": Instrument("SHFE", "cu", Decimal(10), 5),
    "IF2701": Instrument("CFFEX", "IF", Decimal("0.2"), 300),
    "IH2701": Instrument("CFFEX", "IH", Decimal("0.2"), 300),
    "IC2701": Instrument("CFFEX", "IC", Decimal("0.2"), 200),
    "IM2701": Instrument("CFFEX", "IM", Decimal("0.2"), 200),
}


@dataclass
class Quote:
    bid: Decimal | None
    ask: Decimal | None
    last: Decimal
    lower: Decimal
    upper: Decimal
    bid_volume: int
    ask_volume: int
    time: str


def parse_quote(symbol, instrument, row):
    bid = None if row["bid"] in (None, "") else positive_price(row["bid"])
    ask = None if row["ask"] in (None, "") else positive_price(row["ask"])
    last, lower, upper = (positive_price(row[key]) for key in ("last", "lower", "upper"))
    time = row["time"]
    bid_volume = quantity(row["bid_volume"])
    ask_volume = quantity(row["ask_volume"])
    checked = [price for price in (bid, ask, last, lower, upper) if price is not None]
    if (not (lower <= last <= upper)
            or (bid is not None and not (lower <= bid <= upper))
            or (ask is not None and not (lower <= ask <= upper))
            or (bid is not None and ask is not None and bid > ask)
            or (bid is None and bid_volume != 0)
            or (ask is None and ask_volume != 0)
            or any(price % instrument.tick for price in checked)
            or not isinstance(time, str)
            or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]", time)):
        raise ValueError(f"Invalid quote: {symbol}")
    return Quote(bid, ask, last, lower, upper, bid_volume, ask_volume, time)


@dataclass
class Position:
    volume: int = 0
    frozen: int = 0
    basis: Decimal | None = None
    open_basis: Decimal | None = None


@dataclass
class Market:
    instruments: dict = field(default_factory=DEFAULT_INSTRUMENTS.copy)
    configured_instruments: set = field(default_factory=set)
    product_overrides: dict = field(default_factory=dict)
    quotes: dict = field(default_factory=dict)
    positions: dict = field(default_factory=dict)
    accounts: dict = field(default_factory=dict)
    day: str | None = None
    starting_cash: Decimal = Decimal("1000000.00")
    mark_on_roll: bool = True

    @classmethod
    def load(cls, path):
        with open(path, encoding="utf-8") as source:
            data = json.load(source, parse_float=Decimal)
        if not isinstance(data, dict):
            raise ValueError("Market configuration must be a JSON object")
        market = cls()
        if "trading_day" in data:
            market.day = trading_day(data["trading_day"])
        accounting = data.get("accounting", {})
        if not isinstance(accounting, dict):
            raise ValueError("accounting must be a JSON object")
        market.starting_cash = nonnegative(accounting.get("starting_cash", market.starting_cash))
        market.mark_on_roll = accounting.get("mark_on_roll", True)
        if type(market.mark_on_roll) is not bool:
            raise ValueError("mark_on_roll must be a boolean")
        for symbol, row in data.get("instruments", {}).items():
            exchange, product = row["exchange"], row["product"]
            if (not SYMBOL.fullmatch(symbol) or not re.fullmatch(r"[A-Z0-9]{1,8}", exchange)
                    or not SYMBOL.fullmatch(product)):
                raise ValueError(f"Invalid instrument: {symbol}")
            market.instruments[symbol] = Instrument(
                exchange, product, positive_price(row["tick"]), quantity(row["multiplier"], 1),
                nonnegative(row.get("margin_rate", "0.1")), nonnegative(row.get("open_fee", 0)),
                nonnegative(row.get("close_fee", 0)),
                nonnegative(row["close_today_fee"]) if "close_today_fee" in row else None)
            if market.instruments[symbol].margin_rate > 1:
                raise ValueError(f"Invalid margin rate: {symbol}")
            market.configured_instruments.add(symbol)
        for product, row in data.get("product_overrides", {}).items():
            if not SYMBOL.fullmatch(product) or not isinstance(row, dict):
                raise ValueError(f"Invalid product override: {product}")
            override = {}
            if "margin_rate" in row:
                override["margin_rate"] = nonnegative(row["margin_rate"])
                if override["margin_rate"] > 1:
                    raise ValueError(f"Invalid margin rate for product: {product}")
            for fee_key in ("open_fee", "close_fee", "close_today_fee"):
                if fee_key in row:
                    override[fee_key] = nonnegative(row[fee_key])
            market.product_overrides[product] = override
        for symbol, row in data.get("quotes", {}).items():
            market.quotes[symbol] = parse_quote(symbol, market.instruments[symbol], row)
        for row in data.get("positions", []):
            symbol, side = row["symbol"], row["side"]
            if symbol not in market.instruments:
                raise ValueError(f"Unknown position instrument: {symbol}")
            if side not in ("long", "short"):
                raise ValueError(f"Invalid position side: {side}")
            direction = "2" if side == "long" else "3"
            today = quantity(row.get("today", 0))
            yesterday = quantity(row.get("yesterday", 0))
            quantity(today + yesterday)
            quote = market.quotes.get(symbol)
            if "price" in row:
                basis = positive_price(row["price"])
            elif quote is not None:
                basis = quote.last
            elif today or yesterday:
                raise ValueError(f"Starting position {symbol} {side} requires an explicit price or initial quote")
            else:
                basis = None
            for date, size in (("1", today), ("2", yesterday)):
                key = (symbol, direction, date)
                if key in market.positions:
                    raise ValueError(f"Duplicate starting position: {symbol} {side}")
                market.positions[key] = Position(size, basis=basis, open_basis=basis)
        for row in data.get("accounts", []):
            if not isinstance(row, dict):
                raise ValueError("Account entry must be a JSON object")
            broker, user = row["broker"], row["user"]
            if (not isinstance(broker, str) or not isinstance(user, str)
                    or not ACCOUNT_ID.fullmatch(broker) or not ACCOUNT_ID.fullmatch(user)):
                raise ValueError(f"Invalid account identifier: {broker}/{user}")
            key = (broker, user)
            if key in market.accounts:
                raise ValueError(f"Duplicate account: {broker}/{user}")
            cash = nonnegative(row["starting_cash"]) if "starting_cash" in row else None
            market.accounts[key] = cash
        return market
