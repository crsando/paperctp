"""Test operational features: journald logging, STATUS monitoring, CLI control, and SIGTERM shutdown."""

import asyncio
import io
import json
import logging
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from paperctp.ctl import ping, query_status, send_day, send_step
from paperctp.exchange import load_replay
from paperctp.log import PaperFormatter, configure_logging, stderr_is_journal
from paperctp.market import Market
from paperctp.server import DEFAULT_HOST, start_server

ROOT = Path(__file__).resolve().parent.parent
LOOPBACK = "127.0.0.1"


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK, 0))
        return sock.getsockname()[1]


class LoggingTest(unittest.TestCase):
    def tearDown(self):
        logger = logging.getLogger("paperctp")
        logger.handlers.clear()
        logger.addHandler(logging.NullHandler())

    def test_journal_formatter_prefixes_all_lines(self):
        stream = io.StringIO()
        logger = configure_logging("debug", "journal", stream=stream)
        logger.info("listening host=127.0.0.1 port=18614")
        logger.warning("line1\nline2")
        logger.error("boom")
        lines = stream.getvalue().splitlines()
        self.assertEqual(lines, [
            "<6>listening host=127.0.0.1 port=18614",
            "<4>line1",
            "<4>line2",
            "<3>boom",
        ])

    def test_text_formatter_and_level_filtering(self):
        stream = io.StringIO()
        logger = configure_logging("warn", "text", stream=stream)
        logger.info("hidden")
        logger.warning("visible")
        output = stream.getvalue()
        self.assertNotIn("hidden", output)
        self.assertRegex(output.strip(), r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} WARN  visible$")

    def test_stderr_is_journal_matches_dev_and_ino(self):
        with TemporaryDirectory(prefix=".paperctp-check-", dir=ROOT) as directory:
            path = Path(directory) / "stream.log"
            with open(path, "w", encoding="utf-8") as handle:
                st = os.fstat(handle.fileno())
                self.assertTrue(stderr_is_journal(handle, {"JOURNAL_STREAM": f"{st.st_dev}:{st.st_ino}"}))
                self.assertFalse(stderr_is_journal(handle, {"JOURNAL_STREAM": f"{st.st_dev}:{st.st_ino + 1}"}))
                self.assertFalse(stderr_is_journal(handle, {}))

    def test_invalid_log_options_raise(self):
        with self.assertRaises(ValueError):
            configure_logging("verbose", "text")
        with self.assertRaises(ValueError):
            configure_logging("info", "xml")
        self.assertIsInstance(PaperFormatter(journal=True), PaperFormatter)


