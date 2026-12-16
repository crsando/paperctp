#!/usr/bin/env python3
"""Run a paper trading simulator with a tab-separated protocol."""

import argparse
import asyncio
from decimal import Decimal
import hmac
import logging
import os
import re
import signal
import sqlite3
import sys
import time

from .exchange import (
    Exchange, LAST_PRICE_TRIGGERS, LIVE, Order, RequestError, clock_time, load_replay, require,
)
from .log import configure_logging
from .market import MAX_INT, PRICE, SPLIT_EXCHANGES, Market, Position, parse_quote, trading_day

HOST = "127.0.0.1"
DEFAULT_HOST = HOST
DEFAULT_PORT = 18614
MAX_LINE = 4096
MAX_PUSH_BUFFER = 1024 * 1024
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:@-]{1,80}")
UNSIGNED = re.compile(r"[0-9]{1,10}")
ORDER_REF = re.compile(r"[0-9]{1,12}")
ARG_COUNTS = {
    "HELLO": (0, 1), "CTL": (2,), "AUTH": (4,), "LOGIN": (3, 4), "SETTLE": (3,), "ACCOUNT": (3,),
    "POSITIONS": (1, 5), "ORDERS": (1, 8), "TRADES": (1, 8),
    "INSTRUMENT": (2, 5), "DEPTH": (3,), "INSERT": (7, 10, 12), "CANCEL": (6,),
    "TICK": (11,), "DAY": (2,), "STEP": (1,), "SETTLEMENTS": (1, 2), "STATUS": (1,),
    "DEPOSIT": (4,), "WITHDRAW": (4,), "RESET": (3, 4),
}
MUTATING = {"LOGIN", "INSERT", "CANCEL", "TICK", "DAY", "STEP", "DEPOSIT", "WITHDRAW", "RESET"}
logger = logging.getLogger("paperctp")


def request_id(value):
    return UNSIGNED.fullmatch(value) is not None and int(value) <= MAX_INT


def rows(command, id_, data):
    if not data:
        return [("EMPTY", id_, command)]
    return [(command, id_, str(int(index == len(data))), *row)
            for index, row in enumerate(data, 1)]


def _format_peer(peer):
    if isinstance(peer, tuple) and len(peer) >= 2:
        return f"{peer[0]}:{peer[1]}"
    return str(peer or "unknown")


