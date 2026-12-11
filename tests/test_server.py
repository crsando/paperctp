"""Exercise the paper simulator over its loopback TCP protocol."""

import asyncio
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from paperctp.exchange import load_replay
from paperctp.market import Market, parse_quote
from paperctp.server import MAX_LINE, start_server

ROOT = Path(__file__).resolve().parent.parent
LOOPBACK = "127.0.0.1"


class PaperServerCase(unittest.IsolatedAsyncioTestCase):
    market = None

    async def asyncSetUp(self):
        self.server = await start_server(0, self.market, host=LOOPBACK)
        self.addAsyncCleanup(self.stop_server)
        self.reader, self.writer = await self.connect()

    async def stop_server(self):
        self.server.close()
        await self.server.wait_closed()

    async def connect(self):
        host, port = self.server.sockets[0].getsockname()
        self.assertEqual(host, LOOPBACK)
        reader, writer = await asyncio.open_connection(host, port)
        self.addAsyncCleanup(self.close_client, writer)
        return reader, writer

    @staticmethod
    async def close_client(writer):
        writer.close()
        await writer.wait_closed()

    async def request(self, *fields, connection=None):
        reader, writer = connection or (self.reader, self.writer)
        writer.write(("\t".join(fields) + "\n").encode("ascii"))
        await writer.drain()
        return await self.receive(reader)

    async def receive(self, reader=None):
        line = await asyncio.wait_for((reader or self.reader).readline(), 2)
        self.assertTrue(line.endswith(b"\n"))
        return line[:-1].decode("ascii").split("\t")

    async def query(self, command, *fields):
        row = await self.request(command, "99", *fields)
        result = []
        if row == ["EMPTY", "99", command]:
            return result
        while True:
            self.assertEqual(row[:2], [command, "99"])
            result.append(row[3:])
            if row[2] == "1":
                return result
            self.assertEqual(row[2], "0")
            row = await self.receive()

    async def login(self, connection=None, *, broker="9999", user="paper", max_ref="0"):
        self.assertEqual(await self.request("HELLO", "2", connection=connection), ["OK"])
        auth = ["AUTH", "1", broker, user, "paper-app"]
        self.assertEqual(await self.request(*auth, connection=connection), auth)
        login = await self.request("LOGIN", "2", broker, user, connection=connection)
        self.assertEqual(login[:4], ["LOGIN", "2", broker, user])
        day, front, session, reported_ref = login[4:]
        self.assertRegex(day, r"^[0-9]{8}$")
        self.assertGreater(int(front), 0)
        self.assertGreater(int(session), 0)
        self.assertEqual(reported_ref, max_ref)
        settle = await self.request("SETTLE", "3", broker, user, connection=connection)
        self.assertEqual(settle[:5], ["SETTLE", "3", broker, user, day])
        self.assertRegex(settle[5], r"^[0-9]{2}:[0-9]{2}:[0-9]{2}$")
        self.assertEqual(len(settle), 6)
        return session


