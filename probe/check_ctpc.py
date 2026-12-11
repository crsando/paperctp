#!/usr/bin/env python3
"""Run the existing macOS ctp.luajit build against an ephemeral paperctp front."""

import argparse
import asyncio
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from paperctp import session

PROJECT = Path(__file__).resolve().parent
CLIENT = PROJECT.parent.parent / "ctp.luajit"


async def check(libdir):
    async with await asyncio.start_server(session, "127.0.0.1", 0) as server:
        _, port = server.sockets[0].getsockname()
        for mode in ("evaluation", "production"):
            with TemporaryDirectory(prefix=".ctpc-flow-", dir=PROJECT) as flow:
                env = dict(os.environ, CTPC_LIBDIR=str(libdir), CTPC_FLOW_DIR=flow,
                           LUA_PATH=f"{CLIENT}/lua/?.lua;{CLIENT}/lua/?/init.lua;;")
                process = await asyncio.create_subprocess_exec(
                    "luajit", str(PROJECT / "check_ctpc.lua"), str(port), mode,
                    env=env, cwd=PROJECT,
                )
                try:
                    status = await asyncio.wait_for(process.wait(), 10)
                except asyncio.TimeoutError:
                    if process.returncode is None:
                        process.kill()
                    await process.wait()
                    raise RuntimeError(f"{mode} LuaJIT probe timed out") from None
                if status != 0:
                    raise RuntimeError(f"{mode} LuaJIT probe exited with status {status}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--libdir", type=Path, default=CLIENT / "build" / "ctp-6.7.13-macos")
    args = parser.parse_args()
    libdir = args.libdir.resolve()
    if not (libdir / "libctpc.dylib").is_file():
        parser.error(f"existing libctpc.dylib not found in {libdir}")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    asyncio.run(check(libdir))


if __name__ == "__main__":
    main()