class Session:
    def __init__(self, exchange, server_stats=None, peer="local", control_token=None):
        self.exchange = exchange
        self.server_stats = server_stats or (lambda: (0, 1))
        self.peer = peer
        self.control_token = control_token
        self.control_authorized = control_token is None
        self.front_id = "1"
        self.session_id = None
        self.private_mode = "QUICK"
        self.state = "connected"
        self.identity = None

    @property
    def account(self):
        return self.exchange.accounts[self.identity]

    def command(self, command, args):
        exchange = self.exchange
        if command == "HELLO":
            require(not args or args[0] in ("2", "3"), "1", "Unsupported protocol version")
            self.advance("connected", "hello")
            return [("OK",)]
        if command == "CTL":
            require(self.state != "connected", "2", "HELLO required")
            id_, token = args
            require(self.control_token is None or hmac.compare_digest(token, self.control_token),
                    "3", "Invalid control token")
            self.control_authorized = True
            return [("CTL", id_, "OK")]
        if command == "STATUS":
            require(self.state != "connected", "2", "HELLO required")
            uptime_sec, client_count = self.server_stats()
            active_orders = sum(len(bucket) for bucket in exchange.active_orders.values())
            orders = sum(len(account.orders) for account in exchange.accounts.values())
            trades = sum(len(account.trades) for account in exchange.accounts.values())
            return [("STATUS", args[0], exchange.day, str(uptime_sec), str(client_count),
                     str(len(exchange.accounts)), str(active_orders), str(orders), str(trades),
                     str(len(exchange.quotes)), str(exchange.cursor), str(len(exchange.replay)),
                     str(exchange.revision))]
        if command == "AUTH":
            _, broker, user, app = args
            self.validate_identifiers(broker, user, app)
            self.advance("hello", "authenticated")
            self.identity = (broker, user)
            return [(command, *args)]
        if command == "LOGIN":
            id_, broker, user, *extra = args
            private_mode = extra[0] if extra else "QUICK"
            require(private_mode in ("QUICK", "RESTART", "RESUME"), "1", "Unsupported private stream mode")
            self.check_identity(broker, user)
            self.advance("authenticated", "logged_in")
            account = exchange.account(self.identity)
            self.session_id = str(exchange.next_session)
            exchange.next_session += 1
            self.private_mode = private_mode
            max_ref = str(account.max_order_ref())
            logger.info("login broker=%s user=%s session=%s day=%s max_ref=%s private=%s peer=%s",
                        self.identity[0], self.identity[1], self.session_id, exchange.day,
                        max_ref, private_mode, self.peer)
            reply = [(command, id_, broker, user, exchange.day, self.front_id, self.session_id, max_ref)]
            if private_mode in ("RESTART", "RESUME"):
                for existing in account.orders.values():
                    reply.append(("ORDER", "", *existing.row()))
                for trade in account.trades:
                    reply.append(("TRADE", *trade))
            return reply
        if command == "SETTLE":
            self.check_identity(*args[1:])
            require(self.state in ("logged_in", "settled"), "2", "Unexpected session state")
            self.state = "settled"
            return [(command, *args, exchange.day, clock_time())]
        if command in ("TICK", "DAY", "STEP"):
            require(self.state != "connected", "2", "HELLO required")
            require(self.control_authorized, "3", "Control authorization required")
            return self.market_command(command, args)
        if command in ("DEPOSIT", "WITHDRAW", "RESET"):
            require(self.state != "connected", "2", "HELLO required")
            require(self.control_authorized, "3", "Control authorization required")
            return self.funds_command(command, args)

        require(self.state == "settled", "2", "Settlement required")
        id_, *filters = args
        if command == "ACCOUNT":
            self.check_identity(*filters)
            amounts = self.account.funds(exchange)
            return [(command, *args, *(format(amount, ".2f") for amount in amounts))]
        if command == "SETTLEMENTS":
            try:
                day = trading_day(filters[0]) if filters and filters[0] else None
            except ValueError as error:
                raise RequestError("1", str(error)) from error
            return rows(command, id_, [(date, *(format(amount, ".2f") for amount in amounts))
                                       for date, *amounts in self.account.settlements if not day or date == day])
        if command == "INSERT":
            return self.insert(id_, *filters)
        if command == "CANCEL":
            return [self.cancel(id_, *filters)]
        if command == "INSTRUMENT":
            symbol, venue, exchange_symbol, product = (filters + [""] * 3)[:4]
            data = [(name, item.exchange, item.product, str(item.tick), str(item.multiplier))
                    for name, item in sorted(exchange.instruments.items())
                    if (not symbol or name == symbol) and (not venue or item.exchange == venue)
                    and (not exchange_symbol or name == exchange_symbol)
                    and (not product or item.product == product)]
        elif command == "DEPTH":
            symbol, venue = filters
            data = [(name, exchange.instruments[name].exchange,
                     "0" if quote.bid is None else str(quote.bid),
                     "0" if quote.ask is None else str(quote.ask),
                     str(quote.last), str(quote.lower), str(quote.upper), str(quote.bid_volume),
                     str(quote.ask_volume), quote.time)
                    for name, quote in sorted(exchange.quotes.items())
                    if (not symbol or name == symbol)
                    and (not venue or exchange.instruments[name].exchange == venue)]
            require(data, "5", "No market data configured")
        else:
            broker, investor, symbol, venue, key, since, until = (filters + [""] * 7)[:7]
            self.check_identity(broker, investor, optional=True)
            if command == "POSITIONS":
                data = self.position_rows(symbol, venue)
            else:
                orders = command == "ORDERS"
                records = ([order.row() for order in self.account.orders.values()]
                           if orders else self.account.trades)
                key_column, time_column = (3, 11) if orders else (4, 9)
                data = [row for row in records if (not symbol or row[0] == symbol)
                        and (not venue or row[1] == venue) and (not key or row[key_column] == key)
                        and (not since or row[time_column] >= since) and (not until or row[time_column] <= until)]
        return rows(command, id_, data)

    def market_command(self, command, args):
        exchange = self.exchange
        id_ = args[0]
        previous = exchange.day
        if command == "STEP":
            advanced = exchange.step()
            response = ("STEP", id_, str(exchange.cursor), exchange.day, "OK" if advanced else "EOF")
            logger.debug("step cursor=%d day=%s status=%s peer=%s",
                         exchange.cursor, exchange.day, response[4], self.peer)
        else:
            try:
                day = trading_day(args[1])
                if command == "TICK":
                    symbol = args[2]
                    require(symbol in exchange.instruments, "5", "Unknown instrument")
                    values = args[3:]
                    require(all(request_id(value) for value in values[5:7]), "1", "Invalid quote volume")
                    row = dict(zip(("bid", "ask", "last", "lower", "upper", "bid_volume", "ask_volume", "time"),
                                   values[:5] + [int(value) for value in values[5:7]] + values[7:]))
                    exchange.tick(day, symbol, parse_quote(symbol, exchange.instruments[symbol], row))
                    logger.debug("tick day=%s symbol=%s bid=%s ask=%s last=%s peer=%s",
                                 day, symbol, values[0], values[1], values[2], self.peer)
                else:
                    exchange.roll(day)
            except RequestError:
                raise
            except ValueError as error:
                raise RequestError("1", str(error)) from error
            response = (command, id_, day)
        if exchange.day != previous:
            logger.info("day_roll from=%s to=%s peer=%s", previous, exchange.day, self.peer)
            exchange.notify(None, "DAY", (exchange.day,))
        return [response]

    def funds_command(self, command, args):
        id_, broker, user, *extra = args
        self.validate_identifiers(broker, user)
        identity = (broker, user)
        if extra:
            require(PRICE.fullmatch(extra[0]), "1", "Invalid amount")
            amount = Decimal(extra[0])
        else:
            amount = None
        if command == "DEPOSIT":
            delta, funds = self.exchange.deposit(identity, amount)
        elif command == "WITHDRAW":
            delta, funds = self.exchange.withdraw(identity, amount)
        else:
            delta, funds = self.exchange.reset_funds(identity, amount)
        balance, available, margin, _, _, _, _, _, pre_balance = funds
        logger.info("funds_adjust op=%s broker=%s user=%s delta=%s balance=%s available=%s peer=%s",
                    command.lower(), broker, user, format(delta, ".2f"),
                    format(balance, ".2f"), format(available, ".2f"), self.peer)
        return [(command, id_, broker, user,
                 format(delta, ".2f"), format(balance, ".2f"),
                 format(available, ".2f"), format(margin, ".2f"),
                 format(pre_balance, ".2f"))]

    def advance(self, expected, next_state):
        require(self.state == expected, "2", "Unexpected session state")
        self.state = next_state

    @staticmethod
    def validate_identifiers(*fields):
        require(all(IDENTIFIER.fullmatch(item) for item in fields), "1", "Invalid identifier")

    def check_identity(self, broker, investor, optional=False):
        require(self.identity is not None, "2", "Authentication required")
        for value, expected in zip((broker, investor), self.identity):
            if value or not optional:
                self.validate_identifiers(value)
                require(value == expected, "3", "Identity mismatch")

    def _position_metrics(self, symbol, side, pos):
        if not pos.volume or pos.basis is None:
            return Decimal(0), Decimal(0), Decimal(0), Decimal(0)
        instrument = self.exchange.instruments[symbol]
        units = pos.volume * instrument.multiplier
        pos_cost = pos.basis * units
        open_basis = pos.open_basis if pos.open_basis is not None else pos.basis
        open_cost = open_basis * units
        use_margin = pos_cost * instrument.margin_rate
        mark = self.exchange.marks.get(symbol, pos.basis)
        profit = (mark - pos.basis) * units * (1 if side == "2" else -1)
        return pos_cost, open_cost, use_margin, profit

    def position_rows(self, symbol_filter, exchange_filter):
        data = []
        positions = self.account.positions
        pairs = sorted({(symbol, side) for symbol, side, _ in positions})
        for symbol, side in pairs:
            venue = self.exchange.instruments[symbol].exchange
            if (symbol_filter and symbol != symbol_filter) or (exchange_filter and venue != exchange_filter):
                continue
            today = positions.get((symbol, side, "1"), Position())
            yesterday = positions.get((symbol, side, "2"), Position())
            td_metrics = self._position_metrics(symbol, side, today)
            yd_metrics = self._position_metrics(symbol, side, yesterday)
            if venue in SPLIT_EXCHANGES:
                buckets = (
                    ("1", today.volume, 0, today.frozen, td_metrics),
                    ("2", 0, yesterday.volume, yesterday.frozen, yd_metrics),
                )
            else:
                merged = tuple(a + b for a, b in zip(td_metrics, yd_metrics))
                buckets = (("1", today.volume, yesterday.volume, today.frozen + yesterday.frozen, merged),)
            for date, td, yd, frozen, metrics in buckets:
                if td + yd:
                    data.append((symbol, venue, side, date, str(td + yd), str(td), str(yd), str(frozen),
                                 *(format(amount, ".2f") for amount in metrics)))
        return data

    def insert(self, id_, symbol, ref, direction, offset, price, volume,
               price_type="2", tif="3", volume_condition="1", condition="1", stop_price="0"):
        exchange = self.exchange
        account = self.account
        instrument = exchange.instruments.get(symbol)
        require(instrument is not None, "5", "Unknown instrument")
        require(ORDER_REF.fullmatch(ref), "1", "Invalid order reference")
        require(direction in ("0", "1") and offset in ("0", "1", "3", "4"),
                "1", "Unsupported direction or offset")
        require(price_type in ("1", "2", "4") and tif in ("1", "3") and volume_condition in ("1", "3")
                and (tif == "1" or (price_type == "2" and volume_condition == "1")),
                "1", "Unsupported order type")
        require(PRICE.fullmatch(stop_price), "1", "Invalid stop price")
        stop = Decimal(stop_price)
        if condition == "1":
            require(not stop, "1", "Immediate order stop price must be zero")
        else:
            require(condition in LAST_PRICE_TRIGGERS and tif == "3", "1", "Unsupported trigger condition")
            require(stop > 0 and stop % instrument.tick == 0, "1", "Invalid stop price")
        require(request_id(volume) and int(volume) > 0, "1", "Invalid volume")
        ref_int = int(ref)
        require(account.find_by_ref(self.front_id, self.session_id, ref_int) is None,
                "4", "Duplicate order reference")
        quote = exchange.quotes.get(symbol)
        if price_type == "2":
            require(PRICE.fullmatch(price) and Decimal(price) > 0, "1", "Invalid limit price")
            limit = Decimal(price)
            require(limit % instrument.tick == 0, "1", "Limit price is off tick")
            require(not quote or quote.lower <= limit <= quote.upper, "1", "Limit price outside daily limits")
            risk_price = limit
        else:
            require(PRICE.fullmatch(price) and Decimal(price) == 0, "1", "Market/last-price order price must be zero")
            require(quote is not None, "5", "No market data configured")
            if price_type == "1":
                opposite = quote.ask if direction == "0" else quote.bid
                risk_price = opposite if opposite is not None else quote.last
            else:
                risk_price = quote.last

        order = Order(symbol, instrument.exchange, ref, str(exchange.next_system), direction, offset,
                      price, int(volume), id_, quote.time if quote else clock_time(), exchange.day,
                      self.session_id, price_type, tif, volume_condition,
                      condition=condition, stop_price=stop_price, front_id=self.front_id, submit_status="3")
        if offset == "0":
            order.margin_unit = risk_price * instrument.multiplier * instrument.margin_rate
            require(account.funds(exchange)[1] >= order.volume * (order.margin_unit + instrument.open_fee),
                    "6", "Insufficient available funds")
            held = sum(account.positions.get((symbol, order.open_side, date), Position()).volume
                       for date in ("1", "2"))
            require(held + order.volume <= MAX_INT, "6", "Position size overflow")
        else:
            account.reserve(order)
        exchange.next_system += 1
        if condition == "1":
            exchange.queue_order(order)
        else:
            order.status = "b"
        account.orders[order.sysid] = order
        exchange.track_order(self.identity, order)
        submitted = order.submitted_row()
        accepted = order.row()
        exchange.notify(self.identity, "ACK", submitted)
        exchange.notify(self.identity, "ORDER", accepted)
        exchange.match(symbol)
        if tif == "1" and order.status in LIVE:
            exchange.release_order(self.identity, order, ioc=True)
            exchange.notify(self.identity, "ORDER", order.row())
        logger.info("order_insert broker=%s user=%s ref=%s sysid=%s symbol=%s dir=%s offset=%s price=%s vol=%d status=%s",
                    self.identity[0], self.identity[1], ref, order.sysid, symbol, direction, offset,
                    price, order.volume, order.status)
        return [("ORDER", id_, *submitted)]

    def cancel(self, id_, front_id, session_id, ref, venue, sysid):
        if sysid:
            require(ORDER_REF.fullmatch(sysid), "1", "Invalid order identifier")
            require(venue and re.fullmatch(r"[A-Z0-9]{1,8}", venue), "1", "ExchangeID required with OrderSysID")
            order = self.account.orders.get(sysid)
            require(order is not None and order.exchange == venue, "4", "Order not found")
            if ref:
                require(ORDER_REF.fullmatch(ref), "1", "Invalid order identifier")
                require(int(order.ref) == int(ref), "4", "Order not found")
                if front_id and front_id != "0":
                    require(order.front_id == front_id, "4", "Order not found")
                if session_id and session_id != "0":
                    require(order.session == session_id, "4", "Order not found")
        else:
            require(ref and ORDER_REF.fullmatch(ref), "1", "Invalid order identifier")
            require(request_id(front_id) and int(front_id) > 0
                    and request_id(session_id) and int(session_id) > 0,
                    "1", "FrontID and SessionID required with OrderRef")
            order = self.account.find_by_ref(front_id, session_id, int(ref))
            require(order is not None, "4", "Order not found")
            if venue:
                require(order.exchange == venue, "4", "Order not found")
        require(order.status in LIVE, "4", "Order is no longer open")
        self.exchange.release_order(self.identity, order)
        record = order.row()
        self.exchange.notify(self.identity, "ACK", record)
        logger.info("order_cancel broker=%s user=%s ref=%s sysid=%s symbol=%s traded=%d",
                    self.identity[0], self.identity[1], order.ref, order.sysid, order.symbol, order.traded)
        return ("ORDER", id_, *record)

    def handle(self, line):
        fields = line.split("\t")
        command, *args = fields
        req_id = args[0] if command != "HELLO" and args and request_id(args[0]) else "0"
        safe_command = command if re.fullmatch(r"[A-Z]{1,24}", command) else "UNKNOWN"
        state, session_id, private_mode = self.state, self.session_id, self.private_mode
        try:
            require(all(char == "\t" or " " <= char <= "~" for char in line), "1", "Invalid characters")
            require(command in ARG_COUNTS, "1", "Unknown command")
            require(len(args) in ARG_COUNTS[command], "1", "Wrong number of fields")
            require(command == "HELLO" or request_id(args[0]), "1", "Invalid request ID")
            with self.exchange.transaction(command in MUTATING):
                responses = self.command(command, args)
                events = tuple(self.exchange.events)
            for identity, kind, record in events:
                if kind == "TRADE":
                    logger.info("trade broker=%s user=%s trade_id=%s sysid=%s symbol=%s price=%s vol=%s",
                                identity[0], identity[1], record[4], record[3], record[0], record[7], record[8])
            return responses, events
        except RequestError as error:
            logger.warning("request_error cmd=%s req_id=%s code=%s msg=%s peer=%s",
                           safe_command, req_id, error.code, error, self.peer)
            return [("ERROR", req_id, safe_command, error.code, str(error))], ()
        except sqlite3.Error as error:
            self.state, self.session_id, self.private_mode = state, session_id, private_mode
            logger.error("persist_error cmd=%s req_id=%s err=%s peer=%s",
                         safe_command, req_id, error, self.peer)
            return [("ERROR", req_id, safe_command, "7", "Paper state could not be saved")], ()


