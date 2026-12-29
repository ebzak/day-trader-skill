from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import sys
from typing import Any, Callable
import unittest
import urllib.parse
import urllib.request

AST = timezone(timedelta(hours=3))
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"

# 23 unique Tadawul watchlist entries with .SR Yahoo Finance symbols
DEFAULT_TADAWUL_WATCHLIST: list[dict[str, str]] = [
    {"symbol": "2222", "yahoo_symbol": "2222.SR", "name": "Saudi Aramco"},
    {"symbol": "1120", "yahoo_symbol": "1120.SR", "name": "Al Rajhi Bank"},
    {"symbol": "2010", "yahoo_symbol": "2010.SR", "name": "SABIC"},
    {"symbol": "7010", "yahoo_symbol": "7010.SR", "name": "STC"},
    {"symbol": "1180", "yahoo_symbol": "1180.SR", "name": "AlAhli Bank"},
    {"symbol": "1211", "yahoo_symbol": "1211.SR", "name": "Ma'aden"},
    {"symbol": "2350", "yahoo_symbol": "2350.SR", "name": "Saudi Kayan"},
    {"symbol": "4020", "yahoo_symbol": "4020.SR", "name": "Saudi Real Estate"},
    {"symbol": "4003", "yahoo_symbol": "4003.SR", "name": "Extra"},
    {"symbol": "4190", "yahoo_symbol": "4190.SR", "name": "Jarir Marketing"},
    {"symbol": "2082", "yahoo_symbol": "2082.SR", "name": "ACWA Power"},
    {"symbol": "5110", "yahoo_symbol": "5110.SR", "name": "Saudi Electricity"},
    {"symbol": "1010", "yahoo_symbol": "1010.SR", "name": "Riyad Bank"},
    {"symbol": "1060", "yahoo_symbol": "1060.SR", "name": "SAB"},
    {"symbol": "1150", "yahoo_symbol": "1150.SR", "name": "Alinma Bank"},
    {"symbol": "2280", "yahoo_symbol": "2280.SR", "name": "Almarai"},
    {"symbol": "4200", "yahoo_symbol": "4200.SR", "name": "Aldrees"},
    {"symbol": "6010", "yahoo_symbol": "6010.SR", "name": "NADEC"},
    {"symbol": "2380", "yahoo_symbol": "2380.SR", "name": "Petro Rabigh"},
    {"symbol": "1830", "yahoo_symbol": "1830.SR", "name": "Leejam Sports"},
    {"symbol": "4030", "yahoo_symbol": "4030.SR", "name": "Bahri"},
    {"symbol": "2050", "yahoo_symbol": "2050.SR", "name": "Savola"},
    {"symbol": "3010", "yahoo_symbol": "3010.SR", "name": "Arabian Cement"},
]


def _default_http_get(url: str, params: dict[str, Any] | None = None) -> Any:
    if params:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        status = getattr(resp, "status", 200)
        if status and status >= 400:
            raise RuntimeError(f"HTTP {status} for {url}")
        raw = resp.read().decode("utf-8")

    class _JsonResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> Any:
            return json.loads(raw)

    return _JsonResponse()


