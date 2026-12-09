"""Tests for backtest.engine and analysis.orderbook."""
from datetime import time

import numpy as np
import pandas as pd
import pytest

from analysis import orderbook as ob
from backtest.engine import Order, SystemCard, mtf_strategy, run_backtest

DAY = pd.Timestamp("2026-12-01")


def day_bars(prices, start="09:15"):
    """1m candles; each entry is (open, high, low, close)."""
    idx = pd.date_range(DAY + pd.Timedelta(start + ":00"), periods=len(prices), freq="1min")
    return pd.DataFrame(prices, columns=["open", "high", "low", "close"], index=idx)


def flat(n, px=100.0):
    return [(px, px + 0.2, px - 0.2, px)] * n


CARD = SystemCard(lot_size=1, sizing="fixed_lots", fixed_lots=10, brokerage_per_order=20,
                  slippage_points=0.5, turnover_cost_pct=0.0, max_trades_per_day=1,
                  entry_start=time(9, 15), entry_end=time(15, 0), starting_capital=100_000)


def once_at(minute: str, order: Order):
    fired = {"done": False}

    def fn(hist, asof):
        if not fired["done"] and asof.strftime("%H:%M") == minute:
            fired["done"] = True
            return order
        return None
    return fn


# Signal at the 3m close of 09:20 bar (last 1m candle 09:20) -> fill 09:21 open.

def test_target_hit_with_costs():
    bars = flat(6) + [(100, 100.2, 99.9, 100.1)] + [(100.5, 106, 100.4, 105.5)] + flat(5, 105)
    res = run_backtest(day_bars(bars), once_at("09:20", Order("long", 98, 105)), CARD)
    tr = res.trades.iloc[0]
    assert tr.entry == pytest.approx(100.5)        # 09:21 open + 0.5 slippage
    assert tr.exit_reason == "target"
    assert tr.exit == pytest.approx(104.5)         # target - slippage
    assert tr.net_pnl == pytest.approx((104.5 - 100.5) * 10 - 40)


def test_same_candle_stop_and_target_takes_stop():
    bars = flat(6) + [(100, 100.2, 99.9, 100)] + [(100, 106, 97, 101)] + flat(5)
    res = run_backtest(day_bars(bars), once_at("09:20", Order("long", 98, 105)), CARD)
    assert res.trades.iloc[0].exit_reason == "stop"


def test_gap_through_stop_fills_at_open():
    bars = flat(6) + [(100, 100.2, 99.9, 100)] + [(100, 100.1, 99.8, 100)] + [(95, 96, 94, 95)] + flat(3, 95)
    res = run_backtest(day_bars(bars), once_at("09:20", Order("long", 98, 105)), CARD)
    tr = res.trades.iloc[0]
    assert tr.exit_reason == "stop (gap)" and tr.exit == pytest.approx(94.5)
    assert tr.r_multiple < -1


def test_time_exit():
    n = int((pd.Timedelta("15:20:00") - pd.Timedelta("09:15:00")) / pd.Timedelta("1min"))
    res = run_backtest(day_bars(flat(n)), once_at("09:20", Order("long", 98, 105)), CARD)
    tr = res.trades.iloc[0]
    assert tr.exit_reason == "time exit" and tr.exit_time.strftime("%H:%M") == "15:15"


def test_max_trades_per_day_and_red_flags():
    calls = []

    def always(hist, asof):
        calls.append(asof)
        return Order("long", 99, 105)

    res = run_backtest(day_bars(flat(120)), always, CARD)
    assert len(res.trades) == 1                     # card allows 1 a day
    assert any("under 30" in f for f in res.red_flags)


def test_mtf_strategy_runs_end_to_end():
    import sys
    sys.path.insert(0, "tests")
    from test_mtf import synthetic
    df = synthetic(days=25, drift=-0.05, seed=11)
    res = run_backtest(df, mtf_strategy("NIFTY"), SystemCard(), decision_stride=4)
    assert {"total_trades", "profit_factor", "max_drawdown_pct"} <= set(res.metrics)
    assert "TEST" in res.summary()