class PaperServer:
    """Wrap an asyncio.Server so shutdown closes active clients, QuestDB sync, WebUI, and SQLite DB."""

    def __init__(self, server, exchange, clients, web_server=None, questdb_sync=None):
        self._server = server
        self.exchange = exchange
        self._clients = clients
        self.web = web_server
        self.questdb = questdb_sync

    @property
    def sockets(self):
        return self._server.sockets

    def close(self):
        self._server.close()
        for writer in list(self._clients.values()):
            if not writer.is_closing():
                writer.close()

    async def wait_closed(self):
        try:
            if self.questdb is not None:
                try:
                    await self.questdb.close()
                finally:
                    self.questdb = None
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            except asyncio.TimeoutError:
                for writer in list(self._clients.values()):
                    writer.transport.abort()
                await self._server.wait_closed()
        finally:
            if self.web is not None:
                try:
                    await self.web.close()
                finally:
                    self.web = None
            try:
                self.exchange.flush_if_dirty()
            except sqlite3.Error as error:
                logger.error("shutdown_flush_error err=%s", error)
            self.exchange.close()

    async def serve_forever(self):
        await self._server.serve_forever()

    async def __aenter__(self):
        await self._server.__aenter__()
        return self

    async def __aexit__(self, *exc):
        self.close()
        await self.wait_closed()
        return False


