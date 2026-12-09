"""
nevarep-core / analysis / indicators.py

Core technical studies, matching the defaults of a Bloomberg TECH / G chart:
simple and exponential moving averages (50/100/200), RSI, MACD and ATR.

Every function takes a pandas Series or OHLC DataFrame and returns a Series
aligned to the input index. Values use only data up to and including each
bar, so they are safe to use as features without lookahead.
"""
from __future__ import annotations

import pandas as pd


def sma(close: pd.Series, period: int) -> pd.Series:
    """Simple moving average."""
    return close.rolling(period, min_periods=period).mean()


def ema(close: pd.Series, period: int) -> pd.Series:
    """Exponential moving average (span = period)."""
    return close.ewm(span=period, adjust=False, min_periods=period).mean()


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's Relative Strength Index, 0-100."""
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss
    out = 100 - 100 / (1 + rs)
    # No losses in the window -> RSI 100; no gains -> 0.
    out = out.where(avg_loss != 0, 100.0)
    out = out.where(~((avg_gain == 0) & (avg_loss == 0)), 50.0)
    return out


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    """MACD line, signal line and histogram."""
    line = ema(close, fast) - ema(close, slow)
    sig = line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    return pd.DataFrame({"macd": line, "signal": sig, "hist": line - sig})


def atr(ohlc: pd.DataFrame, period: int = 14) -> pd.Series:
    """Wilder's Average True Range."""
    prev_close = ohlc["close"].shift()
    tr = pd.concat(
        [
            ohlc["high"] - ohlc["low"],
            (ohlc["high"] - prev_close).abs(),
            (ohlc["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()


def standard_studies(ohlc: pd.DataFrame) -> pd.DataFrame:
    """The Bloomberg-style default study set on one frame:
    SMA 50/100/200, RSI(14), MACD(12,26,9), ATR(14)."""
    close = ohlc["close"]
    out = pd.DataFrame(index=ohlc.index)
    for p in (50, 100, 200):
        out[f"sma_{p}"] = sma(close, p)
    out["rsi_14"] = rsi(close)
    out = out.join(macd(close))
    out["atr_14"] = atr(ohlc)
    return out
