"""Unit tests for Ember Trend live US equities trading bot."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from bot.live_trader import (
    ASSET_CLASS,
    MAX_GROSS_EXPOSURE,
    MAX_SYMBOL_FRAC,
    EmberTrendBot,
    Position,
    QuoteSeries,
    RuntimeState,
    compute_rsi,
    compute_target_weights,
    fmt_decimal,
    is_regular_market_hours,
    score_symbol,
)


def make_series(symbol: str, prices: list[float]) -> QuoteSeries:
    return QuoteSeries(
        symbol=symbol,
        last_price=prices[-1],
        closes=prices,
        highs=[p * 1.001 for p in prices],
        lows=[p * 0.999 for p in prices],
        volumes=[100_000.0] * len(prices),
        timestamps=list(range(1_700_000_000, 1_700_000_000 + 300 * len(prices), 300)),
        regular_market_price=prices[-1],
    )


class FakeFetcher:
    def __init__(self, data: dict[str, QuoteSeries]):
        self.data = data

    def fetch_universe(self, symbols: list[str]) -> dict[str, QuoteSeries]:
        return {s: self.data[s] for s in symbols if s in self.data}


class FakeClient:
    def __init__(self, equity: float = 100_000.0, positions: list[Position] | None = None):
        self.equity = equity
        self.positions = positions or []
        self.orders: list[dict] = []

    def get_account(self) -> dict:
        return {
            "equity": str(self.equity),
            "domains": [{"domain": "equities_options", "domain_equity": str(self.equity)}],
        }

    def get_positions(self) -> list[Position]:
        return list(self.positions)

    def place_order(self, order_request: dict) -> dict:
        self.orders.append(order_request)
        return {
            "order": {"id": f"ord_test_{len(self.orders)}", "status": "filled"},
            "receipt": {"order_id": f"ord_test_{len(self.orders)}"},
        }


class TestLiveTrader(unittest.TestCase):
    def test_fmt_decimal_plain_strings(self) -> None:
        self.assertEqual(fmt_decimal(1234.50, 2), "1234.5")
        self.assertEqual(fmt_decimal(0.000123, 6), "0.000123")
        with self.assertRaises(ValueError):
            fmt_decimal(0.0, 2)
        with self.assertRaises(ValueError):
            fmt_decimal(-5.0, 2)

    def test_market_hours_et(self) -> None:
        # 2026-12-29 14:30 UTC == 09:30 EST (market open)
        self.assertTrue(
            is_regular_market_hours(datetime(2026, 12, 29, 14, 30, tzinfo=timezone.utc).astimezone(
                __import__("zoneinfo").ZoneInfo("America/New_York")
            ))
        )
        # 2026-12-29 14:29 UTC == 09:29 EST (pre-market)
        self.assertFalse(
            is_regular_market_hours(datetime(2026, 12, 29, 14, 29, tzinfo=timezone.utc).astimezone(
                __import__("zoneinfo").ZoneInfo("America/New_York")
            ))
        )
        # Saturday
        self.assertFalse(
            is_regular_market_hours(datetime(2026, 12, 26, 16, 0, tzinfo=timezone.utc).astimezone(
                __import__("zoneinfo").ZoneInfo("America/New_York")
            ))
        )

    def test_scoring_and_weight_caps(self) -> None:
        # Realistic oscillatory uptrend (positive trend, healthy RSI ~62, not overbought)
        base = [100.0]
        for i in range(44):
            step = 1.0016 if i % 2 == 0 else 0.9990
            base.append(base[-1] * step)
        s_good = score_symbol(make_series("SPY", base))
        self.assertTrue(s_good.eligible, f"Expected eligible, got {s_good}")
        self.assertLessEqual(s_good.rsi, 74.0)

        # Overbought vertical melt-up should be filtered out by mean-reversion guard
        meltup = [100.0 * (1.002 ** i) for i in range(45)]
        s_ob = score_symbol(make_series("QQQ", meltup))
        self.assertFalse(s_ob.eligible)

        # Downtrend should not qualify
        down = [100.0 * (0.999 ** i) for i in range(45)]
        s_bad = score_symbol(make_series("NVDA", down))
        self.assertFalse(s_bad.eligible)

        # Multiple qualified symbols must respect per-symbol 10% and gross 45% caps
        scores = [
            score_symbol(make_series(sym, list(base)))
            for sym in ("SPY", "QQQ", "AAPL", "MSFT", "AMZN", "META")
        ]
        weights = compute_target_weights(scores)
        self.assertGreater(len(weights), 0)
        self.assertLessEqual(sum(weights.values()), MAX_GROSS_EXPOSURE + 1e-9)
        for w in weights.values():
            self.assertLessEqual(w, MAX_SYMBOL_FRAC + 1e-9)

    def test_order_tagging_and_stop_loss_and_eod_flatten(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / ".bot_state.json"
            # Position down -2% should trigger hard stop-loss (-1.2%)
            pos = Position(
                symbol="AAPL",
                qty=10.0,
                avg_entry_price=200.0,
                mark_price=196.0,
                market_value=1960.0,
            )
            client = FakeClient(equity=100_000.0, positions=[pos])
            fetcher = FakeFetcher({"AAPL": make_series("AAPL", [200.0] * 44 + [196.0])})
            bot = EmberTrendBot(
                client=client,
                fetcher=fetcher,
                symbols=["AAPL"],
                commit8="deadbeef",
                state_path=state_path,
                dry_run=False,
            )
            # 11:00 EST == 16:00 UTC
            bot.run_cycle(now_utc=datetime(2026, 12, 29, 16, 0, tzinfo=timezone.utc))
            self.assertEqual(len(client.orders), 1)
            ord0 = client.orders[0]
            self.assertEqual(ord0["side"], "sell")
            self.assertEqual(ord0["asset_class"], ASSET_CLASS)
            self.assertEqual(ord0["client_order_id"], "mf1.deadbeef.1")

            # Verify state persisted monotonically
            reloaded = RuntimeState.load(state_path)
            self.assertEqual(reloaded.seq, 1)

            # EOD flatten at 15:52 EST == 20:52 UTC
            pos2 = Position(
                symbol="SPY",
                qty=5.0,
                avg_entry_price=500.0,
                mark_price=502.0,
                market_value=2510.0,
            )
            client2 = FakeClient(equity=100_000.0, positions=[pos2])
            fetcher2 = FakeFetcher({"SPY": make_series("SPY", [500.0] * 44 + [502.0])})
            bot2 = EmberTrendBot(
                client=client2,
                fetcher=fetcher2,
                symbols=["SPY"],
                commit8="deadbeef",
                state_path=state_path,
                dry_run=False,
            )
            bot2.run_cycle(now_utc=datetime(2026, 12, 29, 20, 52, tzinfo=timezone.utc))
            self.assertEqual(len(client2.orders), 1)
            self.assertEqual(client2.orders[0]["side"], "sell")
            self.assertEqual(client2.orders[0]["client_order_id"], "mf1.deadbeef.2")

    def test_rsi_bounds(self) -> None:
        self.assertGreaterEqual(compute_rsi([100.0 + i for i in range(20)]), 99.0)
        self.assertLessEqual(compute_rsi([100.0 - i for i in range(20)]), 1.0)


if __name__ == "__main__":
    unittest.main()
