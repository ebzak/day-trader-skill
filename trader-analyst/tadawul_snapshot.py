from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

_HERE = Path(__file__).resolve().parent
QUOTE_FRESHNESS_LIMIT_MINUTES = 45
SIGNAL_FRESHNESS_LIMIT_MINUTES = 30


def _load_sibling_module(module_name: str, file_name: str) -> Any:
    path = _HERE / file_name
    spec = spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError("Unable to load {0}".format(path))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_TADAWUL_FACTS = _load_sibling_module("tadawul_facts", "tadawul_facts.py")
fetch_yahoo_fundamentals = _TADAWUL_FACTS.fetch_yahoo_fundamentals

_FETCH_TADAWUL_PATH = _HERE.parent / "fetch_tadawul.py"
_FETCH_TADAWUL_SPEC = spec_from_file_location("fetch_tadawul", _FETCH_TADAWUL_PATH)
if _FETCH_TADAWUL_SPEC is None or _FETCH_TADAWUL_SPEC.loader is None:
    raise ImportError("Unable to load fetch_tadawul.py")
_TADAWUL = module_from_spec(_FETCH_TADAWUL_SPEC)
_FETCH_TADAWUL_SPEC.loader.exec_module(_TADAWUL)
load_watchlist = _TADAWUL.load_watchlist
fetch_yahoo_quote = _TADAWUL.fetch_yahoo_quote
calculate_exit_plan = _TADAWUL.calculate_exit_plan


def _parse_timestamp_utc(value: Any) -> Optional[datetime]:
    """Parse epoch seconds/milliseconds or ISO-8601 strings into UTC datetime."""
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


def _extract_quote_timestamp_utc(quote: Dict[str, Any]) -> Optional[datetime]:
    """Find the most specific quote timestamp field on a quote payload."""
    candidate_keys = (
        "quote_time_utc",
        "regular_market_time_utc",
        "regularMarketTime",
        "regular_market_time",
        "quote_timestamp",
        "timestamp",
        "as_of",
    )
    for key in candidate_keys:
        parsed = _parse_timestamp_utc(quote.get(key))
        if parsed is not None:
            return parsed

    nested = quote.get("quote")
    if isinstance(nested, dict):
        for key in candidate_keys:
            parsed = _parse_timestamp_utc(nested.get(key))
            if parsed is not None:
                return parsed

    return None


def _evaluate_quote_delay(
    quote: Dict[str, Any],
    now_dt: datetime,
    max_age_minutes: int = QUOTE_FRESHNESS_LIMIT_MINUTES,
) -> Tuple[Optional[float], Optional[bool], str]:
    """Return (age_minutes, within_limit_or_none, status_label)."""
    quote_dt = _extract_quote_timestamp_utc(quote)
    if quote_dt is None:
        return None, None, "missing_quote_timestamp"

    age_seconds = (now_dt - quote_dt).total_seconds()
    age_minutes = round(age_seconds / 60.0, 2)
    is_fresh = age_seconds <= max_age_minutes * 60
    status = "fresh" if is_fresh else "delayed_or_stale"
    return age_minutes, is_fresh, status


def build_tadawul_snapshot(
    watchlist: Optional[List[Dict[str, str]]] = None,
    now_utc: Optional[Union[datetime, str]] = None,
    bars_by_symbol: Optional[Dict[str, Any]] = None,
    include_fundamentals: bool = False,
    get_quote: Optional[Callable[..., Any]] = None,
    get_fundamentals: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Build a Tadawul snapshot with optional Yahoo fundamentals attached."""
    if now_utc is None:
        now_dt = datetime.now(timezone.utc)
    elif isinstance(now_utc, datetime):
        now_dt = now_utc
    else:
        now_dt = datetime.fromisoformat(str(now_utc).replace("Z", "+00:00"))

    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    now_dt = now_dt.astimezone(timezone.utc)
    now_iso = now_dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")

    items = load_watchlist() if watchlist is None else watchlist
    bars_map = bars_by_symbol or {}
    entries = []  # type: List[Dict[str, Any]]

    for item in items:
        symbol = item["symbol"]
        yahoo_symbol = item.get("yahoo_symbol") or "{0}.SR".format(symbol)
        name = item.get("name") or symbol

        quote_kwargs = {}  # type: Dict[str, Any]
        if get_quote is not None:
            quote_kwargs["get"] = get_quote

        try:
            quote = fetch_yahoo_quote(yahoo_symbol, symbol, name, **quote_kwargs)
        except Exception as exc:
            err_entry = {
                "symbol": symbol,
                "yahoo_symbol": yahoo_symbol,
                "name": name,
                "error": str(exc),
                "quote_age_minutes": None,
                "quote_within_45m": False,
                "quote_status": "fetch_error",
                "exit_plan": {"status": "unavailable"},
            }  # type: Dict[str, Any]
            if include_fundamentals:
                err_entry["fundamentals"] = None
                err_entry["fundamentals_error"] = str(exc)
            entries.append(err_entry)
            continue

        age_minutes, within_45m, quote_status = _evaluate_quote_delay(
            quote, now_dt, max_age_minutes=QUOTE_FRESHNESS_LIMIT_MINUTES
        )
        quote["quote_age_minutes"] = age_minutes
        quote["quote_within_45m"] = within_45m
        quote["quote_status"] = quote_status
        quote["signal_max_age_minutes"] = SIGNAL_FRESHNESS_LIMIT_MINUTES

        bar_data = bars_map.get(symbol) or bars_map.get(yahoo_symbol) or []
        exit_plan = calculate_exit_plan(bar_data, now_dt)
        quote["exit_plan"] = exit_plan

        if include_fundamentals:
            fund_kwargs = {
                "symbol": symbol,
                "name": name,
            }  # type: Dict[str, Any]
            if get_fundamentals is not None:
                fund_kwargs["get"] = get_fundamentals
            try:
                quote["fundamentals"] = fetch_yahoo_fundamentals(
                    yahoo_symbol, **fund_kwargs
                )
            except Exception as exc:
                quote["fundamentals"] = None
                quote["fundamentals_error"] = str(exc)

        entries.append(quote)

    return {
        "generated_at_utc": now_iso,
        "count": len(entries),
        "quote_freshness_limit_minutes": QUOTE_FRESHNESS_LIMIT_MINUTES,
        "signal_freshness_limit_minutes": SIGNAL_FRESHNESS_LIMIT_MINUTES,
        "includes_fundamentals": include_fundamentals,
        "items": entries,
    }


def main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Build Tadawul market snapshot.")
    parser.add_argument(
        "--fundamentals",
        action="store_true",
        help="Attach Yahoo fundamentals for eligible setups.",
    )
    parser.add_argument(
        "--out",
        type=str,
        default=None,
        help="Optional output JSON file path.",
    )
    args = parser.parse_args(argv)

    snapshot = build_tadawul_snapshot(include_fundamentals=args.fundamentals)
    payload = json.dumps(snapshot, indent=2, ensure_ascii=False)
    if args.out:
        Path(args.out).write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
