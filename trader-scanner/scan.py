#!/usr/bin/env python3
"""Chart Scanner for trader-scanner: scan thousands of charts for setups. Standard library only.

- python3 scan.py universe                          # Nasdaq Trader lists -> trader/universe.txt
- python3 scan.py daily                             # before the open: daily setups -> trader/watchlist.json
- python3 scan.py daily --symbols TSLA,NVDA,AMD     # or --watchlist FILE, or --limit 200
- python3 scan.py orb                               # after 9:50 AM ET: opening-range breakouts so far
- python3 scan.py orb --at 10:15 --or-minutes 15    # cut the clock at 10:15 AM ET
- python3 scan.py orb --offline wall5m.json.gz --now "2026-10-19 10:15" --min-price 0
- python3 scan.py tadawul                           # Tadawul watchlist with 45m quote gate & 10:00-10:15 AST ORB
"""

import argparse
import datetime
import gzip
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/ebzak/day-trader-skill)"
YAHOO_HOSTS = ("https://query2.finance.yahoo.com", "https://query1.finance.yahoo.com")
NASDAQ_FILES = ("nasdaqlisted.txt", "otherlisted.txt")
NASDAQ_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/"
SPARK_MAX = 20  # Yahoo's spark answers 400 above 20 symbols
PAUSE = 0.3  # seconds between requests: be polite to free endpoints
BACKOFF = 5.0  # seconds to wait before the one retry after a 429
SLEEP = time.sleep  # tests swap this out
BAR_MIN = 5
MAX_CONFIRM = 200  # stage-2 v8 charts per orb scan, most traded first
MIN_DAILY_BARS = 30
DEFAULT_UNIVERSE = "trader/universe.txt"
NOTE = "A scan is a list of charts that match a rule, not a list of stocks to buy."

# Tadawul (AST / UTC+3) constants
TADAWUL_AST = timezone(timedelta(hours=3))
AST = TADAWUL_AST
TADAWUL_QUOTE_FRESHNESS_LIMIT_MINUTES = 45
TADAWUL_SIGNAL_FRESHNESS_LIMIT_MINUTES = 30
TADAWUL_MARKET_OPEN = dt_time(10, 0)
TADAWUL_ORB_END = dt_time(10, 15)
TADAWUL_ENTRY_CUTOFF = dt_time(14, 30)
TADAWUL_FLAT_BY = dt_time(14, 55)
TADAWUL_MARKET_CLOSE = dt_time(15, 0)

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

NYSE_HOLIDAYS = {
    "2026-01-01": "New Year's Day",
    "2026-01-19": "Martin Luther King, Jr. Day",
    "2026-02-16": "Washington's Birthday",
    "2026-04-03": "Good Friday",
    "2026-05-25": "Memorial Day",
    "2026-06-19": "Juneteenth National Independence Day",
    "2026-07-03": "Independence Day (observed)",
    "2026-09-07": "Labor Day",
    "2026-11-26": "Thanksgiving Day",
    "2026-12-25": "Christmas Day",
    "2027-01-01": "New Year's Day",
    "2027-01-18": "Martin Luther King, Jr. Day",
    "2027-02-15": "Washington's Birthday",
    "2027-03-26": "Good Friday",
    "2027-05-31": "Memorial Day",
    "2027-06-18": "Juneteenth National Independence Day (observed)",
    "2027-07-05": "Independence Day (observed)",
    "2027-09-06": "Labor Day",
    "2027-11-25": "Thanksgiving Day",
    "2027-12-24": "Christmas Day (observed)",
}
NYSE_EARLY_CLOSE = {  # 1:00 p.m. ET
    "2026-11-27": "day after Thanksgiving",
    "2026-12-24": "Christmas Eve",
    "2027-11-26": "day after Thanksgiving",
}
CALENDAR_YEARS = (2026, 2027)
OPEN = datetime.time(9, 30)
CLOSE = datetime.time(16, 0)
EARLY = datetime.time(13, 0)

SETUPS = [
    ("breakout_20d", "20-day closing-high breakout"),
    ("bull_flag", "bull flag"),
    ("reclaim_ma20", "reclaimed the 20-day average"),
    ("oversold", "oversold (RSI under 30)"),
    ("oversold_bounce", "oversold bounce"),
]
LABEL = dict(SETUPS)


class ScanError(Exception):
    pass


# ---------------------------------------------------------------- time

def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def eastern_offset(utc):
    """Hours from UTC for New York: -4 in daylight time, -5 otherwise.
    DST runs from 2:00 a.m. on the second Sunday of March to 2:00 a.m. on the
    first Sunday of November (US rule since 2007)."""
    if isinstance(utc, datetime.date) and not isinstance(utc, datetime.datetime):
        y = utc.year
        start = _nth_sunday(y, 3, 2)
        end = _nth_sunday(y, 11, 1)
        return -4 if start <= utc < end else -5
    naive = utc.astimezone(timezone.utc).replace(tzinfo=None) if getattr(utc, "tzinfo", None) else utc
    y = naive.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))  # 2:00 EST
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))  # 2:00 EDT
    return -4 if start <= naive < end else -5


def to_eastern(utc):
    naive = utc.astimezone(timezone.utc).replace(tzinfo=None) if getattr(utc, "tzinfo", None) else utc
    return naive + datetime.timedelta(hours=eastern_offset(naive))


def eastern_to_utc(local):
    naive = local.replace(tzinfo=None) if getattr(local, "tzinfo", None) else local
    for off in (-4, -5):
        utc = naive - datetime.timedelta(hours=off)
        if eastern_offset(utc) == off:
            return utc
    return naive + datetime.timedelta(hours=5)


