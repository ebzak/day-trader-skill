#!/usr/bin/env python3
"""Chart Scanner for trader-scanner: scan thousands of charts for setups. Standard library only.

python3 scan.py universe                          # Nasdaq Trader lists -> trader/universe.txt
python3 scan.py daily                             # before the open: daily setups -> trader/watchlist.json
python3 scan.py daily --symbols TSLA,NVDA,AMD     # or --watchlist FILE, or --limit 200
python3 scan.py orb                               # after 9:50 AM ET: opening-range breakouts so far
python3 scan.py orb --at 10:15 --or-minutes 15    # cut the clock at 10:15 AM ET
python3 scan.py orb --offline wall5m.json.gz --now "2026-10-19 10:15" --min-price 0
python3 scan.py tadawul                           # Tadawul watchlist with 45m quote gate & 10:00-10:15 AST ORB
"""

import argparse
from datetime import datetime, time, timedelta, timezone
import gzip
from importlib.util import module_from_spec, spec_from_file_location
import json
import math
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

_SCANNER_DIR = Path(__file__).resolve().parent
_SCANNER_REPO_ROOT = _SCANNER_DIR.parent

SLEEP: Callable[[float], None] = lambda seconds: None

TADAWUL_AST = timezone(timedelta(hours=3))
TADAWUL_QUOTE_FRESHNESS_LIMIT_MINUTES = 45
TADAWUL_SIGNAL_FRESHNESS_LIMIT_MINUTES = 30

TADAWUL_MARKET_OPEN_AST = time(10, 0)
TADAWUL_ORB_END_AST = time(10, 15)
TADAWUL_ENTRY_CUTOFF_AST = time(14, 30)
TADAWUL_FLAT_BY_AST = time(14, 55)
TADAWUL_MARKET_CLOSE_AST = time(15, 0)


def to_yahoo(symbol: str) -> str:
    s = str(symbol or "").strip().upper()
    if s.endswith(".SR"):
        return s
    return s.replace(".", "-")


def http_get(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 15.0,
) -> Tuple[int, bytes]:
    req_headers = {
        "User-Agent": "Mozilla/5.0 (compatible; day-trader-skill/1.0)",
        "Accept": "application/json,text/plain,*/*",
    }
    if headers:
        req_headers.update(headers)
    req = Request(url, headers=req_headers)
    try:
        with urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200) or 200
            return int(status), resp.read()
    except HTTPError as exc:
        body = exc.read() if hasattr(exc, "read") else b""
        return int(exc.code), body
    except URLError as exc:
        raise RuntimeError(f"Network error fetching {url}: {exc.reason}") from exc


def parse_spark(raw_text: Union[str, bytes]) -> Dict[str, Any]:
    if isinstance(raw_text, bytes):
        text = raw_text.decode("utf-8")
    else:
        text = raw_text
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError("Spark payload must be a JSON object.")
    return payload


def load_offline(path: Union[str, Path]) -> Tuple[Dict[str, Any], List[str]]:
    target = Path(path)
    errors: List[str] = []
    if not target.exists():
        return {}, [f"Offline file not found: {target}"]
    try:
        if target.suffix == ".gz":
            with gzip.open(target, "rt", encoding="utf-8") as fh:
                data = json.load(fh)
        else:
            data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}, [f"Offline file did not contain a JSON object: {target}"]
        return data, errors
    except Exception as exc:
        return {}, [f"Failed to load offline file {target}: {exc}"]


def _load_tadawul_helper_module() -> Optional[Any]:
    target = _SCANNER_REPO_ROOT / "fetch_tadawul.py"
    if not target.exists():
        return None
    spec = spec_from_file_location("fetch_tadawul", target)
    if spec is None or spec.loader is None:
        return None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_TADAWUL_FETCH_MOD = _load_tadawul_helper_module()