# ── order book ──

TS = pd.Timestamp("2026-12-01 10:00:00")


def snap(sec, bids, asks):
    return {"ts": TS + pd.Timedelta(seconds=sec), "bids": bids, "asks": asks}


BOOK = snap(0, [(100.00, 50), (99.95, 40), (99.90, 300), (99.85, 30), (99.80, 30)],
           [(100.05, 20), (100.10, 30), (100.15, 50), (100.20, 60), (100.25, 70)])


def test_imbalance_and_spread():
    d = ob.depth_imbalance(BOOK)
    assert d["bid_qty"] == 450 and d["ask_qty"] == 230
    assert ob.spread(BOOK)["spread"] == pytest.approx(0.05)


def test_market_impact_walks_levels():
    imp = ob.market_impact(BOOK, "buy", 60)
    assert imp.levels_used == 3 and imp.worst_price == 100.15
    assert imp.avg_price == pytest.approx((20 * 100.05 + 30 * 100.10 + 10 * 100.15) / 60)
    assert ob.market_impact(BOOK, "buy", 1000).unfilled == 1000 - 230


def test_max_size_within_matches_impact():
    q = ob.max_size_within(BOOK, "buy", 5.0)
    assert ob.market_impact(BOOK, "buy", q).slippage_bps == pytest.approx(5.0, abs=0.05)


def test_pulled_liquidity_without_prints():
    s0 = BOOK
    s1 = snap(1, [(99.95, 40), (99.90, 0), (99.85, 30), (99.80, 30), (99.75, 30)],
              [(100.00, 20), (100.05, 30), (100.10, 50), (100.15, 60), (100.20, 70)])
    s1["bids"] = [(99.95, 40), (99.85, 30), (99.80, 30), (99.75, 30), (99.70, 30)]
    no_trades = pd.DataFrame(columns=["price", "qty"], index=pd.DatetimeIndex([]))
    ev = ob.detect_pulled_liquidity([s0, s1], no_trades)
    assert any(e.kind == "pulled" and e.price == 99.90 for e in ev)
    # Same disappearance, but it traded there: not a spoof.
    traded = pd.DataFrame({"price": [99.90], "qty": [300]}, index=[TS + pd.Timedelta("500ms")])
    assert not [e for e in ob.detect_pulled_liquidity([s0, s1], traded) if e.price == 99.90]


def test_iceberg_refills_with_prints():
    snaps = [snap(i, [(100.0, 50)] + BOOK["bids"][1:], BOOK["asks"]) for i in range(5)]
    trades = pd.DataFrame({"price": [100.0] * 4, "qty": [50] * 4},
                          index=[TS + pd.Timedelta(seconds=i + 0.5) for i in range(4)])
    ev = ob.detect_icebergs(snaps, trades)
    ice = [e for e in ev if e.side == "bid"]
    assert ice and ice[0].detail["traded"] == 200 and ice[0].detail["hidden_multiple"] == 4


def test_absorption_vs_exhaustion():
    sell = pd.DataFrame({"price": [99.99] * 5, "qty": [100] * 5, "side": ["sell"] * 5},
                        index=[TS + pd.Timedelta(seconds=i + 0.5) for i in range(5)])
    held = [snap(i, BOOK["bids"], BOOK["asks"]) for i in range(6)]
    assert ob.absorption_or_exhaustion(held, sell).kind == "absorption"
    falling = [snap(i, [(100.0 - 0.05 * i, 50)] + BOOK["bids"][1:], BOOK["asks"]) for i in range(6)]
    assert ob.absorption_or_exhaustion(falling, sell).kind == "exhaustion"


def test_execution_check():
    ok = ob.execution_check(BOOK, "buy", 10, max_spread_bps=10)
    assert ok["ok"] and ok["order_type"] == "market"
    big = ob.execution_check(BOOK, "buy", 500, max_spread_bps=10)
    assert not big["ok"] and big["order_type"] == "limit"
