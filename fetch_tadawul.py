import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
WATCHLIST_PATH = ROOT / "tadawul_watchlist.json"
SNAPSHOT_PATH = ROOT / "tadawul_snapshot.json"
AST = ZoneInfo("Asia/Riyadh")

MARKET_OPEN = (10, 0)
FIRST_BAR_END = (10, 15)
LAST_ENTRY = (14, 30)
MARKET_CLOSE = (15, 0)
FLAT_TIME_STR = "14:55"
TRADING_WEEKDAYS = {6, 0, 1, 2, 3}  # Sun, Mon, Tue, Wed, Thu

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def parse_ast_hm(value):
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return (hour, minute)


def get_session_status(now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now_ast = now.astimezone(AST)
    hm = (now_ast.hour, now_ast.minute)

    if now_ast.weekday() not in TRADING_WEEKDAYS:
        return "weekend_closed"
    if hm < MARKET_OPEN:
        return "pre_open"
    if hm < MARKET_CLOSE:
        return "open"
    return "after_close"


def is_off_hours(session_status):
    return session_status in {"pre_open", "after_close", "weekend_closed"}


def load_watchlist():
    stocks = json.loads(WATCHLIST_PATH.read_text(encoding="utf-8"))
    if not isinstance(stocks, list) or not stocks:
        raise ValueError("tadawul_watchlist.json must be a non-empty list")
    valid = []
    for item in stocks:
        if isinstance(item, dict) and item.get("symbol") and item.get("name"):
            valid.append({"symbol": str(item["symbol"]).strip(), "name": str(item["name"]).strip()})
    if not valid:
        raise ValueError("tadawul_watchlist.json has no valid symbol/name entries")
    return valid


def fetch_chart_json(yahoo_symbol, interval="5m", range_str="1d"):
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}"
        f"?interval={interval}&range={range_str}&includePrePost=false"
    )
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_bars(chart_payload):
    result = ((chart_payload.get("chart") or {}).get("result") or [None])[0]
    if not isinstance(result, dict):
        return [], None

    meta = result.get("meta") or {}
    currency = meta.get("currency")
    timestamps = result.get("timestamp") or []
    quote_block = (((result.get("indicators") or {}).get("quote")) or [None])[0] or {}
    opens = quote_block.get("open") or []
    highs = quote_block.get("high") or []
    lows = quote_block.get("low") or []
    closes = quote_block.get("close") or []

    bars = []
    count = min(len(timestamps), len(opens), len(highs), len(lows), len(closes))
    for i in range(count):
        ts = timestamps[i]
        o = opens[i]
        h = highs[i]
        l = lows[i]
        c = closes[i]
        if ts is None or any(v is None for v in (o, h, l, c)):
            continue
        try:
            o_f = float(o)
            h_f = float(h)
            l_f = float(l)
            c_f = float(c)
        except (TypeError, ValueError):
            continue
        if o_f <= 0 or h_f <= 0 or l_f <= 0 or c_f <= 0 or l_f > h_f:
            continue

        dt_utc = datetime.fromtimestamp(int(ts), tz=timezone.utc)
        dt_ast = dt_utc.astimezone(AST)
        bars.append(
            {
                "dt_utc": dt_utc,
                "dt_ast": dt_ast,
                "date_ast": dt_ast.date(),
                "hm_ast": (dt_ast.hour, dt_ast.minute),
                "open": o_f,
                "high": h_f,
                "low": l_f,
                "close": c_f,
            }
        )

    return bars, currency


