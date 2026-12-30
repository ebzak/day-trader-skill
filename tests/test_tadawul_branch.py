import datetime
import gzip
import json
import os
import tempfile
import unittest

from _load import load

scan = load("trader-scanner", "scan")


class TadawulRuleAndSnapshotTests(unittest.TestCase):
    """Consolidated unit tests for Tadawul (AST / UTC+3) session rules and snapshot scanning."""

    def test_floor_to_halala(self):
        # 1 halala = 0.01 SAR; truncates downward to two decimal places.
        self.assertEqual(scan._floor_to_halala(27.459), 27.45)
        self.assertEqual(scan._floor_to_halala(100.004), 100.0)
        self.assertEqual(scan._floor_to_halala(41.2), 41.2)

    def test_parse_as_of_ast(self):
        # Naive timestamps are interpreted as AST (+03:00); UTC/offset timestamps convert to AST.
        naive_dt = scan._parse_as_of_ast("2026-12-30T10:15:00")
        self.assertEqual(naive_dt.utcoffset(), datetime.timedelta(hours=3))
        self.assertEqual(naive_dt.hour, 10)

        utc_dt = scan._parse_as_of_ast("2026-12-30T07:15:00+00:00")
        self.assertEqual(utc_dt.hour, 10)
        self.assertEqual(utc_dt.minute, 15)

    def test_is_tadawul_session_sun_thu_and_weekend(self):
        # Sunday (2026-12-27) and Thursday (2026-12-31) during 10:00-15:00 AST are open.
        sun_open = datetime.datetime(2026, 12, 27, 10, 0, tzinfo=scan.TADAWUL_AST)
        thu_open = datetime.datetime(2026, 12, 31, 14, 59, tzinfo=scan.TADAWUL_AST)
        self.assertTrue(scan._is_tadawul_session(sun_open))
        self.assertTrue(scan._is_tadawul_session(thu_open))

        # Before 10:00 AST or after 15:00 AST is closed.
        pre_open = datetime.datetime(2026, 12, 27, 9, 59, tzinfo=scan.TADAWUL_AST)
        post_close = datetime.datetime(2026, 12, 27, 15, 1, tzinfo=scan.TADAWUL_AST)
        self.assertFalse(scan._is_tadawul_session(pre_open))
        self.assertFalse(scan._is_tadawul_session(post_close))

        # Friday (2026-12-25) and Saturday (2026-12-26) are weekend non-trading days.
        fri = datetime.datetime(2026, 12, 25, 11, 0, tzinfo=scan.TADAWUL_AST)
        sat = datetime.datetime(2026, 12, 26, 11, 0, tzinfo=scan.TADAWUL_AST)
        self.assertFalse(scan._is_tadawul_session(fri))
        self.assertFalse(scan._is_tadawul_session(sat))

    def test_check_quote_freshness_45m_gate(self):
        now_ast = datetime.datetime(2026, 12, 30, 10, 45, tzinfo=scan.TADAWUL_AST)
        fresh_ts = datetime.datetime(2026, 12, 30, 10, 10, tzinfo=scan.TADAWUL_AST)  # 35.0m old
        stale_ts = datetime.datetime(2026, 12, 30, 9, 55, tzinfo=scan.TADAWUL_AST)   # 50.0m old
        future_ts = datetime.datetime(2026, 12, 30, 10, 50, tzinfo=scan.TADAWUL_AST)

        ok_fresh, age_fresh, reason_fresh = scan._check_quote_freshness(fresh_ts, now_ast)
        self.assertTrue(ok_fresh)
        self.assertEqual(age_fresh, 35.0)
        self.assertEqual(reason_fresh, "fresh")

        ok_stale, age_stale, reason_stale = scan._check_quote_freshness(stale_ts, now_ast)
        self.assertFalse(ok_stale)
        self.assertEqual(age_stale, 50.0)
        self.assertIn("stale quote", reason_stale)

        ok_none, age_none, reason_none = scan._check_quote_freshness(None, now_ast)
        self.assertFalse(ok_none)
        self.assertIsNone(age_none)
        self.assertEqual(reason_none, "missing quote timestamp")

        ok_future, _, reason_future = scan._check_quote_freshness(future_ts, now_ast)
        self.assertFalse(ok_future)
        self.assertIn("future", reason_future)

    def test_boundary_exact_45m_quote_age_and_exact_30m_signal_age(self):
        # Exact 45.0m quote age (10:00 -> 10:45) and exact 30.0m signal age (10:15 -> 10:45) are both allowed.
        now_ast = datetime.datetime(2026, 12, 30, 10, 45, tzinfo=scan.TADAWUL_AST)
        exact_quote_ts = datetime.datetime(2026, 12, 30, 10, 0, tzinfo=scan.TADAWUL_AST)

        ok_45m, age_45m, reason_45m = scan._check_quote_freshness(exact_quote_ts, now_ast)
        self.assertTrue(ok_45m)
        self.assertEqual(age_45m, 45.0)
        self.assertEqual(reason_45m, "fresh")

        item_exact_limits = scan._evaluate_tadawul_item(
            "2222.SR",
            {
                "price": 28.10,
                "orb_high": 28.00,
                "orb_low": 27.60,
                "timestamp_ast": "2026-12-30T10:00:00+03:00",  # exact 45.0m old
                "signal_at_ast": "2026-12-30T10:15:00+03:00",     # exact 30.0m old
            },
            now_ast,
        )
        self.assertTrue(item_exact_limits["quote_fresh"])
        self.assertEqual(item_exact_limits["quote_age_minutes"], 45.0)
        self.assertEqual(item_exact_limits["signal_age_minutes"], 30.0)
        self.assertEqual(item_exact_limits["action"], "LONG BREAKOUT (ABOVE 10:00-10:15 AST ORB HIGH)")

        # Just past 45.0m quote age (45.1m) triggers SKIP (STALE QUOTE).
        item_45_1m_quote = scan._evaluate_tadawul_item(
            "2222.SR",
            {
                "price": 28.10,
                "orb_high": 28.00,
                "timestamp_ast": "2026-12-30T09:59:54+03:00",  # 45.1m old
                "signal_at_ast": "2026-12-30T10:15:00+03:00",
            },
            now_ast,
        )
        self.assertFalse(item_45_1m_quote["quote_fresh"])
        self.assertEqual(item_45_1m_quote["quote_age_minutes"], 45.1)
        self.assertEqual(item_45_1m_quote["action"], "SKIP (STALE QUOTE)")

        # Fresh quote (10.0m old), but signal just past 30.0m (30.1m) triggers WAIT (SIGNAL OLDER THAN 30m).
        item_30_1m_signal = scan._evaluate_tadawul_item(
            "2222.SR",
            {
                "price": 28.10,
                "orb_high": 28.00,
                "timestamp_ast": "2026-12-30T10:35:00+03:00",  # 10.0m old
                "signal_at_ast": "2026-12-30T10:14:54+03:00",  # 30.1m old
            },
            now_ast,
        )
        self.assertTrue(item_30_1m_signal["quote_fresh"])
        self.assertEqual(item_30_1m_signal["signal_age_minutes"], 30.1)
        self.assertEqual(item_30_1m_signal["action"], "WAIT (SIGNAL OLDER THAN 30m)")

    def test_boundary_exact_1000_ast_open_vs_095959_ast(self):
        payload = {
            "price": 28.20,
            "orb_high": 28.00,
            "orb_low": 27.60,
            "timestamp_ast": "2026-12-30T09:59:00+03:00",
            "signal_at_ast": "2026-12-30T09:59:00+03:00",
        }

        # One second before market open at 09:59:59 AST, session is closed -> NO TRADE (MARKET CLOSED).
        at_095959 = datetime.datetime(2026, 12, 30, 9, 59, 59, tzinfo=scan.TADAWUL_AST)
        self.assertFalse(scan._is_tadawul_session(at_095959))
        item_before_open = scan._evaluate_tadawul_item("2222.SR", payload, at_095959)
        self.assertEqual(item_before_open["action"], "NO TRADE (MARKET CLOSED)")
        self.assertIn("outside Tadawul Sun-Thu 10:00-15:00 AST session", item_before_open["reason"])

        # At exact 10:00:00 AST, session opens (10:00 <= 10:00 <= 15:00) and evaluates item rules.
        at_exact_1000 = datetime.datetime(2026, 12, 30, 10, 0, 0, tzinfo=scan.TADAWUL_AST)
        self.assertTrue(scan._is_tadawul_session(at_exact_1000))
        item_at_open = scan._evaluate_tadawul_item("2222.SR", payload, at_exact_1000)
        self.assertEqual(item_at_open["action"], "LONG BREAKOUT (ABOVE 10:00-10:15 AST ORB HIGH)")

    def test_boundary_exact_1430_ast_cutoff_vs_143001_ast(self):
        entry_payload = {
            "price": 28.20,
            "orb_high": 28.00,
            "orb_low": 27.60,
            "timestamp_ast": "2026-12-30T14:25:00+03:00",
            "signal_at_ast": "2026-12-30T14:15:00+03:00",
        }

        # At exact 14:30:00 AST, now_ast.time() > TADAWUL_ENTRY_CUTOFF is False -> entry allowed.
        at_exact_1430 = datetime.datetime(2026, 12, 30, 14, 30, 0, tzinfo=scan.TADAWUL_AST)
        item_at_cutoff = scan._evaluate_tadawul_item("2222.SR", entry_payload, at_exact_1430)
        self.assertEqual(item_at_cutoff["action"], "LONG BREAKOUT (ABOVE 10:00-10:15 AST ORB HIGH)")

        # One second later at 14:30:01 AST, now_ast.time() > TADAWUL_ENTRY_CUTOFF is True -> blocked.
        at_143001 = datetime.datetime(2026, 12, 30, 14, 30, 1, tzinfo=scan.TADAWUL_AST)
        item_past_cutoff = scan._evaluate_tadawul_item("2222.SR", entry_payload, at_143001)
        self.assertEqual(item_past_cutoff["action"], "NO NEW ENTRY (PAST 14:30 AST CUTOFF)")
        self.assertIn("14:30 AST cutoff", item_past_cutoff["reason"])
        self.assertIn("14:55 AST", item_past_cutoff["reason"])

    def test_boundary_exact_1500_ast_close_vs_150001_ast(self):
        payload = {
            "price": 28.20,
            "orb_high": 28.00,
            "orb_low": 27.60,
            "timestamp_ast": "2026-12-30T14:55:00+03:00",
            "signal_at_ast": "2026-12-30T14:45:00+03:00",
        }

        # At exact 15:00:00 AST, session is still open (10:00 <= 15:00 <= 15:00), though past 14:30 entry cutoff.
        at_exact_1500 = datetime.datetime(2026, 12, 30, 15, 0, 0, tzinfo=scan.TADAWUL_AST)
        self.assertTrue(scan._is_tadawul_session(at_exact_1500))
        item_at_close = scan._evaluate_tadawul_item("2222.SR", payload, at_exact_1500)
        self.assertEqual(item_at_close["action"], "NO NEW ENTRY (PAST 14:30 AST CUTOFF)")

        # One second later at 15:00:01 AST, session is closed -> NO TRADE (MARKET CLOSED).
        at_150001 = datetime.datetime(2026, 12, 30, 15, 0, 1, tzinfo=scan.TADAWUL_AST)
        self.assertFalse(scan._is_tadawul_session(at_150001))
        item_after_close = scan._evaluate_tadawul_item("2222.SR", payload, at_150001)
        self.assertEqual(item_after_close["action"], "NO TRADE (MARKET CLOSED)")
        self.assertIn("outside Tadawul Sun-Thu 10:00-15:00 AST session", item_after_close["reason"])

    def test_evaluate_tadawul_item_breakout_stale_and_cutoff(self):
        now_ast = datetime.datetime(2026, 12, 30, 10, 20, tzinfo=scan.TADAWUL_AST)

        # Fresh breakout above ORB high with fresh signal (5m old <= 30m limit)
        breakout_item = scan._evaluate_tadawul_item(
            "2222.SR",
            {
                "price": 27.658,
                "orb_high": 27.50,
                "orb_low": 27.10,
                "timestamp_ast": "2026-12-30T10:15:00+03:00",
                "signal_at_ast": "2026-12-30T10:15:00+03:00",
            },
            now_ast,
        )
        self.assertEqual(breakout_item["price"], 27.65)
        self.assertTrue(breakout_item["quote_fresh"])
        self.assertEqual(breakout_item["action"], "LONG BREAKOUT (ABOVE 10:00-10:15 AST ORB HIGH)")
        self.assertEqual(breakout_item["flat_by_ast"], "14:55 AST")

        # Stale quote (> 45m old) skips even if price is above ORB high
        stale_item = scan._evaluate_tadawul_item(
            "1120.SR",
            {
                "price": 45.00,
                "orb_high": 44.00,
                "timestamp_ast": "2026-12-30T09:30:00+03:00",
            },
            now_ast,
        )
        self.assertFalse(stale_item["quote_fresh"])
        self.assertEqual(stale_item["action"], "SKIP (STALE QUOTE)")

        # After 14:30 AST entry cutoff blocks new entries
        late_ast = datetime.datetime(2026, 12, 30, 14, 35, tzinfo=scan.TADAWUL_AST)
        late_item = scan._evaluate_tadawul_item(
            "2010.SR",
            {
                "price": 80.50,
                "orb_high": 79.00,
                "timestamp_ast": "2026-12-30T14:34:00+03:00",
                "signal_at_ast": "2026-12-30T14:30:00+03:00",
            },
            late_ast,
        )
        self.assertEqual(late_item["action"], "NO NEW ENTRY (PAST 14:30 AST CUTOFF)")

    def test_evaluate_tadawul_item_wait_signal_older_than_30m(self):
        # Quote is fresh (10m old <= 45m limit), price > orb_high, but signal_at_ast is 35m old (> 30m limit).
        now_ast = datetime.datetime(2026, 12, 30, 10, 50, tzinfo=scan.TADAWUL_AST)
        item = scan._evaluate_tadawul_item(
            "2222.SR",
            {
                "price": 28.257,
                "orb_high": 28.00,
                "orb_low": 27.60,
                "timestamp_ast": "2026-12-30T10:40:00+03:00",
                "signal_at_ast": "2026-12-30T10:15:00+03:00",
            },
            now_ast,
        )
        self.assertTrue(item["quote_fresh"])
        self.assertEqual(item["quote_age_minutes"], 10.0)
        self.assertEqual(item["signal_age_minutes"], 35.0)
        self.assertEqual(item["action"], "WAIT (SIGNAL OLDER THAN 30m)")
        self.assertIn("35.0m", item["reason"])
        self.assertIn("30m window", item["reason"])

    def test_evaluate_tadawul_item_below_orb_low(self):
        # Fresh quote inside session and before 14:30 cutoff, with price below orb_low.
        now_ast = datetime.datetime(2026, 12, 30, 10, 25, tzinfo=scan.TADAWUL_AST)
        item = scan._evaluate_tadawul_item(
            "1180.SR",
            {
                "price": 18.889,
                "orb_high": 19.50,
                "orb_low": 19.00,
                "timestamp_ast": "2026-12-30T10:20:00+03:00",
                "signal_at_ast": "2026-12-30T10:20:00+03:00",
            },
            now_ast,
        )
        self.assertEqual(item["price"], 18.88)
        self.assertTrue(item["quote_fresh"])
        self.assertEqual(item["action"], "BELOW ORB LOW")
        self.assertIn("below 10:00-10:15 AST ORB low", item["reason"])
        self.assertIn("14:55 AST", item["reason"])

    def test_evaluate_tadawul_item_missing_or_non_numeric_fields(self):
        now_ast = datetime.datetime(2026, 12, 30, 10, 20, tzinfo=scan.TADAWUL_AST)

        # Missing price and missing timestamps -> quote is not fresh -> SKIP (STALE QUOTE) with price=None.
        empty_item = scan._evaluate_tadawul_item("2222.SR", {}, now_ast)
        self.assertIsNone(empty_item["price"])
        self.assertFalse(empty_item["quote_fresh"])
        self.assertEqual(empty_item["action"], "SKIP (STALE QUOTE)")

        # Fresh quote inside session, but non-numeric strings for price/orb_high/orb_low.
        non_numeric_item = scan._evaluate_tadawul_item(
            "1120.SR",
            {
                "price": "28.50",
                "orb_high": "28.00",
                "orb_low": "27.50",
                "timestamp_ast": "2026-12-30T10:15:00+03:00",
                "signal_at_ast": "2026-12-30T10:15:00+03:00",
            },
            now_ast,
        )
        self.assertIsNone(non_numeric_item["price"])
        self.assertTrue(non_numeric_item["quote_fresh"])
        self.assertEqual(non_numeric_item["action"], "INSIDE ORB (10:00-10:15 AST)")

    def test_scan_tadawul_with_snapshot_json_and_gz(self):
        snapshot_payload = {
            "quotes": {
                "2222.SR": {
                    "price": 28.129,
                    "orb_high": 28.00,
                    "orb_low": 27.70,
                    "timestamp_ast": "2026-12-30T10:12:00+03:00",
                    "signal_at_ast": "2026-12-30T10:12:00+03:00",
                },
                "1180.SR": {
                    "price": 19.44,
                    "orb_high": 19.60,
                    "orb_low": 19.20,
                    "timestamp_ast": "2026-12-30T10:14:00+03:00",
                },
            }
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            json_path = os.path.join(tmpdir, "snap.json")
            with open(json_path, "w", encoding="utf-8") as fh:
                json.dump(snapshot_payload, fh)

            res = scan.scan_tadawul(
                watchlist=["2222.SR", "1180.SR", "4030.SR"],
                snapshot_path=json_path,
                at_str="2026-12-30T10:15:00+03:00",
            )
            self.assertEqual(res["market"], "Tadawul")
            self.assertTrue(res["session_open"])
            self.assertEqual(res["orb_window_ast"], "10:00-10:15")
            self.assertEqual(res["entry_cutoff_ast"], "14:30")
            self.assertEqual(res["flat_by_ast"], "14:55")
            self.assertEqual(len(res["results"]), 3)

            by_sym = {row["symbol"]: row for row in res["results"]}
            self.assertEqual(by_sym["2222.SR"]["price"], 28.12)
            self.assertEqual(by_sym["2222.SR"]["action"], "LONG BREAKOUT (ABOVE 10:00-10:15 AST ORB HIGH)")
            self.assertEqual(by_sym["1180.SR"]["action"], "INSIDE ORB (10:00-10:15 AST)")
            self.assertEqual(by_sym["4030.SR"]["action"], "SKIP (STALE QUOTE)")

            gz_path = os.path.join(tmpdir, "snap.json.gz")
            with gzip.open(gz_path, "wt", encoding="utf-8") as fh:
                json.dump(snapshot_payload, fh)
            res_gz = scan.scan_tadawul(
                watchlist=["2222.SR"],
                snapshot_path=gz_path,
                at_str="2026-12-30T10:15:00+03:00",
            )
            self.assertEqual(res_gz["results"][0]["symbol"], "2222.SR")

    def test_scan_tadawul_default_watchlist_and_cli(self):
        default_res = scan.scan_tadawul(at_str="2026-12-25T11:00:00+03:00")
        self.assertFalse(default_res["session_open"])
        self.assertEqual(len(default_res["results"]), len(scan.DEFAULT_TADAWUL_WATCHLIST))
        self.assertTrue(all(r["action"] == "NO TRADE (MARKET CLOSED)" for r in default_res["results"]))

        code = scan.main(["tadawul", "--at", "2026-12-30T10:15:00+03:00", "--watchlist", "2222.SR"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
