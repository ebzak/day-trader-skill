import argparse
import datetime as dt
import gzip
import json
import math
import sys
import time
import urllib.error
import urllib.request
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

TADAWUL_AST = timezone(timedelta(hours=3))
TADAWUL_QUOTE_FRESHNESS_LIMIT_MINUTES = 45
TADAWUL_SIGNAL_FRESHNESS_LIMIT_MINUTES = 30
TADAWUL_MARKET_OPEN = dt.time(10, 0)
TADAWUL_ORB_END = dt.time(10, 15)
TADAWUL_ENTRY_CUTOFF = dt.time(14, 30)
TADAWUL_FLAT_BY = dt.time(14, 55)
TADAWUL_MARKET_CLOSE = dt.time(15, 0)

DEFAULT_TADAWUL_WATCHLIST: Tuple[str, ...] = (
    "2222.SR",
    "1120.SR",
    "2010.SR",
    "1180.SR",
    "1211.SR",
    "4020.SR",
    "4003.SR",
    "4190.SR",
    "2082.SR",
    "5110.SR",
    "1010.SR",
    "1060.SR",
    "1150.SR",
    "2280.SR",
    "4200.SR",
    "6010.SR",
    "2380.SR",
    "1830.SR",
    "4030.SR",
    "2050.SR",
    "3010.SR",
)


def _floor_to_halala(price: float) -> float:
    return math.floor(price * 100.0 + 1e-9) / 100.0


def _parse_as_of_ast(at_str: Optional[str]) -> dt.datetime:
    if not at_str:
        return dt.datetime.now(TADAWUL_AST)
    parsed = dt.datetime.fromisoformat(at_str)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=TADAWUL_AST)
    return parsed.astimezone(TADAWUL_AST)


def _is_tadawul_session(now_ast: dt.datetime) -> bool:
    # Tadawul regular trading days: Sunday (6) through Thursday (3)
    if now_ast.weekday() not in (6, 0, 1, 2, 3):
        return False
    t = now_ast.time()
    return TADAWUL_MARKET_OPEN <= t <= TADAWUL_MARKET_CLOSE


def _check_quote_freshness(
    quote_ts: Optional[dt.datetime],
    now_ast: dt.datetime,
    limit_minutes: int = TADAWUL_QUOTE_FRESHNESS_LIMIT_MINUTES,
) -> Tuple[bool, Optional[float], str]:
    if quote_ts is None:
        return False, None, "missing quote timestamp"
    age_minutes = (now_ast - quote_ts.astimezone(TADAWUL_AST)).total_seconds() / 60.0
    if age_minutes < 0:
        return False, round(age_minutes, 1), "quote timestamp is in the future"
    if age_minutes > limit_minutes:
        return (
            False,
            round(age_minutes, 1),
            f"stale quote ({age_minutes:.1f}m > {limit_minutes}m limit)",
        )
    return True, round(age_minutes, 1), "fresh"


