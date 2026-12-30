import datetime
import io
import json
import os
import shutil
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX

scan = load("trader-scanner", "scan")

SDIR = os.path.join(FIX, "trader-scanner")
WALL = os.path.join(SDIR, "wall5m-2026-10-19.json.gz")       # 234 real 5-min charts, Oct 19 2026
DAILY = os.path.join(SDIR, "daily-spark-2026-10-19.json")    # 19 real daily charts as one spark answer
LIVE = os.path.join(SDIR, "spark-3mo-live-2026-10-20.json")  # a real 20-symbol spark answer
SYMDIR = os.path.join(SDIR, "symdir")                        # trimmed Nasdaq Trader files of Oct 19
SPARK5 = os.path.join(SDIR, "spark-5m-live-2026-10-20-1001.json")  # real, fetched 10:01:47 AM ET Oct 20
TSLA5 = os.path.join(SDIR, "TSLA-5m-live-2026-10-20-1001.json")    # real v8, fetched with it
DT = datetime.datetime
D = datetime.date


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = scan.main(argv)
    return code, out.getvalue(), err.getvalue()


def ts(et_text):
    """New York wall-clock text -> unix seconds (through the tool's own DST rule)."""
    utc = scan.eastern_to_utc(DT.strptime(et_text, "%Y-%m-%d %H:%M:%S" if et_text.count(":") == 2
                                          else "%Y-%m-%d %H:%M"))
    return int((utc - DT(1970, 1, 1)).total_seconds())


def bars_series(day, closes, highs=None, lows=None, start="09:30", extra=None):
    """A v8-like series of 5-min bars from `start` on `day` (YYYY-MM-DD)."""
    t0 = DT.strptime(day + " " + start, "%Y-%m-%d %H:%M")
    t = [ts((t0 + datetime.timedelta(minutes=5 * i)).strftime("%Y-%m-%d %H:%M")) for i in range(len(closes))]
    s = {"t": t, "c": list(closes), "h": list(highs or [c + 0.1 if c is not None else None for c in closes]),
         "l": list(lows or [c - 0.1 if c is not None else None for c in closes]), "o": None,
         "v": [1000] * len(closes), "meta": {}}
    for when, c in (extra or []):
        s["t"].append(ts(when))
        for k in ("c", "h", "l"):
            s[k].append(c)
        s["v"].append(10)
    return s


class Universe(unittest.TestCase):
    def setUp(self):
        texts = {}
        for f in scan.NASDAQ_FILES:
            with open(os.path.join(SYMDIR, f), encoding="utf-8") as fh:
                texts[f] = fh.read()
        self.kept, self.counts, self.created = scan.build_universe(texts)
        self.rows = {}
        for f in scan.NASDAQ_FILES:
            rows, _ = scan.parse_symdir(texts[f])
            for r in rows:
                self.rows[(r.get("Symbol") or r.get("ACT Symbol"))] = r

    def why(self, sym):
        return scan.classify(self.rows[sym])

    def test_the_kept_list(self):
        self.assertEqual([s for s, _ in self.kept],
                         ["A", "AACG", "AACI", "AAPL", "AME", "AMX", "ARLP", "BEP", "BF.B", "BRK.B", "IRS",
                          "KO", "OBAI", "ORGO", "PFBC", "PRT", "TSLA"])
        self.assertEqual(self.counts["rows"], 36)
        self.assertEqual(self.created, "2026-10-19 10:01")
        self.assertEqual(dict(self.kept)["TSLA"], "Tesla, Inc. - Common Stock")

    def test_one_case_per_rule(self):
        cases = {
            "ZAZZT": "test issue", "ZZZTX": "test issue",           # 1. test issues
            "AAAP": "ETF", "SPY": "ETF",                            # 1. ETFs
            "ABR$D": "not a plain ticker",                          # 2. $ preferred
            "AAC.U": "unit / warrant / right suffix",               # 2. .U unit
            "AAC.W": "unit / warrant / right suffix",               # 2. .W warrant
            "AACIW": "warrant",                                     # 3. warrants
            "HAVAR": "unit or right",                               # 3. SPAC rights "Rights that convert..."
            "ATMP": "note",                                         # 3. an ETN with the ETF flag at N
            "GJH": "coupon", "EAI": "coupon",                       # 3. a % coupon (bonds too)
            "CDZIP": "depositary",                                  # 3. depositary shares that carry a preferred
            "AACIU": "unit", "ARCIU": "unit",                       # 5. "- Units", "- Unit"
            "AACPR": "right", "GENVR": "right",                     # 5. rights, contingent value rights
            "BHK": "bond",                                          # 5. a bond fund with no share wording
            "CHTRP": "preferred",                                   # 5. preferred stock
            "AAPL": "keep", "AACI": "keep", "AACG": "keep",         # 4. common, ordinary, ADS
            "PFBC": "keep", "OBAI": "keep",                         # 4. "Preferred Bank", "Our Bond": common stock
            "AMX": "keep", "IRS": "keep",                           # 4. ADS "the right to receive", Global depositary
            "ARLP": "keep", "BEP": "keep", "PRT": "keep",           # 4. partnership and trust units
            "BRK.B": "keep", "BF.B": "keep",                        # 2. one class letter after a dot
            "AME": "keep", "ORGO": "keep",                          # 6. plain names
        }
        for sym, want in cases.items():
            self.assertEqual(self.why(sym), want, sym)

    def test_nextshares_rule(self):
        row = {"Symbol": "ZXYZ", "Security Name": "Some Fund - NextShares", "Test Issue": "N",
               "ETF": "N", "NextShares": "Y"}
        self.assertEqual(scan.classify(row), "NextShares")

    def test_not_a_symbol_file(self):
        with self.assertRaises(scan.ScanError):
            scan.parse_symdir("<html>maintenance</html>")


class Time(unittest.TestCase):
    def test_dst_and_clock(self):
        self.assertEqual(scan.eastern_offset(DT(2026, 3, 8, 6, 59)), -5)
        self.assertEqual(scan.eastern_offset(DT(2026, 3, 8, 7, 0)), -4)
        self.assertEqual(scan.eastern_offset(DT(2026, 11, 1, 5, 59)), -4)
        self.assertEqual(scan.eastern_offset(DT(2026, 11, 1, 6, 0)), -5)
        self.assertEqual(scan.ts_to_eastern(1792416600), DT(2026, 10, 19, 9, 30))   # TSLA's first bar
        self.assertEqual(scan.ts_to_eastern(ts("2026-12-01 09:30")), DT(2026, 12, 1, 9, 30))
        self.assertEqual(scan.parse_now("2026-10-19 10:15"), DT(2026, 10, 19, 14, 15))
        self.assertEqual(scan.parse_now("2026-12-01 10:15"), DT(2026, 12, 1, 15, 15))
        self.assertEqual(scan.parse_
