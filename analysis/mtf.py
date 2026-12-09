"""
nevarep-core / analysis / mtf.py

Multi-timeframe (MTF) analysis, read top-down from higher to lower timeframe:

    4H   Major trend           overall market direction
    1H   Key levels            support, resistance and liquidity pools
    15m  Structure shift       break of structure (BOS) / change of character (CHoCH)
    5m   Setup formation       order blocks (OB) and fair value gaps (FVG)
    3m   Precise entry         confirmation candle, tight stop, minimum reward:risk

A trade is proposed only when every layer agrees. The engine is deterministic
and numeric: it produces a checklist, a signal and a feature dict for the
forecaster. Per the NEVAREP principle, the LLM layer may narrate this report
but never makes the decision.

No lookahead: at any `asof` time only fully closed bars are used, and swing
points count only once the bars that confirm them have closed. This makes the
module safe to call inside the walk-forward backtester bar by bar.

Input: 1-minute OHLC(V) candles with a DatetimeIndex in exchange local time
(IST) and columns open, high, low, close[, volume].
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import time
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from analysis.indicators import atr, ema

# ── Configuration ──


@dataclass(frozen=True)
class Session:
    """Trading session. Bars are aligned to the session open."""

    open: time
    close: time

    @property
    def open_offset(self) -> pd.Timedelta:
        return pd.Timedelta(hours=self.open.hour, minutes=self.open.minute)

    @property
    def close_offset(self) -> pd.Timedelta:
        return pd.Timedelta(hours=self.close.hour, minutes=self.close.minute)


NSE_SESSION = Session(time(9, 15), time(15, 30))   # NIFTY, BANKNIFTY
MCX_SESSION = Session(time(9, 0), time(23, 30))    # CRUDEOIL (23:55 in US summer time)

SESSIONS = {"NIFTY": NSE_SESSION, "BANKNIFTY": NSE_SESSION, "CRUDEOIL": MCX_SESSION}


@dataclass(frozen=True)
class MTFConfig:
    trend_tf: str = "4h"
    levels_tf: str = "1h"
    structure_tf: str = "15min"
    setup_tf: str = "5min"
    entry_tf: str = "3min"

    trend_ema: int = 20
    swing_n_trend: int = 2        # bars each side to confirm a 4H swing
    swing_n_levels: int = 3       # 1H swings used as key levels
    swing_n_structure: int = 2    # 15m swings used for BOS / CHoCH

    level_lookback_bars: int = 120      # 1H bars of history for levels
    level_cluster_pct: float = 0.0015   # levels within 0.15% merge into one zone
    setup_lookback_bars: int = 150      # 5m bars searched for OB / FVG
    ob_displacement_atr: float = 1.5    # impulse needed to qualify an order block
    stop_buffer_atr: float = 0.25       # stop placed this many 3m ATRs beyond zone
    min_rr: float = 2.0                 # minimum reward:risk to propose a trade


# ── Result types ──


@dataclass
class Level:
    price: float
    kind: str           # "support" | "resistance"
    touches: int
    liquidity: bool     # equal highs/lows or prior-day extreme: stops rest here
    source: str         # "swing" | "PDH" | "PDL"


@dataclass
class StructureEvent:
    kind: str           # "BOS" | "CHoCH"
    direction: str      # "bull" | "bear"
    level: float
    time: pd.Timestamp


@dataclass
class Zone:
    kind: str           # "OB" | "FVG"
    direction: str      # "bull" | "bear"
    bottom: float
    top: float
    time: pd.Timestamp


@dataclass
class Signal:
    direction: str      # "long" | "short"
    entry: float
    stop: float
    target: float
    rr: float
    zone: Zone
    time: pd.Timestamp


@dataclass
class MTFReport:
    asof: pd.Timestamp
    price: float
    trend: str                                  # "bull" | "bear" | "range"
    trend_detail: Dict[str, object]
    levels: List[Level]
    structure_bias: Optional[str]
    last_structure_event: Optional[StructureEvent]
    zones: List[Zone]
    checklist: Dict[str, bool]
    signal: Optional[Signal]
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """JSON-friendly report for storage and the LLM narration layer."""

        def conv(o):
            if isinstance(o, pd.Timestamp):
                return o.isoformat()
            if isinstance(o, dict):
                return {k: conv(v) for k, v in o.items()}
            if isinstance(o, list):
                return [conv(v) for v in o]
            if isinstance(o, (np.floating, np.integer)):
                return o.item()
            return o

        return conv(asdict(self))

    def features(self) -> Dict[str, float]:
        """Numeric features for the LightGBM forecaster (Tier 1 / Tier 2)."""
        p = self.price
        sup = [lv.price for lv in self.levels if lv.price < p]
        res = [lv.price for lv in self.levels if lv.price > p]
        trend_num = {"bull": 1.0, "bear": -1.0}.get(self.trend, 0.0)
        bias_num = {"bull": 1.0, "bear": -1.0}.get(self.structure_bias or "", 0.0)
        return {
            "mtf_trend": trend_num,
            "mtf_structure_bias": bias_num,
            "mtf_aligned": float(trend_num != 0 and trend_num == bias_num),
            "mtf_last_event_choch": float(
                self.last_structure_event is not None
                and self.last_structure_event.kind == "CHoCH"
            ),
            "mtf_dist_support_pct": (p - max(sup)) / p * 100 if sup else np.nan,
            "mtf_dist_resistance_pct": (min(res) - p) / p * 100 if res else np.nan,
            "mtf_bull_zones": float(sum(z.direction == "bull" for z in self.zones)),
            "mtf_bear_zones": float(sum(z.direction == "bear" for z in self.zones)),
            "mtf_checks_passed": float(sum(self.checklist.values())),
            "mtf_signal": {"long": 1.0, "short": -1.0}.get(
                self.signal.direction if self.signal else "", 0.0
            ),
            "mtf_signal_rr": self.signal.rr if self.signal else np.nan,
        }


# ── Bars ──


def resample_closed(
    df_1m: pd.DataFrame, rule: str, session: Session, asof: pd.Timestamp
) -> pd.DataFrame:
    """Resample 1m candles to `rule`, aligned to the session open, keeping only
    bars that had closed by `asof` (the open time of the last 1m candle)."""
    agg = {"open": "first", "high": "max", "low": "min", "close": "last"}
    if "volume" in df_1m.columns:
        agg["volume"] = "sum"
    bars = (
        df_1m.resample(rule, origin="start_day", offset=session.open_offset,
                       label="left", closed="left")
        .agg(agg)
        .dropna(subset=["open"])
    )
    now = asof + pd.Timedelta(minutes=1)
    freq = pd.Timedelta(pd.tseries.frequencies.to_offset(rule))
    start = bars.index.to_series()
    natural_end = start + freq
    # The session close also ends a bar: the NSE 13:15 4H bar ends at 15:30.
    day_close = start.dt.normalize() + session.close_offset
    bar_end = natural_end.where(natural_end <= day_close, day_close)
    return bars[(bar_end <= now).to_numpy()]


# ── Swings ──


def swing_points(bars: pd.DataFrame, n: int) -> pd.DataFrame:
    """Fractal swing highs/lows: a bar whose high (low) is the extreme of the
    n bars either side. Only swings confirmed by n later closed bars count.
    Returns columns: time, kind ("high"/"low"), price, pos, confirmed_pos."""
    hi = bars["high"].to_numpy()
    lo = bars["low"].to_numpy()
    out = []
    for i in range(n, len(bars) - n):
        left_h, right_h = hi[i - n:i], hi[i + 1:i + n + 1]
        if hi[i] >= left_h.max() and hi[i] > right_h.max():
            out.append((bars.index[i], "high", hi[i], i, i + n))
        left_l, right_l = lo[i - n:i], lo[i + 1:i + n + 1]
        if lo[i] <= left_l.min() and lo[i] < right_l.min():
            out.append((bars.index[i], "low", lo[i], i, i + n))
    return pd.DataFrame(out, columns=["time", "kind", "price", "pos", "confirmed_pos"])


# ── 4H: trend ──


def major_trend(bars: pd.DataFrame, cfg: MTFConfig) -> tuple[str, Dict[str, object]]:
    """Trend from market structure (higher highs + higher lows, or lower highs +
    lower lows), with the EMA as tie-breaker when structure is mixed."""
    detail: Dict[str, object] = {"bars": len(bars)}
    if len(bars) < cfg.trend_ema + 2:
        return "range", {**detail, "note": "not enough 4H history"}

    sw = swing_points(bars, cfg.swing_n_trend)
    highs = [round(float(x), 2) for x in sw[sw.kind == "high"].price.tail(2)]
    lows = [round(float(x), 2) for x in sw[sw.kind == "low"].price.tail(2)]
    structure = "mixed"
    if len(highs) == 2 and len(lows) == 2:
        if highs[1] > highs[0] and lows[1] > lows[0]:
            structure = "bull"
        elif highs[1] < highs[0] and lows[1] < lows[0]:
            structure = "bear"

    e = ema(bars["close"], cfg.trend_ema)
    close, e_now, e_prev = bars["close"].iloc[-1], e.iloc[-1], e.iloc[-4]
    ema_view = "bull" if close > e_now and e_now > e_prev else (
        "bear" if close < e_now and e_now < e_prev else "flat")

    detail.update(structure=structure, ema_view=ema_view,
                  ema=round(float(e_now), 2), swing_highs=highs, swing_lows=lows)

    if structure in ("bull", "bear"):
        # Structure wins unless price has already lost the EMA against it.
        against = (structure == "bull" and ema_view == "bear") or (
            structure == "bear" and ema_view == "bull")
        return ("range" if against else structure), detail
    return (ema_view if ema_view != "flat" else "range"), detail


# ── 1H: key levels & liquidity ──


def key_levels(bars_1h: pd.DataFrame, price: float, cfg: MTFConfig) -> List[Level]:
    """Support/resistance from 1H swing points, clustered into zones. Clusters
    with 2+ touches (equal highs/lows) and the prior day's high/low are marked
    as liquidity, because stop orders pile up there."""
    bars = bars_1h.tail(cfg.level_lookback_bars)
    sw = swing_points(bars, cfg.swing_n_levels)
    raw = [(float(p), "swing") for p in sw.price]

    days = bars.index.normalize()
    if days.nunique() >= 2:
        prev = bars[days == days.unique()[-2]]
        raw += [(float(prev.high.max()), "PDH"), (float(prev.low.min()), "PDL")]

    raw.sort()
    clusters: List[List[tuple]] = []
    for p, src in raw:
        if clusters and abs(p - clusters[-1][0][0]) <= price * cfg.level_cluster_pct:
            clusters[-1].append((p, src))
        else:
            clusters.append([(p, src)])

    levels = []
    for c in clusters:
        prices = [p for p, _ in c]
        srcs = {s for _, s in c}
        lvl = float(np.mean(prices))
        named = [s for s in ("PDH", "PDL") if s in srcs]
        levels.append(Level(
            price=round(lvl, 2),
            kind="resistance" if lvl > price else "support",
            touches=len(c),
            liquidity=len(c) >= 2 or bool(named),
            source=named[0] if named else "swing",
        ))
    return levels


# ── 15m: structure shift ──


def structure_shift(bars: pd.DataFrame, cfg: MTFConfig
                    ) -> tuple[Optional[str], Optional[StructureEvent]]:
    """Walk 15m bars and record each close beyond the latest confirmed swing.
    A break in the same direction as the prior bias is a BOS (continuation);
    a break against it is a CHoCH (the trend-reversal signal)."""
    sw = swing_points(bars, cfg.swing_n_structure)
    if sw.empty:
        return None, None
    closes = bars["close"].to_numpy()
    bias: Optional[str] = None
    last: Optional[StructureEvent] = None
    swing_high = swing_low = None
    broken_high = broken_low = True
    sw = sw.sort_values("confirmed_pos")
    k = 0
    for j in range(len(bars)):
        while k < len(sw) and sw.iloc[k].confirmed_pos <= j:
            row = sw.iloc[k]
            if row.kind == "high":
                swing_high, broken_high = row.price, False
            else:
                swing_low, broken_low = row.price, False
            k += 1
        if swing_high is not None and not broken_high and closes[j] > swing_high:
            kind = "BOS" if bias in (None, "bull") else "CHoCH"
            last = StructureEvent(kind, "bull", float(swing_high), bars.index[j])
            bias, broken_high = "bull", True
        elif swing_low is not None and not broken_low and closes[j] < swing_low:
            kind = "BOS" if bias in (None, "bear") else "CHoCH"
            last = StructureEvent(kind, "bear", float(swing_low), bars.index[j])
            bias, broken_low = "bear", True
    return bias, last


# ── 5m: order blocks & fair value gaps ──


def setup_zones(bars_5m: pd.DataFrame, cfg: MTFConfig) -> List[Zone]:
    """Unmitigated 5m order blocks and fair value gaps.

    FVG: three-candle imbalance. Bullish when candle 3's low is above candle 1's
    high; the gap between them is the zone. Bearish is the mirror.
    OB: the last opposite-colour candle before an impulsive move (displacement
    of at least `ob_displacement_atr` ATRs within 3 bars) that closes beyond it.
    A zone is dropped once a later candle closes through its far side."""
    bars = bars_5m.tail(cfg.setup_lookback_bars)
    if len(bars) < 20:
        return []
    o, h, l, c = (bars[x].to_numpy() for x in ("open", "high", "low", "close"))
    a = atr(bars, 14).to_numpy()
    idx = bars.index
    zones: List[tuple[int, Zone]] = []

    for i in range(2, len(bars)):
        if l[i] > h[i - 2]:
            zones.append((i, Zone("FVG", "bull", round(float(h[i - 2]), 2), round(float(l[i]), 2), idx[i])))
        elif h[i] < l[i - 2]:
            zones.append((i, Zone("FVG", "bear", round(float(h[i]), 2), round(float(l[i - 2]), 2), idx[i])))

    for i in range(14, len(bars) - 1):
        if np.isnan(a[i]):
            continue
        fwd = slice(i + 1, min(i + 4, len(bars)))
        if c[i] < o[i] and c[fwd].max() > h[i] and c[fwd].max() - c[i] >= cfg.ob_displacement_atr * a[i]:
            zones.append((i + 1, Zone("OB", "bull", round(float(l[i]), 2), round(float(h[i]), 2), idx[i])))
        if c[i] > o[i] and c[fwd].min() < l[i] and c[i] - c[fwd].min() >= cfg.ob_displacement_atr * a[i]:
            zones.append((i + 1, Zone("OB", "bear", round(float(l[i]), 2), round(float(h[i]), 2), idx[i])))

    live = []
    for start, z in zones:
        later = c[start + 1:]
        if z.direction == "bull" and (later < z.bottom).any():
            continue
        if z.direction == "bear" and (later > z.top).any():
            continue
        live.append(z)
    return sorted(live, key=lambda z: z.time)


# ── 3m: entry ──


def entry_trigger(bars_3m: pd.DataFrame, zones: List[Zone], direction: str,
                  levels: List[Level], cfg: MTFConfig) -> tuple[Optional[Signal], str]:
    """Entry when the latest closed 3m candle taps a 5m zone in the trend
    direction and closes as a confirmation candle (bullish close above the
    previous candle's high, or the mirror for shorts). Stop sits beyond the
    zone; target is the nearest 1H level in the trade direction."""
    if len(bars_3m) < 15:
        return None, "not enough 3m bars"
    last, prev = bars_3m.iloc[-1], bars_3m.iloc[-2]
    a = float(atr(bars_3m, 14).iloc[-1])
    buffer = cfg.stop_buffer_atr * a
    want = "bull" if direction == "long" else "bear"
    candidates = [z for z in zones if z.direction == want]
    if not candidates:
        return None, f"no unmitigated 5m {want} zone"

    for z in reversed(candidates):  # most recent zone first
        if direction == "long":
            tapped = last.low <= z.top and last.low >= z.bottom - buffer
            confirmed = last.close > last.open and last.close > prev.high
            if not (tapped and confirmed):
                continue
            entry, stop = float(last.close), z.bottom - buffer
            targets = sorted(lv.price for lv in levels if lv.price > entry)
        else:
            tapped = last.high >= z.bottom and last.high <= z.top + buffer
            confirmed = last.close < last.open and last.close < prev.low
            if not (tapped and confirmed):
                continue
            entry, stop = float(last.close), z.top + buffer
            targets = sorted((lv.price for lv in levels if lv.price < entry), reverse=True)

        risk = abs(entry - stop)
        if risk <= 0:
            continue
        # Nearest level that still meets the minimum R:R.
        for t in targets:
            rr = abs(t - entry) / risk
            if rr >= cfg.min_rr:
                return Signal(direction, round(entry, 2), round(stop, 2), round(t, 2),
                              round(rr, 2), z, bars_3m.index[-1]), "ok"
        return None, f"zone tapped but no 1H target gives R:R >= {cfg.min_rr}"
    return None, "no 3m confirmation candle at a zone"


# ── Orchestrator ──


def analyze(df_1m: pd.DataFrame, symbol: str = "NIFTY",
            asof: Optional[pd.Timestamp] = None,
            cfg: MTFConfig = MTFConfig()) -> MTFReport:
    """Run the full top-down MTF read as of `asof` (default: last candle)."""
    session = SESSIONS.get(symbol.upper(), NSE_SESSION)
    df = df_1m.sort_index()
    if asof is not None:
        df = df[df.index <= asof]
    if df.empty:
        raise ValueError("no 1m data at or before asof")
    asof = df.index[-1]

    tf = {name: resample_closed(df, rule, session, asof) for name, rule in (
        ("trend", cfg.trend_tf), ("levels", cfg.levels_tf),
        ("structure", cfg.structure_tf), ("setup", cfg.setup_tf),
        ("entry", cfg.entry_tf))}
    price = float(tf["entry"]["close"].iloc[-1]) if len(tf["entry"]) else float(df.close.iloc[-1])

    trend, trend_detail = major_trend(tf["trend"], cfg)
    levels = key_levels(tf["levels"], price, cfg)
    bias, event = structure_shift(tf["structure"], cfg)
    zones = setup_zones(tf["setup"], cfg)

    direction = {"bull": "long", "bear": "short"}.get(trend)
    checklist = {
        "4H trend defined": trend in ("bull", "bear"),
        "1H levels found": bool(levels),
        "15m structure agrees": bias is not None and bias == trend,
        "5m zone in trend direction": any(z.direction == trend for z in zones),
    }
    reasons: List[str] = []
    signal = None
    if not all(checklist.values()):
        reasons += [f"failed: {k}" for k, v in checklist.items() if not v]
    else:
        signal, why = entry_trigger(tf["entry"], zones, direction, levels, cfg)
        if signal is None:
            reasons.append(why)
    checklist["3m entry with min R:R"] = signal is not None

    return MTFReport(asof=asof, price=round(price, 2), trend=trend,
                     trend_detail=trend_detail, levels=levels,
                     structure_bias=bias, last_structure_event=event,
                     zones=zones[-6:], checklist=checklist, signal=signal,
                     reasons=reasons)


def load_candles_csv(path: str) -> pd.DataFrame:
    """Load 1m candles from CSV with a datetime column (timestamp/datetime/date)
    and open, high, low, close[, volume]."""
    raw = pd.read_csv(path)
    raw.columns = [c.strip().lower() for c in raw.columns]
    ts_col = next(c for c in ("timestamp", "datetime", "date", "time") if c in raw.columns)
    ts = pd.to_datetime(raw[ts_col])
    if ts.dt.tz is not None:
        ts = ts.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
    out = raw.drop(columns=[ts_col]).set_index(ts)
    return out[[c for c in ("open", "high", "low", "close", "volume") if c in out.columns]]