class StatusAndCtlTest(unittest.IsolatedAsyncioTestCase):
    async def test_status_metrics_and_ctl_helpers(self):
        market = Market.load(ROOT / "fixtures" / "demo_market.json")
        market.day = "20270104"
        with TemporaryDirectory(prefix=".paperctp-check-", dir=ROOT) as directory:
            replay_path = Path(directory) / "ticks.jsonl"
            replay_path.write_text(json.dumps({"type": "DAY", "trading_day": "20270105"}) + "\n", encoding="ascii")
            replay = load_replay(replay_path, market)
            async with await start_server(0, market, host=LOOPBACK, state_path=Path(directory) / "paper.sqlite",
                                          replay=replay) as server:
                port = server.sockets[0].getsockname()[1]
                # STATUS before HELLO must fail with state error.
                reader, writer = await asyncio.open_connection(LOOPBACK, port)
                try:
                    writer.write(b"STATUS\t1\n")
                    await writer.drain()
                    rejected = (await asyncio.wait_for(reader.readline(), 2)).decode("ascii").strip().split("\t")
                    self.assertEqual(rejected[:4], ["ERROR", "1", "STATUS", "2"])

                    # Log in and place one conditional resting order so metrics are non-zero.
                    for line in (
                        "HELLO\t3\n",
                        "AUTH\t1\t9999\tpaper\tapp\n",
                        "LOGIN\t2\t9999\tpaper\n",
                        "SETTLE\t3\t9999\tpaper\n",
                    ):
                        writer.write(line.encode("ascii"))
                        await writer.drain()
                        await asyncio.wait_for(reader.readline(), 2)
                    writer.write(b"INSERT\t4\trb2701\t1\t0\t0\t3500\t1\t2\t3\t1\t5\t3600\n")
                    await writer.drain()
                    # Two-stage ORDER: submitted (stage 1) + accepted (stage 2).
                    await asyncio.wait_for(reader.readline(), 2)
                    await asyncio.wait_for(reader.readline(), 2)

                    self.assertTrue(await asyncio.to_thread(ping, port))
                    status = await asyncio.to_thread(query_status, port)
                    self.assertEqual(status["trading_day"], "20270104")
                    self.assertGreaterEqual(status["uptime_sec"], 0)
                    self.assertEqual(status["clients"], 2)
                    self.assertEqual(status["accounts"], 1)
                    self.assertEqual(status["active_orders"], 1)
                    self.assertEqual(status["orders"], 1)
                    self.assertEqual(status["trades"], 0)
                    self.assertEqual(status["quotes"], 2)
                    self.assertEqual(status["replay_cursor"], 0)
                    self.assertEqual(status["replay_total"], 1)
                    self.assertEqual(status["revision"], 2)

                    stepped = await asyncio.to_thread(send_step, port)
                    self.assertEqual(stepped, {"cursor": 1, "trading_day": "20270105", "result": "OK"})
                    rolled = await asyncio.to_thread(send_day, "20270106", port)
                    self.assertEqual(rolled, "20270106")
                finally:
                    writer.close()
                    await writer.wait_closed()

    async def test_control_token_blocks_unauthenticated_mutations(self):
        market = Market.load(ROOT / "fixtures" / "demo_market.json")
        market.day = "20270104"
        with TemporaryDirectory(prefix=".paperctp-check-", dir=ROOT) as directory:
            replay_path = Path(directory) / "ticks.jsonl"
            replay_path.write_text(json.dumps({"type": "DAY", "trading_day": "20270105"}) + "\n", encoding="ascii")
            replay = load_replay(replay_path, market)
            async with await start_server(0, market, host=LOOPBACK, replay=replay,
                                          control_token="secret-ops") as server:
                port = server.sockets[0].getsockname()[1]
                # Read-only status still succeeds without token.
                status = await asyncio.to_thread(query_status, port)
                self.assertEqual(status["trading_day"], "20270104")
                # Mutating control commands fail without token or with wrong token.
                with self.assertRaisesRegex(RuntimeError, "Server error 3"):
                    await asyncio.to_thread(send_step, port)
                with self.assertRaisesRegex(RuntimeError, "Server error 3"):
                    await asyncio.to_thread(send_day, "20270106", port, token="wrong")
                # Valid token authorizes STEP and DAY.
                stepped = await asyncio.to_thread(send_step, port, token="secret-ops")
                self.assertEqual(stepped, {"cursor": 1, "trading_day": "20270105", "result": "OK"})
                rolled = await asyncio.to_thread(send_day, "20270106", port, token="secret-ops")
                self.assertEqual(rolled, "20270106")


class GracefulShutdownTest(unittest.TestCase):
    def test_sigterm_exits_cleanly_even_with_idle_client(self):
        with TemporaryDirectory(prefix=".paperctp-check-", dir=ROOT) as directory:
            port = _free_port()
            state_path = Path(directory) / "paper.sqlite"
            proc = subprocess.Popen(
                [sys.executable, "-m", "paperctp",
                 "--port", str(port),
                 "--market", str(ROOT / "fixtures" / "demo_market.json"),
                 "--state", str(state_path),
                 "--log-level", "info",
                 "--log-format", "journal"],
                cwd=ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            idle_sock = None
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        raise AssertionError(f"Server exited early: {proc.stderr.read()}")
                    try:
                        ping(port, timeout=0.5)
                        break
                    except OSError:
                        time.sleep(0.05)
                else:
                    raise AssertionError("Timed out waiting for paperctp server to listen")

                # Keep an idle client open to verify wait_closed() does not hang on Python 3.12+/3.14.
                idle_sock = socket.create_connection((LOOPBACK, port), timeout=2.0)
                idle_sock.sendall(b"HELLO\t3\n")
                self.assertEqual(idle_sock.recv(16), b"OK\n")

                ctl = subprocess.run(
                    [sys.executable, "-m", "paperctp.ctl", "--host", LOOPBACK, "--port", str(port), "status", "--json"],
                    cwd=ROOT, capture_output=True, text=True, check=True, timeout=5,
                )
                payload = json.loads(ctl.stdout)
                self.assertEqual(payload["clients"], 2)
                self.assertEqual(payload["quotes"], 2)

                proc.send_signal(signal.SIGTERM)
                stdout, stderr = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0, stderr)
                self.assertEqual(stdout, "")
                self.assertEqual(DEFAULT_HOST, LOOPBACK)
                self.assertIn(f"<6>listening host={DEFAULT_HOST} ", stderr)
                self.assertIn("<6>shutdown signal=SIGTERM", stderr)
                self.assertIn("<6>stopped", stderr)
                self.assertTrue(state_path.is_file())
            finally:
                if idle_sock is not None:
                    idle_sock.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()


if __name__ == "__main__":
    unittest.main()