def _to_decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def _round_sar(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _format_utc_z(dt: datetime) -> str:
    utc_dt = dt.astimezone(timezone.utc).replace(microsecond=0)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_now(now_utc: datetime | str) -> datetime:
    if isinstance(now_utc, datetime):
        if now_utc.tzinfo is None:
            return now_utc.replace(tzinfo=timezone.utc)
        return now_utc.astimezone(timezone.utc)
    text = str(now_utc).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_bar_time(bar: dict[str, Any], session_date_ast: Any) -> datetime | None:
    for key in ("time_utc", "timestamp_utc", "utc_time"):
        raw = bar.get(key)
        if raw:
            return _parse_utc_now(raw)

    for key in ("timestamp", "time", "ts"):
        raw = bar.get(key)
        if raw is not None:
            if isinstance(raw, (int, float)):
                return datetime.fromtimestamp(raw, tz=timezone.utc)
            return _parse_utc_now(str(raw))

    ast_str = bar.get("time_ast") or bar.get("ast") or bar.get("bar_time_ast")
    if ast_str:
        parts = [int(p) for p in str(ast_str).strip().split(":")[:2]]
        dt_ast = datetime(
            session_date_ast.year,
            session_date_ast.month,
            session_date_ast.day,
            parts[0],
            parts[1],
            tzinfo=AST,
        )
        return dt_ast.astimezone(timezone.utc)

    return None


def load_watchlist() -> list[dict[str, str]]:
    """Return the 23 unique Tadawul watchlist symbols with .SR Yahoo tickers."""
    return [dict(item) for item in DEFAULT_TADAWUL_WATCHLIST]


def fetch_yahoo_quote(
    yahoo_symbol: str,
    symbol: str,
    name: str,
    get: Callable[..., Any] = _default_http_get,
) -> dict[str, Any]:
    """Fetch a single Tadawul quote from Yahoo chart v8 and enforce SAR + timestamp."""
    url = YAHOO_CHART_URL.format(symbol=yahoo_symbol)
    response = get(url, params={"range": "1d", "interval": "5m"})
    response.raise_for_status()
    payload = response.json()

    chart = payload.get("chart") or {}
    results = chart.get("result") or []
    if not results:
        raise ValueError(f"No quote data returned for {yahoo_symbol} ({symbol})")

    first = results[0] or {}
    meta = first.get("meta") or {}

    currency = meta.get("currency")
    if currency != "SAR":
        raise ValueError(
            f"Unexpected currency {currency!r} for {yahoo_symbol}; expected SAR"
        )

    regular_time = meta.get("regularMarketTime")
    if regular_time is None:
        raise ValueError(f"Missing exchange timestamp for {yahoo_symbol}")

    price_raw = meta.get("regularMarketPrice")
    if price_raw is None:
        raise ValueError(f"Missing regularMarketPrice for {yahoo_symbol}")

    if isinstance(regular_time, (int, float)):
        quote_dt = datetime.fromtimestamp(regular_time, tz=timezone.utc)
    else:
        quote_dt = _parse_utc_now(str(regular_time))

    price = float(_to_decimal(price_raw))
    return {
        "symbol": symbol,
        "yahoo_symbol": yahoo_symbol,
        "name": name,
        "price": price,
        "currency": "SAR",
        "quote_time_utc": _format_utc_z(quote_dt),
        "exit_plan": {"status": "unavailable"},
    }


def calculate_exit_plan(
    data: dict[str, Any] | list[dict[str, Any]],
    now_utc: datetime | str,
) -> dict[str, Any]:
    """Compute a Tadawul 15-minute OR breakout exit plan from 5-minute bars."""
    now_dt = _parse_utc_now(now_utc)
    now_ast = now_dt.astimezone(AST)

    # Tadawul weekend: Friday (4) and Saturday (5) in Python weekday()
    if now_ast.weekday() in (4, 5):
        return {"status": "market_closed"}

    # Cutoff after regular morning/early session window (14:31 AST = 11:31 UTC)
    cutoff_ast = now_ast.replace(hour=14, minute=31, second=0, microsecond=0)
    if now_ast >= cutoff_ast:
        return {"status": "expired"}

    bars = data.get("bars", []) if isinstance(data, dict) else list(data or [])
    if not bars:
        return {"status": "unavailable"}

    parsed_bars: list[tuple[datetime, datetime, Decimal, Decimal, Decimal]] = []
    for bar in bars:
        bar_time_utc = _parse_bar_time(bar, now_ast.date())
        if bar_time_utc is None:
            continue
        bar_time_ast = bar_time_utc.astimezone(AST)
        # Keep only completed 5-minute bars relative to now_utc
        bar_end_utc = bar_time_utc + timedelta(minutes=5)
        if bar_end_utc > now_dt:
            continue
        high_val = _to_decimal(bar["high"])
        low_val = _to_decimal(bar["low"])
        close_val = _to_decimal(bar["close"])
        parsed_bars.append((bar_time_utc, bar_time_ast, high_val, low_val, close_val))

    parsed_bars.sort(key=lambda item: item[0])

    # Tadawul 15-minute opening range: 10:00, 10:05, 10:10 AST bars (3 x 5m bars)
    or_bars = [
        b for b in parsed_bars
        if b[1].date() == now_ast.date()
        and (b[1].hour, b[1].minute) in ((10, 0), (10, 5), (10, 10))
    ]
    if len(or_bars) < 3:
        return {"status": "unavailable"}

    or_high = max(b[2] for b in or_bars)
    or_low = min(b[3] for b in or_bars)
    opening_range = {
        "high": _round_sar(or_high),
        "low": _round_sar(or_low),
        "minutes": 15,
    }

    # Look for confirmed breakout on completed bars after the 10:10 OR bar
    post_or_bars = [
        b for b in parsed_bars
        if b[1].date() == now_ast.date()
        and (b[1].hour, b[1].minute) > (10, 10)
    ]

    trigger_bar = None
    for b in post_or_bars:
        if b[4] > or_high:
            trigger_bar = b
            break

    if trigger_bar is None:
        return {
            "status": "waiting",
            "opening_range": opening_range,
        }

    trig_start_utc, trig_start_ast, _, _, trig_close = trigger_bar
    # Bar starting at 10:15 AST closes at 10:20 AST
    entry_dt_utc = trig_start_utc + timedelta(minutes=5)
    entry_dt_ast = trig_start_ast + timedelta(minutes=5)

    entry = trig_close
    stop = (or_high + or_low) / Decimal("2")
    risk_per_share = entry - stop
    target = entry + (Decimal("2") * risk_per_share)
    age_minutes = max(0, int((now_dt - entry_dt_utc).total_seconds() // 60))

    return {
        "status": "triggered",
        "entry": _round_sar(entry),
        "entry_time_ast": entry_dt_ast.strftime("%H:%M"),
        "entry_time_utc": _format_utc_z(entry_dt_utc),
        "opening_range": opening_range,
        "stop": _round_sar(stop),
        "risk_per_share": _round_sar(risk_per_share),
        "target": _round_sar(target),
        "reward_risk": 2.0,
        "signal_age_minutes": age_minutes,
        "late_trigger": age_minutes > 5,
    }


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "test":
        suite = unittest.defaultTestLoader.discover("tests")
        runner = unittest.TextTestRunner(verbosity=2)
        result = runner.run(suite)
        return 0 if result.wasSuccessful() else 1

    watchlist = load_watchlist()
    print(f"Loaded {len(watchlist)} Tadawul symbols.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
