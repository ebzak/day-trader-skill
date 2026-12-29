import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
ROOT = Path(__file__).resolve().parent
WATCHLIST_FILE = ROOT / "tadawul_watchlist.json"
OUTPUT_FILE = ROOT / "tadawul_snapshot.json"

HEADERS = {
    "User-Agent": "day-trader-skill Tadawul quote reader (public Yahoo Finance chart endpoint)",
    "Accept": "application/json",
}
REQUEST_DELAY_SECONDS = 2
BATCH_SIZE = 5
BATCH_DELAY_SECONDS = 15
MAX_RATE_LIMIT_RETRIES = 2


def _retry_delay(response, attempt):
    retry_after = (getattr(response, "headers", None) or {}).get("Retry-After")
    try:
        return min(max(float(retry_after), 1), 120)
    except (TypeError, ValueError):
        return 10 * (2 ** attempt)


def _unavailable_quote(stock, error):
    return {
        "symbol": stock["symbol"],
        "yahoo_symbol": stock["yahoo_symbol"],
        "name": stock["name"],
        "price": None,
        "quote_time_utc": None,
        "currency": None,
        "error": error,
        "source": "Yahoo Finance chart",
    }


def load_watchlist(path=WATCHLIST_FILE):
    try:
        stocks = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("could not load Tadawul watchlist: %s" % exc)
    if not isinstance(stocks, list) or not stocks:
        raise ValueError("Tadawul watchlist must be a non-empty JSON list")

    seen = set()
    result = []
    for stock in stocks:
        if not isinstance(stock, dict):
            raise ValueError("each watchlist entry must be an object")
        symbol = stock.get("symbol")
        name = stock.get("name")
        if not isinstance(symbol, str) or not re.fullmatch(r"\d{4}", symbol):
            raise ValueError("invalid Tadawul symbol: %r" % symbol)
        if not isinstance(name, str) or not name.strip():
            raise ValueError("missing company name for %s" % symbol)
        if symbol in seen:
            raise ValueError("duplicate Tadawul symbol: %s" % symbol)
        seen.add(symbol)
        result.append({"symbol": symbol, "name": name.strip(), "yahoo_symbol": symbol + ".SR"})
    return result


def _quote_time(timestamp):
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or timestamp <= 0:
        raise ValueError("Yahoo response has no valid quote timestamp")
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def fetch_yahoo_quote(yahoo_symbol, code, name, get=requests.get, sleep=time.sleep):
    for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
        response = get(
            CHART_URL.format(symbol=yahoo_symbol),
            params={"range": "5d", "interval": "1d"},
            headers=HEADERS,
            timeout=20,
        )
        if response.status_code == 429 and attempt < MAX_RATE_LIMIT_RETRIES:
            delay = _retry_delay(response, attempt)
            print("Yahoo rate limited %s; retrying in %s seconds." % (yahoo_symbol, delay))
            sleep(delay)
            continue
        response.raise_for_status()
        break

    payload = response.json()
    chart = payload.get("chart") if isinstance(payload, dict) else None
    if not isinstance(chart, dict):
        raise ValueError("Yahoo response has no chart data")
    if chart.get("error"):
        raise ValueError("Yahoo returned an error: %s" % chart["error"])
    results = chart.get("result")
    if not isinstance(results, list) or not results:
        raise ValueError("Yahoo returned no quote for %s" % yahoo_symbol)

    meta = results[0].get("meta") or {}
    price = meta.get("regularMarketPrice")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or price <= 0:
        raise ValueError("Yahoo returned no valid market price for %s" % yahoo_symbol)
    currency = meta.get("currency")
    if currency != "SAR":
        raise ValueError("expected SAR quote for %s, received %r" % (yahoo_symbol, currency))

    prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
    change = None
    change_percent = None
    if isinstance(prev_close, (int, float)) and not isinstance(prev_close, bool) and prev_close > 0:
        change = round(float(price) - float(prev_close), 4)
        change_percent = round(change / float(prev_close) * 100, 2)

    return {
        "symbol": code,
        "yahoo_symbol": yahoo_symbol,
        "name": meta.get("shortName") or meta.get("longName") or name,
        "price": round(float(price), 2),
        "quote_time_utc": _quote_time(meta.get("regularMarketTime")),
        "prev_close": round(float(prev_close), 2) if isinstance(prev_close, (int, float)) else None,
        "change": change,
        "change_percent": change_percent,
        "currency": currency,
        "volume": meta.get("regularMarketVolume"),
        "source": "Yahoo Finance chart",
        "data_delay_note": "Yahoo Finance quote; exact delay is not guaranteed by this endpoint.",
    }


def main():
    stocks = load_watchlist()
    quotes = []
    rate_limited = False
    for idx, stock in enumerate(stocks):
        try:
            quote = fetch_yahoo_quote(
                stock["yahoo_symbol"], stock["symbol"], stock["name"])
            print("Fetched %s: %s SAR at %s" % (
                stock["yahoo_symbol"], quote["price"], quote["quote_time_utc"]))
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            quote = _unavailable_quote(stock, str(exc))
            print("Unavailable %s: %s" % (stock["yahoo_symbol"], exc))
            rate_limited = getattr(getattr(exc, "response", None), "status_code", None) == 429
        quotes.append(quote)
        if rate_limited:
            remaining = stocks[idx + 1:]
            print("Yahoo rate limit persisted; skipping %d remaining symbols." % len(remaining))
            quotes.extend(
                _unavailable_quote(item, "Skipped after Yahoo Finance rate limit")
                for item in remaining
            )
            break
        if idx < len(stocks) - 1:
            if (idx + 1) % BATCH_SIZE == 0:
                time.sleep(BATCH_DELAY_SECONDS)
            else:
                time.sleep(REQUEST_DELAY_SECONDS)

    valid_quotes = sum(q.get("price") is not None for q in quotes)
    if not valid_quotes:
        raise SystemExit(
            "ERROR: Yahoo Finance returned no valid Tadawul quotes; existing snapshot was not overwritten."
        )

    snapshot = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "source": "Yahoo Finance chart endpoint",
        "quote_delay_note": "Yahoo Finance quote delays vary; check each quote timestamp.",
        "quotes": quotes,
    }
    OUTPUT_FILE.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    print("Saved %d quote rows (%d valid) to %s" % (
        len(quotes), valid_quotes, OUTPUT_FILE))


if __name__ == "__main__":
    main()
