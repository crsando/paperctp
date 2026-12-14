"""End-to-end tests for the read-only embedded WebUI and JSON API."""

import asyncio
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import aiohttp

from paperctp.market import Market
from paperctp.server import start_server

ROOT = Path(__file__).resolve().parent.parent
LOOPBACK = "127.0.0.1"


class WebUITest(unittest.IsolatedAsyncioTestCase):
    async def _send_lines(self, port, lines):
        reader, writer = await asyncio.open_connection(LOOPBACK, port)
        try:
            for line in lines:
                writer.write((line + "\n").encode("ascii"))
            await writer.drain()
            # Drain replies for each command so server finishes processing before closing.
            await asyncio.sleep(0.05)
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_web_disabled_by_default(self):
        async with await start_server(0, host=LOOPBACK) as server:
            self.assertIsNone(server.web)

    async def test_static_assets_snapshot_activity_and_readonly_guard(self):
        market = Market.load(ROOT / "fixtures" / "demo_market.json")
        market.day = "20270104"
        async with await start_server(0, market, host=LOOPBACK, web_port=0) as server:
            self.assertIsNotNone(server.web)
            tcp_port = server.sockets[0].getsockname()[1]
            base_url = server.web.url

            async with aiohttp.ClientSession() as http:
                # Static files load cleanly with nosniff header.
                async with http.get(f"{base_url}/") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                    html = await resp.text()
                    self.assertIn("paperctp", html)
                    self.assertIn("account-select", html)
                    self.assertIn("chart-stage", html)
                    self.assertIn("/static/app.js", html)

                for asset, expected_ct in (("style.css", "text/css"), ("app.js", "javascript")):
                    async with http.get(f"{base_url}/static/{asset}") as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn(expected_ct, resp.headers.get("Content-Type", ""))

                # Empty snapshot before any account logs in still shows configured quotes by default.
                async with http.get(f"{base_url}/api/snapshot") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
                    empty = await resp.json()
                    self.assertEqual(empty["server"]["trading_day"], "20270104")
                    self.assertEqual(empty["accounts"], [])
                    self.assertEqual([q["symbol"] for q in empty["quotes"]], ["m2701", "rb2701"])

                # Snapshot with quotes=0 omits quotes array while preserving server quote count.
                async with http.get(f"{base_url}/api/snapshot?quotes=0") as resp:
                    self.assertEqual(resp.status, 200)
                    slim = await resp.json()
                    self.assertNotIn("quotes", slim)
                    self.assertEqual(slim["server"]["quotes"], 2)

                # Dedicated quotes endpoint supports filtering and bounded limit.
                async with http.get(f"{base_url}/api/quotes?q=rb") as resp:
                    self.assertEqual(resp.status, 200)
                    qdata = await resp.json()
                    self.assertEqual(qdata["total"], 2)
                    self.assertEqual(qdata["matched"], 1)
                    self.assertEqual([q["symbol"] for q in qdata["quotes"]], ["rb2701"])
                async with http.get(f"{base_url}/api/quotes?limit=1") as resp:
                    self.assertEqual(resp.status, 200)
                    qdata = await resp.json()
                    self.assertEqual(qdata["matched"], 2)
                    self.assertEqual(len(qdata["quotes"]), 1)
                async with http.get(f"{base_url}/api/quotes?limit=bad") as resp:
                    self.assertEqual(resp.status, 400)

                # Mutating HTTP methods are strictly rejected with 405.
                for method in ("POST", "PUT", "DELETE"):
                    async with http.request(method, f"{base_url}/api/snapshot") as resp:
                        self.assertEqual(resp.status, 405)
                        self.assertEqual(resp.headers.get("Allow"), "GET, HEAD")

                # Log in two accounts, place orders with fills and frozen conditional close, then inject a mark tick.
                await self._send_lines(tcp_port, [
                    "HELLO\t3",
                    "AUTH\t1\t9999\talice\tapp",
                    "LOGIN\t2\t9999\talice",
                    "SETTLE\t3\t9999\talice",
                    # Buy 2 rb2701 @3502 -> immediately fills 2 @3502.
                    "INSERT\t4\trb2701\t1\t0\t0\t3502\t2",
                    # Close 2 m2701 @2901 -> immediately fills 2 @2901.
                    "INSERT\t5\tm2701\t2\t0\t1\t2901\t2",
                    # Conditional close 1 m2701 @2901 when last > 3000 -> rests active with frozen=1.
                    "INSERT\t6\tm2701\t3\t0\t1\t2901\t1\t2\t3\t1\t5\t3000",
                    # Push rb2701 mark up to 3510 so long positions show positive PnL.
                    "TICK\t7\t20270104\trb2701\t3509\t3511\t3510\t3300\t3700\t5\t5\t09:35:00",
                ])
                await self._send_lines(tcp_port, [
                    "HELLO\t3",
                    "AUTH\t1\t1080\tbob\tapp",
                    "LOGIN\t2\t1080\tbob",
                    "SETTLE\t3\t1080\tbob",
                ])

                async with http.get(f"{base_url}/api/snapshot") as resp:
                    self.assertEqual(resp.status, 200)
                    snap = await resp.json()
                    self.assertEqual(snap["server"]["accounts"], 2)
                    self.assertEqual([(a["broker"], a["user"]) for a in snap["accounts"]],
                                     [("1080", "bob"), ("9999", "alice")])
                    alice = snap["accounts"][1]
                    self.assertEqual(alice["counts"]["active_orders"], 1)
                    self.assertEqual(alice["counts"]["orders"], 3)
                    self.assertEqual(alice["counts"]["trades"], 2)
                    self.assertGreater(Decimal(alice["funds"]["position_profit"]), 0)
                    self.assertGreater(Decimal(alice["funds"]["risk_ratio_pct"]), 0)

                    # Verify SHFE split buckets (rb2701 today + yesterday) and DCE merged bucket (m2701).
                    pos_by_key = {(p["symbol"], p["position_date"]): p for p in alice["positions"]}
                    self.assertIn(("rb2701", "today"), pos_by_key)
                    self.assertIn(("rb2701", "yesterday"), pos_by_key)
                    self.assertIn(("m2701", "combined"), pos_by_key)
                    self.assertEqual(pos_by_key[("rb2701", "today")]["volume"], 2)
                    self.assertEqual(pos_by_key[("rb2701", "today")]["basis"], "3502.00")
                    self.assertEqual(pos_by_key[("rb2701", "today")]["mark"], "3510")
                    self.assertEqual(pos_by_key[("rb2701", "today")]["position_profit"], "160.00")
                    self.assertEqual(pos_by_key[("m2701", "combined")]["frozen"], 1)
                    self.assertEqual(pos_by_key[("m2701", "combined")]["closable"], 0)

                # Activity endpoint returns newest-first orders, trades, and equity history.
                async with http.get(f"{base_url}/api/accounts/9999/alice/activity") as resp:
                    self.assertEqual(resp.status, 200)
                    act = await resp.json()
                    self.assertEqual(len(act["orders"]), 3)
                    self.assertEqual(act["orders"][0]["symbol"], "m2701")
                    self.assertEqual(act["orders"][0]["status_label"], "条件未触发")
                    self.assertTrue(act["orders"][0]["is_live"])
                    self.assertEqual(len(act["trades"]), 2)
                    self.assertEqual(act["settlements"], [])
                    # History should capture init + 2 trades + 1 mark tick.
                    self.assertEqual([p["event"] for p in act["history"]], ["init", "trade", "trade", "tick"])

                # Dedicated history endpoint supports limit and day filter.
                async with http.get(f"{base_url}/api/accounts/9999/alice/history?limit=2") as resp:
                    self.assertEqual(resp.status, 200)
                    hist = await resp.json()
                    self.assertEqual(len(hist["points"]), 2)
                    self.assertEqual(hist["points"][0]["event"], "init")
                    self.assertEqual(hist["points"][-1]["event"], "tick")
                async with http.get(f"{base_url}/api/accounts/9999/alice/history?limit=bad") as resp:
                    self.assertEqual(resp.status, 400)

                # Roll trading day and verify historical settlement + day_roll equity point.
                await self._send_lines(tcp_port, ["HELLO\t3", "DAY\t7\t20270105"])
                async with http.get(f"{base_url}/api/accounts/9999/alice/activity") as resp:
                    self.assertEqual(resp.status, 200)
                    rolled = await resp.json()
                    self.assertEqual(rolled["trading_day"], "20270105")
                    self.assertEqual(len(rolled["settlements"]), 1)
                    self.assertEqual(rolled["settlements"][0]["trading_day"], "20270104")
                    self.assertEqual(rolled["orders"], [])
                    self.assertEqual(rolled["trades"], [])
                    self.assertEqual(rolled["history"][-1]["event"], "day_roll")

                # Unknown account returns 404.
                async with http.get(f"{base_url}/api/accounts/9999/nobody/activity") as resp:
                    self.assertEqual(resp.status, 404)
                async with http.get(f"{base_url}/api/accounts/9999/nobody/history") as resp:
                    self.assertEqual(resp.status, 404)

    async def test_preregistered_accounts_and_sqlite_equity_history_persistence(self):
        with TemporaryDirectory(prefix=".paperctp-check-", dir=ROOT) as directory:
            market_path = Path(directory) / "market.json"
            state_path = Path(directory) / "paper.sqlite"
            market_path.write_text(json.dumps({
                "trading_day": "20270104",
                "quotes": {
                    "rb2701": {
                        "bid": 3500, "ask": 3501, "last": 3500, "lower": 3300, "upper": 3700,
                        "bid_volume": 4, "ask_volume": 4, "time": "09:30:00",
                    }
                },
                "accounts": [
                    {"broker": "9999", "user": "seeded", "starting_cash": 500000},
                ],
            }), encoding="ascii")
            market = Market.load(market_path)

            async with await start_server(0, market, host=LOOPBACK, state_path=state_path, web_port=0) as server:
                tcp_port = server.sockets[0].getsockname()[1]
                async with aiohttp.ClientSession() as http:
                    # Pre-registered account is immediately available before any CTP login.
                    async with http.get(f"{server.web.url}/api/snapshot") as resp:
                        snap = await resp.json()
                        self.assertEqual(len(snap["accounts"]), 1)
                        self.assertEqual(snap["accounts"][0]["user"], "seeded")
                        self.assertEqual(snap["accounts"][0]["funds"]["balance"], "500000.00")

                    await self._send_lines(tcp_port, [
                        "HELLO\t3",
                        "AUTH\t1\t9999\tseeded\tapp",
                        "LOGIN\t2\t9999\tseeded",
                        "SETTLE\t3\t9999\tseeded",
                        "INSERT\t4\trb2701\t1\t0\t0\t3501\t1",
                        "TICK\t5\t20270104\trb2701\t3519\t3521\t3520\t3300\t3700\t4\t4\t09:31:00",
                        # Same last price -> balance unchanged, should not add duplicate tick point.
                        "TICK\t6\t20270104\trb2701\t3519\t3521\t3520\t3300\t3700\t4\t4\t09:32:00",
                    ])
                    # With SQLite enabled, in-memory equity_history only retains the latest point for dedup.
                    acct = server.exchange.accounts[("9999", "seeded")]
                    self.assertEqual(len(acct.equity_history), 1)

                    # Add enough distinct ticks to exercise SQLite-side downsampling.
                    more_ticks = [
                        f"TICK\t{10 + i}\t20270104\trb2701\t{3520 + i}\t{3522 + i}\t{3521 + i}\t3300\t3700\t4\t4\t09:33:{i:02d}"
                        for i in range(1, 18)
                    ]
                    await self._send_lines(tcp_port, ["HELLO\t3", *more_ticks])
                    self.assertEqual(len(acct.equity_history), 1)
                    async with http.get(f"{server.web.url}/api/accounts/9999/seeded/history?limit=5") as resp:
                        self.assertEqual(resp.status, 200)
                        sampled = await resp.json()
                        self.assertEqual(len(sampled["points"]), 5)
                        self.assertEqual(sampled["points"][0]["event"], "init")
                        self.assertEqual(sampled["points"][0]["balance"], "500000.00")
                        self.assertEqual(sampled["points"][-1]["balance"], "500370.00")

            # Restart against the same SQLite DB and verify account & equity history persist intact.
            async with await start_server(0, market, host=LOOPBACK, state_path=state_path, web_port=0) as server:
                async with aiohttp.ClientSession() as http:
                    async with http.get(f"{server.web.url}/api/accounts/9999/seeded/history") as resp:
                        self.assertEqual(resp.status, 200)
                        hist = await resp.json()
                        self.assertEqual(len(hist["points"]), 20)
                        self.assertEqual(hist["points"][0]["event"], "init")
                        self.assertEqual(hist["points"][1]["event"], "trade")
                        self.assertEqual(hist["points"][2]["event"], "tick")
                        self.assertEqual(hist["points"][0]["balance"], "500000.00")
                        self.assertEqual(hist["points"][-1]["balance"], "500370.00")


if __name__ == "__main__":
    unittest.main()