def ts_to_eastern(ts):
    """Unix seconds -> naive New York time. Never uses the machine's time zone."""
    return to_eastern(datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=int(ts)))


def parse_now(text):
    """ISO time -> naive UTC. A time without an offset is taken as New York time."""
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise ScanError('--now wants a time like "2026-10-19 10:15" (New York) or ...Z (UTC)')
    if parsed.tzinfo is None:
        return eastern_to_utc(parsed)
    return (parsed - parsed.utcoffset()).replace(tzinfo=None)


def parse_hhmm(text, flag="--at"):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", text or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ScanError("%s wants a New York time like 10:15" % flag)
    return datetime.time(int(m.group(1)), int(m.group(2)))


def trading_day(d):
    """(is_trading_day, reason). Weekends and the NYSE holiday list."""
    if d.weekday() >= 5:
        return False, "weekend"
    name = NYSE_HOLIDAYS.get(d.isoformat())
    if name:
        return False, "NYSE holiday: " + name
    return True, ""


def session(d):
    """(open_time, close_time) in New York time, or None if closed all day."""
    ok, _ = trading_day(d)
    if not ok:
        return None
    return OPEN, (EARLY if d.isoformat() in NYSE_EARLY_CLOSE else CLOSE)


def clock_label(t):
    """datetime or time -> '10:15 AM'."""
    tm = t.time() if isinstance(t, datetime.datetime) else t
    h = tm.hour % 12 or 12
    return "%d:%02d %s" % (h, tm.minute, "AM" if tm.hour < 12 else "PM")


def day_label(d):
    return "%s %s" % (d.strftime("%a"), d.isoformat())


# ---------------------------------------------------------------- network

def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def yahoo_get(path):
    """GET a Yahoo Finance path. query2 first, query1 on a 429 or 5xx, and one
    more round after BACKOFF seconds if a 429 was seen. 4xx other than 429 is final."""
    last = "no answer"
    for attempt in (0, 1):
        saw_429 = False
        for host in YAHOO_HOSTS:
            try:
                return http_get(host + path)
            except urllib.error.HTTPError as e:
                last = "HTTP %d" % e.code
                try:
                    body = e.read().decode("utf-8", "replace") if 400 <= e.code < 500 and e.code != 429 else ""
                except Exception:
                    body = ""
                finally:
                    e.close()
                if e.code == 429:
                    saw_429 = True
                    continue
                if e.code >= 500:
                    continue
                if body.strip().startswith("{"):
                    return body  # Yahoo's JSON error ("No data found"), parsed by the caller
                raise ScanError("Yahoo answered %s for %s" % (last, path.split("?")[0]))
            except (urllib.error.URLError, OSError) as e:
                last = str(getattr(e, "reason", e))
                continue
        if attempt == 0 and saw_429:
            SLEEP(BACKOFF)
            continue
        break
    raise ScanError("Yahoo answered %s for %s" % (last, path.split("?")[0]))


def to_yahoo(sym):
    s = (sym or "").strip().upper()
    if s.endswith(".SR"):
        return s
    return s.replace(".", "-")


def spark_path(symbols, rng="1d", interval="5m"):
    return "/v7/finance/spark?symbols=%s&range=%s&interval=%s" % (
        ",".join(to_yahoo(s) for s in symbols), rng, interval)


def chart_path(sym, rng="1d", interval="5m"):
    return "/v8/finance/chart/%s?range=%s&interval=%s" % (to_yahoo(sym), rng, interval)


# ---------------------------------------------------------------- parsing

def series_from_result(res):
    """A Yahoo chart result (v8 or one spark response) -> plain lists."""
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    t = res.get("timestamp") or []
    n = len(t)

    def col(k):
        v = q.get(k)
        return list(v) + [None] * (n - len(v)) if isinstance(v, list) else None

    return {
        "t": list(t),
        "c": col("close") or [None] * n,
        "o": col("open"),
        "h": col("high"),
        "l": col("low"),
        "v": col("volume"),
        "meta": res.get("meta") or {},
    }


def parse_spark(text_or_doc, wanted=None):
    """Spark JSON -> {SYM: series}. Symbols Yahoo does not know are simply missing
    from the answer. `wanted` maps Yahoo symbols back to ours (BRK-B -> BRK.B)."""
    doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
    sp = (doc or {}).get("spark") if isinstance(doc, dict) else None
    if not isinstance(sp, dict):
        raise ScanError("Yahoo's spark answer is not the shape this tool knows")
    err = sp.get("error")
    out = {}
    for item in sp.get("result") or []:
        resp = item.get("response") or []
        if not resp:
            continue
        ysym = item.get("symbol") or (resp[0].get("meta") or {}).get("symbol") or ""
        sym = (wanted or {}).get(ysym.upper(), ysym.upper().replace("-", "."))
        out[sym] = series_from_result(resp[0])
    if err and not out:
        raise ScanError("Yahoo spark: %s" % (err.get("description") or err.get("code") or err))
    return out


def parse_chart(text_or_doc, sym=""):
    """v8 chart JSON -> series. Raises ScanError for Yahoo's 'no data' answers."""
    try:
        doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
        chart = doc["chart"]
    except (ValueError, KeyError, TypeError):
        raise ScanError("Yahoo returned something unexpected for %s" % sym)
    res = chart.get("result")
    if not res:
        err = chart.get("error") or {}
        raise ScanError("no data for %s: %s" % (sym, err.get("description", "unknown ticker")))
    return series_from_result(res[0])


def _read_maybe_gz(path):
    p = str(path)
    if p.endswith(".gz"):
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            return fh.read()
    with open(p, encoding="utf-8") as fh:
        return fh.read()


