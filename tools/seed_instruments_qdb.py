#!/usr/bin/env python3
"""Cold-start futures instruments from a CTP profile into QuestDB ctp_instrument."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TOOLS_DIR = Path(__file__).resolve().parent
DUMP_SCRIPT = TOOLS_DIR / "dump_instruments.lua"
BJ_TZ = timezone(timedelta(hours=8))

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ctp_instrument (
    ts TIMESTAMP,
    symbol SYMBOL CAPACITY 4096,
    exchange_id SYMBOL,
    product_id SYMBOL,
    product_class SYMBOL,
    instrument_name STRING,
    volume_multiple LONG,
    price_tick DOUBLE,
    long_margin_ratio DOUBLE,
    short_margin_ratio DOUBLE,
    open_date SYMBOL,
    expire_date SYMBOL,
    is_trading BOOLEAN,
    max_limit_order_volume LONG,
    max_market_order_volume LONG,
    position_date_type SYMBOL,
    trading_day SYMBOL,
    source SYMBOL,
    updated_at TIMESTAMP
) TIMESTAMP(ts) PARTITION BY YEAR WAL
DEDUP UPSERT KEYS(ts, symbol);
""".strip()


def qdb_exec(qdb_url: str, sql: str, timeout: float = 15.0) -> dict:
    url = f"{qdb_url.rstrip('/')}/exec?{urllib.parse.urlencode({'query': sql})}"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"QuestDB SQL error ({err.code}): {body}") from None


def qdb_write_ilp(qdb_url: str, lines: list[str], timeout: float = 30.0) -> None:
    url = f"{qdb_url.rstrip('/')}/write"
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "text/plain; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status not in (200, 204):
                raise RuntimeError(f"Unexpected QuestDB /write status {resp.status}")
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"QuestDB /write error ({err.code}): {body}") from None


def _escape_tag(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace(",", "\\,")
        .replace("=", "\\=")
        .replace(" ", "\\ ")
        .replace("\n", "")
        .replace("\r", "")
    )


def _escape_str(value: str) -> str:
    cleaned = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("\r", "")
    return f'"{cleaned}"'


def _char_code(value) -> str:
    if isinstance(value, int) and 32 <= value <= 126:
        return chr(value)
    if isinstance(value, str) and value:
        return value[0]
    return ""


def _valid_positive(value, *, max_value: float = 1e300) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if math.isfinite(value) and 0 < value < max_value:
            return float(value)
    return None


def _valid_margin(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if math.isfinite(value) and 0 < value <= 1.0:
            return float(value)
    return None


def _valid_int(value) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    return None


def day_ts_ns(trading_day: str) -> int:
    if len(trading_day) == 8 and trading_day.isdigit():
        dt = datetime(int(trading_day[:4]), int(trading_day[4:6]), int(trading_day[6:8]), tzinfo=BJ_TZ)
    else:
        now_bj = datetime.now(BJ_TZ)
        dt = datetime(now_bj.year, now_bj.month, now_bj.day, tzinfo=BJ_TZ)
    return int(dt.timestamp()) * 1_000_000_000


def to_ilp_line(item: dict, *, trading_day: str, source: str, ts_ns: int, updated_us: int) -> str | None:
    symbol = str(item.get("InstrumentID") or "").strip()
    if not symbol:
        return None

    tags = [("symbol", symbol)]
    for col, raw in (
        ("exchange_id", str(item.get("ExchangeID") or "").strip()),
        ("product_id", str(item.get("ProductID") or "").strip()),
        ("product_class", _char_code(item.get("ProductClass"))),
        ("open_date", str(item.get("OpenDate") or "").strip()),
        ("expire_date", str(item.get("ExpireDate") or "").strip()),
        ("position_date_type", _char_code(item.get("PositionDateType"))),
        ("trading_day", trading_day),
        ("source", source),
    ):
        if raw:
            tags.append((col, raw))

    fields = []
    name = str(item.get("InstrumentName") or "").strip()
    if name:
        fields.append(f"instrument_name={_escape_str(name)}")

    mult = _valid_int(item.get("VolumeMultiple"))
    if mult is not None:
        fields.append(f"volume_multiple={mult}i")

    tick = _valid_positive(item.get("PriceTick"))
    if tick is not None:
        fields.append(f"price_tick={tick}")

    long_mr = _valid_margin(item.get("LongMarginRatio"))
    if long_mr is not None:
        fields.append(f"long_margin_ratio={long_mr}")

    short_mr = _valid_margin(item.get("ShortMarginRatio"))
    if short_mr is not None:
        fields.append(f"short_margin_ratio={short_mr}")

    is_trading = bool(item.get("IsTrading"))
    fields.append(f"is_trading={'t' if is_trading else 'f'}")

    max_lim = _valid_int(item.get("MaxLimitOrderVolume"))
    if max_lim is not None:
        fields.append(f"max_limit_order_volume={max_lim}i")

    max_mkt = _valid_int(item.get("MaxMarketOrderVolume"))
    if max_mkt is not None:
        fields.append(f"max_market_order_volume={max_mkt}i")

    fields.append(f"updated_at={updated_us}t")

    tag_part = ",".join(f"{k}={_escape_tag(v)}" for k, v in tags)
    field_part = ",".join(fields)
    return f"ctp_instrument,{tag_part} {field_part} {ts_ns}"


def dump_from_ctp(profile: str) -> dict:
    proc = subprocess.run(
        ["luajit", str(DUMP_SCRIPT), profile],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.stderr:
        print(proc.stderr, end="", file=sys.stderr)
    if proc.returncode != 0:
        raise RuntimeError(f"dump_instruments.lua exited with code {proc.returncode}")
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("dump_instruments.lua produced no JSON output")
    return json.loads(lines[-1])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="simnow-7x24", help="CTP trader profile in ~/.ctp.luajit/accounts.lua")
    parser.add_argument("--questdb", default="http://192.168.5.18:9000", help="QuestDB HTTP base URL")
    parser.add_argument("--from-json", type=Path, help="Read dumped JSON file instead of querying CTP")
    parser.add_argument("--save-json", type=Path, help="Optionally save raw CTP dump to JSON file")
    parser.add_argument("--dry-run", action="store_true", help="Dump and validate without writing to QuestDB")
    args = parser.parse_args()

    if args.from_json:
        payload = json.loads(args.from_json.read_text(encoding="utf-8"))
    else:
        payload = dump_from_ctp(args.profile)

    if args.save_json:
        args.save_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    instruments = payload.get("instruments") or []
    trading_day = str(payload.get("trading_day") or "").strip()
    source = str(payload.get("profile") or args.profile).strip()
    if not instruments:
        raise SystemExit("error: no instruments returned")

    ts_ns = day_ts_ns(trading_day)
    updated_us = int(time.time() * 1_000_000)
    ilp_lines = []
    for item in instruments:
        line = to_ilp_line(item, trading_day=trading_day, source=source, ts_ns=ts_ns, updated_us=updated_us)
        if line:
            ilp_lines.append(line)

    print(f"Prepared {len(ilp_lines)} futures instruments (profile={source}, trading_day={trading_day or 'today'})")
    if args.dry_run:
        print("Sample ILP:", ilp_lines[0])
        return

    qdb_exec(args.questdb, CREATE_TABLE_SQL)
    batch_size = 500
    for i in range(0, len(ilp_lines), batch_size):
        qdb_write_ilp(args.questdb, ilp_lines[i:i + batch_size])
    print(f"Imported {len(ilp_lines)} rows into {args.questdb}/ctp_instrument")


if __name__ == "__main__":
    main()
