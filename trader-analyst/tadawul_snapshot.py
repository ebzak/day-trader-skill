from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

_HERE = Path(__file__).resolve().parent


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


def _is_exit_plan_eligible(exit_plan: Any) -> bool:
    """Return True only when calculate_exit_plan produced an actionable setup."""
    if not isinstance(exit_plan, dict):
        return False

    status = str(exit_plan.get("status") or "").strip().lower()
    if not status or status in {
        "unavailable",
        "no_data",
        "insufficient_data",
        "blocked",
        "stale",
        "expired",
        "no_setup",
        "invalid",
    }:
        return False

    if exit_plan.get("eligible") is False or exit_plan.get("blocked") is True:
        return False

    return True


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
    now_iso = (
        now_dt.astimezone(timezone.utc)
        .replace(microsecond=0)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )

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
                "exit_plan": {"status": "unavailable"},
            }  # type: Dict[str, Any]
            if include_fundamentals:
                err_entry["fundamentals"] = None
            entries.append(err_entry)
            continue

        bar_data = bars_map.get(symbol) or bars_map.get(yahoo_symbol) or []
        exit_plan = calculate_exit_plan(bar_data, now_dt)
        quote["exit_plan"] = exit_plan

        if include_fundamentals:
            if not _is_exit_plan_eligible(exit_plan):
                quote["fundamentals"] = None
            else:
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