class PaperServerTest(PaperServerCase):
    async def test_order_lifecycle(self):
        await self.login()
        account = await self.request("ACCOUNT", "4", "9999", "paper")
        self.assertEqual(account[:4], ["ACCOUNT", "4", "9999", "paper"])
        self.assertEqual(len(account), 13)
        balance, available = map(float, account[4:6])
        self.assertGreater(available, 0)
        self.assertLessEqual(available, balance)
        for command in ("POSITIONS", "ORDERS", "TRADES"):
            self.assertEqual(await self.request(command, "5"), ["EMPTY", "5", command])
        self.assertEqual(await self.query("INSTRUMENT", "rb2701"),
                         [["rb2701", "SHFE", "rb", "1", "10"]])
        self.assertEqual(await self.query("INSTRUMENT", "missing"), [])
        self.assertEqual((await self.request("DEPTH", "6", "rb2701", ""))[:4],
                         ["ERROR", "6", "DEPTH", "5"])
        order = await self.request("INSERT", "7", "rb2701", "0001", "0", "0", "3500", "2")
        self.assertEqual(len(order), 21)
        sysid = order[5]
        self.assertTrue(sysid.isdecimal())
        self.assertEqual(order[:13], ["ORDER", "7", "rb2701", "SHFE", "0001", sysid,
                                      "0", "0", "3500", "2", "0", "3", "7"])
        self.assertEqual(order[16:], ["2", "3", "1", "1", "0"])
        self.assertEqual(await self.query("ORDERS"), [order[2:]])
        self.assertEqual(len(self.server.exchange.active_orders["rb2701"]), 1)
        canceled = await self.request("CANCEL", "8", "", sysid)
        self.assertEqual(canceled, ["ORDER", "8", *order[2:11], "5", *order[12:]])
        self.assertEqual(self.server.exchange.active_orders, {})
        self.assertEqual((await self.request("CANCEL", "9", "0001", sysid))[:3],
                         ["ERROR", "9", "CANCEL"])

    async def test_bad_requests_preserve_session_and_order(self):
        self.assertEqual((await self.request("LOGIN", "11", "9999", "paper"))[:3],
                         ["ERROR", "11", "LOGIN"])
        await self.login()
        self.assertEqual((await self.request("ACCOUNT", "12", "9999", "other"))[:3],
                         ["ERROR", "12", "ACCOUNT"])
        for fields in (
            ("INSERT", "13", "rb2701", "1", "0", "0", "NaN", "1"),
            ("INSERT", "13", "rb2701", "1", "0", "0", "-10", "1"),
            ("INSERT", "13", "rb2701", "1", "2", "0", "3500", "1"),
            ("INSERT", "13", "rb2701", "1", "", "0", "3500", "1"),
            ("INSERT", "13", "rb2701", "1", "0", "0", "3500", "0"),
            ("INSERT", "13", "rb2701", "1", "0", "0", "3500", "-2"),
            ("INSERT", "13", "rb2701", "1", "0", "0", "3500", "1", "extra"),
        ):
            self.assertEqual((await self.request(*fields))[:3], ["ERROR", "13", "INSERT"])
        self.assertEqual((await self.request("ORDERS", "2147483648"))[:3], ["ERROR", "0", "ORDERS"])
        order = await self.request("INSERT", "14", "rb2701", "1", "0", "0", "3500", "1")
        self.assertEqual(order[11], "3")
        duplicate = await self.request("INSERT", "15", "rb2701", "01", "0", "0", "3500", "1")
        self.assertEqual(duplicate[:3], ["ERROR", "15", "INSERT"])
        wrong_sysid = await self.request("CANCEL", "16", "1", str(int(order[5]) + 1))
        self.assertEqual(wrong_sysid[:3], ["ERROR", "16", "CANCEL"])
        self.assertEqual((await self.request("CANCEL", "17", "1", order[5]))[11], "5")

    async def test_account_sharing_and_broker_isolation(self):
        first_session = await self.login()
        order = await self.request("INSERT", "4", "rb2701", "1", "0", "0", "3500", "1")
        second = await self.connect()
        self.assertNotEqual(await self.login(second, max_ref="1"), first_session)
        other = await self.connect()
        await self.login(other, broker="8888")
        self.assertEqual(await self.request("ORDERS", "5", connection=other), ["EMPTY", "5", "ORDERS"])
        self.assertEqual((await self.request("CANCEL", "6", "1", order[5], connection=other))[:3],
                         ["ERROR", "6", "CANCEL"])
        self.assertEqual((await self.request("CANCEL", "7", "1", order[5], connection=second))[11], "5")
        self.assertEqual((await self.receive())[0:2], ["ORDER", ""])

    async def test_malformed_and_oversized_frames(self):
        self.writer.write(b"HE")
        await self.writer.drain()
        self.writer.write(b"LLO\nAUTH\t1\t9999\tpa\xffper\tapp\nAUTH\t2\t9999\tpaper\tapp\n")
        await self.writer.drain()
        self.assertEqual(await asyncio.wait_for(self.reader.readline(), 2), b"OK\n")
        self.assertTrue((await asyncio.wait_for(self.reader.readline(), 2)).startswith(b"ERROR\t1\tAUTH\t"))
        self.assertEqual(await asyncio.wait_for(self.reader.readline(), 2), b"AUTH\t2\t9999\tpaper\tapp\n")

        self.writer.write(b"x" * (MAX_LINE + 1) + b"\n")
        await self.writer.drain()
        self.assertTrue((await asyncio.wait_for(self.reader.readline(), 2)).startswith(b"ERROR\t0\tUNKNOWN\t"))
        self.assertEqual(await asyncio.wait_for(self.reader.readline(), 2), b"")
        self.assertEqual(await self.request("HELLO", connection=await self.connect()), ["OK"])