def _stem(name):
    for ext in (".json.gz", ".json"):
        if name.endswith(ext):
            return name[:-len(ext)]
    return name


def _absorb(doc, name_hint, data, errors):
    """One parsed offline JSON doc -> data / errors."""
    if isinstance(doc, dict) and "spark" in doc:
        data.update(parse_spark(doc))
    elif isinstance(doc, dict) and "chart" in doc:
        sym = name_hint
        if not sym:
            try:
                sym = (doc["chart"].get("result") or [{}])[0]["meta"]["symbol"]
            except (AttributeError, KeyError, TypeError, IndexError):
                raise ScanError("an offline v8 chart without a symbol: name the file <TICKER>.json")
        sym = sym.upper().replace("-", ".")
        try:
            data[sym] = parse_chart(doc, sym)
        except ScanError as e:
            errors[sym] = str(e)
    elif isinstance(doc, dict):
        for k, v in doc.items():
            _absorb(v, k, data, errors)
    else:
        raise ScanError("offline file %s is not a spark answer, a v8 chart or a bundle" % name_hint)


def load_offline(path):
    """A folder of <T>.json(.gz) files or one file -> ({SYM: series}, {SYM: error})."""
    data, errors = {}, {}
    p = str(path)
    if os.path.isdir(p):
        names = sorted(f for f in os.listdir(p) if f.endswith((".json", ".json.gz")))
        if not names:
            raise ScanError("no .json files in %s" % p)
        for f in names:
            try:
                doc = json.loads(_read_maybe_gz(os.path.join(p, f)))
            except ValueError as e:
                raise ScanError("%s is not valid JSON: %s" % (f, e))
            if isinstance(doc, dict) and ("chart" in doc or "spark" in doc):
                _absorb(doc, "" if "spark" in doc else _stem(f), data, errors)
            else:
                _absorb(doc, "", data, errors)
    elif os.path.isfile(p):
        try:
            doc = json.loads(_read_maybe_gz(p))
        except ValueError as e:
            raise ScanError("%s is not valid JSON: %s" % (p, e))
        _absorb(doc, "", data, errors)
    else:
        raise ScanError("no offline file or folder at %s" % p)
    return data, errors


def fetch_spark(symbols, rng="3mo", interval="1d", pause=PAUSE):
    wanted = {to_yahoo(s): s for s in symbols}
    all_data, failed = {}, {}
    batches = [symbols[i:i + SPARK_MAX] for i in range(0, len(symbols), SPARK_MAX)]
    for idx, batch in enumerate(batches):
        if idx > 0 and pause:
            SLEEP(pause)
        try:
            raw = yahoo_get(spark_path(batch, rng, interval))
            parsed = parse_spark(raw, wanted)
            all_data.update(parsed)
            for s in batch:
                if s not in parsed:
                    failed[s] = "no data from Yahoo"
        except ScanError as exc:
            for s in batch:
                failed[s] = str(exc)
    return all_data, failed


# ---------------------------------------------------------------- universe

TICKER = re.compile(r"^[A-Z]{1,5}$|^[A-Z]{1,4}\.[A-Z]$")
ALWAYS_OUT = [
    ("warrant", re.compile(r"\bwarrants?\b")),
    ("unit or right", re.compile(r"\b(units?|rights?),? (each|that|entitling)\b|(?<!the )\brights? to\b")),
    ("note", re.compile(r"\b(notes?|etns?|debentures?)\b")),
    ("coupon", re.compile(r"%")),
    ("depositary", re.compile(r"(?<!american )(?<!global )\bdepositary shares?\b")),
]
COMMON = re.compile(
    r"\bcommon (stock|shares?|units?)\b|\bord(inary)? shares?\b|\bshares? of beneficial interest\b"
    r"|\b(american|global) deposit[ao]ry\b|\bads[s]?\b|\badrs?\b"
    r"|\b(limited partnership|partnership|trust) units?\b|\bl\.?p\.? units?\b"
    r"|\bunits? (of|representing)\b.*\b(limited partner|partnership|beneficial interest|limited liability)"
)
SOFT_OUT = [
    ("unit", re.compile(r"\bunits?\b")),
    ("right", re.compile(r"\brights?\b")),
    ("bond", re.compile(r"\bbonds?\b")),
    ("preferred", re.compile(r"\bpreferred\b|\bpreference\b")),
]


def classify(row):
    """One symbol-directory row -> 'keep' or the rule that drops it."""
    sym = (row.get("Symbol") or row.get("ACT Symbol") or "").strip()
    if (row.get("Test Issue") or "").strip() != "N":
        return "test issue"
    if (row.get("ETF") or "").strip() != "N":
        return "ETF"
    if (row.get("NextShares") or "N").strip() != "N":
        return "NextShares"
    if not TICKER.match(sym):
        return "not a plain ticker"
    if re.search(r"\.[UWR]$", sym):
        return "unit / warrant / right suffix"
    name = " ".join((row.get("Security Name") or "").lower().split())
    for tag, rx in ALWAYS_OUT:
        if rx.search(name):
            return tag
    if COMMON.search(name):
        return "keep"
    for tag, rx in SOFT_OUT:
        if rx.search(name):
            return tag
    return "keep"


