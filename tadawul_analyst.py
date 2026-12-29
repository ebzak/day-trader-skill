from __future__ import annotations

from datetime import datetime, timezone
import json
import sys
from typing import Any, Callable
import urllib.parse
import urllib.request

YAHOO_QUOTE_SUMMARY_URL = (
    "https://query2.finance.yahoo.com/v10/finance/quoteSummary/{symbol}"
)
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"

DEFAULT_MODULES = (
    "financialData",
    "defaultKeyStatistics",
    "earningsHistory",
    "calendarEvents",
    "summaryDetail",
)


def _default_http_get(url: str, params: dict[str, Any] | None = None) -> Any:
    if params:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Accept": "application/json",
        },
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


def _unwrap_num(value: Any) -> float | None:
    """Extract numeric value from Yahoo's {'raw': 12.3, 'fmt': ...} or plain number."""
    if value is None:
        return None
    if isinstance(value, dict):
        if "raw" in value and value["raw"] is not None:
            return float(value["raw"])
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip())
    except ValueError:
        return None


def _unwrap_iso_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict):
        raw = value.get("raw")
        if isinstance(raw, (int, float)):
            return datetime.fromtimestamp(float(raw), tz=timezone.utc).strftime("%Y-%m-%d")
        fmt = value.get("fmt")
        return str(fmt) if fmt else None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime("%Y-%m-%d")
    return str(value)


def _format_pct(ratio: float | None) -> float | None:
    if ratio is None:
        return None
    return round(ratio * 100.0, 2)


def fetch_yahoo_fundamentals(
    yahoo_symbol: str,
    symbol: str | None = None,
    name: str | None = None,
    get: Callable[..., Any] = _default_http_get,
    modules: tuple[str, ...] = DEFAULT_MODULES,
) -> dict[str, Any]:
    """Fetch Tadawul earnings, valuation, and analyst data from Yahoo Finance."""
    resolved_symbol = symbol or yahoo_symbol.replace(".SR", "")
    url = YAHOO_QUOTE_SUMMARY_URL.format(symbol=yahoo_symbol)
    resp = get(
        url,
        params={
            "modules": ",".join(modules),
            "corsDomain": "finance.yahoo.com",
            "formatted": "false",
        },
    )
    resp.raise_for_status()
    payload = resp.json()

    quote_summary = payload.get("quoteSummary") or {}
    if quote_summary.get("error"):
        err = quote_summary["error"]
        msg = err.get("description") if isinstance(err, dict) else str(err)
        raise ValueError(f"yahoo fundamentals error for {yahoo_symbol}: {msg}")

    results = quote_summary.get("result") or []
    if not results:
        raise ValueError(f"no fundamentals data returned for {yahoo_symbol}")

    data = results[0] or {}
    fin = data.get("financialData") or {}
    stats = data.get("defaultKeyStatistics") or {}
    summary = data.get("summaryDetail") or {}
    cal = data.get("calendarEvents") or {}
    earnings_hist_raw = ((data.get("earningsHistory") or {}).get("history")) or []

    currency = fin.get("financialCurrency") or summary.get("currency") or "SAR"

    quarters: list[dict[str, Any]] = []
    for item in earnings_hist_raw:
        if not isinstance(item, dict):
            continue
        quarters.append(
            {
                "quarter": item.get("quarter") or _unwrap_iso_date(item.get("periodEndDate")),
                "eps_actual": _unwrap_num(item.get("epsActual")),
                "eps_estimate": _unwrap_num(item.get("epsEstimate")),
                "eps_surprise": _unwrap_num(item.get("epsDifference")),
                "surprise_pct": _format_pct(_unwrap_num(item.get("surprisePercent"))),
            }
        )

    earnings_dates_raw = ((cal.get("earnings") or {}).get("earningsDate")) or []
    next_earnings_dates = [
        d for d in (_unwrap_iso_date(item) for item in earnings_dates_raw) if d
    ]

    return {
        "symbol": resolved_symbol,
        "yahoo_symbol": yahoo_symbol,
        "name": name or resolved_symbol,
        "currency": currency,
        "fetched_at_utc": datetime.now(timezone.utc).replace(microsecond=0).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "profitability": {
            "revenue_growth_pct": _format_pct(_unwrap_num(fin.get("revenueGrowth"))),
            "earnings_growth_pct": _format_pct(_unwrap_num(fin.get("earningsGrowth"))),
            "gross_margin_pct": _format_pct(_unwrap_num(fin.get("grossMargins"))),
            "operating_margin_pct": _format_pct(_unwrap_num(fin.get("operatingMargins"))),
            "profit_margin_pct": _format_pct(_unwrap_num(fin.get("profitMargins"))),
            "return_on_equity_pct": _format_pct(_unwrap_num(fin.get("returnOnEquity"))),
        },
        "cash_and_debt": {
            "total_cash": _unwrap_num(fin.get("totalCash")),
            "total_debt": _unwrap_num(fin.get("totalDebt")),
            "debt_to_equity_pct": _unwrap_num(fin.get("debtToEquity")),
            "free_cash_flow": _unwrap_num(fin.get("freeCashflow")),
            "operating_cash_flow": _unwrap_num(fin.get("operatingCashflow")),
        },
        "valuation": {
            "current_price": _unwrap_num(fin.get("currentPrice"))
            or _unwrap_num(summary.get("regularMarketPrice")),
            "trailing_pe": _unwrap_num(summary.get("trailingPE")),
            "forward_pe": _unwrap_num(summary.get("forwardPE"))
            or _unwrap_num(stats.get("forwardPE")),
            "price_to_book": _unwrap_num(stats.get("priceToBook")),
            "trailing_eps": _unwrap_num(stats.get("trailingEps")),
            "forward_eps": _unwrap_num(stats.get("forwardEps")),
        },
        "analyst_view": {
            "recommendation_key": fin.get("recommendationKey"),
            "recommendation_mean": _unwrap_num(fin.get("recommendationMean")),
            "analyst_count": _unwrap_num(fin.get("numberOfAnalystOpinions")),
            "target_mean": _unwrap_num(fin.get("targetMeanPrice")),
            "target_high": _unwrap_num(fin.get("targetHighPrice")),
            "target_low": _unwrap_num(fin.get("targetLowPrice")),
            "next_earnings_dates": next_earnings_dates,
        },
        "recent_earnings_quarters": quarters,
    }