class MatchingTest(PaperServerCase):
    market = Market.load(ROOT / "fixtures" / "demo_market.json")

    async def insert(self, ref, direction, offset, price, volume, symbol="rb2701", fill=None):
        accepted = await self.request("INSERT", ref, symbol, ref, direction, offset, price, volume)
        self.assertEqual(accepted[0], "ORDER")
        self.assertEqual(accepted[10:12], ["0", "3"])
        if fill is None:
            return accepted
        trade = await self.receive()
        self.assertEqual(trade[0:5], ["TRADE", *accepted[2:6]])
        self.assertEqual(trade[6:10], [direction, offset, *fill])
        self.assertEqual(len(trade), 12)
        updated = await self.receive()
        self.assertEqual(updated[2:10], accepted[2:10])
        self.assertEqual(updated[10:12], [fill[1], "0" if fill[1] == volume else "1"])
        return updated

    async def test_catalog_depth_and_filters(self):
        await self.login()
        catalog = await self.query("INSTRUMENT", "")
        self.assertIn(["m2701", "DCE", "m", "1", "10"], catalog)
        self.assertGreater(len(catalog), 2)
        self.assertEqual(await self.query("INSTRUMENT", "", "SHFE", "", "rb"),
                         [["rb2701", "SHFE", "rb", "1", "10"]])
        self.assertEqual(await self.query("DEPTH", "rb2701", "SHFE"),
                         [["rb2701", "SHFE", "3500", "3501", "3500", "3300", "3700", "4", "2", "09:30:00"]])
        for price in ("3500.5", "3701"):
            rejected = await self.request("INSERT", "4", "rb2701", "1", "0", "0", price, "1")
            self.assertEqual(rejected[:4], ["ERROR", "4", "INSERT", "1"])
        self.assertEqual(await self.query("ORDERS"), [])

    async def test_partial_open_close_today_and_yesterday(self):
        await self.login()
        order = await self.insert("5", "0", "0", "3502", "3", fill=("3501", "2"))
        self.assertEqual((await self.query("DEPTH", "rb2701", ""))[0][8], "0")
        await self.insert("6", "0", "0", "3502", "1")  # Ask liquidity is exhausted.
        self.assertEqual((await self.request("CANCEL", "7", "", order[5]))[10:12], ["2", "5"])
        await self.insert("8", "1", "3", "3499", "2", fill=("3500", "2"))
        await self.insert("9", "1", "4", "3499", "1", fill=("3500", "1"))
        self.assertEqual(await self.query("POSITIONS", "9999", "paper", "rb2701", "SHFE"),
                         [["rb2701", "SHFE", "2", "2", "1", "0", "1", "0"]])
        self.assertEqual([row[9] for row in await self.query("ORDERS")], ["5", "3", "0", "0"])
        self.assertEqual(len(self.server.exchange.active_orders["rb2701"]), 1)
        trades = await self.query("TRADES", "9999", "paper", "rb2701", "SHFE", "", "", "")
        self.assertEqual([(row[6], row[7], row[8]) for row in trades],
                         [("0", "3501", "2"), ("3", "3500", "2"), ("4", "3500", "1")])
        self.assertEqual(len({row[4] for row in trades}), 3)
        self.assertEqual(await self.query("TRADES", "", "", "m2701", "", "", "", ""), [])

    async def test_short_open_and_split_exchange_generic_close(self):
        await self.login()
        await self.insert("5", "1", "0", "3500", "2", fill=("3500", "2"))
        self.assertEqual((await self.query("POSITIONS", "", "", "rb2701", ""))[1],
                         ["rb2701", "SHFE", "3", "1", "2", "2", "0", "0"])
        rejected = await self.request("INSERT", "6", "rb2701", "6", "0", "1", "3501", "1")
        self.assertEqual(rejected[:4], ["ERROR", "6", "INSERT", "6"])
        await self.insert("7", "0", "3", "3501", "2", fill=("3501", "2"))
        await self.insert("8", "1", "1", "3500", "2", fill=("3500", "2"))
        self.assertEqual(await self.query("POSITIONS", "", "", "rb2701", ""), [])
        self.assertEqual(self.server.exchange.active_orders, {})

    async def test_partial_close_freeze_release_and_user_isolation(self):
        await self.login()
        close = await self.insert("5", "0", "1", "2901", "3", symbol="m2701", fill=("2901", "2"))
        filters = ("9999", "paper", "m2701", "DCE")
        expected = ["m2701", "DCE", "3", "1", "1", "1", "0"]
        self.assertEqual(await self.query("POSITIONS", *filters), [[*expected, "1"]])
        rejected = await self.request("INSERT", "6", "m2701", "6", "0", "3", "2901", "1")
        self.assertEqual(rejected[:4], ["ERROR", "6", "INSERT", "6"])
        self.assertEqual((await self.request("CANCEL", "7", "", close[5]))[10:12], ["2", "5"])
        self.assertEqual(await self.query("POSITIONS", *filters), [[*expected, "0"]])
        second = await self.connect()
        await self.login(second, user="other")
        initial = await self.request("POSITIONS", "8", "9999", "other", *filters[2:], connection=second)
        self.assertEqual(initial[3:], ["m2701", "DCE", "3", "1", "3", "1", "2", "0"])
        self.assertEqual(await self.request("TRADES", "9", connection=second), ["EMPTY", "9", "TRADES"])