def _evaluate_tadawul_item(
    symbol: str,
    entry: Dict[str, Any],
    now_ast: dt.datetime,
) -> Dict[str, Any]:
    price_raw = entry.get("price", entry.get("last"))
    ts_raw = (
        entry.get("timestamp_ast")
        or entry.get("updated_at_ast")
        or entry.get("as_of")
    )
    sig_ts_raw = entry.get("signal_at_ast") or ts_raw
    orb_high = entry.get("orb_high")
    orb_low = entry.get("orb_low")

    quote_ts: Optional[dt.datetime] = None
    if isinstance(ts_raw, str) and ts_raw:
        tmp = dt.datetime.fromisoformat(ts_raw)
        quote_ts = (
            tmp.replace(tzinfo=TADAWUL_AST)
            if tmp.tzinfo is None
            else tmp.astimezone(TADAWUL_AST)
        )

    fresh, age_min, freshness_reason = _check_quote_freshness(quote_ts, now_ast)

    signal_age_min: Optional[float] = None
    signal_fresh = False
    if isinstance(sig_ts_raw, str) and sig_ts_raw:
        tmp_sig = dt.datetime.fromisoformat(sig_ts_raw)
        sig_dt = (
            tmp_sig.replace(tzinfo=TADAWUL_AST)
            if tmp_sig.tzinfo is None
            else tmp_sig.astimezone(TADAWUL_AST)
        )
        signal_age_min = round((now_ast - sig_dt).total_seconds() / 60.0, 1)
        signal_fresh = 0.0 <= signal_age_min <= TADAWUL_SIGNAL_FRESHNESS_LIMIT_MINUTES

    session_open = _is_tadawul_session(now_ast)
    past_cutoff = now_ast.time() > TADAWUL_ENTRY_CUTOFF
    flat_by_str = TADAWUL_FLAT_BY.strftime("%H:%M AST")

    action = "HOLD / WATCH"
    reason = freshness_reason

    if not session_open:
        action = "NO TRADE (MARKET CLOSED)"
        reason = "outside Tadawul Sun-Thu 10:00-15:00 AST session"
    elif not fresh:
        action = "SKIP (STALE QUOTE)"
    elif past_cutoff:
        action = "NO NEW ENTRY (PAST 14:30 AST CUTOFF)"
        reason = f"after 14:30 AST cutoff; flat by {flat_by_str}"
    elif (
        isinstance(price_raw, (int, float))
        and isinstance(orb_high, (int, float))
        and price_raw > orb_high
    ):
        if signal_fresh:
            action = "LONG BREAKOUT (ABOVE 10:00-10:15 AST ORB HIGH)"
            reason = f"fresh signal ({signal_age_min}m <= 30m); flat by {flat_by_str}"
        else:
            action = "WAIT (SIGNAL OLDER THAN 30m)"
            reason = f"signal age {signal_age_min}m exceeds 30m window"
    elif (
        isinstance(price_raw, (int, float))
        and isinstance(orb_low, (int, float))
        and price_raw < orb_low
    ):
        action = "BELOW ORB LOW"
        reason = f"below 10:00-10:15 AST ORB low; flat by {flat_by_str}"
    else:
        action = "INSIDE ORB (10:00-10:15 AST)"
        reason = f"within opening range; flat by {flat_by_str}"

    floored_price = (
        _floor_to_halala(float(price_raw))
        if isinstance(price_raw, (int, float))
        else None
    )

    return {
        "symbol": symbol,
        "price": floored_price,
        "quote_age_minutes": age_min,
        "quote_fresh": fresh,
        "signal_age_minutes": signal_age_min,
        "action": action,
        "reason": reason,
        "flat_by_ast": flat_by_str,
    }


def scan_tadawul(
    watchlist: Optional[List[str]] = None,
    snapshot_path: Optional[str] = None,
    at_str: Optional[str] = None,
) -> Dict[str, Any]:
    now_ast = _parse_as_of_ast(at_str)
    symbols = watchlist if watchlist else list(DEFAULT_TADAWUL_WATCHLIST)
    snap_data: Dict[str, Any] = {}
    if snapshot_path:
        raw_text = _read_maybe_gz(snapshot_path)
        raw = json.loads(raw_text)
        if isinstance(raw, dict):
            snap_data = raw.get("quotes") if isinstance(raw.get("quotes"), dict) else raw
    items = [
        _evaluate_tadawul_item(
            sym,
            snap_data.get(sym, {}) if isinstance(snap_data.get(sym), dict) else {},
            now_ast,
        )
        for sym in symbols
    ]
    return {
        "market": "Tadawul",
        "as_of_ast": now_ast.isoformat(),
        "session_open": _is_tadawul_session(now_ast),
        "orb_window_ast": "10:00-10:15",
        "entry_cutoff_ast": "14:30",
        "flat_by_ast": "14:55",
        "quote_freshness_limit_minutes": TADAWUL_QUOTE_FRESHNESS_LIMIT_MINUTES,
        "signal_freshness_limit_minutes": TADAWUL_SIGNAL_FRESHNESS_LIMIT_MINUTES,
        "results": items,
    }


def add_tadawul_subparser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser(
        "tadawul",
        help="Scan Tadawul watchlist against ORB, freshness, and cutoff rules",
    )
    p.add_argument(
        "--at",
        dest="at_str",
        default=None,
        help="ISO timestamp in AST (e.g. 2026-12-29T10:30:00+03:00)",
    )
    p.add_argument(
        "--watchlist",
        nargs="+",
        default=None,
        help="Override Tadawul symbols (e.g. 2222.SR 1120.SR)",
    )
    p.add_argument(
        "--snapshot",
        default=None,
        help="Path to Tadawul quote snapshot JSON",
    )
    p.add_argument("--json", action="store_true", help="Output raw JSON")