def summarize_tadawul_analyst(report: dict[str, Any]) -> str:
    """Render a concise earnings/analyst summary in the style of /trader-analyst."""
    ticker = f"{report.get('symbol')} ({report.get('yahoo_symbol')})"
    name = report.get("name") or ""
    ccy = report.get("currency") or "SAR"
    prof = report.get("profitability") or {}
    val = report.get("valuation") or {}
    analyst = report.get("analyst_view") or {}

    lines = [f"Tadawul Analyst Summary: {ticker} - {name}".rstrip(" -")]

    growth_parts = []
    if prof.get("revenue_growth_pct") is not None:
        growth_parts.append(f"Rev growth: {prof['revenue_growth_pct']:+.2f}%")
    if prof.get("earnings_growth_pct") is not None:
        growth_parts.append(f"Earnings growth: {prof['earnings_growth_pct']:+.2f}%")
    if prof.get("profit_margin_pct") is not None:
        growth_parts.append(f"Net margin: {prof['profit_margin_pct']:.2f}%")
    if growth_parts:
        lines.append("Growth & Margins: " + " | ".join(growth_parts))

    val_parts = []
    if val.get("current_price") is not None:
        val_parts.append(f"Price: {val['current_price']:.2f} {ccy}")
    if val.get("trailing_pe") is not None:
        val_parts.append(f"Trailing P/E: {val['trailing_pe']:.2f}")
    if val.get("forward_pe") is not None:
        val_parts.append(f"Forward P/E: {val['forward_pe']:.2f}")
    if val_parts:
        lines.append("Valuation: " + " | ".join(val_parts))

    target_parts = []
    if analyst.get("recommendation_key"):
        target_parts.append(f"Consensus: {analyst['recommendation_key']}")
    if analyst.get("target_mean") is not None:
        target_parts.append(f"Target mean: {analyst['target_mean']:.2f} {ccy}")
    if analyst.get("next_earnings_dates"):
        target_parts.append(
            f"Next earnings: {', '.join(analyst['next_earnings_dates'])}"
        )
    if target_parts:
        lines.append("Street & Calendar: " + " | ".join(target_parts))

    quarters = report.get("recent_earnings_quarters") or []
    if quarters:
        latest = quarters[-1]
        if latest.get("eps_actual") is not None or latest.get("eps_estimate") is not None:
            lines.append(
                f"Latest EPS ({latest.get('quarter') or 'quarter'}): "
                f"actual={latest.get('eps_actual')} vs est={latest.get('eps_estimate')}"
            )

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("Usage: python tadawul_analyst.py <SYMBOL.SR> [--json]")
        return 1

    as_json = "--json" in args
    positional = [a for a in args if not a.startswith("--")]
    if not positional:
        print("Error: missing Yahoo symbol (e.g. 2222.SR)")
        return 1

    yahoo_symbol = positional[0].upper()
    if not yahoo_symbol.endswith(".SR"):
        yahoo_symbol = f"{yahoo_symbol}.SR"

    report = fetch_yahoo_fundamentals(yahoo_symbol)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(summarize_tadawul_analyst(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
