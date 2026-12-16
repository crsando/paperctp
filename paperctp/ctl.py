#!/usr/bin/env python3
"""Control and monitoring CLI for a paperctp server."""

import argparse
from decimal import Decimal, InvalidOperation
import json
import os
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

FUNDS_FIELDS = ("broker", "user", "delta", "balance", "available", "margin", "pre_balance")


def _format_amount(value):
    if isinstance(value, bool):
        raise ValueError(f"Invalid amount: {value}")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except InvalidOperation as error:
        raise ValueError(f"Invalid amount: {value}") from error
    if not dec.is_finite():
        raise ValueError(f"Invalid amount: {value}")
    text = format(dec, "f")
    return "0" if text == "-0" else text


def _check_field(name, value):
    if not isinstance(value, str) or not value or any(ch in value for ch in "\t\r\n"):
        raise ValueError(f"Invalid {name}: {value!r}")
    return value


def _roundtrip(port, commands, *, host=DEFAULT_CTL_HOST, timeout=3.0):
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        payload = "".join("\t".join(cmd) + "\n" for cmd in commands).encode("ascii")
        sock.sendall(payload)
        stream = sock.makefile("rb")
        replies = []
        for _ in commands:
            line = stream.readline()
            if not line.endswith(b"\n"):
                raise RuntimeError("Server closed connection before replying")
            replies.append(line[:-1].removesuffix(b"\r").decode("ascii").split("\t"))
        return replies


def _control_roundtrip(port, command, *, host=DEFAULT_CTL_HOST, timeout=3.0, token=None):
    commands = [("HELLO", "3")]
    if token:
        commands.append(("CTL", "0", token))
    commands.append(command)
    replies = _roundtrip(port, commands, host=host, timeout=timeout)
    if replies[0] != ["OK"]:
        raise RuntimeError(f"Unexpected HELLO reply: {replies[0]}")
    if token:
        auth = replies[1]
        if auth[0] == "ERROR":
            raise RuntimeError(f"Server error {auth[3]}: {auth[4]}")
        if auth != ["CTL", "0", "OK"]:
            raise RuntimeError(f"Unexpected CTL reply: {auth}")
    return replies[-1]


def ping(port=DEFAULT_PORT, *, host=DEFAULT_CTL_HOST, timeout=3.0):
    (hello,) = _roundtrip(port, [("HELLO", "3")], host=host, timeout=timeout)
    if hello != ["OK"]:
        raise RuntimeError(f"Unexpected HELLO reply: {hello}")
    return True


def query_status(port=DEFAULT_PORT, *, host=DEFAULT_CTL_HOST, timeout=3.0):
    hello, reply = _roundtrip(port, [("HELLO", "3"), ("STATUS", "1")], host=host, timeout=timeout)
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


def send_day(day, port=DEFAULT_PORT, *, host=DEFAULT_CTL_HOST, timeout=3.0, token=None):
    reply = _control_roundtrip(port, ("DAY", "1", day), host=host, timeout=timeout, token=token)
    if reply[0] == "ERROR":
        raise RuntimeError(f"Server error {reply[3]}: {reply[4]}")
    if reply != ["DAY", "1", day]:
        raise RuntimeError(f"Unexpected DAY reply: {reply}")
    return day


def send_step(port=DEFAULT_PORT, *, host=DEFAULT_CTL_HOST, timeout=3.0, token=None):
    reply = _control_roundtrip(port, ("STEP", "1"), host=host, timeout=timeout, token=token)
    if reply[0] == "ERROR":
        raise RuntimeError(f"Server error {reply[3]}: {reply[4]}")
    if reply[:2] != ["STEP", "1"] or len(reply) != 5:
        raise RuntimeError(f"Unexpected STEP reply: {reply}")
    return {"cursor": int(reply[2]), "trading_day": reply[3], "result": reply[4]}


def _send_funds_command(command, broker, user, amount=None, *,
                        port=DEFAULT_PORT, host=DEFAULT_CTL_HOST, timeout=3.0, token=None):
    fields = [command, "1", _check_field("broker", broker), _check_field("user", user)]
    if amount is not None:
        fields.append(_format_amount(amount))
    reply = _control_roundtrip(port, tuple(fields), host=host, timeout=timeout, token=token)
    if reply[0] == "ERROR":
        raise RuntimeError(f"Server error {reply[3]}: {reply[4]}")
    if reply[:2] != [command, "1"] or len(reply) != 2 + len(FUNDS_FIELDS):
        raise RuntimeError(f"Unexpected {command} reply: {reply}")
    return dict(zip(FUNDS_FIELDS, reply[2:]))


