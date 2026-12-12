"""Exercise the paper simulator over its loopback TCP protocol."""

import asyncio
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from paperctp.exchange import Exchange, load_replay
from paperctp.market import Market, Position, parse_quote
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

    async def login(self, connection=None, *, broker="9999", user="paper", max_ref="0", private_mode=None):
        self.assertEqual(await self.request("HELLO", "3", connection=connection), ["OK"])
        auth = ["AUTH", "1", broker, user, "paper-app"]
        self.assertEqual(await self.request(*auth, connection=connection), auth)
        login_args = ["LOGIN", "2", broker, user]
        if private_mode is not None:
            login_args.append(private_mode)
        login = await self.request(*login_args, connection=connection)
        self.assertEqual(login[:4], ["LOGIN", "2", broker, user])
        day, front, session, reported_ref = login[4:]
        self.assertRegex(day, r"^[0-9]{8}$")
        self.assertGreater(int(front), 0)
        self.assertGreater(int(session), 0)
        self.assertEqual(reported_ref, max_ref)
        if private_mode in ("RESTART", "RESUME"):
            return session
        settle = await self.request("SETTLE", "3", broker, user, connection=connection)
        self.assertEqual(settle[:5], ["SETTLE", "3", broker, user, day])
        self.assertRegex(settle[5], r"^[0-9]{2}:[0-9]{2}:[0-9]{2}$")
        self.assertEqual(len(settle), 6)
        return session

    async def insert_two_stage(self, id_, symbol, ref, direction, offset, price, volume, *extra,
                               connection=None, expected_status="3"):
        reader = connection[0] if connection else None
        submitted = await self.request("INSERT", id_, symbol, ref, direction, offset, price, volume,
                                       *extra, connection=connection)
        self.assertEqual(submitted[0:2], ["ORDER", id_])
        self.assertEqual(len(submitted), 23)
        self.assertEqual(submitted[5], "")
        self.assertEqual(submitted[10:12], ["0", "a"])
        self.assertEqual(submitted[21:23], ["1", "0"])
        accepted = await self.receive(reader)
        self.assertEqual(accepted[0:2], ["ORDER", ""])
        self.assertEqual(len(accepted), 23)
        self.assertTrue(accepted[5].isdecimal())
        self.assertEqual(accepted[2:5], submitted[2:5])
        self.assertEqual(accepted[6:10], submitted[6:10])
        self.assertEqual(accepted[10:12], ["0", expected_status])
        self.assertEqual(accepted[12:21], submitted[12:21])
        self.assertEqual(accepted[21:23], ["1", "3"])
        return accepted


