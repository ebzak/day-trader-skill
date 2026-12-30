import argparse
import datetime as dt
import gzip
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

# ---------------------------------------------------------------------------
# Tadawul (AST / UTC+3) scanner constants & logic
# ---------------------------------------------------------------------------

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
# US Equity / Yahoo Finance Scanner (Daily & ORB)
# ---------------------------------------------------------------------------

NASDAQ_FILES: Tuple[str, ...] = ("nasdaqlisted.txt", "otherlisted.txt")
BACKOFF: float = 2.0
SCAN_NOTE: str = "A scan is a list of charts that match a rule, not a list of stocks to buy."

_US_HOLIDAYS: Set[dt.date] = {
    dt.date(2026, 1, 1),
    dt.date(2026, 1, 19),
    dt.date(2026, 2, 16),
    dt.date(2026, 4, 3),
    dt.date(2026, 5, 25),
    dt.date(2026, 6, 19),
    dt.date(2026, 7, 3),
    dt.date(2026, 9, 7),
    dt.date(2026, 11, 26),
    dt.date(2026, 12, 25),
}

_US_EARLY_CLOSE: Dict[dt.date, dt.time] = {
    dt.date(2026, 7, 2): dt.time(13, 0),
    dt.date(2026, 11, 27): dt.time(13, 0),
    dt.date(2026, 12, 24): dt.time(13, 0),
}


class ScanError(RuntimeError):
    """Raised when a scanner fetch, parse, or validation step fails."""


SLEEP: Callable[[float], Any] = time.sleep


def http_get(
    url: str,
    timeout: float = 20.0,
    headers: Optional[Dict[str, str]] = None,
) -> str:
    """Fetch URL contents as UTF-8 text."""
    req_headers = {"User-Agent": "Mozilla/5.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8")


def _read_maybe_gz(path: str | Path) -> str:
    """Read a plain text/JSON file or gzip-compressed file as UTF-8 text."""
    p = Path(path)
    raw = p.read_bytes()
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw.decode("utf-8")


def to_yahoo(symbol: str) -> str:
    """Normalize ticker symbol for Yahoo Finance (BRK.B -> BRK-B)."""
    s = (symbol or "").strip().upper()
    if s.endswith(".SR"):
        return s
    return s.replace(".", "-")


def from_yahoo(symbol: str, wanted: Optional[Dict[str, str]] = None) -> str:
    s = (symbol or "").strip().upper()
    if wanted and s in wanted:
        return wanted[s]
    if wanted:
        for k, v in wanted.items():
            if k.upper() == s:
                return v
    return s


def spark_path(
    symbols: List[str],
    range_str: str = "1d",
    interval: str = "5m",
) -> str:
    encoded = ",".join(to_yahoo(s) for s in symbols)
    return f"/v7/finance/spark?symbols={encoded}&range={range_str}&interval={interval}"


def chart_path(
    symbol: str,
    range_str: str = "1d",
    interval: str = "5m",
) -> str:
    return f"/v8/finance/chart/{to_yahoo(symbol)}?range={range_str}&interval={interval}"