def calculate_exit_plan(bars, now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now_ast = now.astimezone(AST)
    today_ast = now_ast.date()
    session_status = get_session_status(now)

    if session_status == "weekend_closed":
        return {
            "status": "market_closed",
            "detail": "Tadawul is closed on weekends (normal session is Sunday-Thursday, 10:00-15:00 AST).",
        }

    if session_status == "pre_open":
        return {
            "status": "waiting",
            "detail": "Waiting for the Tadawul session to open at 10:00 AST.",
        }

    session_bars = [
        b
        for b in bars
        if b["date_ast"] == today_ast
        and MARKET_OPEN <= b["hm_ast"] < MARKET_CLOSE
        and b["dt_ast"] <= now_ast
    ]
    session_bars.sort(key=lambda b: b["dt_ast"])

    if not session_bars:
        return {
            "status": "no_data",
            "detail": "No completed 5-minute Tadawul bars returned yet for today's session.",
        }

    opening_bars = [b for b in session_bars if MARKET_OPEN <= b["hm_ast"] < FIRST_BAR_END]
    if (now_ast.hour, now_ast.minute) < FIRST_BAR_END or len(opening_bars) < 3:
        return {
            "status": "waiting",
            "detail": "Waiting for the first 15-minute opening range (10:00-10:15 AST) to complete.",
        }

    or_high = max(b["high"] for b in opening_bars)
    or_low = min(b["low"] for b in opening_bars)
    or_mid = (or_high + or_low) / 2.0

    trigger_bar = None
    for b in session_bars:
        if b["hm_ast"] < FIRST_BAR_END:
            continue
        if b["hm_ast"] > LAST_ENTRY:
            break
        if b["close"] > or_high:
            trigger_bar = b
            break

    opening_range = {"high": round(or_high, 4), "low": round(or_low, 4)}

    if trigger_bar is None:
        if (now_ast.hour, now_ast.minute) > LAST_ENTRY:
            detail = "No 5-minute close above the opening-range high occurred before the 14:30 AST entry cutoff."
        else:
            detail = "No completed 5-minute bar has closed above the opening-range high yet."
        return {
            "status": "no_trigger",
            "opening_range": opening_range,
            "detail": detail,
        }

    entry = trigger_bar["close"]
    stop = or_mid
    risk = entry - stop
    if risk <= 0:
        return {
            "status": "no_trigger",
            "opening_range": opening_range,
            "detail": "Breakout close is at or below the opening-range midpoint.",
        }

    target = entry + 2.0 * risk
    reward_risk = (target - entry) / risk
    age_minutes = max(0, int((now_ast - trigger_bar["dt_ast"]).total_seconds() // 60))

    return {
        "status": "triggered",
        "entry": round(entry, 4),
        "stop": round(stop, 4),
        "target": round(target, 4),
        "reward_risk": round(reward_risk, 2),
        "opening_range": opening_range,
        "entry_time_utc": trigger_bar["dt_utc"].isoformat(),
        "entry_time_ast": trigger_bar["dt_ast"].strftime("%H:%M"),
        "signal_age_minutes": age_minutes,
        "late_trigger": age_minutes > 5,
        "flat_by_ast": FLAT_TIME_STR,
        "detail": "Long signal on first 5-minute close above opening-range high; stop at range midpoint, 2R target.",
    }


def fetch_yahoo_quote(symbol, now=None):
    now = now or datetime.now(timezone.utc)
    yahoo_symbol = f"{symbol}.SR"
    payload = fetch_chart_json(yahoo_symbol, interval="5m", range_str="1d")
    bars, currency = parse_bars(payload)
    result = ((payload.get("chart") or {}).get("result") or [None])[0] or {}
    meta = result.get("meta") or {}

    price = meta.get("regularMarketPrice")
    market_time = meta.get("regularMarketTime")
    if price is None and bars:
        price = bars[-1]["close"]
    if market_time is None and bars:
        market_time = int(bars[-1]["dt_utc"].timestamp())

    if price is None or market_time is None:
        raise ValueError(f"missing price or timestamp for {yahoo_symbol}")

    price_float = float(price)
    if price_float <= 0:
        raise ValueError(f"non-positive price for {yahoo_symbol}")

    quote_dt = datetime.fromtimestamp(int(market_time), tz=timezone.utc)
    exit_plan = calculate_exit_plan(bars, now=now)

    return {
        "symbol": symbol,
        "yahoo_symbol": yahoo_symbol,
        "price": round(price_float, 4),
        "currency": currency or "SAR",
        "quote_time_utc": quote_dt.isoformat(),
        "exit_plan": exit_plan,
    }


def main():
    run_time = datetime.now(timezone.utc)
    run_ast_str = run_time.astimezone(AST).strftime("%Y-%m-%d %H:%M:%S AST")
    session_status = get_session_status(run_time)
    off_hours = is_off_hours(session_status)

    watchlist = load_watchlist()
    quotes = []
    errors = []

    for item in watchlist:
        symbol = item["symbol"]
        try:
            quote = fetch_yahoo_quote(symbol, now=run_time)
            quotes.append(quote)
            plan_status = quote["exit_plan"].get("status", "unknown")
            quote_ast = datetime.fromisoformat(quote["quote_time_utc"]).astimezone(AST).strftime("%m-%d %H:%M AST")
            if off_hours:
                print(f"OK {symbol}.SR: {quote['price']} {quote['currency']} (close/last {quote_ast}, plan={plan_status})")
            else:
                print(f"OK {symbol}.SR: {quote['price']} {quote['currency']} ({quote_ast}, plan={plan_status})")
        except (HTTPError, URLError, TimeoutError, ValueError, KeyError, json.JSONDecodeError) as exc:
            msg = f"{symbol}.SR: {exc}"
            errors.append(msg)
            print(f"WARN Unavailable {msg}", file=sys.stderr)

    if not quotes:
        print("ERROR: No valid Tadawul quotes retrieved from Yahoo Finance.", file=sys.stderr)
        sys.exit(1)

    snapshot = {
        "source": "Yahoo Finance",
        "session_status": session_status,
        "updated_at_utc": run_time.isoformat(),
        "quotes": quotes,
    }
    SNAPSHOT_PATH.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")

    mode_note = "off-hours last-close snapshot" if off_hours else "active session snapshot"
    print(f"Saved {len(quotes)} quotes ({session_status}, {mode_note}) at {run_ast_str}; errors={len(errors)}")


if __name__ == "__main__":
    main()