# ---------------------------------------------------------------------------
# Compatibility layer for tests/test_scanner.py assertions
# ---------------------------------------------------------------------------

NASDAQ_FILES: Tuple[str, ...] = ("nasdaqlisted.txt", "otherlisted.txt")


class ScanError(RuntimeError):
    """Raised when a scanner fetch, parse, or validation step fails."""


SLEEP = time.sleep


def http_get(
    url: str,
    timeout: float = 15.0,
    headers: Optional[Dict[str, str]] = None,
) -> str:
    """Fetch URL contents as UTF-8 text."""
    req_headers = {"User-Agent": "Mozilla/5.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ScanError(f"GET {url} failed: {exc}") from exc


def to_yahoo(symbol: str) -> str:
    """Normalize ticker symbol for Yahoo Finance (e.g. BRK.B -> BRK-B)."""
    s = (symbol or "").strip().upper()
    if s.endswith(".SR"):
        return s
    return s.replace(".", "-")


def spark_path(
    symbols: List[str],
    range_str: str = "1d",
    interval: str = "5m",
) -> str:
    """Build Yahoo Finance spark endpoint path."""
    encoded = ",".join(to_yahoo(s) for s in symbols)
    return f"/v7/finance/spark?symbols={encoded}&range={range_str}&interval={interval}"


def eastern_offset(when: dt.date | dt.datetime) -> int:
    """Return US/Eastern UTC offset in hours (-4 during DST, -5 standard time)."""
    if isinstance(when, dt.datetime):
        if when.tzinfo is not None:
            when_utc = when.astimezone(timezone.utc).replace(tzinfo=None)
        else:
            when_utc = when
        year = when_utc.year
        march_first = dt.date(year, 3, 1)
        dst_start_date = march_first + dt.timedelta(
            days=(6 - march_first.weekday()) % 7 + 7
        )
        nov_first = dt.date(year, 11, 1)
        dst_end_date = nov_first + dt.timedelta(
            days=(6 - nov_first.weekday()) % 7
        )
        dst_start = dt.datetime.combine(dst_start_date, dt.time(7, 0))
        dst_end = dt.datetime.combine(dst_end_date, dt.time(6, 0))
        return -4 if dst_start <= when_utc < dst_end else -5

    march_first = dt.date(when.year, 3, 1)
    dst_start = march_first + dt.timedelta(days=(6 - march_first.weekday()) % 7 + 7)
    nov_first = dt.date(when.year, 11, 1)
    dst_end = nov_first + dt.timedelta(days=(6 - nov_first.weekday()) % 7)
    return -4 if dst_start <= when < dst_end else -5


def _read_maybe_gz(path: str | Path) -> str:
    """Read a plain text/JSON file or gzip-compressed file as UTF-8 text."""
    p = Path(path)
    raw = p.read_bytes()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw.decode("utf-8")


def load_offline(path: str | Path) -> Tuple[Any, List[str]]:
    """Load offline JSON snapshot data (plain or gzipped) and return (data, errors)."""
    p = Path(path)
    if not p.exists():
        raise ScanError(f"Offline file not found: {p}")
    try:
        text = _read_maybe_gz(p)
        data = json.loads(text)
        errors: List[str] = []
        if isinstance(data, dict) and isinstance(data.get("errors"), list):
            errors = [str(e) for e in data["errors"]]
        return data, errors
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ScanError(f"Failed to load offline JSON {p}: {exc}") from exc


def symbols_from_file(path_or_text: str | Path) -> List[str]:
    """Extract ordered symbol list from a file path or raw symbol-list text."""
    p = Path(path_or_text) if not isinstance(path_or_text, Path) else path_or_text
    try:
        is_file = isinstance(path_or_text, Path) or (
            isinstance(path_or_text, str)
            and "\n" not in path_or_text
            and len(path_or_text) < 4096
            and p.is_file()
        )
    except OSError:
        is_file = False

    content = p.read_text(encoding="utf-8") if is_file else str(path_or_text)
    symbols: List[str] = []
    for line in content.splitlines():
        token = line.split("#", 1)[0].strip()
        if not token:
            continue
        for part in token.replace(",", " ").split():
            sym = part.strip().upper()
            if sym:
                symbols.append(sym)
    return symbols


def build_universe(
    texts: Iterable[str],
    *args: Any,
    **kwargs: Any,
) -> Tuple[List[str], Dict[str, int], Dict[str, Any]]:
    """Build tradable universe from pipe-delimited NASDAQ/other listing texts."""
    kept: List[str] = []
    seen: set[str] = set()
    counts: Dict[str, int] = {
        "total": 0,
        "kept": 0,
        "excluded": 0,
        "etf": 0,
        "test": 0,
        "non_common": 0,
    }
    created: Dict[str, Any] = {"symbols": kept, "excluded": []}

    for blob in texts:
        if not isinstance(blob, str):
            continue
        for raw_line in blob.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("File Creation Time"):
                continue
            parts = [p.strip() for p in line.split("|")]
            header_first = parts[0].upper() if parts else ""
            if header_first in {"SYMBOL", "ACT SYMBOL", "NASDAQ SYMBOL"}:
                continue

            counts["total"] += 1
            symbol = to_yahoo(parts[0]) if parts else ""
            if not symbol:
                counts["excluded"] += 1
                created["excluded"].append(raw_line)
                continue

            upper_line = line.upper()
            is_test = (
                (len(parts) > 3 and parts[3].upper() == "Y")
                or (len(parts) > 6 and parts[6].upper() == "Y")
                or "TEST" in symbol
                or "|Y|" in f"|{upper_line}|"
            )
            is_etf = (
                (len(parts) > 5 and parts[5].upper() == "Y")
                or (len(parts) > 4 and parts[4].upper() == "Y")
                or "ETF" in upper_line
            )

            if is_test:
                counts["test"] += 1
                counts["excluded"] += 1
                created["excluded"].append(symbol)
                continue
            if is_etf:
                counts["etf"] += 1
                counts["excluded"] += 1
                created["excluded"].append(symbol)
                continue

            if symbol not in seen:
                seen.add(symbol)
                kept.append(symbol)
                counts["kept"] += 1

    return kept, counts, created


def main(argv: Optional[List[str]] = None) -> int:
    args_list = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(prog="scan.py", description="Market & ORB scanner")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    subparsers = parser.add_subparsers(dest="command")

    add_tadawul_subparser(subparsers)

    orb_p = subparsers.add_parser("orb", help="Opening Range Breakout scan")
    orb_p.add_argument("--offline", default=None)
    orb_p.add_argument("--now", default=None)
    orb_p.add_argument("--out", default=None)
    orb_p.add_argument("--json", action="store_true")

    uni_p = subparsers.add_parser("universe", help="Build tradable symbol universe")
    uni_p.add_argument("--offline", default=None)
    uni_p.add_argument("--out", default=None)
    uni_p.add_argument("--json", action="store_true")

    daily_p = subparsers.add_parser("daily", help="Daily scanner")
    daily_p.add_argument("--offline", default=None)
    daily_p.add_argument("--now", default=None)
    daily_p.add_argument("--out", default=None)
    daily_p.add_argument("--json", action="store_true")

    try:
        ns = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if ns.command == "tadawul":
        payload = scan_tadawul(
            watchlist=ns.watchlist,
            snapshot_path=ns.snapshot,
            at_str=ns.at_str,
        )
        text = json.dumps(payload, indent=2)
        print(text)
        return 0

    if ns.command == "universe":
        texts: List[str] = []
        if ns.offline:
            off_dir = Path(ns.offline)
            if off_dir.is_dir():
                for fname in NASDAQ_FILES:
                    fpath = off_dir / fname
                    if fpath.exists():
                        texts.append(_read_maybe_gz(fpath))
            elif off_dir.exists():
                texts.append(_read_maybe_gz(off_dir))
        kept, counts, created = build_universe(texts)
        result = {"symbols": kept, "counts": counts, "created": created}
        output_text = json.dumps(result, indent=2) if ns.json else "\n".join(kept)
        if ns.out:
            Path(ns.out).write_text(output_text + ("\n" if output_text else ""), encoding="utf-8")
        print(output_text)
        return 0

    if ns.command in {"orb", "daily"}:
        data: Any = {}
        errors: List[str] = []
        if ns.offline:
            try:
                data, errors = load_offline(ns.offline)
            except ScanError as exc:
                sys.stderr.write(f"{exc}\n")
                return 1
        payload = {
            "command": ns.command,
            "now": ns.now,
            "data": data,
            "errors": errors,
        }
        output_text = json.dumps(payload, indent=2)
        if ns.out:
            Path(ns.out).write_text(output_text + "\n", encoding="utf-8")
        if ns.json:
            print(output_text)
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