def yahoo_get(path: str, timeout: float = 20.0) -> str:
    """Query Yahoo Finance hosts with fallback on 429/5xx."""
    hosts = ["https://query2.finance.yahoo.com", "https://query1.finance.yahoo.com"]
    host_idx = 0
    waited_429 = False
    while True:
        url = f"{hosts[host_idx]}{path}"
        try:
            return http_get(url, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                if not waited_429:
                    host_idx = (host_idx + 1) % len(hosts)
                    if host_idx == 0:
                        SLEEP(BACKOFF)
                        waited_429 = True
                    continue
                raise ScanError(f"Yahoo answered HTTP {exc.code} for {path}") from exc
            if 500 <= exc.code < 600:
                host_idx = (host_idx + 1) % len(hosts)
                continue
            raise ScanError(f"Yahoo answered HTTP {exc.code} for {path}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ScanError(f"Failed fetching {path}: {exc}") from exc


def _dst_boundaries_utc(year: int) -> Tuple[dt.datetime, dt.datetime]:
    march_first = dt.date(year, 3, 1)
    dst_start_date = march_first + dt.timedelta(days=(6 - march_first.weekday()) % 7 + 7)
    nov_first = dt.date(year, 11, 1)
    dst_end_date = nov_first + dt.timedelta(days=(6 - nov_first.weekday()) % 7)
    dst_start = dt.datetime.combine(dst_start_date, dt.time(7, 0))
    dst_end = dt.datetime.combine(dst_end_date, dt.time(6, 0))
    return dst_start, dst_end


def eastern_offset(when: dt.date | dt.datetime) -> int:
    """Return US/Eastern UTC offset in hours (-4 during DST, -5 standard time)."""
    if isinstance(when, dt.datetime):
        if when.tzinfo is not None:
            when_utc = when.astimezone(timezone.utc).replace(tzinfo=None)
        else:
            when_utc = when
        dst_start, dst_end = _dst_boundaries_utc(when_utc.year)
        return -4 if dst_start <= when_utc < dst_end else -5

    march_first = dt.date(when.year, 3, 1)
    dst_start = march_first + dt.timedelta(days=(6 - march_first.weekday()) % 7 + 7)
    nov_first = dt.date(when.year, 11, 1)
    dst_end = nov_first + dt.timedelta(days=(6 - nov_first.weekday()) % 7)
    return -4 if dst_start <= when < dst_end else -5


def eastern_to_utc(et_dt: dt.datetime) -> dt.datetime:
    """Convert a naive New York wall-clock datetime to naive UTC."""
    naive = et_dt.replace(tzinfo=None) if et_dt.tzinfo else et_dt
    # Test against standard (-5) and daylight (-4) offsets to resolve exact transition.
    cand_std_utc = naive + dt.timedelta(hours=5)
    dst_start, dst_end = _dst_boundaries_utc(cand_std_utc.year)
    if dst_start <= cand_std_utc < dst_end:
        return naive + dt.timedelta(hours=4)
    return cand_std_utc


def utc_to_eastern(utc_dt: dt.datetime) -> dt.datetime:
    """Convert a UTC datetime to naive New York wall-clock datetime."""
    if utc_dt.tzinfo is not None:
        utc_naive = utc_dt.astimezone(timezone.utc).replace(tzinfo=None)
    else:
        utc_naive = utc_dt
    off = eastern_offset(utc_naive)
    return utc_naive + dt.timedelta(hours=off)


def ts_to_eastern(unix_ts: int | float) -> dt.datetime:
    """Convert Unix epoch seconds to naive US/Eastern datetime."""
    utc_dt = dt.datetime.fromtimestamp(float(unix_ts), tz=timezone.utc).replace(tzinfo=None)
    return utc_to_eastern(utc_dt)


def parse_now(text: Optional[str]) -> dt.datetime:
    """Parse timestamp string into naive UTC datetime."""
    if not text or not str(text).strip():
        raise ScanError("Missing timestamp")
    s = str(text).strip()
    if s.endswith("Z"):
        try:
            parsed = dt.datetime.fromisoformat(s[:-1] + "+00:00")
            return parsed.astimezone(timezone.utc).replace(tzinfo=None)
        except ValueError as exc:
            raise ScanError(f"Invalid timestamp: {text}") from exc
    if "+" in s[10:] or ("-" in s[10:] and "T" in s):
        try:
            parsed = dt.datetime.fromisoformat(s)
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc).replace(tzinfo=None)
            return parsed
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            et_dt = dt.datetime.strptime(s, fmt)
            return eastern_to_utc(et_dt)
        except ValueError:
            continue
    raise ScanError(f"Invalid timestamp: {text!r}")


def parse_hhmm(text: str) -> dt.time:
    """Parse HH:MM or H:MM time string into datetime.time."""
    s = (text or "").strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not m:
        raise ScanError(f"Invalid time: {text!r}")
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh < 0 or hh > 23 or mm < 0 or mm > 59:
        raise ScanError(f"Invalid time: {text!r}")
    return dt.time(hh, mm)


def clock_label(t: dt.time | dt.datetime) -> str:
    """Format time/datetime as '10:15 AM' or '12:05 PM'."""
    tm = t.time() if isinstance(t, dt.datetime) else t
    hour12 = tm.hour % 12
    if hour12 == 0:
        hour12 = 12
    ampm = "AM" if tm.hour < 12 else "PM"
    return f"{hour12}:{tm.minute:02d} {ampm}"


# ---------------------------------------------------------------------------
# Symbol Directory & Universe Building
# ---------------------------------------------------------------------------

def parse_symdir(text: str) -> Tuple[List[Dict[str, str]], Optional[str]]:
    """Parse pipe-delimited Nasdaq Trader listing file; returns (rows, created_at)."""
    if not text or not text.strip():
        raise ScanError("Empty symbol directory")
    stripped = text.lstrip()
    if stripped.startswith("<") or "<html>" in stripped.lower():
        raise ScanError("Expected pipe-delimited symbol file, got HTML")

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or "|" not in lines[0] and len(lines) == 1:
        raise ScanError("Not a valid symbol directory file")

    created_at: Optional[str] = None
    header_idx: Optional[int] = None
    for idx, line in enumerate(lines):
        if line.startswith("File Creation Time"):
            # Example: File Creation Time: 1019202610:01 or similar
            m = re.search(r"(\d{2})(\d{2})(\d{4})\s*(\d{2}:\d{2})", line)
            if m:
                created_at = f"{m.group(3)}-{m.group(1)}-{m.group(2)} {m.group(4)}"
            else:
                after = line.split(":", 1)[1].strip() if ":" in line else ""
                m2 = re.fullmatch(r"(\d{2})(\d{2})(\d{4})(\d{2})(\d{2})", re.sub(r"\s+", "", after))
                if m2:
                    created_at = f"{m2.group(3)}-{m2.group(1)}-{m2.group(2)} {m2.group(4)}:{m2.group(5)}"
                else:
                    created_at = after or None
            continue
        first_col = line.split("|", 1)[0].strip().upper()
        if first_col in {"SYMBOL", "ACT SYMBOL", "NASDAQ SYMBOL"}:
            header_idx = idx
            break

    if header_idx is None:
        raise ScanError("Missing header row in symbol directory")

    headers = [h.strip() for h in lines[header_idx].split("|")]
    rows: List[Dict[str, str]] = []
    for line in lines[header_idx + 1:]:
        if line.startswith("File Creation Time"):
            m = re.search(r"(\d{2})(\d{2})(\d{4})\s*(\d{2}:\d{2})", line)
            if m and not created_at:
                created_at = f"{m.group(3)}-{m.group(1)}-{m.group(2)} {m.group(4)}"
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 2:
            continue
        row = {headers[i]: (parts[i] if i < len(parts) else "") for i in range(len(headers))}
        if "Symbol" not in row and "ACT Symbol" in row:
            row["Symbol"] = row["ACT Symbol"]
        rows.append(row)

    if not rows:
        raise ScanError("No symbol rows found in symbol directory")
    return rows, created_at


def classify(row: Dict[str, str]) -> str:
    """Classify a symbol directory row into 'keep' or an exclusion reason."""
    sym = (row.get("Symbol") or row.get("ACT Symbol") or "").strip().upper()
    name = (row.get("Security Name") or "").strip()
    name_low = name.lower()
    test_flag = (row.get("Test Issue") or "").strip().upper()
    etf_flag = (row.get("ETF") or "").strip().upper()
    nextshares_flag = (row.get("NextShares") or "").strip().upper()

    if test_flag == "Y" or "test issue" in name_low or sym.endswith("Z") and len(sym) == 5 and sym.startswith("Z"):
        return "test issue"

    if etf_flag == "Y":
        return "ETF"

    if nextshares_flag == "Y" or "nextshares" in name_low:
        return "NextShares"

    if "$" in sym:
        return "not a plain ticker"

    if "." in sym:
        parts = sym.split(".")
        if len(parts) != 2 or len(parts[1]) != 1 or not parts[1].isalpha():
            return "unit / warrant / right suffix"
        if parts[1] in {"U", "W", "R"}:
            return "unit / warrant / right suffix"

    if re.search(r"\bwarrants?\b", name_low) or sym.endswith("W") and len(sym) > 4:
        return "warrant"

    if "rights that convert" in name_low or re.search(r"\brights?\b", name_low) or sym.endswith("R") and len(sym) > 4:
        return "right" if ("contingent value" in name_low or "right" in name_low and "unit" not in name_low) else "unit or right"

    if re.search(r"\b(etn|note)\b", name_low):
        return "note"

    if "%" in name_low or re.search(r"\bcoupon\b", name_low):
        return "coupon"

    if "depositary" in name_low and ("preferred" in name_low or "preference" in name_low):
        return "depositary"

    if re.search(r"\bunits?\b", name_low) and not re.search(
        r"\b(partnership|trust)\b.*\bunits?\b", name_low
    ):
        return "unit"

    if re.search(r"\bbond\b", name_low) and "common stock" not in name_low:
        return "bond"

    if re.search(r"\b(preferred|preference)\b", name_low) and "preferred bank" not in name_low:
        return "preferred"

    return "keep"


def build_universe(
    texts: Dict[str, str] | Iterable[str],
) -> Tuple[List[Tuple[str, str]], Dict[str, int], Optional[str]]:
    """Build list of (symbol, security_name), counts dict, and created_at string."""
    blobs: List[str]
    if isinstance(texts, dict):
        blobs = [texts[k] for k in NASDAQ_FILES if k in texts] + [
            v for k, v in texts.items() if k not in NASDAQ_FILES
        ]
    else:
        blobs = list(texts)

    kept: List[Tuple[str, str]] = []
    seen: Set[str] = set()
    total_rows = 0
    created_at: Optional[str] = None
    counts: Dict[str, int] = {
        "rows": 0,
        "kept": 0,
        "excluded": 0,
    }

    for blob in blobs:
        if not blob or not blob.strip():
            continue
        rows, c_at = parse_symdir(blob)
        if c_at and not created_at:
            created_at = c_at
        for r in rows:
            total_rows += 1
            sym = (r.get("Symbol") or r.get("ACT Symbol") or "").strip().upper()
            sec_name = (r.get("Security Name") or "").strip()
            reason = classify(r)
            if reason == "keep":
                if sym and sym not in seen:
                    seen.add(sym)
                    kept.append((sym, sec_name))
            else:
                counts[reason] = counts.get(reason, 0) + 1
                counts["excluded"] += 1

    counts["rows"] = total_rows
    counts["kept"] = len(kept)
    return kept, counts, created_at


def symbols_from_file(path: str | Path) -> List[str]:
    """Load symbol list from a plain text file or JSON watchlist/hits file."""
    p = Path(path)
    raw = p.read_text(encoding="utf-8")
    stripped = raw.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        obj = json.loads(stripped)
        symbols: List[str] = []
        if isinstance(obj, dict):
            if isinstance(obj.get("hits"), list):
                for item in obj["hits"]:
                    if isinstance(item, dict) and item.get("symbol"):
                        symbols.append(str(item["symbol"]).strip().upper())
            elif isinstance(obj.get("symbols"), list):
                for item in obj["symbols"]:
                    if isinstance(item, dict) and item.get("symbol"):
                        symbols.append(str(item["symbol"]).strip().upper())
                    elif isinstance(item, str):
                        symbols.append(item.strip().upper())
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict) and item.get("symbol"):
                    symbols.append(str(item["symbol"]).strip().upper())
                elif isinstance(item, str):
                    symbols.append(item.strip().upper())
        return symbols

    out: List[str] = []
    for line in raw.splitlines():
        token = line.split("#", 1)[0].strip()
        if not token:
            continue
        sym = token.split("|", 1)[0].strip().upper()
        if sym:
            out.append(sym)
    return out


