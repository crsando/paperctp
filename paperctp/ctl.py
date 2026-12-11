#!/usr/bin/env python3
"""Control and monitoring CLI for a paperctp server."""

import argparse
import json
import socket
import sys

from .server import DEFAULT_PORT

DEFAULT_CTL_HOST = "127.0.0.1"

STATUS_FIELDS = (
    "trading_day",
    "uptime_sec",
    "clients",
    "accounts",
    "active_orders",
    "orders",
    "trades",
    "quotes",
    "replay_cursor",
    "replay_total",
    "revision",
)


def _roundtrip(port, commands, *, host=DEFAULT_CTL_HOST, timeout=3.0):
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        stream = sock.makefile("rwb", buffering=0)
        payload = "".join("\t".join(cmd) + "\n" for cmd in commands).encode("ascii")
        stream.write(payload)
        replies = []
        for _ in commands:
            line = stream.readline()
            if not line.endswith(b"\n"):
                raise RuntimeError("Server closed connection before replying")
            replies.append(line[:-1].decode("ascii").split("\t"))
        return replies


def ping(port=DEFAULT_PORT, *, host=DEFAULT_CTL_HOST, timeout=3.0):
    (hello,) = _roundtrip(port, [("HELLO", "2")], host=host, timeout=timeout)
    if hello != ["OK"]:
        raise RuntimeError(f"Unexpected HELLO reply: {hello}")
    return True


def query_status(port=DEFAULT_PORT, *, host=DEFAULT_CTL_HOST, timeout=3.0):
    hello, reply = _roundtrip(port, [("HELLO", "2"), ("STATUS", "1")], host=host, timeout=timeout)
    if hello != ["OK"]:
        raise RuntimeError(f"Unexpected HELLO reply: {hello}")
    if reply[0] == "ERROR":
        raise RuntimeError(f"Server error {reply[3]}: {reply[4]}")
    if reply[:2] != ["STATUS", "1"] or len(reply) != 2 + len(STATUS_FIELDS):
        raise RuntimeError(f"Unexpected STATUS reply: {reply}")
    values = reply[2:]
    data = {"trading_day": values[0]}
    for key, raw in zip(STATUS_FIELDS[1:], values[1:]):
        data[key] = int(raw)
    return data


def send_day(day, port=DEFAULT_PORT, *, host=DEFAULT_CTL_HOST, timeout=3.0):
    hello, reply = _roundtrip(port, [("HELLO", "2"), ("DAY", "1", day)], host=host, timeout=timeout)
    if hello != ["OK"]:
        raise RuntimeError(f"Unexpected HELLO reply: {hello}")
    if reply[0] == "ERROR":
        raise RuntimeError(f"Server error {reply[3]}: {reply[4]}")
    if reply != ["DAY", "1", day]:
        raise RuntimeError(f"Unexpected DAY reply: {reply}")
    return day


def send_step(port=DEFAULT_PORT, *, host=DEFAULT_CTL_HOST, timeout=3.0):
    hello, reply = _roundtrip(port, [("HELLO", "2"), ("STEP", "1")], host=host, timeout=timeout)
    if hello != ["OK"]:
        raise RuntimeError(f"Unexpected HELLO reply: {hello}")
    if reply[0] == "ERROR":
        raise RuntimeError(f"Server error {reply[3]}: {reply[4]}")
    if reply[:2] != ["STEP", "1"] or len(reply) != 5:
        raise RuntimeError(f"Unexpected STEP reply: {reply}")
    return {"cursor": int(reply[2]), "trading_day": reply[3], "result": reply[4]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=DEFAULT_CTL_HOST, help=f"Server host (default: {DEFAULT_CTL_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--timeout", type=float, default=3.0)
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("ping", help="Check whether the server accepts HELLO")

    status_parser = sub.add_parser("status", help="Query server metrics and state summary")
    status_parser.add_argument("--json", action="store_true", help="Print metrics as JSON")

    day_parser = sub.add_parser("day", help="Advance trading day (YYYYMMDD)")
    day_parser.add_argument("trading_day")

    step_parser = sub.add_parser("step", help="Advance one event in replay mode")
    step_parser.add_argument("--json", action="store_true", help="Print step result as JSON")

    args = parser.parse_args(argv)
    try:
        if args.action == "ping":
            ping(args.port, host=args.host, timeout=args.timeout)
            print("ok")
        elif args.action == "status":
            data = query_status(args.port, host=args.host, timeout=args.timeout)
            if args.json:
                print(json.dumps(data, sort_keys=False))
            else:
                print(" ".join(f"{key}={value}" for key, value in data.items()))
        elif args.action == "day":
            day = send_day(args.trading_day, args.port, host=args.host, timeout=args.timeout)
            print(f"trading_day={day}")
        elif args.action == "step":
            data = send_step(args.port, host=args.host, timeout=args.timeout)
            if args.json:
                print(json.dumps(data, sort_keys=False))
            else:
                print(f"cursor={data['cursor']} trading_day={data['trading_day']} result={data['result']}")
    except (OSError, RuntimeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