def send_deposit(broker, user, amount, port=DEFAULT_PORT, *, host=DEFAULT_CTL_HOST, timeout=3.0, token=None):
    return _send_funds_command("DEPOSIT", broker, user, amount,
                               port=port, host=host, timeout=timeout, token=token)


def send_withdraw(broker, user, amount, port=DEFAULT_PORT, *, host=DEFAULT_CTL_HOST, timeout=3.0, token=None):
    return _send_funds_command("WITHDRAW", broker, user, amount,
                               port=port, host=host, timeout=timeout, token=token)


def send_reset(broker, user, amount=None, port=DEFAULT_PORT, *, host=DEFAULT_CTL_HOST, timeout=3.0, token=None):
    return _send_funds_command("RESET", broker, user, amount,
                               port=port, host=host, timeout=timeout, token=token)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=DEFAULT_CTL_HOST, help=f"Server host (default: {DEFAULT_CTL_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--timeout", type=float, default=3.0)
    parser.add_argument("--token", help="Control token for write control commands (default: PAPERCTP_CONTROL_TOKEN)")
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("ping", help="Check whether the server accepts HELLO")

    status_parser = sub.add_parser("status", help="Query server metrics and state summary")
    status_parser.add_argument("--json", action="store_true", help="Print metrics as JSON")

    day_parser = sub.add_parser("day", help="Advance trading day (YYYYMMDD)")
    day_parser.add_argument("trading_day")

    step_parser = sub.add_parser("step", help="Advance one event in replay mode")
    step_parser.add_argument("--json", action="store_true", help="Print step result as JSON")

    deposit_parser = sub.add_parser("deposit", help="Deposit funds into an existing account")
    deposit_parser.add_argument("broker")
    deposit_parser.add_argument("user")
    deposit_parser.add_argument("amount")
    deposit_parser.add_argument("--json", action="store_true", help="Print result as JSON")

    withdraw_parser = sub.add_parser("withdraw", help="Withdraw available funds from an existing account")
    withdraw_parser.add_argument("broker")
    withdraw_parser.add_argument("user")
    withdraw_parser.add_argument("amount")
    withdraw_parser.add_argument("--json", action="store_true", help="Print result as JSON")

    reset_parser = sub.add_parser("reset", help="Reset an existing account's balance (preserving positions/orders)")
    reset_parser.add_argument("broker")
    reset_parser.add_argument("user")
    reset_parser.add_argument("amount", nargs="?", default=None,
                              help="Target balance (default: account starting cash)")
    reset_parser.add_argument("--json", action="store_true", help="Print result as JSON")

    args = parser.parse_args(argv)
    token = args.token if args.token is not None else os.environ.get("PAPERCTP_CONTROL_TOKEN")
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
            day = send_day(args.trading_day, args.port, host=args.host, timeout=args.timeout, token=token)
            print(f"trading_day={day}")
        elif args.action == "step":
            data = send_step(args.port, host=args.host, timeout=args.timeout, token=token)
            if args.json:
                print(json.dumps(data, sort_keys=False))
            else:
                print(f"cursor={data['cursor']} trading_day={data['trading_day']} result={data['result']}")
        elif args.action in ("deposit", "withdraw", "reset"):
            if args.action == "deposit":
                data = send_deposit(args.broker, args.user, args.amount,
                                    args.port, host=args.host, timeout=args.timeout, token=token)
            elif args.action == "withdraw":
                data = send_withdraw(args.broker, args.user, args.amount,
                                     args.port, host=args.host, timeout=args.timeout, token=token)
            else:
                data = send_reset(args.broker, args.user, args.amount,
                                  args.port, host=args.host, timeout=args.timeout, token=token)
            if args.json:
                print(json.dumps(data, sort_keys=False))
            else:
                print(" ".join(f"{key}={value}" for key, value in data.items()))
    except (OSError, RuntimeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