def write_rows(writer, responses, peer="unknown"):
    if responses and not writer.is_closing():
        if writer.transport.get_write_buffer_size() >= MAX_PUSH_BUFFER:
            logger.warning("push_buffer_overflow peer=%s", peer)
            writer.transport.abort()
            return
        writer.write("".join("\t".join(response) + "\n" for response in responses).encode("ascii"))


async def start_server(port=DEFAULT_PORT, market=None, *, host=DEFAULT_HOST, state_path=None,
                       replay=(), control_token=None, web_port=None, web_host=None,
                       questdb_url=None, questdb_interval=1.0, questdb_instrument_interval=300.0):
    if questdb_url and replay:
        raise ValueError("questdb_url and replay cannot be used together")
    exchange = Exchange(Market() if market is None else market, state_path, replay)
    clients = {}
    started_at = time.monotonic()

    def server_stats():
        return int(time.monotonic() - started_at), len(clients)

    def broadcast_events(events, source_session=None):
        for identity, kind, record in events:
            if source_session is None and kind == "TRADE":
                logger.info("trade broker=%s user=%s trade_id=%s sysid=%s symbol=%s price=%s vol=%s",
                            identity[0], identity[1], record[4], record[3], record[0], record[7], record[8])
            elif source_session is None and kind == "DAY":
                logger.info("day_roll to=%s source=questdb", record[0])
            for peer_session, target in list(clients.items()):
                if kind == "DAY":
                    if peer_session.state in ("logged_in", "settled"):
                        write_rows(target, [("DAY", "", *record)], peer_session.peer)
                elif peer_session.identity == identity and peer_session.state in ("logged_in", "settled"):
                    if kind == "TRADE":
                        write_rows(target, [(kind, *record)], peer_session.peer)
                    elif kind != "ACK" or peer_session is not source_session:
                        write_rows(target, [("ORDER", "", *record)], peer_session.peer)

    async def serve_client(reader, writer):
        peer = _format_peer(writer.get_extra_info("peername"))
        session = Session(exchange, server_stats=server_stats, peer=peer, control_token=control_token)
        clients[session] = writer
        logger.debug("client_connect peer=%s clients=%d", peer, len(clients))
        try:
            while True:
                try:
                    line = await reader.readuntil(b"\n")
                except asyncio.IncompleteReadError:
                    break
                except asyncio.LimitOverrunError:
                    logger.warning("oversized_line peer=%s", peer)
                    writer.write(b"ERROR\t0\tUNKNOWN\t1\tLine too long\n")
                    await writer.drain()
                    break
                text = line[:-1].removesuffix(b"\r").decode("ascii", errors="replace")
                responses, events = session.handle(text)
                write_rows(writer, responses, peer)
                broadcast_events(events, source_session=session)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            clients.pop(session, None)
            logger.debug("client_disconnect peer=%s clients=%d", peer, len(clients))
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    questdb_sync = None
    if questdb_url:
        from .questdb import QuestDBSync

        questdb_sync = QuestDBSync(
            questdb_url,
            exchange,
            on_events=lambda events: broadcast_events(events, source_session=None),
            interval=questdb_interval,
            instrument_interval=questdb_instrument_interval,
        )
        try:
            await questdb_sync.sync_initial()
        except Exception as error:
            logger.warning("questdb_initial_failed url=%s err=%s", questdb_url, error)

    try:
        server = await asyncio.start_server(serve_client, host, port, limit=MAX_LINE)
    except Exception:
        if questdb_sync is not None:
            await questdb_sync.close()
        exchange.close()
        raise
    web_server = None
    if web_port is not None:
        from .web import start_web_server

        try:
            web_server = await start_web_server(
                exchange,
                server_stats,
                host=host if web_host is None else web_host,
                port=web_port,
            )
        except Exception:
            if questdb_sync is not None:
                await questdb_sync.close()
            server.close()
            await server.wait_closed()
            exchange.close()
            raise
    if questdb_sync is not None:
        questdb_sync.start()
    return PaperServer(server, exchange, clients, web_server=web_server, questdb_sync=questdb_sync)


