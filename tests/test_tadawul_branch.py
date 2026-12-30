import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Adjust import path if your test runner runs from repo root vs trader-scanner/
try:
    from trader_scanner import scan as scan_mod
except ModuleNotFoundError:
    import importlib.util

    _SCAN_PATH = Path(__file__).resolve().parents[1] / "trader-scanner" / "scan.py"
    _spec = importlib.util.spec_from_file_location("trader_scanner_scan", _SCAN_PATH)
    scan_mod = importlib.util.module_from_spec(_spec)
    assert _spec and _spec.loader
    _spec.loader.exec_module(scan_mod)

scan_tadawul = scan_mod.scan_tadawul
_evaluate_tadawul_item = scan_mod._evaluate_tadawul_item
AST = scan_mod.TADAWUL_AST


class TadawulRuleTests(unittest.TestCase):
    def test_sr_tickers_and_default_watchlist(self):
        # Wednesday 2026-12-30 at 10:30 AST (within Sun-Thu 10:00-15:00 session)
        now_ast = datetime.datetime(2026, 12, 30, 10, 30, tzinfo=AST)
        payload = scan_tadawul(at_str=now_ast.isoformat())

        self.assertEqual(payload["market"], "Tadawul")
        self.assertTrue(payload["session_open"])
        self.assertGreater(len(payload["results"]), 0)
        for item in payload["results"]:
            self.assertTrue(item["symbol"].endswith(".SR"), f"Unexpected symbol: {item['symbol']}")
            self.assertIn(
                item["action"],
                {"SKIP (STALE QUOTE)", "NO TRADE (MARKET CLOSED)"},
            )

    def test_sun_thu_session_hours_and_weekend_closed(self):
        # Friday 2027-01-01 is outside Sun-Thu Tadawul session
        fri_ast = datetime.datetime(2027, 1, 1, 11, 0, tzinfo=AST)
        res_fri = _evaluate_tadawul_item(
            "2222.SR",
            {
                "price": 28.55,
                "orb_high": 28.40,
                "orb_low": 28.10,
                "timestamp_ast": "2027-01-01T10:55:00+03:00",
            },
            fri_ast,
        )
        self.assertEqual(res_fri["action"], "NO TRADE (MARKET CLOSED)")

        # Sunday 2027-01-03 at 10:30 AST is inside Sun-Thu 10:00-15:00 AST session
        sun_ast = datetime.datetime(2027, 1, 3, 10, 30, tzinfo=AST)
        res_sun = _evaluate_tadawul_item(
            "2222.SR",
            {
                "price": 28.55,
                "orb_high": 28.40,
                "orb_low": 28.10,
                "timestamp_ast": "2027-01-03T10:25:00+03:00",
                "signal_at_ast": "2027-01-03T10:20:00+03:00",
            },
            sun_ast,
        )
        self.assertEqual(res_sun["action"], "LONG BREAKOUT (ABOVE 10:00-10:15 AST ORB HIGH)")

        # Outside 10:00-15:00 AST (e.g., 09:59 AST and 15:01 AST)
        for t_hour, t_min in ((9, 59), (15, 1)):
            edge_ast = datetime.datetime(2026, 12, 30, t_hour, t_min, tzinfo=AST)
            res_edge = _evaluate_tadawul_item("1120.SR", {"price": 50.0}, edge_ast)
            self.assertEqual(res_edge["action"], "NO TRADE (MARKET CLOSED)")

    def test_45_minute_quote_freshness_gate(self):
        now_ast = datetime.datetime(2026, 12, 30, 11, 0, tzinfo=AST)

        # Fresh quote (44 minutes old)
        fresh = _evaluate_tadawul_item(
            "2010.SR",
            {
                "price": 75.20,
                "orb_high": 74.80,
                "orb_low": 74.00,
                "timestamp_ast": "2026-12-30T10:16:00+03:00",
                "signal_at_ast": "2026-12-30T10:45:00+03:00",
            },
            now_ast,
        )
        self.assertTrue(fresh["quote_fresh"])
        self.assertEqual(fresh["action"], "LONG BREAKOUT (ABOVE 10:00-10:15 AST ORB HIGH)")

        # Stale quote (46 minutes old -> > 45m limit)
        stale = _evaluate_tadawul_item(
            "2010.SR",
            {
                "price": 75.20,
                "orb_high": 74.80,
                "orb_low": 74.00,
                "timestamp_ast": "2026-12-30T10:14:00+03:00",
                "signal_at_ast": "2026-12-30T10:45:00+03:00",
            },
            now_ast,
        )
        self.assertFalse(stale["quote_fresh"])
        self.assertEqual(stale["action"], "SKIP (STALE QUOTE)")

    def test_1430_ast_entry_cutoff(self):
        # 14:31 AST is past the 14:30 AST new-entry cutoff
        late_ast = datetime.datetime(2026, 12, 30, 14, 31, tzinfo=AST)
        res = _evaluate_tadawul_item(
            "1180.SR",
            {
                "price": 42.10,
                "orb_high": 41.50,
                "orb_low": 41.00,
                "timestamp_ast": "2026-12-30T14:30:30+03:00",
                "signal_at_ast": "2026-12-30T14:25:00+03:00",
            },
            late_ast,
        )
        self.assertEqual(res["action"], "NO NEW ENTRY (PAST 14:30 AST CUTOFF)")
        self.assertEqual(res["flat_by_ast"], "14:55 AST")

    def test_halala_floor_rounding(self):
        now_ast = datetime.datetime(2026, 12, 30, 10, 30, tzinfo=AST)
        # 12.349 SAR must floor to 12.34 SAR (never round up to 12.35)
        res = _evaluate_tadawul_item(
            "4020.SR",
            {
                "price": 12.349,
                "orb_high": 12.20,
                "orb_low": 12.00,
                "timestamp_ast": "2026-12-30T10:29:00+03:00",
                "signal_at_ast": "2026-12-30T10:25:00+03:00",
            },
            now_ast,
        )
        self.assertEqual(res["price"], 12.34)

    def test_scan_tadawul_with_snapshot_file(self):
        snapshot = {
            "quotes": {
                "2222.SR": {
                    "price": 27.889,
                    "orb_high": 27.70,
                    "orb_low": 27.50,
                    "timestamp_ast": "2026-12-30T10:28:00+03:00",
                    "signal_at_ast": "2026-12-30T10:20:00+03:00",
                },
                "1120.SR": {
                    "price": 61.50,
                    "orb_high": 62.00,
                    "orb_low": 61.00,
                    "timestamp_ast": "2026-12-30T10:29:00+03:00",
                },
            }
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_file = Path(tmpdir) / "tadawul_snap.json"
            snap_file.write_text(json.dumps(snapshot), encoding="utf-8")

            with mock.patch.object(scan_mod, "_is_tadawul_session", return_value=True):
                out = scan_tadawul(
                    watchlist=["2222.SR", "1120.SR"],
                    snapshot_path=str(snap_file),
                    at_str="2026-12-30T10:30:00+03:00",
                )

        by_sym = {r["symbol"]: r for r in out["results"]}
        self.assertEqual(by_sym["2222.SR"]["price"], 27.88)
        self.assertEqual(by_sym["2222.SR"]["action"], "LONG BREAKOUT (ABOVE 10:00-10:15 AST ORB HIGH)")
        self.assertEqual(by_sym["1120.SR"]["action"], "INSIDE ORB (10:00-10:15 AST)")


if __name__ == "__main__":
    unittest.main()
