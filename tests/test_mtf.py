"""Tests for analysis.indicators and analysis.mtf."""
import numpy as np
import pandas as pd
import pytest

from analysis import indicators as ind
from analysis.mtf import (
    MTFConfig, NSE_SESSION, analyze, resample_closed, setup_zones,
    structure_shift, swing_points,
)


def nse_minutes(days: int, start="2026-11-02") -> pd.DatetimeIndex:
    """1m timestamps for NSE sessions 09:15-15:29 on weekdays."""
    out = []
    for d in pd.bdate_range(start, periods=days):
        out.append(pd.date_range(d + pd.Timedelta("9h15min"), d + pd.Timedelta("15h29min"), freq="1min"))
    return out[0].append(out[1:])


def synthetic(days=30, drift=0.02, seed=7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = nse_minutes(days)
    close = 24000 + np.cumsum(rng.normal(drift, 3.0, len(idx)))
    open_ = np.r_[close[0], close[:-1]]
    spread = np.abs(rng.normal(0, 2.0, len(idx)))
    return pd.DataFrame({
        "open": open_, "close": close,
        "high": np.maximum(open_, close) + spread,
        "low": np.minimum(open_, close) - spread,
        "volume": rng.integers(100, 1000, len(idx)),
    }, index=idx)


def bars(rows, start="2026-12-01 09:15", freq="15min"):
    idx = pd.date_range(start, periods=len(rows), freq=freq)
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


# ── indicators ──

def test_rsi_extremes():
    up = pd.Series(np.arange(1, 60, dtype=float))
    assert ind.rsi(up).iloc[-1] == pytest.approx(100.0)
    assert ind.rsi(-up).iloc[-1] == pytest.approx(0.0)


def test_sma_and_macd_shapes():
    s = pd.Series(np.linspace(100, 200, 300))
    st = ind.standard_studies(pd.DataFrame({"open": s, "high": s + 1, "low": s - 1, "close": s}))
    assert st["sma_200"].isna().sum() == 199
    assert st["sma_50"].iloc[-1] == pytest.approx(s.tail(50).mean())
    assert {"macd", "signal", "hist", "rsi_14", "atr_14"} <= set(st.columns)


# ── resampling ──

def test_4h_bars_align_to_session_and_close_at_1530():
    df = synthetic(days=2)
    day1_end = pd.Timestamp("2026-11-02 15:29")
    b = resample_closed(df, "4h", NSE_SESSION, day1_end)
    assert list(b.index.strftime("%H:%M")) == ["09:15", "13:15"]
    # At 15:28 the 13:15 bar is still open and must be excluded.
    b2 = resample_closed(df, "4h", NSE_SESSION, pd.Timestamp("2026-11-02 15:28"))
    assert list(b2.index.strftime("%H:%M")) == ["09:15"]


def test_incomplete_15m_bar_excluded():
    df = synthetic(days=1)
    b = resample_closed(df, "15min", NSE_SESSION, pd.Timestamp("2026-11-02 09:37"))
    assert b.index[-1] == pd.Timestamp("2026-11-02 09:15")


# ── swings / structure ──

def test_swing_needs_confirmation():
    b = bars([(10, 11, 9, 10), (10, 12, 9, 11), (11, 15, 10, 14), (14, 13, 11, 12), (12, 12.5, 10, 11)])
    sw = swing_points(b, 2)
    assert ((sw.kind == "high") & (sw.price == 15)).any()
    assert swing_points(b.iloc[:4], 2).empty  # not yet confirmed


def test_choch_after_bearish_bos():
    rows = [
        (100, 101, 99, 100), (100, 103, 99, 102), (102, 105, 101, 104),  # swing high 105
        (104, 104, 98, 99), (99, 100, 95, 96), (96, 97, 93, 94),         # swing low 93
        (94, 99, 94, 98), (98, 99, 96, 97), (97, 98, 90, 91),            # close < 93: bear BOS
        (91, 99, 91, 98), (98, 100, 97, 99), (99, 107, 99, 106),         # close > swing high: CHoCH
    ]
    bias, ev = structure_shift(bars(rows), MTFConfig(swing_n_structure=2))
    assert bias == "bull"
    assert ev.kind == "CHoCH" and ev.direction == "bull"


# ── zones ──

def test_bullish_fvg_detected_and_mitigated():
    flat = [(100, 100.5, 99.5, 100)] * 20
    gap = [(100, 101, 99.8, 100.9), (101, 104, 100.9, 103.8), (103.8, 106, 102, 105.5)]
    z = setup_zones(bars(flat + gap, freq="5min"), MTFConfig())
    fvg = [x for x in z if x.kind == "FVG" and x.direction == "bull"]
    assert fvg and fvg[-1].bottom == 101 and fvg[-1].top == 102
    # A later close below the gap kills it.
    z2 = setup_zones(bars(flat + gap + [(105, 105, 100, 100.5)], freq="5min"), MTFConfig())
    assert not [x for x in z2 if x.kind == "FVG" and x.bottom == 101]


# ── full pipeline ──

def test_analyze_runs_and_reports():
    df = synthetic()
    rep = analyze(df, "NIFTY")
    assert rep.trend in ("bull", "bear", "range")
    assert set(rep.checklist) >= {"4H trend defined", "3m entry with min R:R"}
    d = rep.to_dict()
    assert isinstance(d["asof"], str)
    f = rep.features()
    assert set(f) >= {"mtf_trend", "mtf_signal", "mtf_aligned"}
    if rep.signal:
        s = rep.signal
        assert s.rr >= MTFConfig().min_rr
        assert (s.stop < s.entry < s.target) if s.direction == "long" else (s.target < s.entry < s.stop)


def test_no_lookahead():
    df = synthetic()
    asof = df.index[len(df) // 2]
    past_only = analyze(df[df.index <= asof], "NIFTY").to_dict()
    with_future = analyze(df, "NIFTY", asof=asof).to_dict()
    assert past_only == with_future