async def serve(port, market, state_path=None, replay=(), *, host=DEFAULT_HOST, control_token=None,
                web_port=None, web_host=None, questdb_url=None, questdb_interval=1.0,
                questdb_instrument_interval=300.0):
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    stop_reason = []

    def request_stop(sig):
        if not stop_event.is_set():
            stop_reason.append(sig.name)
            stop_event.set()

    installed = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_stop, sig)
            installed.append(sig)
        except NotImplementedError:
            pass

    try:
        async with await start_server(port, market, host=host, state_path=state_path,
                                      replay=replay, control_token=control_token,
                                      web_port=web_port, web_host=web_host,
                                      questdb_url=questdb_url, questdb_interval=questdb_interval,
                                      questdb_instrument_interval=questdb_instrument_interval) as server:
            bound_host, bound_port = server.sockets[0].getsockname()[:2]
            if bound_host not in ("127.0.0.1", "::1", "localhost") and not control_token:
                logger.warning("control_unauthenticated host=%s hint=set --control-token or PAPERCTP_CONTROL_TOKEN",
                               bound_host)
            logger.info("listening host=%s port=%d day=%s state=%s replay_events=%d control_auth=%s web=%s questdb=%s",
                        bound_host, bound_port, server.exchange.day,
                        state_path or "memory", len(server.exchange.replay),
                        "token" if control_token else "open",
                        server.web.url if server.web is not None else "disabled",
                        questdb_url or "disabled")
            await stop_event.wait()
            logger.info("shutdown signal=%s", stop_reason[0] if stop_reason else "stop")
        logger.info("stopped")
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--web-host", help="Bind address for read-only WebUI (default: same as --host)")
    parser.add_argument("--web-port", type=int, help="Enable read-only WebUI HTTP server on this port (e.g. 18615)")
    parser.add_argument("--market", help="JSON contract, quote and starting-position fixture")
    parser.add_argument("--state", help="SQLite state file for one paper server")
    parser.add_argument("--replay", help="JSONL tick/day events advanced with STEP")
    parser.add_argument("--questdb",
                        help="QuestDB HTTP URL for ctp_instrument/ctp_tick sync (default: PAPERCTP_QUESTDB_URL)")
    parser.add_argument("--questdb-interval", type=float, default=1.0,
                        help="QuestDB tick poll interval in seconds (default: 1.0)")
    parser.add_argument("--questdb-instrument-interval", type=float, default=300.0,
                        help="QuestDB instrument/limit refresh interval in seconds (default: 300.0)")
    parser.add_argument("--control-token",
                        help="Require CTL token before write control commands (default: PAPERCTP_CONTROL_TOKEN)")
    parser.add_argument("--log-level", choices=("debug", "info", "warn", "warning", "error", "off"),
                        help="Log level (default: PAPERCTP_LOG_LEVEL or info)")
    parser.add_argument("--log-format", choices=("auto", "text", "journal"),
                        help="Log format (default: PAPERCTP_LOG_FORMAT or auto)")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.web_port is not None and not 0 <= args.web_port <= 65535:
        parser.error("--web-port must be between 0 and 65535")
    if args.questdb_interval <= 0:
        parser.error("--questdb-interval must be positive")
    if args.questdb_instrument_interval <= 0:
        parser.error("--questdb-instrument-interval must be positive")
    questdb_url = args.questdb if args.questdb is not None else os.environ.get("PAPERCTP_QUESTDB_URL")
    if questdb_url == "":
        questdb_url = None
    if questdb_url is not None and not questdb_url.startswith(("http://", "https://")):
        parser.error("--questdb must start with http:// or https://")
    if questdb_url and args.replay:
        parser.error("--questdb and --replay cannot be used together")
    control_token = args.control_token if args.control_token is not None else os.environ.get("PAPERCTP_CONTROL_TOKEN")
    if control_token == "":
        control_token = None
    if control_token is not None and not all(" " <= char <= "~" for char in control_token):
        parser.error("--control-token must contain printable ASCII characters without tabs or newlines")
    try:
        configure_logging(args.log_level, args.log_format)
        market = Market.load(args.market) if args.market else Market()
        replay = load_replay(args.replay, market) if args.replay else ()
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f"error: could not load paper simulator configuration: {error}", file=sys.stderr)
        raise SystemExit(1) from None
    try:
        asyncio.run(serve(args.port, market, args.state, replay, host=args.host,
                          control_token=control_token, web_port=args.web_port, web_host=args.web_host,
                          questdb_url=questdb_url, questdb_interval=args.questdb_interval,
                          questdb_instrument_interval=args.questdb_instrument_interval))
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, sqlite3.Error) as error:
        logger.error("startup_or_io_error err=%s", error)
        raise SystemExit(1) from None
    except Exception:
        logger.exception("fatal_server_error")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
