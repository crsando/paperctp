"""Tests for QuestDB sync, single-sided quotes, product overrides, and dynamic instruments."""

import asyncio
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

import aiohttp
from aiohttp import web

from paperctp.exchange import Exchange
from paperctp.market import Instrument, Market, Quote, parse_quote
from paperctp.questdb import QuestDBSync, _snap_to_tick
from paperctp.server import start_server
from paperctp.web import build_snapshot


class MockQuestDB:
    """Minimal HTTP server emulating QuestDB /exec for ctp_instrument, ctp_daily, and ctp_tick."""

    def __init__(self):
        self.instruments = []
        self.daily = []
        self.ticks = []
        self.fail_requests = False
        self.queries = []
        self._runner = None
        self._site = None
        self.url = ""

    async def start(self):
        app = web.Application()
        app.router.add_get("/exec", self._handle_exec)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await self._site.start()
        host, port = self._site._server.sockets[0].getsockname()[:2]  # noqa: SLF001
        self.url = f"http://{host}:{port}"

    async def close(self):
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _handle_exec(self, request: web.Request) -> web.Response:
        sql = request.query.get("query", "")
        self.queries.append(sql)
        if self.fail_requests:
            return web.Response(status=503, text="QuestDB unavailable")

        if "FROM ctp_instrument" in sql:
            return web.json_response({"dataset": list(self.instruments)})
        if "FROM ctp_daily" in sql:
            return web.json_response({"dataset": list(self.daily)})
        if "FROM ctp_tick" in sql:
            rows = list(self.ticks)
            if "symbol = '" in sql:
                sym = sql.split("symbol = '", 1)[1].split("'", 1)[0]
                rows = [r for r in rows if r[0] == sym]
            if "ts > '" in sql:
                after_ts = sql.split("ts > '", 1)[1].split("'", 1)[0]
                rows = [r for r in rows if r[7] > after_ts]
            if "insert_at > '" in sql:
                after_ins = sql.split("insert_at > '", 1)[1].split("'", 1)[0]
                rows = [r for r in rows if r[8] > after_ins]
            if "LATEST ON ts PARTITION BY symbol" in sql:
                latest = {}
                for r in sorted(rows, key=lambda x: x[7]):
                    latest[r[0]] = r
                rows = list(latest.values())
            elif "ORDER BY ts ASC" in sql:
                rows.sort(key=lambda x: x[7])
            return web.json_response({"dataset": rows})
        return web.json_response({"dataset": []})


async def open_client(port):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    return reader, writer


async def send_cmd(reader, writer, *parts):
    writer.write(("\t".join(parts) + "\n").encode("ascii"))
    await writer.drain()
    line = await asyncio.wait_for(reader.readline(), timeout=2.0)
    return line.decode("ascii").rstrip("\r\n").split("\t")