class PaperServerTest(PaperServerCase):
    async def test_order_lifecycle(self):
        session = await self.login()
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
        # Conditional limit order stays resting until triggered and can be canceled.
        order = await self.insert_two_stage("7", "rb2701", "0001", "0", "0", "3500", "2",
                                            "2", "3", "1", "5", "3600", expected_status="b")
        sysid = order[5]
        self.assertEqual(order[2:13], ["rb2701", "SHFE", "0001", sysid,
                                       "0", "0", "3500", "2", "0", "b", "7"])
        self.assertEqual(order[16:23], ["2", "3", "1", "5", "3600", "1", "3"])
        self.assertEqual(await self.query("ORDERS"), [order[2:]])
        self.assertEqual(len(self.server.exchange.active_orders["rb2701"]), 1)
        canceled = await self.request("CANCEL", "8", "0", "0", "", "SHFE", sysid)
        self.assertEqual(canceled, ["ORDER", "8", *order[2:11], "5", *order[12:]])
        self.assertEqual(self.server.exchange.active_orders, {})
        self.assertEqual((await self.request("CANCEL", "9", "1", session, "0001", "SHFE", sysid))[:3],
                         ["ERROR", "9", "CANCEL"])
        # Immediate limit order fills directly at its specified price even without a quote.
        filled_order = await self.insert_two_stage("10", "rb2701", "0002", "0", "0", "3500", "1")
        trade = await self.receive()
        done = await self.receive()
        self.assertEqual((trade[0], trade[1], trade[8], trade[9]), ("TRADE", "rb2701", "3500", "1"))
        self.assertEqual((done[5], done[11]), (filled_order[5], "0"))
        self.assertEqual(self.server.exchange.active_orders, {})

    async def test_bad_requests_preserve_session_and_order(self):
        session = await self.login()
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
        order = await self.insert_two_stage("14", "rb2701", "1", "0", "0", "3500", "1",
                                            "2", "3", "1", "5", "3600", expected_status="b")
        duplicate = await self.request("INSERT", "15", "rb2701", "01", "0", "0", "3500", "1")
        self.assertEqual(duplicate[:3], ["ERROR", "15", "INSERT"])
        # Wrong sysid, missing exchange, wrong exchange, wrong session must all be rejected.
        self.assertEqual((await self.request("CANCEL", "16", "0", "0", "", "SHFE", str(int(order[5]) + 1)))[:4],
                         ["ERROR", "16", "CANCEL", "4"])
        self.assertEqual((await self.request("CANCEL", "16", "0", "0", "", "", order[5]))[:4],
                         ["ERROR", "16", "CANCEL", "1"])
        self.assertEqual((await self.request("CANCEL", "16", "0", "0", "", "DCE", order[5]))[:4],
                         ["ERROR", "16", "CANCEL", "4"])
        self.assertEqual((await self.request("CANCEL", "16", "1", str(int(session) + 9), "1", "", ""))[:4],
                         ["ERROR", "16", "CANCEL", "4"])
        self.assertEqual((await self.request("CANCEL", "16", "2", session, "1", "", ""))[:4],
                         ["ERROR", "16", "CANCEL", "4"])
        self.assertEqual((await self.request("CANCEL", "16", "0", "0", "1", "", ""))[:4],
                         ["ERROR", "16", "CANCEL", "1"])
        # Valid cancel by FrontID+SessionID+OrderRef succeeds.
        self.assertEqual((await self.request("CANCEL", "17", "1", session, "1", "", ""))[11], "5")

    async def test_login_before_auth_fails(self):
        self.assertEqual((await self.request("LOGIN", "11", "9999", "paper"))[:3],
                         ["ERROR", "11", "LOGIN"])

    async def test_account_sharing_multi_session_refs_and_broker_isolation(self):
        first_session = await self.login()
        order1 = await self.insert_two_stage("4", "rb2701", "1", "0", "0", "3500", "1",
                                             "2", "3", "1", "5", "3600", expected_status="b")
        second = await self.connect()
        second_session = await self.login(second, max_ref="1")
        self.assertNotEqual(second_session, first_session)
        # Concurrent session can submit OrderRef "1" under its own SessionID without colliding.
        order2 = await self.insert_two_stage("5", "rb2701", "1", "0", "0", "3500", "1",
                                             "2", "3", "1", "5", "3600", connection=second, expected_status="b")
        # First session receives stage 1 + stage 2 push for order2.
        push_sub = await self.receive()
        push_acc = await self.receive()
        self.assertEqual((push_sub[0:2], push_sub[5], push_sub[11], push_sub[22]), (["ORDER", ""], "", "a", "0"))
        self.assertEqual((push_acc[0:2], push_acc[5], push_acc[11], push_acc[22]),
                         (["ORDER", ""], order2[5], "b", "3"))
        other = await self.connect()
        await self.login(other, broker="8888")
        self.assertEqual(await self.request("ORDERS", "5", connection=other), ["EMPTY", "5", "ORDERS"])
        self.assertEqual((await self.request("CANCEL", "6", "0", "0", "", "SHFE", order1[5], connection=other))[:3],
                         ["ERROR", "6", "CANCEL"])
        # Cancel order1 from session 2 by ExchangeID+OrderSysID, and order2 by FrontID+SessionID+OrderRef.
        self.assertEqual((await self.request("CANCEL", "7", "0", "0", "", "SHFE", order1[5], connection=second))[11],
                         "5")
        self.assertEqual((await self.receive())[0:2], ["ORDER", ""])
        self.assertEqual((await self.request("CANCEL", "8", "1", second_session, "1", "", "", connection=second))[11],
                         "5")
        self.assertEqual((await self.receive())[0:2], ["ORDER", ""])

    async def test_private_stream_restart_replays_orders_and_trades(self):
        self.server.exchange.quotes["rb2701"] = parse_quote(
            "rb2701", self.server.exchange.instruments["rb2701"],
            {"bid": 3500, "ask": 3501, "last": 3500, "lower": 3300, "upper": 3700,
             "bid_volume": 2, "ask_volume": 2, "time": "09:30:00"})
        await self.login()
        order = await self.insert_two_stage("4", "rb2701", "1", "0", "0", "3501", "1")
        trade = await self.receive()
        filled = await self.receive()
        self.assertEqual(trade[0], "TRADE")
        self.assertEqual(filled[11], "0")
        second = await self.connect()
        await self.login(second, max_ref="1", private_mode="RESTART")
        replayed_order = await self.receive(second[0])
        replayed_trade = await self.receive(second[0])
        self.assertEqual(replayed_order[:2], ["ORDER", ""])
        self.assertEqual(replayed_order[5], order[5])
        self.assertEqual(replayed_order[11], "0")
        self.assertEqual(replayed_trade, trade)
        settle = await self.request("SETTLE", "3", "9999", "paper", connection=second)
        self.assertEqual(settle[:4], ["SETTLE", "3", "9999", "paper"])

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
        accepted = await self.insert_two_stage(ref, symbol, ref, direction, offset, price, volume)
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
        # Limit order ignores ask_volume=2 and fills full 3 lots at its specified limit price 3502.
        await self.insert("5", "0", "0", "3502", "3", fill=("3502", "3"))
        self.assertEqual((await self.query("DEPTH", "rb2701", ""))[0][8], "2")
        # Another immediate limit order fills cleanly without depleting depth.
        await self.insert("6", "0", "0", "3502", "1", fill=("3502", "1"))
        await self.insert("8", "1", "3", "3499", "4", fill=("3499", "4"))
        await self.insert("9", "1", "4", "3499", "1", fill=("3499", "1"))
        self.assertEqual(await self.query("POSITIONS", "9999", "paper", "rb2701", "SHFE"),
                         [["rb2701", "SHFE", "2", "2", "1", "0", "1", "0",
                           "35000.00", "35000.00", "3500.00", "0.00"]])
        self.assertEqual([row[9] for row in await self.query("ORDERS")], ["0", "0", "0", "0"])
        self.assertEqual(self.server.exchange.active_orders, {})
        trades = await self.query("TRADES", "9999", "paper", "rb2701", "SHFE", "", "", "")
        self.assertEqual([(row[6], row[7], row[8]) for row in trades],
                         [("0", "3502", "3"), ("0", "3502", "1"), ("3", "3499", "4"), ("4", "3499", "1")])
        self.assertEqual(len({row[4] for row in trades}), 4)
        self.assertEqual(await self.query("TRADES", "", "", "m2701", "", "", "", ""), [])

    async def test_short_open_and_split_exchange_generic_close(self):
        await self.login()
        await self.insert("5", "1", "0", "3500", "2", fill=("3500", "2"))
        self.assertEqual((await self.query("POSITIONS", "", "", "rb2701", ""))[1][:8],
                         ["rb2701", "SHFE", "3", "1", "2", "2", "0", "0"])
        rejected = await self.request("INSERT", "6", "rb2701", "6", "0", "1", "3501", "1")
        self.assertEqual(rejected[:4], ["ERROR", "6", "INSERT", "6"])
        await self.insert("7", "0", "3", "3501", "2", fill=("3501", "2"))
        await self.insert("8", "1", "1", "3500", "2", fill=("3500", "2"))
        self.assertEqual(await self.query("POSITIONS", "", "", "rb2701", ""), [])
        self.assertEqual(self.server.exchange.active_orders, {})

    async def test_partial_close_freeze_release_and_user_isolation(self):
        await self.login()
        # Close 2 of 3 short m2701 immediately at 2901, then place conditional close for remaining 1 lot.
        await self.insert("5", "0", "1", "2901", "2", symbol="m2701", fill=("2901", "2"))
        close = await self.insert_two_stage("6", "m2701", "6", "0", "1", "2901", "1",
                                            "2", "3", "1", "5", "3000", expected_status="b")
        filters = ("9999", "paper", "m2701", "DCE")
        expected = ["m2701", "DCE", "3", "1", "1", "1", "0"]
        self.assertEqual((await self.query("POSITIONS", *filters))[0][:8], [*expected, "1"])
        rejected = await self.request("INSERT", "7", "m2701", "7", "0", "3", "2901", "1")
        self.assertEqual(rejected[:4], ["ERROR", "7", "INSERT", "6"])
        self.assertEqual((await self.request("CANCEL", "8", "0", "0", "", "DCE", close[5]))[10:12], ["0", "5"])
        self.assertEqual((await self.query("POSITIONS", *filters))[0][:8], [*expected, "0"])
        second = await self.connect()
        await self.login(second, user="other")
        initial = await self.request("POSITIONS", "9", "9999", "other", *filters[2:], connection=second)
        self.assertEqual(initial[3:11], ["m2701", "DCE", "3", "1", "3", "1", "2", "0"])
        self.assertEqual(await self.request("TRADES", "10", connection=second), ["EMPTY", "10", "TRADES"])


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

    async def order(self, ref, price, volume, *, direction="0", offset="0", extra=(), connection=None,
                    expect_error=False, expected_status="3"):
        if expect_error:
            return await self.request("INSERT", str(ref), self.symbol, str(ref), direction, offset,
                                      str(price), str(volume), *extra, connection=connection)
        return await self.insert_two_stage(str(ref), self.symbol, str(ref), direction, offset,
                                           str(price), str(volume), *extra, connection=connection,
                                           expected_status=expected_status)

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
        # Two conditional orders across accounts with the same trigger condition fill in sysid order without consuming depth.
        first = await self.order(7, 100, 3, extra=("2", "3", "1", "8", "98"), connection=other, expected_status="b")
        second = await self.order(2, 99, 2, extra=("2", "3", "1", "8", "98"), expected_status="b")
        for bad in ({"bid": 104}, {"bid": "99.5"}, {"ask_volume": "1.0"}, {"time": "24:00:00"}):
            self.assertEqual((await self.tick(**bad))[:4], ["ERROR", "40", "TICK", "1"])
        invalid = ("TICK", "41", self.next_day, self.symbol, "97", "98", "99", "80", "120", "2", "2", "09:00:01")
        self.assertEqual((await self.request(*invalid))[:4], ["ERROR", "41", "TICK", "1"])
        self.assertEqual((await self.tick(bid=97, ask=98, last=98, ask_volume=1, time="09:00:01"))[0], "TICK")
        # Both conditional orders trigger and fill full size at their specified limit prices even though ask_volume=1.
        self.assertEqual((await self.receive(other[0]))[11], "3")
        await self.fill(first, 1, 100, 3, 3, "0", other)
        self.assertEqual((await self.receive())[11], "3")
        await self.fill(second, 2, 99, 2, 2, "0")
        self.assertEqual((await self.query("DEPTH", self.symbol, ""))[0][8], "1")
        self.assertEqual(self.server.exchange.active_orders, {})

    async def test_funds_fees_mark_and_roll(self):
        await self.login()
        self.assertEqual((await self.order(15, 100, 100, expect_error=True))[:4], ["ERROR", "15", "INSERT", "6"])
        open_order = await self.order(1, 100, 2)
        await self.fill(open_order, 1, 100, 2, 2, "0")
        await self.funds(996, 796, 200, 0, 4, 0, 0, 0, 1000)
        await self.tick(bid=103, ask=105, last=104, bid_volume=1)
        await self.funds(1076, 876, 200, 0, 4, 0, 80, 0, 1000)
        close = await self.order(2, 103, 1, direction="1", offset="3")
        await self.fill(close, 2, 103, 1, 1, "0")
        await self.funds(1061, 961, 100, 0, 9, 30, 40, 0, 1000)
        resting = await self.order(3, 110, 1, direction="1", offset="3",
                                   extra=("2", "3", "1", "6", "110"), expected_status="b")
        await self.funds(1061, 956, 100, 0, 9, 30, 40, 5, 1000)
        self.assertEqual(await self.request("DAY", "18", self.next_day), ["DAY", "18", self.next_day])
        expired = await self.receive()
        self.assertEqual(expired[5:6] + expired[11:12] + expired[14:15], [resting[5], "5", self.day])
        self.assertEqual(await self.receive(), ["DAY", "", self.next_day])
        await self.funds(1061, 957, 104, 0, 0, 0, 0, 0, 1061)
        self.assertEqual(await self.query("ORDERS"), [])
        self.assertEqual(await self.query("TRADES"), [])
        self.assertEqual((await self.query("POSITIONS"))[0][3:],
                         ["2", "1", "0", "1", "0", "1040.00", "1000.00", "104.00", "0.00"])
        self.assertEqual((await self.request("DEPTH", "20", self.symbol, ""))[:4], ["ERROR", "20", "DEPTH", "5"])
        self.assertEqual((await self.request("DAY", "21", self.day))[:4], ["ERROR", "21", "DAY", "1"])
        self.day = self.next_day
        await self.tick(bid=106, ask=107, last=106)
        # OrderRef 1 can be reused on the new trading day without colliding with day 1.
        close = await self.order(1, 106, 1, direction="1", offset="1")
        trade = await self.fill(close, 3, 106, 1, 1, "0")
        self.assertEqual(trade[-1], self.next_day)
        await self.funds(1078, 1078, 0, 0, 3, 20, 0, 0, 1061)
        self.assertEqual(await self.query("POSITIONS"), [])

    async def test_ioc_fok_any_price_and_last_price(self):
        await self.login()
        self.assertEqual((await self.order(1, 0, 1, extra=("1", "3", "1"), expect_error=True))[:4],
                         ["ERROR", "1", "INSERT", "1"])
        # Limit FOK fills full 3 lots at specified limit 101 even though ask_volume=2, leaving depth untouched.
        fok = await self.order(2, 101, 3, extra=("2", "1", "3"))
        await self.fill(fok, 1, 101, 3, 3, "0")
        self.assertEqual((await self.query("DEPTH", self.symbol, ""))[0][8], "2")
        # LastPrice IOC fills directly at quote.last (100).
        last = await self.order(3, 0, 1, extra=("4", "1", "1"))
        self.assertEqual(last[16:19], ["4", "1", "1"])
        await self.fill(last, 2, 100, 1, 1, "0")
        # AnyPrice IOC buys at quote.ask (101) ignoring ask_volume=2.
        market_buy = await self.order(4, 0, 3, extra=("1", "1", "1"))
        await self.fill(market_buy, 3, 101, 3, 3, "0")
        # AnyPrice IOC sells at quote.bid (99).
        market_sell = await self.order(5, 0, 2, direction="1", offset="3", extra=("1", "1", "1"))
        await self.fill(market_sell, 4, 99, 2, 2, "0")
        # Single-sided quote (ask missing): AnyPrice buy falls back to quote.last (102).
        await self.tick(bid=101, ask="", last=102, bid_volume=1, ask_volume=0)
        fallback = await self.order(6, 0, 1, extra=("1", "1", "1"))
        await self.fill(fallback, 5, 102, 1, 1, "0")
        self.assertEqual(self.server.exchange.active_orders, {})

    async def test_ioc_partial_fill_uses_net_funds_after_remainder_release(self):
        # Buying above last incurs immediate negative variation; verify funds guard rejects unaffordable fill cleanly.
        market = Market(day=self.day, starting_cash=Decimal(205))
        instrument = market.instruments[self.symbol]
        market.quotes[self.symbol] = parse_quote(self.symbol, instrument, self.quote(ask=101, last=100, ask_volume=0))
        await self.close_client(self.writer)
        await self.stop_server()
        self.server = await start_server(0, market, host=LOOPBACK)
        self.reader, self.writer = await self.connect()
        await self.login()
        # Buy 2 @ 101: margin=202, variation=(100-101)*10*2=-20 -> needs 222 > 205, so IOC cancels cleanly.
        ioc = await self.order(1, 101, 2, extra=("2", "1", "1"))
        canceled = await self.receive()
        self.assertEqual((canceled[5], canceled[10], canceled[11]), (ioc[5], "0", "4"))
        await self.funds(205, 205, 0, 0, 0, 0, 0, 0, 205)
        # Buy 1 @ 101: margin=101, variation=-10 -> needs 111 <= 205, fills full 1 lot even with ask_volume=0!
        ok_ioc = await self.order(2, 101, 1, extra=("2", "1", "1"))
        await self.fill(ok_ioc, 1, 101, 1, 1, "0")
        await self.funds(195, 94, 101, 0, 0, 0, -10, 0, 205)

    async def test_mark_on_roll_false_preserves_cost_basis_across_days(self):
        market = Market(day=self.day, starting_cash=Decimal(1000), mark_on_roll=False)
        instrument = market.instruments[self.symbol]
        market.quotes[self.symbol] = parse_quote(self.symbol, instrument, self.quote(ask=100, last=100, ask_volume=2))
        await self.close_client(self.writer)
        await self.stop_server()
        self.server = await start_server(0, market, host=LOOPBACK)
        self.reader, self.writer = await self.connect()
        await self.login()
        buy = await self.order(1, 100, 1)
        await self.fill(buy, 1, 100, 1, 1, "0")
        await self.tick(bid=110, ask=111, last=110, bid_volume=2)
        await self.funds(1100, 1000, 100, 0, 0, 0, 100, 0, 1000)
        self.assertEqual(await self.request("DAY", "18", self.next_day), ["DAY", "18", self.next_day])
        self.assertEqual(await self.receive(), ["DAY", "", self.next_day])
        # Variation settled at roll must be 0, cost basis remains 100 (PositionCost=1000).
        settlement = (await self.query("SETTLEMENTS", self.day))[0]
        self.assertEqual(Decimal(settlement[-1]), Decimal(0))
        pos = (await self.query("POSITIONS"))[0]
        self.assertEqual(pos[8:12], ["1000.00", "1000.00", "100.00", "100.00"])
        self.day = self.next_day
        await self.tick(bid=115, ask=116, last=115, bid_volume=2)
        close = await self.order(2, 115, 1, direction="1", offset="4")
        await self.fill(close, 2, 115, 1, 1, "0")
        # Realized close profit = (115 - 100) * 10 = 150, total balance = 1150 (counted once).
        await self.funds(1150, 1150, 0, 0, 0, 150, 0, 0, 1100)
        self.assertEqual(await self.query("POSITIONS"), [])

    async def test_manual_day_roll_rejects_conflicting_replay_events(self):
        with TemporaryDirectory(prefix=".paperctp-check-", dir=ROOT) as directory:
            replay_path = Path(directory) / "ticks.jsonl"
            replay = [
                dict(self.quote(ask=100, last=100, ask_volume=1), type="TICK", trading_day=self.day),
                {"type": "DAY", "trading_day": self.next_day},
            ]
            replay_path.write_text("\n".join(map(json.dumps, replay)), encoding="ascii")
            events = load_replay(replay_path, self.market)
            await self.close_client(self.writer)
            await self.stop_server()
            self.server = await start_server(0, self.market, host=LOOPBACK, replay=events)
            self.reader, self.writer = await self.connect()
            await self.login()
            # Next replay event is TICK on self.day -> manual DAY roll must be rejected.
            self.assertEqual((await self.request("DAY", "10", self.next_day))[:4], ["ERROR", "10", "DAY", "1"])
            self.assertEqual(await self.request("STEP", "11"), ["STEP", "11", "1", self.day, "OK"])
            # Next replay event is DAY self.next_day -> manual DAY to >= next_day must be rejected.
            self.assertEqual((await self.request("DAY", "12", self.next_day))[:4], ["ERROR", "12", "DAY", "1"])
            self.assertEqual((await self.request("DAY", "13", "20270106"))[:4], ["ERROR", "13", "DAY", "1"])
            self.assertEqual(await self.request("STEP", "14"), ["STEP", "14", "2", self.next_day, "OK"])
            self.assertEqual(await self.receive(), ["DAY", "", self.next_day])

    async def test_initial_position_and_day_first_replay_validation(self):
        with TemporaryDirectory(prefix=".paperctp-check-", dir=ROOT) as directory:
            # Missing price without quote must fail on Market.load and Exchange.
            bad_market_path = Path(directory) / "bad_market.json"
            bad_market_path.write_text(json.dumps({
                "positions": [{"symbol": "rb2701", "side": "long", "yesterday": 1}],
            }), encoding="ascii")
            with self.assertRaisesRegex(ValueError, "explicit price or initial quote"):
                Market.load(bad_market_path)

            prog_market = Market(day=self.day)
            prog_market.positions[("rb2701", "2", "2")] = Position(1, basis=None)
            with self.assertRaisesRegex(ValueError, "explicit price or initial quote"):
                Exchange(prog_market)

            # Replay starting with DAY requires explicit trading_day in market.
            replay_path = Path(directory) / "day_first.jsonl"
            replay_path.write_text(json.dumps({"type": "DAY", "trading_day": "20200102"}) + "\n", encoding="ascii")
            no_day_market = Market()
            events = load_replay(replay_path, no_day_market)
            with self.assertRaisesRegex(ValueError, "explicit trading_day"):
                Exchange(no_day_market, replay=events)
            explicit_market = Market(day="20200101")
            ex = Exchange(explicit_market, replay=events)
            self.assertTrue(ex.step())
            self.assertEqual(ex.day, "20200102")

        # Accounts logging in before vs after a tick share the same initial position basis.
        priced_market = Market(day=self.day, starting_cash=Decimal(10000))
        priced_market.positions[("rb2701", "2", "2")] = Position(1, basis=Decimal(100), open_basis=Decimal(100))
        await self.close_client(self.writer)
        await self.stop_server()
        self.server = await start_server(0, priced_market, host=LOOPBACK)
        self.reader, self.writer = await self.connect()
        await self.login(user="early")
        await self.tick(bid=109, ask=111, last=110)
        late = await self.connect()
        await self.login(late, user="late")
        early_acct = await self.request("ACCOUNT", "20", "9999", "early")
        late_acct = await self.request("ACCOUNT", "21", "9999", "late", connection=late)
        self.assertEqual(early_acct[4:], late_acct[4:])

    async def test_conditional_limit_uses_trigger_time_priority_and_reserves_funds(self):
        await self.login()
        conditional = ("2", "3", "1", "6", "105")
        self.assertEqual((await self.order(12, 100, 1, extra=("2", "3", "1", "6", "105.5"), expect_error=True))[:4],
                         ["ERROR", "12", "INSERT", "1"])
        self.assertEqual((await self.order(12, 100, 1, extra=("2", "1", "1", "6", "105"), expect_error=True))[:4],
                         ["ERROR", "12", "INSERT", "1"])
        dormant = await self.order(1, 100, 1, extra=conditional, expected_status="b")
        self.assertEqual(dormant[11], "b")
        self.assertEqual(dormant[19:21], ["6", "105"])
        await self.funds(1000, 898, 0, 100, 0, 0, 0, 2, 1000)
        canceled = await self.order(2, 100, 1, extra=conditional, expected_status="b")
        self.assertEqual((await self.request("CANCEL", "21", "0", "0", "", "SHFE", canceled[5]))[11], "5")
        await self.tick(ask=104, last=104, ask_volume=1)
        # Condition not yet met (104 < 105), dormant still waiting.
        self.assertEqual(len(self.server.exchange.active_orders[self.symbol]), 1)
        # Trigger tick arrives (last=105 >= 105) -> transitions to "3" and fills immediately at specified limit 100.
        await self.tick(ask=106, last=105, ask_volume=0)
        triggered = await self.receive()
        self.assertEqual(triggered[5:6] + triggered[11:12], [dormant[5], "3"])
        await self.fill(dormant, 1, 100, 1, 1, "0")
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
            await self.fill(open_order, 1, 100, 1, 1, "0")
            self.assertEqual(await self.request("STEP", "50"), ["STEP", "50", "1", self.day, "OK"])
            close = await self.order(2, 110, 1, direction="1", offset="3",
                                     extra=("2", "3", "1", "6", "110"), expected_status="b")
            await self.funds(998, 893, 100, 0, 2, 0, 0, 5, 1000)
            await self.close_client(self.writer)
            await self.stop_server()
            self.server = await start_server(0, self.market, host=LOOPBACK, state_path=path, replay=events)
            self.reader, self.writer = await self.connect()
            self.assertNotEqual(await self.login(max_ref="2"), session)
            self.assertEqual(len(self.server.exchange.active_orders[self.symbol]), 1)
            self.assertEqual((await self.query("ORDERS"))[1][13], session)
            self.assertEqual((await self.query("POSITIONS"))[0][7], "1")
            await self.funds(998, 893, 100, 0, 2, 0, 0, 5, 1000)
            self.assertEqual(await self.request("STEP", "51"), ["STEP", "51", "2", self.day, "OK"])
            self.assertEqual((await self.receive())[11], "3")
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
            failed = await self.order(1, 100, 1, expect_error=True)
            self.assertEqual(failed[:4], ["ERROR", "1", "INSERT", "7"])
            self.assertEqual(await self.query("ORDERS"), [])
            self.assertEqual(self.server.exchange.active_orders, {})


if __name__ == "__main__":
    unittest.main()
