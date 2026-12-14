#!/usr/bin/env python3
"""Exercise paper trading through the original ctp.luajit build and example."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

PROJECT = Path(__file__).resolve().parent.parent
CLIENT = PROJECT.parent / "ctp.luajit"
sys.path.insert(0, str(PROJECT))

from paperctp.exchange import load_replay
from paperctp.market import Market
from paperctp.server import start_server


async def run_lua(script, *args, env, cwd):
    process = await asyncio.create_subprocess_exec(
        "luajit", str(script), *args, env=env, cwd=cwd,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), 20)
    except asyncio.TimeoutError:
        if process.returncode is None:
            process.kill()
        await process.communicate()
        raise RuntimeError(f"{script.name} timed out") from None
    output = stdout.decode(errors="replace")
    print(output, end="")
    if process.returncode:
        raise RuntimeError(f"{script.name} failed with status {process.returncode}")
    return output


async def check(libdir, trader):
    with TemporaryDirectory(prefix=".paperctp-check-", dir=PROJECT) as directory:
        work = Path(directory)
        flow = work / "flow"
        flow.mkdir()
        profile = work / "home" / ".ctp.luajit" / "accounts.lua"
        profile.parent.mkdir(parents=True)
        env = dict(os.environ, HOME=str(work / "home"), CTPC_LIBDIR=str(libdir.resolve()),
                   CTPC_PROVIDER_PAPERCTP=str(trader.resolve()),
                   CTPC_FLOW_DIR=str(flow), LUA_PATH=f"{CLIENT}/lua/?.lua;{CLIENT}/lua/?/init.lua;;")
        market = Market.load(PROJECT / "fixtures" / "demo_market.json")
        market.day = "20270104"
        replay_path = work / "ticks.jsonl"
        ticks = [dict(type="TICK", trading_day=market.day, symbol="IF2701", bid="3900",
                      ask=ask, last=ask, lower="3800", upper="4100", bid_volume=2,
                      ask_volume=volume, time=time)
                 for ask, volume, time in (("3900.2", 1, "09:31:01"), ("3900.4", 3, "09:31:02"))]
        next_day = "20270105"
        ticks.extend((dict(type="DAY", trading_day=next_day),
                      dict(type="TICK", trading_day=next_day, symbol="rb2701", bid=3500, ask=3501,
                           last=3500, lower=3300, upper=3700, bid_volume=4, ask_volume=2, time="09:30:00")))
        replay_path.write_text("\n".join(map(json.dumps, ticks)), encoding="ascii")
        replay = load_replay(replay_path, market)
        state_path = work / "paper.sqlite"
        async with await start_server(0, market, host="127.0.0.1", state_path=state_path,
                                      replay=replay) as server:
            port = server.sockets[0].getsockname()[1]
            profile.write_text(f'''return {{ trader = {{ paper = {{
    front_addr = "tcp://127.0.0.1:{port}", broker = "9999", user = "paper", pass = "paper",
    app_id = "paper", auth_code = "0000000000000000", production = false, provider = "paperctp",
}} }} }}
''', encoding="ascii")
            await run_lua(PROJECT / "tests" / "check_compat.lua", str(port), "--replay", env=env, cwd=work)
            example = CLIENT / "examples" / "trade.lua"
            dry_run = await run_lua(example, "paper", "buy", "rb2701", "--dry-run", env=env, cwd=work)
            if "buy rb2701(SHFE) 1 手 @ 3503  [open 1" not in dry_run or "OrderSysID=" in dry_run:
                raise RuntimeError("trade.lua did not produce the expected dry-run plan")
            fill = await run_lua(example, "paper", "sell", "rb2701", env=env, cwd=work)
            if ("sell rb2701(SHFE) 1 手 @ 3498  [close_yesterday 1" not in fill
                    or "close_yesterday: filled  OrderSysID=" not in fill):
                raise RuntimeError("trade.lua did not fill the paper close-yesterday order")
            missing = await run_lua(example, "paper", "buy", "cu2701", "--dry-run", env=env, cwd=work)
            if ("error: query_depth_market_data:" not in missing
                    or "no market data" not in missing.lower()
                    or "OrderSysID=" in missing):
                raise RuntimeError("trade.lua did not report the missing quote")

        # Exercise same-instance auto-reconnect across a server restart on the same port and state DB.
        server1 = await start_server(0, market, host="127.0.0.1", state_path=state_path, replay=replay)
        reconnect_port = server1.sockets[0].getsockname()[1]
        proc = await asyncio.create_subprocess_exec(
            "luajit", str(PROJECT / "tests" / "check_compat.lua"), str(reconnect_port), "--reconnect",
            env=env, cwd=work, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        server2 = None
        try:
            while True:
                line = await asyncio.wait_for(proc.stdout.readline(), 10)
                if not line:
                    raise RuntimeError("reconnect script exited before READY_FOR_RESTART")
                text = line.decode(errors="replace")
                print(text, end="")
                if "READY_FOR_RESTART" in text:
                    break
            server1.close()
            await server1.wait_closed()
            server1 = None
            await asyncio.sleep(0.15)
            server2 = await start_server(reconnect_port, market, host="127.0.0.1",
                                         state_path=state_path, replay=replay)
            rest, _ = await asyncio.wait_for(proc.communicate(), 15)
            print(rest.decode(errors="replace"), end="")
            if proc.returncode:
                raise RuntimeError(f"reconnect check failed with status {proc.returncode}")
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.communicate()
            if server1 is not None:
                server1.close()
                await server1.wait_closed()
            if server2 is not None:
                server2.close()
                await server2.wait_closed()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--libdir", type=Path, required=True)
    parser.add_argument("--trader", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(check(args.libdir, args.trader))


if __name__ == "__main__":
    main()
