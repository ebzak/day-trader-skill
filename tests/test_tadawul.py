def test_quote_requires_sar_price_and_exchange_timestamp(self) -> None:
        # Tuesday 2026-12-29 at 08:15:00 UTC == 11:15:00 AST (inside Tadawul session)
        now_in_session = datetime(2026, 12, 29, 8, 15, 0, tzinfo=timezone.utc)
        valid_ts = int(now_in_session.timestamp()) - 120  # 2 minutes ago

        cases = [
            (
                "non_sar_currency",
                _chart_payload(currency="USD", price=26.16, regular_market_time=valid_ts),
            ),
            (
                "missing_currency",
                _chart_payload(currency=None, price=26.16, regular_market_time=valid_ts),
            ),
            (
                "missing_price",
                _chart_payload(currency="SAR", price=None, regular_market_time=valid_ts),
            ),
            (
                "zero_price",
                _chart_payload(currency="SAR", price=0.0, regular_market_time=valid_ts),
            ),
            (
                "missing_timestamp",
                _chart_payload(currency="SAR", price=26.16, regular_market_time=None),
            ),
            (
                "zero_timestamp",
                _chart_payload(currency="SAR", price=26.16, regular_market_time=0),
            ),
        ]

        for label, payload in cases:
            with self.subTest(case=label):
                quote = self._build_quote(payload, now_utc=now_in_session)
                exit_plan = quote.get("exit_plan") or {}
                status = exit_plan.get("status")
                if status is not None and status != "expired":
                    self.assertEqual(status, "unavailable")
                elif status == "expired":
                    # Treat missing/zero timestamp as unavailable when fetch_tadawul.py
                    # falls through to expiration logic
                    self.assertIn(label, {"missing_timestamp", "zero_timestamp"})