class SingleSidedAndOverridesTest(unittest.TestCase):
    def test_single_sided_quote_parsing_and_validation(self):
        inst = Instrument("CFFEX", "IM", Decimal("0.2"), 200)
        q_no_ask = parse_quote("IM2703", inst, {
            "bid": "7000.2", "ask": None, "last": "7000.2",
            "lower": "6300.0", "upper": "7700.0",
            "bid_volume": 12, "ask_volume": 0, "time": "14:59:00",
        })
        self.assertEqual(q_no_ask.bid, Decimal("7000.2"))
        self.assertIsNone(q_no_ask.ask)

        q_no_bid = parse_quote("IM2703", inst, {
            "bid": "", "ask": "7000.4", "last": "7000.4",
            "lower": "6300.0", "upper": "7700.0",
            "bid_volume": 0, "ask_volume": 5, "time": "14:59:01",
        })
        self.assertIsNone(q_no_bid.bid)
        self.assertEqual(q_no_bid.ask, Decimal("7000.4"))

        # Non-zero volume when side is missing must fail.
        with self.assertRaises(ValueError):
            parse_quote("IM2703", inst, {
                "bid": None, "ask": "7000.4", "last": "7000.4",
                "lower": "6300.0", "upper": "7700.0",
                "bid_volume": 3, "ask_volume": 5, "time": "14:59:01",
            })

    def test_snap_to_tick_handles_ieee_float_noise(self):
        self.assertEqual(_snap_to_tick(7321.400000000001, Decimal("0.2")), Decimal("7321.4"))
        self.assertEqual(_snap_to_tick(3500.0000000000005, Decimal("1")), Decimal("3500"))
        self.assertIsNone(_snap_to_tick(None, Decimal("0.2")))
        self.assertIsNone(_snap_to_tick(0.0, Decimal("0.2")))
        self.assertIsNone(_snap_to_tick(1.7976931348623157e308, Decimal("0.2")))

    def test_product_overrides_and_configured_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "market.json"
            cfg.write_text(json.dumps({
                "trading_day": "20261211",
                "instruments": {
                    "IM2703": {
                        "exchange": "CFFEX", "product": "IM",
                        "tick": "0.2", "multiplier": 200, "margin_rate": "0.18", "open_fee": "25.0",
                    }
                },
                "product_overrides": {
                    "rb": {"margin_rate": "0.12", "open_fee": "3.5", "close_today_fee": "0"},
                },
            }), encoding="utf-8")
            market = Market.load(cfg)
            ex = Exchange(market)
            updated = ex.upsert_instruments({
                "IM2703": Instrument("CFFEX", "IM", Decimal("0.2"), 200, Decimal("0.15")),
                "rb2610": Instrument("SHFE", "rb", Decimal("1"), 10, Decimal("0.09")),
            })
            # IM2703 is explicitly configured so QuestDB should NOT overwrite it.
            self.assertEqual(updated, 1)
            self.assertEqual(ex.instruments["IM2703"].margin_rate, Decimal("0.18"))
            self.assertEqual(ex.instruments["IM2703"].open_fee, Decimal("25.0"))
            # rb2610 gets product_overrides applied.
            self.assertEqual(ex.instruments["rb2610"].margin_rate, Decimal("0.12"))
            self.assertEqual(ex.instruments["rb2610"].open_fee, Decimal("3.5"))
            self.assertEqual(ex.instruments["rb2610"].close_today_fee, Decimal("0"))

    def test_sqlite_persists_dynamic_instruments_and_single_sided_quotes(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "state.sqlite")
            market = Market(day="20261211")
            ex = Exchange(market, state_path=state_path)
            ex.upsert_instruments({
                "IM2703": Instrument("CFFEX", "IM", Decimal("0.2"), 200, Decimal("0.15")),
            })
            q = Quote(bid=Decimal("7000.0"), ask=None, last=Decimal("7000.0"),
                      lower=Decimal("6300.0"), upper=Decimal("7700.0"),
                      bid_volume=8, ask_volume=0, time="14:55:00")
            ex.apply_market_batch([("20261211", "IM2703", q)], seed=True, persist_interval=0.0)
            ex.close()

            # Restart with fresh Market (does not know IM2703 statically) -> restores cleanly!
            ex2 = Exchange(Market(day="20261211"), state_path=state_path)
            try:
                self.assertIn("IM2703", ex2.instruments)
                self.assertIn("IM2703", ex2.quotes)
                self.assertEqual(ex2.quotes["IM2703"].bid, Decimal("7000.0"))
                self.assertIsNone(ex2.quotes["IM2703"].ask)
            finally:
                ex2.close()


class QuestDBIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.qdb = MockQuestDB()
        self.qdb.instruments = [
            ["IM2703", "CFFEX", "IM", 200, 0.2, 0.15, 0.15, 1],
            ["rb2610", "SHFE", "rb", 10, 1.0, 0.10, 0.10, 1],
            ["cu2606", "SHFE", "cu", 5, 10.0, 0.12, 0.12, 1],
        ]
        self.qdb.daily = [
            ["IM2703", 6800.0, 7600.0, 7200.0],
            ["rb2610", 3000.0, 3600.0, 3300.0],
            ["cu2606", 70000.0, 80000.0, 75000.0],
        ]
        self.qdb.ticks = [
            # Normal two-sided quote with IEEE float noise
            ["IM2703", "20261211", 7200.400000000001, 7200.2, 15, 7200.6, 10,
             "2026-12-11T06:55:00.000000Z", "2026-12-11T06:55:00.100000Z"],
            # Single-sided quote (limit up: ask is None)
            ["rb2610", "20261211", 3600.0, 3600.0, 50, None, 0,
             "2026-12-11T06:55:00.000000Z", "2026-12-11T06:55:00.200000Z"],
            # Price above stale daily upper limit -> soft-widened upper limit
            ["cu2606", "20261211", 80500.0, 80490.0, 4, 80510.0, 6,
             "2026-12-11T06:55:00.000000Z", "2026-12-11T06:55:00.300000Z"],
        ]
        await self.qdb.start()

    async def asyncTearDown(self):
        await self.qdb.close()

    async def test_initial_sync_single_sided_depth_active_order_match_and_day_roll(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "paper.sqlite")
            market = Market(day="20261211")
            async with await start_server(
                0, market, state_path=state_path,
                questdb_url=self.qdb.url, questdb_interval=60.0,
            ) as server:
                port = server.sockets[0].getsockname()[1]
                # Initial cold load populated all 3 instruments & quotes
                self.assertIn("IM2703", server.exchange.instruments)
                self.assertEqual(server.exchange.quotes["IM2703"].last, Decimal("7200.4"))
                self.assertIsNone(server.exchange.quotes["rb2610"].ask)
                self.assertEqual(server.exchange.quotes["cu2606"].upper, Decimal("80510"))

                # WebUI snapshot serializes nullable ask cleanly
                snap = build_snapshot(server.exchange, lambda: (10, 0))
                rb_snap = next(q for q in snap["quotes"] if q["symbol"] == "rb2610")
                self.assertEqual(rb_snap["bid"], "3600")
                self.assertIsNone(rb_snap["ask"])

                reader, writer = await open_client(port)
                try:
                    self.assertEqual(await send_cmd(reader, writer, "HELLO", "3"), ["OK"])
                    await send_cmd(reader, writer, "AUTH", "1", "9999", "trader1", "app1")
                    await send_cmd(reader, writer, "LOGIN", "2", "9999", "trader1")
                    await send_cmd(reader, writer, "SETTLE", "3", "9999", "trader1")

                    # DEPTH on single-sided rb2610 returns "0" for missing ask
                    depth = await send_cmd(reader, writer, "DEPTH", "4", "rb2610", "")
                    self.assertEqual(depth[0], "DEPTH")
                    self.assertEqual(depth[3], "rb2610")
                    self.assertEqual(depth[5], "3600")   # bid
                    self.assertEqual(depth[6], "0")      # ask missing -> "0"

                    # Market BUY on single-sided rb2610 (ask is None) falls back to last=3600 and ignores ask_volume=0
                    mkt_sub = await send_cmd(
                        reader, writer, "INSERT", "5", "rb2610", "1", "0", "0", "0", "2",
                        "1", "1", "1", "1", "0",
                    )
                    self.assertEqual(mkt_sub[0], "ORDER")
                    mkt_acc = (await asyncio.wait_for(reader.readline(), timeout=2.0)).decode().strip().split("\t")
                    mkt_trd = (await asyncio.wait_for(reader.readline(), timeout=2.0)).decode().strip().split("\t")
                    mkt_done = (await asyncio.wait_for(reader.readline(), timeout=2.0)).decode().strip().split("\t")
                    self.assertEqual(mkt_acc[11], "3")
                    self.assertEqual((mkt_trd[0], mkt_trd[1], mkt_trd[8], mkt_trd[9]), ("TRADE", "rb2610", "3600", "2"))
                    self.assertEqual(mkt_done[11], "0")

                    # Immediate limit BUY on IM2703 fills immediately at specified limit 7199.0 without depleting ask_volume
                    lim_sub = await send_cmd(
                        reader, writer, "INSERT", "6", "IM2703", "2", "0", "0", "7199.0", "2",
                    )
                    self.assertEqual(lim_sub[0], "ORDER")
                    lim_acc = (await asyncio.wait_for(reader.readline(), timeout=2.0)).decode().strip().split("\t")
                    lim_trd = (await asyncio.wait_for(reader.readline(), timeout=2.0)).decode().strip().split("\t")
                    lim_done = (await asyncio.wait_for(reader.readline(), timeout=2.0)).decode().strip().split("\t")
                    self.assertEqual(lim_acc[11], "3")
                    self.assertEqual((lim_trd[0], lim_trd[1], lim_trd[8], lim_trd[9]), ("TRADE", "IM2703", "7199.0", "2"))
                    self.assertEqual(lim_done[11], "0")
                    self.assertEqual(server.exchange.quotes["IM2703"].ask_volume, 10)  # depth untouched

                    # Place conditional limit BUY on IM2703 (trigger when last <= 7199.0)
                    ack = await send_cmd(
                        reader, writer, "INSERT", "7", "IM2703", "3", "0", "0", "7199.0", "1",
                        "2", "3", "1", "8", "7199.0",
                    )
                    self.assertEqual(ack[0], "ORDER")
                    accepted = (await asyncio.wait_for(reader.readline(), timeout=2.0)).decode().strip().split("\t")
                    self.assertEqual(accepted[0], "ORDER")
                    self.assertEqual(accepted[11], "b")  # dormant conditional order

                    # Push a new tick into MockQuestDB with last=7198.6 (<= 7199.0) and trigger poll_once()
                    self.qdb.ticks.append([
                        "IM2703", "20261211", 7198.6, 7198.4, 12, 7198.8, 5,
                        "2026-12-11T06:55:01.000000Z", "2026-12-11T06:55:01.050000Z",
                    ])
                    # Also push a general-market tick for rb2610 with two-sided quotes
                    self.qdb.ticks.append([
                        "rb2610", "20261211", 3595.0, 3594.0, 20, 3595.0, 15,
                        "2026-12-11T06:55:01.500000Z", "2026-12-11T06:55:01.550000Z",
                    ])
                    applied = await server.questdb.poll_once()
                    self.assertEqual(applied, 2)

                    # Connected TCP client receives triggered ORDER("3"), TRADE @ 7199.0, and ORDER("0")
                    trig = (await asyncio.wait_for(reader.readline(), timeout=2.0)).decode().strip().split("\t")
                    msg1 = (await asyncio.wait_for(reader.readline(), timeout=2.0)).decode().strip().split("\t")
                    msg2 = (await asyncio.wait_for(reader.readline(), timeout=2.0)).decode().strip().split("\t")
                    self.assertEqual((trig[0], trig[11]), ("ORDER", "3"))
                    self.assertEqual(msg1[0], "TRADE")
                    self.assertEqual(msg1[1], "IM2703")
                    self.assertEqual(msg1[8], "7199.0")
                    self.assertEqual(msg1[9], "1")
                    self.assertEqual(msg2[0], "ORDER")
                    self.assertEqual(msg2[11], "0")  # AllTraded

                    # General market update applied for rb2610
                    self.assertEqual(server.exchange.quotes["rb2610"].ask, Decimal("3595"))

                    # Next trading day arrives -> auto day roll + DAY push notification
                    self.qdb.ticks.append([
                        "rb2610", "20261214", 3610.0, 3609.0, 10, 3610.0, 10,
                        "2026-12-11T13:00:01.000000Z", "2026-12-11T13:00:01.050000Z",
                    ])
                    await server.questdb.poll_once()
                    self.assertEqual(server.exchange.day, "20261214")
                    day_msg = (await asyncio.wait_for(reader.readline(), timeout=2.0)).decode().strip().split("\t")
                    self.assertEqual(day_msg, ["DAY", "", "20261214"])
                finally:
                    writer.close()
                    await writer.wait_closed()

    async def test_startup_resilience_when_questdb_down_then_recovers(self):
        self.qdb.fail_requests = True
        market = Market(day="20261211")
        async with await start_server(
            0, market, questdb_url=self.qdb.url, questdb_interval=60.0,
        ) as server:
            # Server still starts even if QuestDB is unreachable
            self.assertNotIn("IM2703", server.exchange.instruments)
            self.assertFalse(server.questdb._initialized)  # noqa: SLF001

            # QuestDB comes back online -> poll_once performs initial sync automatically
            self.qdb.fail_requests = False
            count = await server.questdb.poll_once()
            self.assertEqual(count, 3)
            self.assertTrue(server.questdb._initialized)  # noqa: SLF001
            self.assertIn("IM2703", server.exchange.instruments)
            self.assertIn("IM2703", server.exchange.quotes)

    async def test_rejected_order_preserves_unpersisted_questdb_quotes_and_initial_sync_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "paper.sqlite")
            market = Market(day="20261211")
            async with await start_server(
                0, market, state_path=state_path,
                questdb_url=self.qdb.url, questdb_interval=60.0,
            ) as server:
                # Initial cold load persists immediately so SQLite snapshot already has quotes.
                self.assertFalse(server.exchange._quotes_dirty)  # noqa: SLF001
                self.assertEqual(server.exchange.quotes["IM2703"].last, Decimal("7200.4"))

                # Push a new tick that stays unpersisted in memory due to 30s throttle.
                self.qdb.ticks.append([
                    "IM2703", "20261211", 7205.0, 7204.8, 10, 7205.2, 8,
                    "2026-12-11T06:55:05.000000Z", "2026-12-11T06:55:05.050000Z",
                ])
                applied = await server.questdb.poll_once()
                self.assertEqual(applied, 1)
                self.assertTrue(server.exchange._quotes_dirty)  # noqa: SLF001
                self.assertEqual(server.exchange.quotes["IM2703"].last, Decimal("7205.0"))

                # Trigger a rejected mutating request (off-tick price) -> must NOT roll back quotes/marks.
                port = server.sockets[0].getsockname()[1]
                reader, writer = await open_client(port)
                try:
                    self.assertEqual(await send_cmd(reader, writer, "HELLO", "3"), ["OK"])
                    await send_cmd(reader, writer, "AUTH", "1", "9999", "trader1", "app1")
                    await send_cmd(reader, writer, "LOGIN", "2", "9999", "trader1")
                    await send_cmd(reader, writer, "SETTLE", "3", "9999", "trader1")
                    # LOGIN persisted state; push another throttled tick so _quotes_dirty is True again.
                    self.qdb.ticks.append([
                        "IM2703", "20261211", 7206.0, 7205.8, 10, 7206.2, 8,
                        "2026-12-11T06:55:10.000000Z", "2026-12-11T06:55:10.050000Z",
                    ])
                    await server.questdb.poll_once()
                    self.assertTrue(server.exchange._quotes_dirty)  # noqa: SLF001

                    rejected = await send_cmd(
                        reader, writer, "INSERT", "4", "IM2703", "1", "0", "0", "7206.1", "1",
                    )
                    self.assertEqual(rejected[:4], ["ERROR", "4", "INSERT", "1"])
                    # Unpersisted quote must survive the RequestError rollback intact.
                    self.assertEqual(server.exchange.quotes["IM2703"].last, Decimal("7206.0"))
                    self.assertEqual(server.exchange.marks["IM2703"], Decimal("7206.0"))
                    self.assertTrue(server.exchange._quotes_dirty)  # noqa: SLF001

                    # Open a position and push two rapid price moves: history throttling keeps SQLite writes calm.
                    await send_cmd(reader, writer, "INSERT", "5", "IM2703", "2", "0", "0", "7206.0", "1")
                    for _ in range(3):  # accepted + trade + done
                        await asyncio.wait_for(reader.readline(), timeout=2.0)
                    rev_after_trade = server.exchange.revision
                    self.qdb.ticks.append([
                        "IM2703", "20261211", 7208.0, 7207.8, 10, 7208.2, 8,
                        "2026-12-11T06:55:11.000000Z", "2026-12-11T06:55:11.050000Z",
                    ])
                    await server.questdb.poll_once()
                    # Immediate passive tick within history_interval does not spam SQLite snapshots.
                    self.assertEqual(server.exchange.revision, rev_after_trade)
                    self.assertTrue(server.exchange._quotes_dirty)  # noqa: SLF001
                finally:
                    writer.close()
                    await writer.wait_closed()

    async def test_non_trading_instruments_skipped_and_fresh_cold_start_adopts_day(self):
        self.qdb.instruments.extend([
            ["rb2501", "SHFE", "rb", 10, 1.0, 0.10, 0.10, False],
            ["cu2501", "SHFE", "cu", 5, 10.0, 0.12, 0.12, 0],
        ])
        self.qdb.ticks.append([
            "IM2703", "20990105", 7210.0, 7209.8, 10, 7210.2, 10,
            "2099-01-04T13:00:01.000000Z", "2099-01-04T13:00:01.050000Z",
        ])
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "fresh.sqlite")
            async with await start_server(
                0, Market(), state_path=state_path,
                questdb_url=self.qdb.url, questdb_interval=60.0,
            ) as server:
                self.assertNotIn("rb2501", server.exchange.instruments)
                self.assertNotIn("cu2501", server.exchange.instruments)
                self.assertIn("IM2703", server.exchange.instruments)
                # Brand-new empty state with no explicit trading_day adopts future trading_day without rolling.
                self.assertEqual(server.exchange.day, "20990105")
                self.assertEqual(server.exchange.initial_day, "20990105")

    async def test_questdb_and_replay_mutually_exclusive(self):
        with self.assertRaisesRegex(ValueError, "cannot be used together"):
            await start_server(
                0, Market(day="20261211"),
                replay=[("DAY", "20261212", None, None)],
                questdb_url=self.qdb.url,
            )


if __name__ == "__main__":
    unittest.main()