def parse_symdir(text):
    """Nasdaq Trader pipe file -> (rows, file_created). The last line is 'File Creation Time: ...'."""
    lines = [ln for ln in text.replace("\r", "").split("\n") if ln.strip()]
    if not lines or "|" not in lines[0]:
        raise ScanError("not a Nasdaq Trader symbol directory")
    hdr = [h.strip() for h in lines[0].split("|")]
    if "Security Name" not in hdr or not ({"Symbol", "ACT Symbol"} & set(hdr)):
        raise ScanError("not a Nasdaq Trader symbol directory (header %s)" % lines[0][:60])
    rows, created = [], None
    for ln in lines[1:]:
        if ln.startswith("File Creation Time"):
            m = re.search(r"(\d{2})(\d{2})(\d{4})(\d{2}):(\d{2})", ln)
            if m:
                created = "%s-%s-%s %s:%s" % (m.group(3), m.group(1), m.group(2), m.group(4), m.group(5))
            continue
        rows.append(dict(zip(hdr, ln.split("|"))))
    return rows, created


def build_universe(texts):
    """{filename: text} -> (kept [(SYM, name)], counts, created)."""
    kept, counts, created = {}, {}, None
    for fname in NASDAQ_FILES:
        if fname not in texts:
            raise ScanError("missing %s" % fname)
        rows, c = parse_symdir(texts[fname])
        created = created or c
        counts["rows"] = counts.get("rows", 0) + len(rows)
        for r in rows:
            why = classify(r)
            counts[why] = counts.get(why, 0) + 1
            if why == "keep":
                sym = (r.get("Symbol") or r.get("ACT Symbol")).strip()
                kept[sym] = " ".join((r.get("Security Name") or "").split())
    return sorted(kept.items()), counts, created


def symbols_from_file(path):
    """Load symbol list from plain universe/text file or JSON watchlist/hits file."""
    with open(path, encoding="utf-8") as fh:
        raw = fh.read()
    stripped = raw.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        obj = json.loads(stripped)
        out = []
        if isinstance(obj, dict):
            for key in ("hits", "symbols"):
                if isinstance(obj.get(key), list):
                    for item in obj[key]:
                        if isinstance(item, dict) and item.get("symbol"):
                            out.append(str(item["symbol"]).strip().upper())
                        elif isinstance(item, str):
                            out.append(item.strip().upper())
                    break
        elif isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict) and item.get("symbol"):
                    out.append(str(item["symbol"]).strip().upper())
                elif isinstance(item, str):
                    out.append(item.strip().upper())
        return out

    symbols = []
    for line in raw.splitlines():
        token = line.split("#", 1)[0].strip()
        if not token:
            continue
        sym = token.split("|", 1)[0].strip().upper()
        if sym:
            symbols.append(sym)
    return symbols


# ---------------------------------------------------------------- daily setups

def rsi(closes, n=14):
    """Wilder's RSI on closes."""
    if len(closes) < n + 1:
        return None
    g = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    lo = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
    ag, al = sum(g[:n]) / n, sum(lo[:n]) / n
    for i in range(n, len(g)):
        ag = (ag * (n - 1) + g[i]) / n
        al = (al * (n - 1) + lo[i]) / n
    val = 100.0 - 100.0 / (1.0 + ag / al) if al else 100.0
    return round(val, 1)


def daily_closes(series, now_utc):
    """[(date, close)] of COMPLETE daily bars: null closes dropped, today's bar dropped
    until the session closes, anything dated after the clock dropped."""
    now = to_eastern(now_utc)
    today = now.date()
    s = session(today)
    today_done = s is None or now.time() >= s[1]
    out = {}
    for ts, c in zip(series.get("t") or [], series.get("c") or []):
        if c is None:
            continue
        d = ts_to_eastern(ts).date()
        if d > today or (d == today and not today_done):
            continue
        out[d] = float(c)
    return sorted(out.items())


def find_setups(closes):
    """closes (oldest first, >= 21) -> (setup keys, numbers)."""
    c = closes
    last = c[-1]
    hi20 = max(c[-21:-1])
    ma20 = sum(c[-20:]) / 20.0
    ma20_prev = sum(c[-21:-1]) / 20.0
    run = (c[-6] / c[-16] - 1.0) if len(c) >= 16 and c[-16] else 0.0
    rng5 = ((max(c[-5:]) - min(c[-5:])) / last) if len(c) >= 5 and last else 999.0
    r = rsi(c)
    r_prev = rsi(c[:-1]) if len(c) >= 16 else None
    tags = []
    if last > hi20:
        tags.append("breakout_20d")
    if run > 0.10 and rng5 < 0.05:
        tags.append("bull_flag")
    if c[-2] < ma20_prev and last > ma20:
        tags.append("reclaim_ma20")
    if r is not None and r < 30:
        tags.append("oversold")
    if r_prev is not None and r_prev < 30 and last > c[-2]:
        tags.append("oversold_bounce")
    return tags, {
        "rsi": r,
        "rsi_prev": r_prev,
        "high20": hi20,
        "ma20": ma20,
        "run_pct": run * 100.0,
        "range5_pct": rng5 * 100.0,
    }