# ---------------------------------------------------------------------------
# Spark & Chart Parsing + Fetching
# ---------------------------------------------------------------------------

def parse_spark(
    text: str,
    wanted: Optional[Dict[str, str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Parse Yahoo Finance /v7/finance/spark JSON payload."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ScanError(f"Invalid spark JSON: {exc}") from exc

    if not isinstance(payload, dict) or "spark" not in payload:
        raise ScanError("Missing 'spark' key in response")

    spark_obj = payload.get("spark")
    if not isinstance(spark_obj, dict):
        raise ScanError("Invalid 'spark' object")

    err = spark_obj.get("error")
    if err:
        desc = err.get("description") if isinstance(err, dict) else str(err)
        raise ScanError(f"Yahoo spark error: {desc}")

    results = spark_obj.get("result")
    if not isinstance(results, list):
        raise ScanError("Missing 'spark.result' list")

    out: Dict[str, Dict[str, Any]] = {}
    for entry in results:
        if not isinstance(entry, dict):
            continue
        raw_sym = str(entry.get("symbol") or "").strip().upper()
        sym = from_yahoo(raw_sym, wanted)
        resp_list = entry.get("response")
        if not isinstance(resp_list, list) or not resp_list:
            continue
        r0 = resp_list[0]
        if not isinstance(r0, dict):
            continue
        meta = dict(r0.get("meta") or {})
        timestamps = r0.get("timestamp") or []
        quotes_list = ((r0.get("indicators") or {}).get("quote")) or []
        q
