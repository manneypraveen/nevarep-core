"""
nevarep-core / backtest / engine.py

Bar-by-bar intraday backtester driven by a System Card.

Rules follow the "Backtesting Starter Guide" checklist:
  - every rule is an explicit setting (the SystemCard), nothing implied
  - costs on every entry and exit: brokerage per order, slippage points per
    side, and a turnover-based charge (STT, exchange, stamp: verify rates)
  - no lookahead: the signal sees only closed bars; fills happen on the NEXT
    1m candle's open
  - stated handling of the tricky cases:
      * stop and target touched in the same 1m candle  -> stop wins (conservative)
      * candle opens beyond the stop (gap)              -> fill at that open
      * signal on the last candle of the window          -> ignored
  - time exit, entry window, max trades per day
  - 70/30 train/test split by date; the last 30% is the "final exam"
  - metrics beyond net profit, plus automatic red flags

The engine is strategy-agnostic. A strategy is a function
    signal_fn(history_1m: DataFrame, asof: Timestamp) -> Optional[Order]
called at every decision bar close. `mtf_strategy()` wraps analysis.mtf.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import time
from typing import Callable, List, Optional

import numpy as np
import pandas as pd


@dataclass
class SystemCard:
    """Every rule of the system, written down. Defaults are a NIFTY futures example."""

    instrument: str = "NIFTY"
    decision_tf: str = "3min"            # how often the strategy is asked for a signal
    entry_start: time = time(9, 20)
    entry_end: time = time(14, 30)
    time_exit: time = time(15, 15)
    max_trades_per_day: int = 2
    breakeven_at_r: Optional[float] = None   # e.g. 1.0 moves stop to entry at +1R

    lot_size: int = 65                   # check NSE's current lot size
    sizing: str = "risk_pct"             # "fixed_lots" | "risk_pct"
    fixed_lots: int = 1
    risk_pct: float = 0.01               # of current equity, when sizing = risk_pct
    starting_capital: float = 500_000.0

    brokerage_per_order: float = 20.0    # Rs per order (entry and exit are 2 orders)
    slippage_points: float = 1.0         # per side
    turnover_cost_pct: float = 0.0003    # STT + exchange + stamp + GST, approx; verify

    train_fraction: float = 0.70


@dataclass
class Order:
    side: str          # "long" | "short"
    stop: float
    target: float
    reason: str = ""


@dataclass
class Trade:
    side: str
    entry_time: pd.Timestamp
    entry: float
    stop: float
    target: float
    qty: int
    exit_time: pd.Timestamp = None
    exit: float = np.nan
    exit_reason: str = ""
    gross_pnl: float = 0.0
    costs: float = 0.0
    net_pnl: float = 0.0
    r_multiple: float = 0.0
    init_risk: float = 0.0
    signal_reason: str = ""


SignalFn = Callable[[pd.DataFrame, pd.Timestamp], Optional[Order]]


@dataclass
class BacktestResult:
    card: SystemCard
    trades: pd.DataFrame
    equity: pd.Series
    metrics: dict
    train_metrics: dict
    test_metrics: dict
    red_flags: List[str] = field(default_factory=list)

    def summary(self) -> str:
        def block(name, m):
            return (f"{name:<6} trades {m['total_trades']:>4} | win {m['win_rate']:>5.1%} | "
                    f"PF {m['profit_factor']:>5.2f} | net Rs {m['net_profit']:>12,.0f} | "
                    f"maxDD {m['max_drawdown_pct']:>5.1%} | max losing streak {m['max_consecutive_losses']}")
        lines = [block("ALL", self.metrics), block("TRAIN", self.train_metrics),
                 block("TEST", self.test_metrics)]
        if self.red_flags:
            lines.append("RED FLAGS:")
            lines += [f"  - {f}" for f in self.red_flags]
        return "\n".join(lines)


# ── Engine ──


def _costs(card: SystemCard, entry: float, exit_: float, qty: int) -> float:
    turnover = (entry + exit_) * qty
    return 2 * card.brokerage_per_order + turnover * card.turnover_cost_pct


def _size(card: SystemCard, equity: float, risk_points: float) -> int:
    if card.sizing == "fixed_lots":
        return card.fixed_lots * card.lot_size
    lots = math.floor(equity * card.risk_pct / (risk_points * card.lot_size))
    return lots * card.lot_size


def run_backtest(df_1m: pd.DataFrame, signal_fn: SignalFn, card: SystemCard = SystemCard(),
                 decision_stride: int = 1) -> BacktestResult:
    """Simulate the card on 1m candles. `decision_stride` > 1 asks for a signal
    only every Nth decision bar (faster, for rough scans)."""
    df = df_1m.sort_index()
    idx = df.index
    o, h, l, c = (df[x].to_numpy() for x in ("open", "high", "low", "close"))
    step = pd.Timedelta(pd.tseries.frequencies.to_offset(card.decision_tf))
    minutes_per_step = int(step / pd.Timedelta("1min"))
    from analysis.mtf import NSE_SESSION, SESSIONS
    sess_open = SESSIONS.get(card.instrument.upper(), NSE_SESSION).open
    open_min = sess_open.hour * 60 + sess_open.minute

    equity = card.starting_capital
    curve = []
    trades: List[Trade] = []
    pos: Optional[Trade] = None
    pending: Optional[Order] = None
    trades_today, today = 0, None
    decision_count = 0

    for i in range(len(df)):
        t = idx[i]
        if t.date() != today:
            today, trades_today = t.date(), 0
            pending = None  # never carry a signal into the next session

        # 1) fill a pending entry at this candle's open
        if pending is not None and pos is None:
            entry = o[i] + (card.slippage_points if pending.side == "long" else -card.slippage_points)
            risk = abs(entry - pending.stop)
            valid = (pending.stop < entry < pending.target) if pending.side == "long" \
                else (pending.target < entry < pending.stop)
            qty = _size(card, equity, risk) if risk > 0 else 0
            if valid and qty > 0:
                pos = Trade(pending.side, t, entry, pending.stop, pending.target, qty,
                            init_risk=risk, signal_reason=pending.reason)
                trades_today += 1
            pending = None

        # 2) manage the open position on this candle
        if pos is not None:
            long = pos.side == "long"
            exit_px, why = None, ""
            last_of_day = i + 1 >= len(df) or idx[i + 1].date() != t.date()
            if t.time() >= card.time_exit:
                exit_px, why = o[i], "time exit"
            elif long and o[i] <= pos.stop:
                exit_px, why = o[i], "stop (gap)"
            elif not long and o[i] >= pos.stop:
                exit_px, why = o[i], "stop (gap)"
            elif long and l[i] <= pos.stop:
                exit_px, why = pos.stop, "stop"          # checked before target: conservative
            elif not long and h[i] >= pos.stop:
                exit_px, why = pos.stop, "stop"
            elif long and h[i] >= pos.target:
                exit_px, why = pos.target, "target"
            elif not long and l[i] <= pos.target:
                exit_px, why = pos.target, "target"
            elif last_of_day:
                exit_px, why = c[i], "session end (no candle at time exit)"

            if exit_px is not None:
                exit_px += -card.slippage_points if long else card.slippage_points
                sign = 1 if long else -1
                pos.exit_time, pos.exit, pos.exit_reason = t, exit_px, why
                pos.gross_pnl = sign * (exit_px - pos.entry) * pos.qty
                pos.costs = _costs(card, pos.entry, exit_px, pos.qty)
                pos.net_pnl = pos.gross_pnl - pos.costs
                pos.r_multiple = sign * (exit_px - pos.entry) / pos.init_risk
                equity += pos.net_pnl
                trades.append(pos)
                pos = None
            elif card.breakeven_at_r:
                r = abs(pos.entry - pos.stop)
                move = (c[i] - pos.entry) if long else (pos.entry - c[i])
                if r > 0 and move >= card.breakeven_at_r * r:
                    pos.stop = pos.entry

        curve.append(equity)

        # 3) at a decision-bar close, ask the strategy (fill happens next candle)
        nxt = t + pd.Timedelta("1min")
        closes_bar = (nxt.hour * 60 + nxt.minute - open_min) % minutes_per_step == 0
        next_is_same_day = i + 1 < len(df) and idx[i + 1].date() == t.date()
        in_window = card.entry_start <= (t + pd.Timedelta("1min")).time() <= card.entry_end
        if (closes_bar and pos is None and pending is None and next_is_same_day and in_window
                and trades_today < card.max_trades_per_day):
            decision_count += 1
            if decision_count % decision_stride == 0:
                pending = signal_fn(df.iloc[: i + 1], t)

    log = pd.DataFrame([asdict(tr) for tr in trades])
    eq = pd.Series(curve, index=idx, name="equity")
    return _report(card, log, eq)


# ── Metrics ──


def metrics(log: pd.DataFrame, start_equity: float) -> dict:
    if log.empty:
        return {"total_trades": 0, "win_rate": 0.0, "avg_win": 0.0, "avg_loss": 0.0,
                "profit_factor": 0.0, "net_profit": 0.0, "max_drawdown_pct": 0.0,
                "max_consecutive_losses": 0, "avg_r": 0.0, "total_costs": 0.0}
    pnl = log["net_pnl"]
    wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
    eq = start_equity + pnl.cumsum()
    peak = np.maximum.accumulate(np.r_[start_equity, eq.to_numpy()])[1:]
    dd = ((peak - eq) / peak).max()
    streak = best = 0
    for p in pnl:
        streak = streak + 1 if p <= 0 else 0
        best = max(best, streak)
    gross_loss = -losses.sum()
    return {
        "total_trades": int(len(log)),
        "win_rate": float(len(wins) / len(log)),
        "avg_win": float(wins.mean()) if len(wins) else 0.0,
        "avg_loss": float(losses.mean()) if len(losses) else 0.0,
        "profit_factor": float(wins.sum() / gross_loss) if gross_loss > 0 else float("inf"),
        "net_profit": float(pnl.sum()),
        "max_drawdown_pct": float(dd),
        "max_consecutive_losses": int(best),
        "avg_r": float(log["r_multiple"].mean()),
        "total_costs": float(log["costs"].sum()),
    }


def _report(card: SystemCard, log: pd.DataFrame, eq: pd.Series) -> BacktestResult:
    days = sorted(set(eq.index.date))
    cut = days[int(len(days) * card.train_fraction)] if days else None
    if not log.empty and cut is not None:
        train = log[log.entry_time.dt.date < cut]
        test = log[log.entry_time.dt.date >= cut]
        test_start_eq = card.starting_capital + train.net_pnl.sum()
    else:
        train = test = log
        test_start_eq = card.starting_capital
    m_all = metrics(log, card.starting_capital)
    m_train = metrics(train, card.starting_capital)
    m_test = metrics(test, test_start_eq)
    return BacktestResult(card, log, eq, m_all, m_train, m_test,
                          red_flags(card, m_all, m_train, m_test, days))


def red_flags(card: SystemCard, m: dict, train: dict, test: dict, days: list) -> List[str]:
    flags = []
    n = m["total_trades"]
    if n < 30:
        flags.append(f"only {n} trades: under 30, don't trust any of it")
    elif n < 100:
        flags.append(f"{n} trades: under 100, sample is still small")
    if card.brokerage_per_order == 0 and card.slippage_points == 0 and card.turnover_cost_pct == 0:
        flags.append("costs are set to zero")
    if m["profit_factor"] > 3 and n >= 10:
        flags.append(f"profit factor {m['profit_factor']:.2f} > 3: check for lookahead or overfitting")
    if m["max_drawdown_pct"] > 0.25:
        flags.append(f"max drawdown {m['max_drawdown_pct']:.0%}: hard to sit through live")
    if train["total_trades"] >= 10 and test["total_trades"] >= 10 and \
            train["profit_factor"] > 1 and test["profit_factor"] < 1:
        flags.append("profitable on train, losing on test: likely overfit")
    if days and (days[-1] - days[0]).days < 365 * 2:
        flags.append(f"test period is {(days[-1] - days[0]).days} days: guide asks for 2+ years "
                     "across more than one market phase")
    return flags


# ── Strategies ──


def mtf_strategy(symbol: str = "NIFTY", cfg=None) -> SignalFn:
    """Wrap the multi-timeframe engine as a backtest strategy."""
    from analysis.mtf import MTFConfig, analyze
    cfg = cfg or MTFConfig()

    def fn(hist: pd.DataFrame, asof: pd.Timestamp) -> Optional[Order]:
        rep = analyze(hist, symbol, asof=asof, cfg=cfg)
        s = rep.signal
        if s is None:
            return None
        return Order(s.direction, s.stop, s.target, f"MTF {s.zone.kind} {s.zone.direction} rr={s.rr}")
    return fn