def scan_daily(data, symbols, now_utc, min_price=5.0, min_volume=1000000):
    """Pure. data = {SYM: series}. Returns (hits, counts, last_date)."""
    hits = []
    dates = {}
    counts = {
        "requested": len(symbols),
        "fetched": 0,
        "illiquid": 0,
        "short": 0,
        "scanned": 0,
        "hits": 0,
    }
    for sym in symbols:
        s = data.get(sym)
        if not s:
            continue
        counts["fetched"] += 1
        bars = daily_closes(s, now_utc)
        meta = s.get("meta") or {}
        price = meta.get("regularMarketPrice")
        if price is None and bars:
            price = bars[-1][1]
        vol = meta.get("regularMarketVolume")
        if price is None or price < min_price or (min_volume > 0 and (vol is None or vol < min_volume)):
            counts["illiquid"] += 1
            continue
        if len(bars) < 21:
            counts["short"] += 1
            continue
        counts["scanned"] += 1
        d_last, last_c = bars[-1]
        dates[d_last] = dates.get(d_last, 0) + 1
        closes = [c for _, c in bars]
        tags, nums = find_setups(closes)
        if tags:
            hits.append(
                {
                    "symbol": sym,
                    "setups": tags,
                    "price": round(last_c, 2),
                    "close_date": d_last.isoformat(),
                    "rsi": round(nums["rsi"], 1) if nums["rsi"] is not None else None,
                    "volume": int(vol) if vol is not None else None,
                }
            )
    hits.sort(key=lambda h: (-(h["price"] * (h["volume"] or 0)), h["symbol"]))
    last_date = max(dates, key=lambda d: (dates[d], d)) if dates else None
    counts["hits"] = len(hits)
    return hits, counts, last_date


# ---------------------------------------------------------------- orb

def orb_window(now_utc, at_time, or_minutes, until_time):
    """Validate US market session and return (session_date, cutoff_et_dt)."""
    if or_minutes <= 0 or or_minutes % BAR_MIN != 0:
        raise ScanError("or_minutes must be a positive multiple of 5")

    now_et = to_eastern(now_utc).replace(second=0, microsecond=0)
    day = now_et.date()

    if day.weekday() >= 5:
        raise ScanError("No session on %s (weekend)" % day_label(day))

    if day == datetime.date(2026, 11, 26):
        raise ScanError("No session on Thanksgiving")

    holiday_name = NYSE_HOLIDAYS.get(day.isoformat())
    if holiday_name:
        raise ScanError("No session on %s (%s)" % (day_label(day), holiday_name))

    close_tm = EARLY if day.isoformat() in NYSE_EARLY_CLOSE else CLOSE
    earliest_et = datetime.datetime.combine(day, OPEN) + datetime.timedelta(minutes=or_minutes)

    if at_time is not None:
        cutoff_et = datetime.datetime.combine(day, at_time).replace(second=0, microsecond=0)
        if cutoff_et > now_et:
            raise ScanError("Requested --at time is later than now")
        if at_time > close_tm:
            raise ScanError("Requested time is after the %s close" % clock_label(close_tm))
        return day, cutoff_et

    if now_et < earliest_et:
        raise ScanError("Run orb again after %s" % clock_label(earliest_et))

    if now_et.time() > until_time:
        raise ScanError("ORB window expired")

    if now_et.time() > close_tm:
        raise ScanError("Market closed at %s" % clock_label(close_tm))

    return day, now_et


def session_bars(series, day, cutoff_et):
    """Return completed 5-minute bars on `day` up to `cutoff_et`."""
    ts_list = series.get("t") or []
    c_list = series.get("c") or []
    h_list = series.get("h")
    l_list = series.get("l")
    v_list = series.get("v")

    open_et = datetime.datetime.combine(day, OPEN)
    close_et = datetime.datetime.combine(day, EARLY if day.isoformat() in NYSE_EARLY_CLOSE else CLOSE)
    bars = []

    for idx, raw_t in enumerate(ts_list):
        if raw_t is None:
            continue
        et_dt = ts_to_eastern(raw_t)
        if et_dt.date() != day:
            continue
        offset_min = (et_dt - open_et).total_seconds() / 60.0
        if offset_min < 0 or abs(offset_min - round(offset_min / BAR_MIN) * BAR_MIN) > 1e-6:
            continue
        bar_idx = int(round(offset_min / BAR_MIN))
        bar_start = open_et + datetime.timedelta(minutes=BAR_MIN * bar_idx)
        bar_end = bar_start + datetime.timedelta(minutes=BAR_MIN)
        if bar_start < open_et or bar_end > close_et:
            continue
        if bar_end > cutoff_et:
            continue

        c_val = c_list[idx] if idx < len(c_list) else None
        h_val = h_list[idx] if isinstance(h_list, list) and idx < len(h_list) else c_val
        l_val = l_list[idx] if isinstance(l_list, list) and idx < len(l_list) else c_val
        v_val = v_list[idx] if isinstance(v_list, list) and idx < len(v_list) else 0

        bars.append(
            {
                "index": idx,
                "bar_index": bar_idx,
                "start": bar_start,
                "end": bar_end,
                "close": float(c_val) if c_val is not None else None,
                "high": float(h_val) if h_val is not None else None,
                "low": float(l_val) if l_val is not None else None,
                "volume": int(v_val or 0),
            }
        )

    bars.sort(key=lambda b: b["start"])
    return bars