class ReplayAccountingTest(PaperServerCase):
    day = "20270104"
    next_day = "20270105"
    symbol = "rb2701"

    async def asyncSetUp(self):
        self.market = Market(day=self.day, starting_cash=Decimal(1000))
        instrument = self.market.instruments[self.symbol]
        self.market.instruments[self.symbol] = replace(instrument, open_fee=Decimal(2),
                                                       close_fee=Decimal(3), close_today_fee=Decimal(5))
        self.market.quotes[self.symbol] = parse_quote(self.symbol, instrument, self.quote())
        await super().asyncSetUp()

    def quote(self, **changes):
        return dict({"symbol": self.symbol, "bid": 99, "ask": 101, "last": 100,
                     "lower": 80, "upper": 120, "bid_volume": 2, "ask_volume": 2,
                     "time": "09:00:00"}, **changes)

    async def tick(self, **changes):
        quote = self.quote(**changes)
        return await self.request("TICK", "40", self.day, self.symbol,
                                  *(str(quote[key]) for key in ("bid", "ask", "last", "lower", "upper",
                                                               "bid_volume", "ask_volume", "time")))

    async def order(self, ref, price, volume, *, direction="0", offset="0", extra=(), connection=None):
        return await self.request("INSERT", str(ref), self.symbol, str(ref), direction, offset,
                                  str(price), str(volume), *extra, connection=connection)

    async def fill(self, order, trade_number, price, size, traded, status, connection=None):
        reader = connection[0] if connection else None
        trade, updated = await self.receive(reader), await self.receive(reader)
        self.assertEqual(trade[:6], ["TRADE", *order[2:6], str(trade_number)])
        self.assertEqual(trade[8:10], [str(price), str(size)])
        self.assertEqual(updated[:6], ["ORDER", "", *order[2:6]])
        self.assertEqual(updated[10:12], [str(traded), status])
        return trade

    async def funds(self, *expected):
        response = await self.request("ACCOUNT", "9", "9999", "paper")
        self.assertEqual([Decimal(amount) for amount in response[4:]], list(expected))

    async def test_tick_validation_price_time_and_shared_liquidity(self):
        await self.login()
        other = await self.connect()
        await self.login(other, user="other")
        low = await self.order(9, 98, 1)
        first = await self.order(7, 100, 3, connection=other)
        tied = await self.order(2, 100, 1)
        for bad in ({"bid": 104}, {"bid": "99.5"}, {"ask_volume": "1.0"}, {"time": "24:00:00"}):
            self.assertEqual((await self.tick(**bad))[:4], ["ERROR", "40", "TICK", "1"])
        invalid = ("TICK", "41", self.next_day, self.symbol, "97", "98", "99", "80", "120", "2", "2", "09:00:01")
        self.assertEqual((await self.request(*invalid))[:4], ["ERROR", "41", "TICK", "1"])
        self.assertEqual((await self.tick(bid=97, ask=98, ask_volume=1, time="09:00:01"))[0], "TICK")
        await self.fill(first, 1, 98, 1, 1, "1", other)
        self.assertEqual((await self.query("DEPTH", self.symbol, ""))[0][8], "0")
        await self.tick(bid=97, ask=98, ask_volume=3, time="09:00:02")
        await self.fill(first, 2, 98, 2, 3, "0", other)
        await self.fill(tied, 3, 98, 1, 1, "0")
        await self.tick(bid=97, ask=98, ask_volume=5, time="09:00:03")
        await self.fill(low, 4, 98, 1, 1, "0")
        self.assertEqual((await self.query("DEPTH", self.symbol, ""))[0][8], "4")
        self.assertEqual(self.server.exchange.active_orders, {})

    async def test_funds_fees_mark_and_roll(self):
        await self.login()
        self.assertEqual((await self.order(15, 100, 100))[:4], ["ERROR", "15", "INSERT", "6"])
        open_order = await self.order(1, 100, 2)
        await self.funds(1000, 796, 0, 200, 0, 0, 0, 4, 1000)
        await self.tick(ask=100, last=102, ask_volume=1)
        await self.fill(open_order, 1, 100, 1, 1, "1")
        await self.funds(1018, 816, 100, 100, 2, 0, 20, 2, 1000)
        await self.tick(ask=100, last=104, ask_volume=1)
        await self.fill(open_order, 2, 100, 1, 2, "0")
        await self.funds(1076, 876, 200, 0, 4, 0, 80, 0, 1000)
        await self.tick(bid=103, ask=105, last=104, bid_volume=1)
        close = await self.order(2, 101, 1, direction="1", offset="3")
        await self.fill(close, 3, 103, 1, 1, "0")
        await self.funds(1061, 961, 100, 0, 9, 30, 40, 0, 1000)
        resting = await self.order(3, 110, 1, direction="1", offset="3")
        await self.funds(1061, 956, 100, 0, 9, 30, 40, 5, 1000)
        self.assertEqual(await self.request("DAY", "18", self.next_day), ["DAY", "18", self.next_day])
        expired = await self.receive()
        self.assertEqual(expired[5:6] + expired[11:12] + expired[14:15], [resting[5], "5", self.day])
        self.assertEqual(await self.receive(), ["DAY", "", self.next_day])
        await self.funds(1061, 957, 104, 0, 0, 0, 0, 0, 1061)
        self.assertEqual(await self.query("ORDERS"), [])
        self.assertEqual(await self.query("TRADES"), [])
        self.assertEqual((await self.query("POSITIONS"))[0][3:], ["2", "1", "0", "1", "0"])
        self.assertEqual((await self.request("DEPTH", "20", self.symbol, ""))[:4], ["ERROR", "20", "DEPTH", "5"])
        self.assertEqual((await self.request("DAY", "21", self.day))[:4], ["ERROR", "21", "DAY", "1"])
        self.day = self.next_day
        await self.tick(bid=106, ask=107, last=106)
        # OrderRef 1 can be reused on the new trading day without colliding with day 1.
        close = await self.order(1, 106, 1, direction="1", offset="1")
        trade = await self.fill(close, 4, 106, 1, 1, "0")
        self.assertEqual(trade[-1], self.next_day)
        await self.funds(1078, 1078, 0, 0, 3, 20, 0, 0, 1061)
        self.assertEqual(await self.query("POSITIONS"), [])

    async def test_ioc_fok_any_price_and_last_price(self):
        await self.login()
        self.assertEqual((await self.order(1, 0, 1, extra=("1", "3", "1")))[:4],
                         ["ERROR", "1", "INSERT", "1"])
        fok = await self.order(2, 101, 3, extra=("2", "1", "3"))
        expired = await self.receive()
        self.assertEqual(expired[5:6] + expired[10:12], [fok[5], "0", "4"])
        self.assertEqual((await self.query("DEPTH", self.symbol, ""))[0][8], "2")
        last = await self.order(3, 0, 1, extra=("4", "1", "1"))
        self.assertEqual(last[16:19], ["4", "1", "1"])
        self.assertEqual((await self.receive())[11], "4")
        market = await self.order(4, 0, 3, extra=("1", "1", "1"))
        await self.fill(market, 1, 101, 2, 2, "1")
        self.assertEqual((await self.receive())[10:12], ["2", "2"])
        await self.funds(976, 774, 202, 0, 4, 0, -20, 0, 1000)
        await self.tick(ask_volume=3)
        self.assertEqual(len(await self.query("TRADES")), 1)
        fok_fill = await self.order(5, 101, 3, extra=("2", "1", "3"))
        await self.fill(fok_fill, 2, 101, 3, 3, "0")
        self.assertEqual(self.server.exchange.active_orders, {})

    async def test_conditional_limit_uses_trigger_time_priority_and_reserves_funds(self):
        await self.login()
        conditional = ("2", "3", "1", "6", "105")
        self.assertEqual((await self.order(12, 100, 1, extra=("2", "3", "1", "6", "105.5")))[:4],
                         ["ERROR", "12", "INSERT", "1"])
        self.assertEqual((await self.order(12, 100, 1, extra=("2", "1", "1", "6", "105")))[:4],
                         ["ERROR", "12", "INSERT", "1"])
        dormant = await self.order(1, 100, 1, extra=conditional)
        self.assertEqual(dormant[11], "b")
        self.assertEqual(dormant[-2:], ["6", "105"])
        await self.funds(1000, 898, 0, 100, 0, 0, 0, 2, 1000)
        canceled = await self.order(2, 100, 1, extra=conditional)
        self.assertEqual((await self.request("CANCEL", "21", "", canceled[5]))[11], "5")
        queued = await self.order(3, 100, 1)
        await self.tick(ask=100, last=104, ask_volume=1)
        await self.fill(queued, 1, 100, 1, 1, "0")
        later = await self.order(4, 100, 1)
        await self.tick(ask=100, last=105, ask_volume=1)
        triggered = await self.receive()
        self.assertEqual(triggered[5:6] + triggered[11:12], [dormant[5], "3"])
        await self.fill(later, 2, 100, 1, 1, "0")
        await self.tick(ask=100, last=104, ask_volume=1)
        await self.fill(dormant, 3, 100, 1, 1, "0")
        self.assertEqual(self.server.exchange.active_orders, {})

    async def test_replay_cursor_and_live_close_restore_after_restart(self):
        with TemporaryDirectory(prefix=".paperctp-check-", dir=ROOT) as directory:
            path = Path(directory) / "paper.sqlite"
            replay_path = Path(directory) / "ticks.jsonl"
            replay = [dict(self.quote(ask=100, last=100, ask_volume=1), type="TICK", trading_day=self.day),
                      dict(self.quote(bid=110, ask=111, last=110), type="TICK", trading_day=self.day),
                      {"type": "DAY", "trading_day": self.next_day}]
            replay_path.write_text("\n".join(map(json.dumps, replay)), encoding="ascii")
            events = load_replay(replay_path, self.market)
            await self.close_client(self.writer)
            await self.stop_server()
            self.server = await start_server(0, self.market, host=LOOPBACK, state_path=path, replay=events)
            self.reader, self.writer = await self.connect()
            session = await self.login()
            open_order = await self.order(1, 100, 1)
            self.assertEqual(await self.request("STEP", "50"), ["STEP", "50", "1", self.day, "OK"])
            await self.fill(open_order, 1, 100, 1, 1, "0")
            close = await self.order(2, 110, 1, direction="1", offset="3")
            await self.funds(998, 893, 100, 0, 2, 0, 0, 5, 1000)
            await self.close_client(self.writer)
            await self.stop_server()
            self.server = await start_server(0, self.market, host=LOOPBACK, state_path=path, replay=events)
            self.reader, self.writer = await self.connect()
            self.assertNotEqual(await self.login(max_ref="2"), session)
            self.assertEqual(len(self.server.exchange.active_orders[self.symbol]), 1)
            self.assertEqual((await self.query("ORDERS"))[1][13], session)
            self.assertEqual((await self.query("POSITIONS"))[0][-1], "1")
            await self.funds(998, 893, 100, 0, 2, 0, 0, 5, 1000)
            self.assertEqual(await self.request("STEP", "51"), ["STEP", "51", "2", self.day, "OK"])
            await self.fill(close, 2, 110, 1, 1, "0")
            self.assertEqual(await self.query("POSITIONS"), [])
            await self.funds(1093, 1093, 0, 0, 7, 100, 0, 0, 1000)
            self.assertEqual(await self.request("STEP", "52"), ["STEP", "52", "3", self.next_day, "OK"])
            self.assertEqual(await self.receive(), ["DAY", "", self.next_day])
            await self.close_client(self.writer)
            await self.stop_server()
            self.server = await start_server(0, self.market, host=LOOPBACK, state_path=path, replay=events)
            self.reader, self.writer = await self.connect()
            await self.login(max_ref="0")
            self.assertEqual(await self.request("STEP", "53"), ["STEP", "53", "3", self.next_day, "EOF"])
            await self.funds(1093, 1093, 0, 0, 0, 0, 0, 0, 1093)
            settlements = await self.query("SETTLEMENTS", self.day)
            self.assertEqual(settlements[0][0], self.day)
            self.assertEqual(list(map(Decimal, settlements[0][1:])), [1093, 1093, 0, 0, 7, 100, 0, 0, 1000, 0])
            self.assertEqual(await self.query("ORDERS"), [])
            self.assertEqual(await self.query("TRADES"), [])

    async def test_state_conflict_rolls_back_in_memory_state(self):
        with TemporaryDirectory(prefix=".paperctp-check-", dir=ROOT) as directory:
            path = Path(directory) / "paper.sqlite"
            await self.close_client(self.writer)
            await self.stop_server()
            self.server = await start_server(0, self.market, host=LOOPBACK, state_path=path)
            self.reader, self.writer = await self.connect()
            await self.login()
            # Simulate another server bumping revision on disk.
            other = await start_server(0, self.market, host=LOOPBACK, state_path=path)
            try:
                other_conn = await asyncio.open_connection(*other.sockets[0].getsockname())
                try:
                    await self.login(other_conn, user="other")
                finally:
                    await self.close_client(other_conn[1])
            finally:
                other.close()
                await other.wait_closed()
            # Next mutating command on the stale server must fail with code 7 and roll back cleanly.
            failed = await self.order(1, 100, 1)
            self.assertEqual(failed[:4], ["ERROR", "1", "INSERT", "7"])
            self.assertEqual(await self.query("ORDERS"), [])
            self.assertEqual(self.server.exchange.active_orders, {})


if __name__ == "__main__":
    unittest.main()
