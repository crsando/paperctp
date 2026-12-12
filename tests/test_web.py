"""End-to-end tests for the read-only embedded WebUI and JSON API."""

import asyncio
from decimal import Decimal
from pathlib import Path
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
                    self.assertIn("/static/app.js", html)

                for asset, expected_ct in (("style.css", "text/css"), ("app.js", "javascript")):
                    async with http.get(f"{base_url}/static/{asset}") as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn(expected_ct, resp.headers.get("Content-Type", ""))

                # Empty snapshot before any account logs in still shows configured quotes.
                async with http.get(f"{base_url}/api/snapshot") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
                    empty = await resp.json()
                    self.assertEqual(empty["server"]["trading_day"], "20270104")
                    self.assertEqual(empty["accounts"], [])
                    self.assertEqual([q["symbol"] for q in empty["quotes"]], ["m2701", "rb2701"])

                # Mutating HTTP methods are strictly rejected with 405.
                for method in ("POST", "PUT", "DELETE"):
                    async with http.request(method, f"{base_url}/api/snapshot") as resp:
                        self.assertEqual(resp.status, 405)
                        self.assertEqual(resp.headers.get("Allow"), "GET, HEAD")

                # Log in two accounts, place orders with fills and frozen lots, then inject a mark tick.
                await self._send_lines(tcp_port, [
                    "HELLO\t3",
                    "AUTH\t1\t9999\talice\tapp",
                    "LOGIN\t2\t9999\talice",
                    "SETTLE\t3\t9999\talice",
                    # Buy 3 rb2701 @3502 -> fills 2 @3501, 1 rests active.
                    "INSERT\t4\trb2701\t1\t0\t0\t3502\t3",
                    # Close 3 m2701 @2901 -> fills 2 @2901, 1 rests with frozen=1.
                    "INSERT\t5\tm2701\t2\t0\t1\t2901\t3",
                    # Push rb2701 mark up to 3510 so long positions show positive PnL.
                    "TICK\t6\t20270104\trb2701\t3509\t3511\t3510\t3300\t3700\t5\t5\t09:35:00",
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
                    self.assertEqual(alice["counts"]["active_orders"], 2)
                    self.assertEqual(alice["counts"]["orders"], 2)
                    self.assertEqual(alice["counts"]["trades"], 2)
                    self.assertGreater(Decimal(alice["funds"]["position_profit"]), 0)
                    self.assertGreater(Decimal(alice["funds"]["risk_ratio_pct"]), 0)

                    # Verify SHFE split buckets (rb2701 today + yesterday) and DCE merged bucket (m2701).
                    pos_by_key = {(p["symbol"], p["position_date"]): p for p in alice["positions"]}
                    self.assertIn(("rb2701", "today"), pos_by_key)
                    self.assertIn(("rb2701", "yesterday"), pos_by_key)
                    self.assertIn(("m2701", "combined"), pos_by_key)
                    self.assertEqual(pos_by_key[("rb2701", "today")]["volume"], 2)
                    self.assertEqual(pos_by_key[("rb2701", "today")]["basis"], "3501.00")
                    self.assertEqual(pos_by_key[("rb2701", "today")]["mark"], "3510")
                    self.assertEqual(pos_by_key[("rb2701", "today")]["position_profit"], "180.00")
                    self.assertEqual(pos_by_key[("m2701", "combined")]["frozen"], 1)
                    self.assertEqual(pos_by_key[("m2701", "combined")]["closable"], 0)

                # Activity endpoint returns newest-first orders and trades.
                async with http.get(f"{base_url}/api/accounts/9999/alice/activity") as resp:
                    self.assertEqual(resp.status, 200)
                    act = await resp.json()
                    self.assertEqual(len(act["orders"]), 2)
                    self.assertEqual(act["orders"][0]["symbol"], "m2701")
                    self.assertEqual(act["orders"][0]["status_label"], "部成挂单")
                    self.assertTrue(act["orders"][0]["is_live"])
                    self.assertEqual(len(act["trades"]), 2)
                    self.assertEqual(act["settlements"], [])

                # Roll trading day and verify historical settlement shows up in activity.
                await self._send_lines(tcp_port, ["HELLO\t3", "DAY\t7\t20270105"])
                async with http.get(f"{base_url}/api/accounts/9999/alice/activity") as resp:
                    self.assertEqual(resp.status, 200)
                    rolled = await resp.json()
                    self.assertEqual(rolled["trading_day"], "20270105")
                    self.assertEqual(len(rolled["settlements"]), 1)
                    self.assertEqual(rolled["settlements"][0]["trading_day"], "20270104")
                    self.assertEqual(rolled["orders"], [])
                    self.assertEqual(rolled["trades"], [])

                # Unknown account returns 404.
                async with http.get(f"{base_url}/api/accounts/9999/nobody/activity") as resp:
                    self.assertEqual(resp.status, 404)


if __name__ == "__main__":
    unittest.main()