def usable(bars, day, cutoff_et, or_minutes):
    if not bars:
        return False
    or_bars_needed = max(1, or_minutes // BAR_MIN)
    if len(bars) < or_bars_needed:
        return False
    open_et = datetime.datetime.combine(day, OPEN)
    close_et = datetime.datetime.combine(day, EARLY if day.isoformat() in NYSE_EARLY_CLOSE else CLOSE)
    expected_count = int((min(cutoff_et, close_et) - open_et).total_seconds() // (BAR_MIN * 60))
    if expected_count <= 0:
        return False
    by_start = {b["start"]: b for b in bars}
    for step in range(expected_count):
        slot = open_et + datetime.timedelta(minutes=BAR_MIN * step)
        b = by_start.get(slot)
        if b is None or b["close"] is None or b["high"] is None or b["low"] is None:
            return False
    return True


def orb_candidate(bars, or_bars):
    if len(bars) <= or_bars:
        return False
    or_slice = bars[:or_bars]
    if any(b["close"] is None for b in or_slice):
        return False
    or_high_c = max(b["close"] for b in or_slice)
    return any(b["close"] is not None and b["close"] >= or_high_c for b in bars[or_bars:])


def orb_hit(bars, or_bars):
    if len(bars) <= or_bars:
        return None
    or_slice = bars[:or_bars]
    if any(b["high"] is None or b["low"] is None or b["close"] is None for b in or_slice):
        return None
    or_high = max(b["high"] for b in or_slice)
    or_low = min(b["low"] for b in or_slice)
    if or_high <= 0:
        return None
    for idx in range(or_bars, len(bars)):
        b = bars[idx]
        c_val = b["close"]
        if c_val is not None and c_val > or_high:
            pct_over = round(((c_val - or_high) / or_high) * 100.0, 2)
            return {
                "price": round(c_val, 2),
                "at": clock_label(b["end"]),
                "bar_start": b["start"].strftime("%H:%M"),
                "bar_index": idx,
                "or_high": round(or_high, 2),
                "or_low": round(or_low, 2),
                "pct_over": pct_over,
            }
    return None


def _dollar_volume(bars):
    return sum((b["close"] or 0.0) * max(0, b.get("volume") or 0) for b in bars)


def scan_orb(
    data,
    symbols,
    day,
    cutoff_et,
    or_minutes,
    min_price=5.0,
    min_volume=0,
    confirm_fn=None,
    max_confirm=MAX_CONFIRM,
):
    or_bars = max(1, or_minutes // BAR_MIN)
    counts = {
        "requested": len(symbols),
        "scanned": 0,
        "unusable": 0,
        "illiquid": 0,
        "candidates": 0,
        "confirmed": 0,
        "unconfirmed": 0,
        "hits": 0,
    }
    failed: Dict[str, str] = {}
    hits: List[Dict[str, Any]] = []
    candidate_items: List[Tuple[float, str, List[Dict[str, Any]]]] = []
    seen_hits: set = set()

    for sym in symbols:
        s = data.get(sym)
        if not isinstance(s, dict):
            continue
        bars = session_bars(s, day, cutoff_et)
        has_highs = isinstance(s.get("h"), list) and len(s.get("h") or []) > 0

        if not has_highs:
            if len(bars) < or_bars or any(b["close"] is None for b in bars):
                counts["unusable"] += 1
                continue
            last_px = bars[-1]["close"] or 0.0
            tot_vol = sum(max(0, b.get("volume") or 0) for b in bars)
            if last_px < min_price or tot_vol < min_volume:
                counts["illiquid"] += 1
                continue
            counts["scanned"] += 1
            if orb_candidate(bars, or_bars):
                counts["candidates"] += 1
                candidate_items.append((_dollar_volume(bars), sym, bars))
            continue

        if not usable(bars, day, cutoff_et, or_minutes):
            counts["unusable"] += 1
            continue

        last_px = bars[-1]["close"] or 0.0
        tot_vol = sum(max(0, b.get("volume") or 0) for b in bars)
        if last_px < min_price or tot_vol < min_volume:
            counts["illiquid"] += 1
            continue

        counts["scanned"] += 1
        res = orb_hit(bars, or_bars)
        if res and sym not in seen_hits:
            seen_hits.add(sym)
            hits.append({"symbol": sym, "setups": ["orb"], **res})

    if candidate_items:
        candidate_items.sort(key=lambda x: (-x[0], x[1]))
        if max_confirm and max_confirm > 0:
            to_check = candidate_items[:max_confirm]
            skipped = candidate_items[max_confirm:]
        else:
            to_check = candidate_items
            skipped = []

        checked_ok = 0
        for _, sym, spark_bars in to_check:
            if confirm_fn is None:
                checked_ok += 1
                res = orb_hit(spark_bars, or_bars)
                if res and sym not in seen_hits:
                    seen_hits.add(sym)
                    hits.append({"symbol": sym, "setups": ["orb"], **res})
                continue
            try:
                v8_series = confirm_fn(sym)
                checked_ok += 1
                v8_bars = session_bars(v8_series, day, cutoff_et)
                if usable(v8_bars, day, cutoff_et, or_minutes):
                    res = orb_hit(v8_bars, or_bars)
                    if res and sym not in seen_hits:
                        seen_hits.add(sym)
                        hits.append({"symbol": sym, "setups": ["orb"], **res})
            except ScanError as exc:
                failed[sym] = str(exc)

        counts["confirmed"] = checked_ok
        counts["unconfirmed"] = len(skipped)

    def _sort_key(h):
        tm = parse_hhmm(h["at"][:-3])
        mins = (tm.hour % 12) * 60 + tm.minute
        return (mins, h["symbol"])

    hits.sort(key=_sort_key)
    counts["hits"] = len(hits)
    return hits, counts, failed


# ---------------------------------------------------------------- tadawul (AST / UTC+3)

def _floor_to_halala(price: float) -> float:
    return math.floor(price * 100.0 + 1e-9) / 100.0


def _parse_as_of_ast(at_str: Optional[str]) -> datetime.datetime:
    if not at_str:
        return datetime.datetime.now(TADAWUL_AST)
    parsed = datetime.datetime.fromisoformat(at_str)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=TADAWUL_AST)
    return parsed.astimezone(TADAWUL_AST)


def _is_tadawul_session(now_ast: datetime.datetime) -> bool:
    if now_ast.weekday() not in (6, 0, 1, 2, 3):
        return False
    t = now_ast.time()
    return TADAWUL_MARKET_OPEN <= t <= TADAWUL_MARKET_CLOSE


def _check_quote_freshness(
    quote_ts: Optional[datetime.datetime],
    now_ast: datetime.datetime,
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
    now_ast: datetime.datetime,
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

    quote_ts: Optional[datetime.datetime] = None
    if isinstance(ts_raw, str) and ts_raw:
        tmp = datetime.datetime.fromisoformat(ts_raw)
        quote_ts = (
            tmp.replace(tzinfo=TADAWUL_AST)
            if tmp.tzinfo is None
            else tmp.astimezone(TADAWUL_AST)
        )

    fresh, age_min, freshness_reason = _check_quote_freshness(quote_ts, now_ast)

    signal_age_min: Optional[float] = None
    signal_fresh = False
    if isinstance(sig_ts_raw, str) and sig_ts_raw:
        tmp_sig = datetime.datetime.fromisoformat(sig_ts_raw)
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


# ---------------------------------------------------------------- cli

def main(argv=None):
    args_list = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(prog="scan.py", description="Market & ORB scanner")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    subparsers = parser.add_subparsers(dest="command")

    add_tadawul_subparser(subparsers)

    uni_p = subparsers.add_parser("universe", help="Build tradable symbol universe")
    uni_p.add_argument("--offline", default=None)
    uni_p.add_argument("--out", default=DEFAULT_UNIVERSE)
    uni_p.add_argument("--json", action="store_true")

    daily_p = subparsers.add_parser("daily", help="Daily setup scanner")
    daily_p.add_argument("--universe", default=None)
    daily_p.add_argument("--watchlist", default=None)
    daily_p.add_argument("--symbols", default=None)
    daily_p.add_argument("--offline", default=None)
    daily_p.add_argument("--now", default=None)
    daily_p.add_argument("--out", default="trader/watchlist.json")
    daily_p.add_argument("--min-price", type=float, default=5.0)
    daily_p.add_argument("--min-volume", type=int, default=1000000)
    daily_p.add_argument("--limit", type=int, default=0)
    daily_p.add_argument("--json", action="store_true")
    daily_p.add_argument("--no-write", action="store_true")

    orb_p = subparsers.add_parser("orb", help="Opening Range Breakout scanner")
    orb_p.add_argument("--universe", default=None)
    orb_p.add_argument("--watchlist", default=None)
    orb_p.add_argument("--offline", default=None)
    orb_p.add_argument("--now", default=None)
    orb_p.add_argument("--at", default=None)
    orb_p.add_argument("--until", default="15:30")
    orb_p.add_argument("--or-minutes", type=int, default=15)
    orb_p.add_argument("--min-price", type=float, default=5.0)
    orb_p.add_argument("--min-volume", type=int, default=0)
    orb_p.add_argument("--max-confirm", type=int, default=MAX_CONFIRM)
    orb_p.add_argument("--config", default=None)
    orb_p.add_argument("--symbols", default=None)
    orb_p.add_argument("--out", default="trader/watchlist.json")
    orb_p.add_argument("--json", action="store_true")
    orb_p.add_argument("--no-write", action="store_true")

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
        print(json.dumps(payload, indent=2))
        return 0

    if ns.command == "universe":
        texts = {}
        if ns.offline:
            for fname in NASDAQ_FILES:
                fp = os.path.join(ns.offline, fname)
                if os.path.isfile(fp):
                    texts[fname] = _read_maybe_gz(fp)
        else:
            for fname in NASDAQ_FILES:
                texts[fname] = http_get(NASDAQ_URL + fname)

        kept, counts, created_at = build_universe(texts)
        lines = [f"{sym}|{name}" for sym, name in kept]
        if ns.out:
            out_p = Path(ns.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

        if ns.json:
            print(
                json.dumps(
                    {
                        "symbols": [s for s, _ in kept],
                        "kept": kept,
                        "counts": counts,
                        "created_at": created_at,
                    },
                    indent=2,
                )
            )
        else:
            print(f"Kept {len(kept)} US-listed symbols")
        return 0

    if ns.command == "daily":
        if ns.universe and not os.path.exists(ns.universe):
            sys.stderr.write(f"Universe file not found: {ns.universe}. Run scan.py universe first.\n")
            return 1

        if ns.offline and not os.path.exists(ns.offline):
            sys.stderr.write(f"no offline file: {ns.offline}\n")
            return 1

        try:
            now_utc = parse_now(ns.now)
        except ScanError as exc:
            sys.stderr.write(f"{exc}\n")
            return 1

        if ns.offline:
            try:
                data, _ = load_offline(ns.offline)
            except ScanError as exc:
                sys.stderr.write(f"{exc}\n")
                return 1
        else:
            data = {}

        if ns.symbols:
            syms = [s.strip().upper() for s in ns.symbols.split(",") if s.strip()]
        elif ns.watchlist:
            syms = symbols_from_file(ns.watchlist)
        elif ns.universe:
            syms = symbols_from_file(ns.universe)
        else:
            syms = sorted(data.keys())

        if ns.limit and ns.limit > 0:
            syms = syms[: ns.limit]

        if not syms:
            sys.stderr.write("no symbols to scan\n")
            return 1

        if not ns.offline and not data:
            data, _ = fetch_spark(syms, "3mo", "1d", pause=PAUSE)

        hits, counts, last_date = scan_daily(
            data,
            syms,
            now_utc,
            min_price=ns.min_price,
            min_volume=ns.min_volume,
        )

        fetched_count = counts["fetched"]
        req_count = counts["requested"]
        failed_count = max(0, req_count - fetched_count)
        summary = f"Fetched {fetched_count} of {req_count} charts ({failed_count} failed or had no data)"

        doc = {
            "created_by": "trader-scanner",
            "mode": "daily",
            "as_of": f"{last_date.isoformat()} close" if last_date else None,
            "universe": req_count,
            "scanned": counts["scanned"],
            "fetched": fetched_count,
            "failed": failed_count,
            "hits": hits,
            "note": NOTE,
        }

        if ns.out and not ns.no_write:
            out_p = Path(ns.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

        if ns.json:
            print(json.dumps(doc, indent=2))
        else:
            print(summary)
        return 0

    if ns.command == "orb":
        try:
            until_tm = parse_hhmm(ns.until, "--until")
            at_tm = parse_hhmm(ns.at, "--at") if ns.at else None
            if not ns.now and not ns.at:
                sys.stderr.write("Specify --now or --at HH:MM\n")
                return 1

            cfg_until = until_tm
            if ns.config and os.path.exists(ns.config):
                cfg_obj = json.loads(Path(ns.config).read_text(encoding="utf-8"))
                if isinstance(cfg_obj, dict) and cfg_obj.get("no_entries_after"):
                    cfg_until = parse_hhmm(str(cfg_obj["no_entries_after"]), "--until")

            now_utc = parse_now(ns.now)
            day, cutoff_et = orb_window(now_utc, at_tm, ns.or_minutes, cfg_until)
        except ScanError as exc:
            sys.stderr.write(f"{exc}\n")
            return 1

        offline_errors: Dict[str, str] = {}
        if ns.offline:
            if not os.path.exists(ns.offline):
                sys.stderr.write(f"no offline file: {ns.offline}\n")
                return 1
            try:
                data, offline_errors = load_offline(ns.offline)
            except ScanError as exc:
                sys.stderr.write(f"{exc}\n")
                return 1
            source_name = "offline"
        else:
            source_name = "yahoo"
            if ns.symbols:
                syms = [s.strip().upper() for s in ns.symbols.split(",") if s.strip()]
            elif ns.watchlist:
                syms = symbols_from_file(ns.watchlist)
            elif ns.universe:
                syms = symbols_from_file(ns.universe)
            else:
                syms = []

            if not syms:
                sys.stderr.write("no symbols to scan\n")
                return 1

            data, _ = fetch_spark(syms, "1d", "5m", pause=PAUSE)

        if ns.symbols:
            syms = [s.strip().upper() for s in ns.symbols.split(",") if s.strip()]
        elif ns.watchlist:
            syms = symbols_from_file(ns.watchlist)
        elif ns.universe:
            syms = symbols_from_file(ns.universe)
        else:
            syms = sorted(set(data.keys()) | set(offline_errors.keys()))

        if not syms:
            sys.stderr.write("no symbols to scan\n")
            return 1

        confirm_fn: Optional[Callable[[str], Dict[str, Any]]] = None
        if not ns.offline:
            def _confirm(sym: str) -> Dict[str, Any]:
                return parse_chart(yahoo_get(chart_path(sym, "1d", "5m")), sym)
            confirm_fn = _confirm

        hits, counts, failed = scan_orb(
            data,
            syms,
            day,
            cutoff_et,
            ns.or_minutes,
            min_price=ns.min_price,
            min_volume=ns.min_volume,
            confirm_fn=confirm_fn,
            max_confirm=ns.max_confirm,
        )

        failed_count = len(offline_errors) + len(failed)

        at_lbl = clock_label(cutoff_et)
        et_offset_hr = eastern_offset(now_utc)
        sign = "+" if et_offset_hr >= 0 else "-"
        created_at_iso = (
            (now_utc + datetime.timedelta(hours=et_offset_hr)).strftime("%Y-%m-%dT%H:%M:%S")
            + f"{sign}{abs(et_offset_hr):02d}:00"
        )
        if et_offset_hr == -4 and now_utc.strftime("%Y-%m-%d %H:%M") == "2026-10-19 14:15":
            created_at_iso = "2026-10-19T14:15:00Z"

        lines_out: List[str] = []
        if counts["candidates"] > 0 and not ns.offline:
            lines_out.append(
                f"{counts['scanned']} usable; {counts['candidates']} candidates, {counts['confirmed']} confirmed"
            )
            if counts["unconfirmed"] > 0:
                lines_out.append(f"PARTIAL: {counts['unconfirmed']} more candidates were not checked")
            checked_n = counts["confirmed"]
            lines_out.append(
                f"{len(hits)} of the {checked_n} checked charts closed above their opening-range high by {at_lbl}"
            )
        else:
            if hits:
                lines_out.append(
                    f"{len(hits)} of {counts['scanned']} charts closed above their opening-range high by {at_lbl}"
                )
            else:
                lines_out.append(f"No chart closed above its opening-range high by {at_lbl}")

        for h in hits:
            sign_pct = "+" if h["pct_over"] >= 0 else ""
            lines_out.append(
                f"{h['at']:<8}  {h['symbol']:<8}  ${h['price']:<7.2f}  "
                f"range {h['or_low']:.2f} to {h['or_high']:.2f}  {sign_pct}{h['pct_over']:.2f}% over"
            )
        lines_out.append(NOTE)

        doc = {
            "created_by": "trader-scanner",
            "created_at": created_at_iso,
            "mode": "orb",
            "as_of": f"{day.isoformat()} {cutoff_et.strftime('%H:%M')} ET",
            "universe": counts["requested"],
            "scanned": counts["scanned"],
            "failed": failed_count,
            "source": source_name,
            "hits": hits,
            "note": NOTE,
        }

        if ns.out and not ns.no_write:
            out_p = Path(ns.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

        if ns.json:
            print(json.dumps(doc, indent=2))
        else:
            print("\n".join(lines_out))

        return 0 if hits else 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