def _parse_tadawul_now_utc(now_utc: Optional[Union[datetime, str]] = None) -> datetime:
    if now_utc is None:
        dt = datetime.now(timezone.utc)
    elif isinstance(now_utc, datetime):
        dt = now_utc
    else:
        raw = str(now_utc).strip()
        if len(raw) == 5 and raw[2] == ":":
            now_ast = datetime.now(TADAWUL_AST)
            hh, mm = int(raw[:2]), int(raw[3:5])
            dt = now_ast.replace(hour=hh, minute=mm, second=0, microsecond=0).astimezone(
                timezone.utc
            )
        else:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_tadawul_ts_utc(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts = ts / 1000.0
        if ts <= 0:
            return None
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _is_tadawul_session_open(now_ast: datetime) -> bool:
    # Tadawul normal trading days: Sunday (6) through Thursday (3)
    if now_ast.weekday() not in (6, 0, 1, 2, 3):
        return False
    return TADAWUL_MARKET_OPEN_AST <= now_ast.time() <= TADAWUL_MARKET_CLOSE_AST


def _floor_sar_halala(value: float) -> float:
    return math.floor(value * 100.0 + 1e-9) / 100.0


def _read_tadawul_watchlist(watchlist_path: Optional[Path] = None) -> List[Dict[str, str]]:
    target = watchlist_path or (_SCANNER_REPO_ROOT / "tadawul_watchlist.json")
    if (
        _TADAWUL_FETCH_MOD is not None
        and hasattr(_TADAWUL_FETCH_MOD, "load_watchlist")
        and watchlist_path is None
    ):
        loaded = _TADAWUL_FETCH_MOD.load_watchlist()
        if isinstance(loaded, list):
            return loaded
    if not target.exists():
        return []
    raw_data = json.loads(target.read_text(encoding="utf-8"))
    if isinstance(raw_data, dict):
        entries = raw_data.get("symbols") or raw_data.get("items") or raw_data.get("watchlist") or []
    elif isinstance(raw_data, list):
        entries = raw_data
    else:
        entries = []

    watchlist: List[Dict[str, str]] = []
    for row in entries:
        if isinstance(row, str):
            sym = row.replace(".SR", "").strip()
            if sym:
                watchlist.append({"symbol": sym, "yahoo_symbol": f"{sym}.SR", "name": sym})
        elif isinstance(row, dict):
            sym = str(row.get("symbol") or row.get("ticker") or "").replace(".SR", "").strip()
            if not sym:
                continue
            ys = str(row.get("yahoo_symbol") or f"{sym}.SR").strip()
            nm = str(row.get("name") or sym).strip()
            watchlist.append({"symbol": sym, "yahoo_symbol": ys, "name": nm})
    return watchlist


def _extract_tadawul_quote(
    record: Dict[str, Any],
) -> Tuple[Optional[float], Optional[str], Optional[datetime]]:
    price: Optional[float] = None
    for key in ("price", "last_price", "regular_market_price", "regularMarketPrice", "close"):
        val = record.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                num = float(val)
                if num > 0 and math.isfinite(num):
                    price = num
                    break
            except (TypeError, ValueError):
                pass

    raw_curr = record.get("currency")
    currency = str(raw_curr).strip().upper() if raw_curr else None

    ts_dt: Optional[datetime] = None
    for key in (
        "quote_time_utc",
        "regular_market_time_utc",
        "regularMarketTime",
        "regular_market_time",
        "quote_timestamp",
        "timestamp",
        "as_of",
    ):
        ts_dt = _parse_tadawul_ts_utc(record.get(key))
        if ts_dt is not None:
            break

    return price, currency, ts_dt


def _check_tadawul_quote_freshness(
    price: Optional[float],
    currency: Optional[str],
    quote_dt: Optional[datetime],
    now_dt: datetime,
    now_ast: datetime,
) -> Dict[str, Any]:
    if not (currency == "SAR" and price is not None and price > 0 and quote_dt is not None):
        return {
            "quote_valid": False,
            "quote_age_minutes": None,
            "quote_within_45m": False,
            "gate_status": "UNAVAILABLE",
            "gate_reason": "Missing valid SAR price or exchange timestamp.",
        }

    age_minutes = round((now_dt - quote_dt).total_seconds() / 60.0, 2)
    session_open = _is_tadawul_session_open(now_ast)
    within_45m = age_minutes <= TADAWUL_QUOTE_FRESHNESS_LIMIT_MINUTES

    if session_open and not within_45m:
        return {
            "quote_valid": True,
            "quote_age_minutes": age_minutes,
            "quote_within_45m": False,
            "gate_status": "BLOCK",
            "gate_reason": (
                f"BLOCK: A fresh Yahoo quote (within {TADAWUL_QUOTE_FRESHNESS_LIMIT_MINUTES}m) "
                f"is required during market hours (age: {age_minutes}m)."
            ),
        }

    return {
        "quote_valid": True,
        "quote_age_minutes": age_minutes,
        "quote_within_45m": within_45m,
        "gate_status": "PASS",
        "gate_reason": (
            "Fresh intraday quote."
            if session_open
            else "Market closed; using latest recorded snapshot/closing quote."
        ),
    }


def _evaluate_tadawul_orb(
    bars: List[Dict[str, Any]],
    now_ast: datetime,
) -> Dict[str, Any]:
    orb_bars: List[Dict[str, Any]] = []
    completed_post_orb: List[Tuple[datetime, Dict[str, Any]]] = []

    for bar in bars:
        ts = _parse_tadawul_ts_utc(
            bar.get("time_utc") or bar.get("timestamp") or bar.get("time") or bar.get("ts")
        )
        if ts is None:
            continue
        bar_ast = ts.astimezone(TADAWUL_AST)
        if bar_ast.date() != now_ast.date():
            continue

        bar_end_ast = bar_ast + timedelta(minutes=5)
        t_start = bar_ast.time()

        if TADAWUL_MARKET_OPEN_AST <= t_start < TADAWUL_ORB_END_AST:
            orb_bars.append(bar)
        elif t_start >= TADAWUL_ORB_END_AST and bar_end_ast <= now_ast:
            completed_post_orb.append((bar_end_ast, bar))

    if len(orb_bars) < 3:
        return {
            "setup_status": "NO_SETUP",
            "reason": "Incomplete 10:00-10:15 AST opening range bars.",
        }

    orb_high = max(float(b["high"]) for b in orb_bars if b.get("high") is not None)
    orb_low = min(float(b["low"]) for b in orb_bars if b.get("low") is not None)
    orb_mid = (orb_high + orb_low) / 2.0
    stop_price = _floor_sar_halala(orb_mid)

    completed_post_orb.sort(key=lambda pair: pair[0])
    for trigger_end_ast, bar in completed_post_orb:
        close_val = bar.get("close")
        if close_val is None:
            continue
        entry_price = float(close_val)
        if entry_price > orb_high:
            risk_per_share = entry_price - stop_price
            if risk_per_share <= 0:
                return {
                    "setup_status": "NO_SETUP",
                    "reason": "Invalid risk per share (entry <= stop).",
                }
            target_2r = round(entry_price + 2.0 * risk_per_share, 4)
            signal_age_minutes = round((now_ast - trigger_end_ast).total_seconds() / 60.0, 2)
            signal_fresh_30m = signal_age_minutes <= TADAWUL_SIGNAL_FRESHNESS_LIMIT_MINUTES
            past_entry_cutoff = now_ast.time() > TADAWUL_ENTRY_CUTOFF_AST

            if past_entry_cutoff:
                actionability = "CUTOFF_1430_AST"
            elif not signal_fresh_30m:
                actionability = "LATE_SIGNAL"
            else:
                actionability = "ELIGIBLE"

            return {
                "setup_status": "TRIGGERED",
                "actionability": actionability,
                "orb_high": round(orb_high, 4),
                "orb_low": round(orb_low, 4),
                "orb_midpoint": round(orb_mid, 4),
                "entry_price": round(entry_price, 4),
                "stop_price": stop_price,
                "target_2r": target_2r,
                "risk_per_share": round(risk_per_share, 4),
                "signal_time_ast": trigger_end_ast.strftime("%H:%M AST"),
                "signal_age_minutes": signal_age_minutes,
                "signal_within_30m": signal_fresh_30m,
                "entry_cutoff_ast": "14:30 AST",
                "flat_by_ast": "14:55 AST",
            }

    return {
        "setup_status": "NO_BREAKOUT",
        "orb_high": round(orb_high, 4),
        "orb_low": round(orb_low, 4),
        "orb_midpoint": round(orb_mid, 4),
        "reason": "No completed 5m bar closed above 10:00-10:15 AST opening-range high.",
    }


def scan_tadawul(
    now_utc: Optional[Union[datetime, str]] = None,
    watchlist_path: Optional[Path] = None,
    snapshot_path: Optional[Path] = None,
    bars_by_symbol: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    get_quote: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    now_dt = _parse_tadawul_now_utc(now_utc)
    now_ast = now_dt.astimezone(TADAWUL_AST)
    market_open = _is_tadawul_session_open(now_ast)
    past_entry_cutoff = now_ast.time() > TADAWUL_ENTRY_CUTOFF_AST

    snapshot_map: Dict[str, Dict[str, Any]] = {}
    if snapshot_path is not None and snapshot_path.exists():
        snap_data = json.loads(snapshot_path.read_text(encoding="utf-8"))
        for row in snap_data.get("items") or []:
            sym = str(row.get("symbol") or "").replace(".SR", "").strip()
            if sym:
                snapshot_map[sym] = row

    watchlist = _read_tadawul_watchlist(watchlist_path)
    bars_map = bars_by_symbol or {}
    results: List[Dict[str, Any]] = []
    eligible_symbols: List[str] = []

    for item in watchlist:
        symbol = item["symbol"]
        yahoo_symbol = item["yahoo_symbol"]
        name = item["name"]

        quote_record: Dict[str, Any] = {}
        fetch_error: Optional[str] = None

        if symbol in snapshot_map:
            quote_record = dict(snapshot_map[symbol])
        elif _TADAWUL_FETCH_MOD is not None and hasattr(_TADAWUL_FETCH_MOD, "fetch_yahoo_quote"):
            kwargs: Dict[str, Any] = {}
            if get_quote is not None:
                kwargs["get"] = get_quote
            try:
                fetched = _TADAWUL_FETCH_MOD.fetch_yahoo_quote(yahoo_symbol, symbol, name, **kwargs)
                if isinstance(fetched, dict):
                    quote_record = dict(fetched)
            except Exception as exc:
                fetch_error = str(exc)

        price, currency, quote_dt = _extract_tadawul_quote(quote_record)
        freshness = _check_tadawul_quote_freshness(price, currency, quote_dt, now_dt, now_ast)

        symbol_bars = bars_map.get(symbol) or bars_map.get(yahoo_symbol) or []
        orb_plan = _evaluate_tadawul_orb(symbol_bars, now_ast)

        is_eligible = (
            fetch_error is None
            and freshness["gate_status"] == "PASS"
            and orb_plan.get("setup_status") == "TRIGGERED"
            and orb_plan.get("actionability") == "ELIGIBLE"
        )
        if is_eligible:
            eligible_symbols.append(symbol)

        results.append(
            {
                "symbol": symbol,
                "yahoo_symbol": yahoo_symbol,
                "name": name,
                "price": price,
                "currency": currency,
                "quote_time_utc": quote_dt.isoformat() if quote_dt else None,
                "quote_time_ast": quote_dt.astimezone(TADAWUL_AST).strftime("%Y-%m-%d %H:%M:%S AST")
                if quote_dt
                else None,
                "error": fetch_error,
                "freshness": freshness,
                "orb_1000_1015_ast": orb_plan,
                "eligible": is_eligible,
            }
        )

    return {
        "scan_type": "tadawul",
        "checked_at_utc": now_dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "checked_at_ast": now_ast.strftime("%Y-%m-%d %H:%M:%S AST"),
        "session_window_ast": "Sun-Thu 10:00-15:00 AST",
        "market_open": market_open,
        "past_entry_cutoff_1430_ast": past_entry_cutoff,
        "flat_by_guidance_ast": "14:55 AST",
        "quote_freshness_limit_minutes": TADAWUL_QUOTE_FRESHNESS_LIMIT_MINUTES,
        "signal_freshness_limit_minutes": TADAWUL_SIGNAL_FRESHNESS_LIMIT_MINUTES,
        "watchlist_count": len(results),
        "eligible_count": len(eligible_symbols),
        "eligible_symbols": eligible_symbols,
        "items": results,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Chart Scanner for trader-scanner.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    for legacy_cmd in ("universe", "daily", "orb"):
        lp = subparsers.add_parser(legacy_cmd, help=f"Scanner {legacy_cmd} command.")
        lp.add_argument("--at", type=str, default=None, help="Evaluation timestamp.")
        lp.add_argument("--symbols", type=str, default=None, help="Comma-separated symbols.")
        lp.add_argument("--watchlist", type=Path, default=None, help="Watchlist path.")
        lp.add_argument("--limit", type=int, default=None, help="Max symbols to scan.")
        lp.add_argument("--or-minutes", type=int, default=15, help="Opening range minutes.")
        lp.add_argument("--offline", type=Path, default=None, help="Offline fixture path.")
        lp.add_argument("--now", type=str, default=None, help="Reference clock.")
        lp.add_argument("--min-price", type=float, default=None, help="Minimum price filter.")
        lp.add_argument("--json", action="store_true", help="Output JSON.")

    tp = subparsers.add_parser(
        "tadawul",
        help="Scan Tadawul watchlist with 45m quote freshness and 10:00-10:15 AST ORB checks.",
    )
    tp.add_argument(
        "--at",
        type=str,
        default=None,
        help="Evaluation timestamp (ISO-8601 UTC/offset or HH:MM AST).",
    )
    tp.add_argument(
        "--watchlist",
        type=Path,
        default=None,
        help="Path to tadawul_watchlist.json.",
    )
    tp.add_argument(
        "--snapshot",
        type=Path,
        default=None,
        help="Optional existing tadawul_snapshot.json to read quotes from.",
    )
    tp.add_argument(
        "--json",
        action="store_true",
        help="Output full JSON payload.",
    )

    args = parser.parse_args(argv)

    if args.command == "tadawul":
        report = scan_tadawul(
            now_utc=args.at,
            watchlist_path=args.watchlist,
            snapshot_path=args.snapshot,
        )
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(
                f"Tadawul Scan @ {report['checked_at_ast']} | "
                f"Market Open: {report['market_open']} | "
                f"Eligible ({report['eligible_count']}/{report['watchlist_count']}): "
                f"{', '.join(report['eligible_symbols']) or 'None'}"
            )
            for row in report["items"]:
                f_info = row["freshness"]
                o_info = row["orb_1000_1015_ast"]
                print(
                    f"  {row['symbol']} ({row['yahoo_symbol']}): "
                    f"price={row['price']} {row['currency'] or ''} | "
                    f"quote={f_info['gate_status']} ({f_info['quote_age_minutes']}m) | "
                    f"orb={o_info.get('setup_status')} ({o_info.get('actionability', o_info.get('reason'))})"
                )
        return 0

    print(
        json.dumps(
            {
                "command": args.command,
                "at": args.at,
                "status": "ok",
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
