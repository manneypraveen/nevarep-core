"""
nevarep-core / analysis / orderbook.py

Order book (market depth) reads, coded to their honest interpretation:

    The book shows intent that can be cancelled, not commitment. Depth says
    where resting orders sit now; only trades say what actually filled. Read
    the two together, never the book alone.

So every "direction" read here needs trade prints to back it, and the module's
main job is EXECUTION: how much size can move without slipping, where a
market order will land, and whether the book is too thin to trade. Use it to
decide HOW to enter a trade the MTF engine already has a reason for, not
WHETHER to enter.

Data shapes
-----------
Snapshot: dict with
    "ts":   Timestamp
    "bids": list of (price, qty), best first
    "asks": list of (price, qty), best first
Trades: DataFrame indexed by Timestamp with columns price, qty
    (optional "side": "buy" | "sell" for the aggressor; inferred if missing).

Retail feeds usually give 5 levels (20 with paid depth), and even 20 levels
miss undisclosed queued orders. Every read here is on a partial book.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

Level = Tuple[float, float]


# ── Single-snapshot reads ──


def best(snap: dict) -> Tuple[float, float]:
    return snap["bids"][0][0], snap["asks"][0][0]


def mid(snap: dict) -> float:
    b, a = best(snap)
    return (b + a) / 2


def spread(snap: dict) -> Dict[str, float]:
    b, a = best(snap)
    m = (a + b) / 2
    return {"spread": a - b, "spread_bps": (a - b) / m * 1e4}


def depth_imbalance(snap: dict, levels: int = 5) -> Dict[str, float]:
    """Top-N bid size vs ask size. +1 = all bids, -1 = all asks.
    Weak signal: it flips in seconds and is the easiest number to fake."""
    bq = sum(q for _, q in snap["bids"][:levels])
    aq = sum(q for _, q in snap["asks"][:levels])
    tot = bq + aq
    return {"bid_qty": bq, "ask_qty": aq,
            "imbalance": (bq - aq) / tot if tot else 0.0,
            "ratio": bq / aq if aq else np.inf}


@dataclass
class Impact:
    side: str
    qty: float
    filled: float
    avg_price: float
    worst_price: float
    levels_used: int
    slippage: float          # vs mid, in price points (always >= 0 = cost)
    slippage_bps: float
    unfilled: float


def market_impact(snap: dict, side: str, qty: float) -> Impact:
    """Walk the visible book for a market order of `qty`. `side` is the
    order side: "buy" lifts asks, "sell" hits bids. This is the core
    execution read: size off what actually rests, not off the chart."""
    book = snap["asks"] if side == "buy" else snap["bids"]
    left, cost, used, worst = qty, 0.0, 0, np.nan
    for px, q in book:
        if left <= 0:
            break
        take = min(left, q)
        cost += take * px
        left -= take
        used += 1
        worst = px
    filled = qty - left
    avg = cost / filled if filled else np.nan
    m = mid(snap)
    slip = (avg - m) if side == "buy" else (m - avg)
    return Impact(side, qty, filled, avg, worst, used,
                  float(slip) if filled else np.nan,
                  float(slip / m * 1e4) if filled else np.nan, left)


def max_size_within(snap: dict, side: str, max_slippage_bps: float) -> float:
    """Largest market order whose average fill stays within `max_slippage_bps`
    of mid, using visible depth only."""
    book = snap["asks"] if side == "buy" else snap["bids"]
    m = mid(snap)
    cum_q = cum_cost = 0.0
    best_q = 0.0
    for px, q in book:
        # Average after taking all of this level:
        new_q, new_cost = cum_q + q, cum_cost + px * q
        avg = new_cost / new_q
        slip = ((avg - m) if side == "buy" else (m - avg)) / m * 1e4
        if slip <= max_slippage_bps:
            best_q, cum_q, cum_cost = new_q, new_q, new_cost
            continue
        # Partial take of this level up to the limit: solve avg slippage = limit.
        target_avg = m * (1 + max_slippage_bps / 1e4) if side == "buy" else m * (1 - max_slippage_bps / 1e4)
        denom = px - target_avg
        if denom != 0:
            x = (target_avg * cum_q - cum_cost) / denom
            if 0 < x < q:
                best_q = cum_q + x
        break
    return float(best_q)


# ── Trades: aggressor side ──


def classify_aggressor(trades: pd.DataFrame, snapshots: Sequence[dict]) -> pd.DataFrame:
    """Add a "side" column if missing: a print at or above the prevailing mid
    is buyer-initiated, below is seller-initiated (quote rule), with the tick
    rule breaking ties at mid."""
    if "side" in trades.columns:
        return trades
    t = trades.sort_index().copy()
    snap_ts = pd.DatetimeIndex([s["ts"] for s in snapshots])
    mids = np.array([mid(s) for s in snapshots])
    pos = snap_ts.searchsorted(t.index, side="right") - 1
    prevailing = np.where(pos >= 0, mids[np.clip(pos, 0, None)], np.nan)
    tick = np.sign(t["price"].diff().fillna(0)).replace(0, np.nan).ffill().fillna(1)
    side = np.where(t["price"] > prevailing, "buy",
                    np.where(t["price"] < prevailing, "sell",
                             np.where(tick > 0, "buy", "sell")))
    t["side"] = side
    return t


def _prints_at(trades: pd.DataFrame, price: float, t0, t1, tol: float) -> float:
    w = trades[(trades.index > t0) & (trades.index <= t1)]
    return float(w.loc[(w["price"] - price).abs() <= tol, "qty"].sum())


# ── Multi-snapshot patterns ──


@dataclass
class BookEvent:
    kind: str            # "pulled" | "iceberg" | "absorption" | "exhaustion" | "spread_widening"
    side: str            # "bid" | "ask" | "both"
    price: float
    ts: pd.Timestamp
    detail: dict


def large_levels(snap: dict, mult: float = 3.0) -> List[Tuple[str, float, float]]:
    """Levels at least `mult` times the median level size in this snapshot."""
    allq = [q for _, q in snap["bids"]] + [q for _, q in snap["asks"]]
    if not allq:
        return []
    med = float(np.median(allq))
    out = [("bid", p, q) for p, q in snap["bids"] if q >= mult * med]
    out += [("ask", p, q) for p, q in snap["asks"] if q >= mult * med]
    return out


def detect_pulled_liquidity(snapshots: Sequence[dict], trades: pd.DataFrame,
                            mult: float = 3.0, tick: float = 0.05,
                            near_ticks: int = 4) -> List[BookEvent]:
    """A large order that vanishes as price approaches, with no print at its
    price, was never meant to fill (spoof, or moved). No print, no proof."""
    events = []
    for prev, cur in zip(snapshots, snapshots[1:]):
        cur_levels = {("bid", p): q for p, q in cur["bids"]} | {("ask", p): q for p, q in cur["asks"]}
        b, a = best(cur)
        for side, px, q in large_levels(prev, mult):
            remaining = cur_levels.get((side, px), 0.0)
            if remaining >= 0.25 * q:
                continue
            # Only count it if price had come close and the level was still in view.
            near = (side == "bid" and b - px <= near_ticks * tick) or \
                   (side == "ask" and px - a <= near_ticks * tick)
            in_view = (side == "bid" and px >= cur["bids"][-1][0]) or \
                      (side == "ask" and px <= cur["asks"][-1][0])
            traded = _prints_at(trades, px, prev["ts"], cur["ts"], tick / 2)
            if near and in_view and traded < 0.25 * (q - remaining):
                events.append(BookEvent("pulled", side, px, cur["ts"],
                                        {"size_before": q, "size_after": remaining,
                                         "traded_at_level": traded}))
    return events


def detect_icebergs(snapshots: Sequence[dict], trades: pd.DataFrame,
                    tick: float = 0.05, min_refills: int = 2) -> List[BookEvent]:
    """A level that keeps refilling at the same price while prints keep hitting
    it. The hidden size is proven by fills: the most reliable read here."""
    events = []
    for side in ("bid", "ask"):
        key = "bids" if side == "bid" else "asks"
        tops = [(s["ts"], s[key][0][0], s[key][0][1]) for s in snapshots]
        run_start, refills, shown_max = 0, 0, 0.0
        for k in range(1, len(tops) + 1):
            same = k < len(tops) and abs(tops[k][1] - tops[run_start][1]) < tick / 2
            if same:
                traded = _prints_at(trades, tops[k][1], tops[k - 1][0], tops[k][0], tick / 2)
                # Refill: prints ate at least the shown size, yet the level is still there.
                if traded >= 0.8 * tops[k - 1][2]:
                    refills += 1
                shown_max = max(shown_max, tops[k][2], tops[k - 1][2])
                continue
            if refills >= min_refills:
                px = tops[run_start][1]
                total = _prints_at(trades, px, tops[run_start][0], tops[k - 1][0], tick / 2)
                events.append(BookEvent("iceberg", side, px, tops[k - 1][0],
                                        {"refills": refills, "traded": total,
                                         "max_shown": shown_max,
                                         "hidden_multiple": total / shown_max if shown_max else np.nan}))
            run_start, refills, shown_max = k, 0, 0.0
    return events


def absorption_or_exhaustion(snapshots: Sequence[dict], trades: pd.DataFrame,
                             tick: float = 0.05, heavy_mult: float = 2.0,
                             collapse_ticks: int = 3) -> Optional[BookEvent]:
    """Same tape, opposite conclusions:
    heavy selling into a bid that holds   -> absorption (a buyer is taking supply)
    heavy selling into a bid that collapses level by level -> exhaustion
    (and the mirror for buying into the ask)."""
    if len(snapshots) < 2 or trades.empty:
        return None
    t = classify_aggressor(trades, snapshots)
    t0, t1 = snapshots[0]["ts"], snapshots[-1]["ts"]
    w = t[(t.index > t0) & (t.index <= t1)]
    if w.empty:
        return None
    sells = w.loc[w.side == "sell", "qty"].sum()
    buys = w.loc[w.side == "buy", "qty"].sum()
    first, last = snapshots[0], snapshots[-1]
    if sells >= heavy_mult * max(buys, 1):
        moved = (first["bids"][0][0] - last["bids"][0][0]) / tick
        kind = "exhaustion" if moved >= collapse_ticks else "absorption"
        return BookEvent(kind, "bid", last["bids"][0][0], t1,
                         {"sell_qty": sells, "buy_qty": buys, "bid_moved_ticks": moved})
    if buys >= heavy_mult * max(sells, 1):
        moved = (last["asks"][0][0] - first["asks"][0][0]) / tick
        kind = "exhaustion" if moved >= collapse_ticks else "absorption"
        return BookEvent(kind, "ask", last["asks"][0][0], t1,
                         {"sell_qty": sells, "buy_qty": buys, "ask_moved_ticks": moved})
    return None


def spread_widening(snapshots: Sequence[dict], mult: float = 3.0, window: int = 50) -> List[BookEvent]:
    """Spread jumping well above its recent median: market makers stepping
    back (news, event). A reason to stand aside, not a direction."""
    s = pd.Series([spread(x)["spread"] for x in snapshots],
                  index=[x["ts"] for x in snapshots])
    base = s.rolling(window, min_periods=5).median().shift()
    hits = s[s > mult * base]
    return [BookEvent("spread_widening", "both", float(v), ts, {"baseline": float(base[ts])})
            for ts, v in hits.items()]


# ── Execution gate for the MTF engine ──


def execution_check(snap: dict, side: str, qty: float, max_slippage_bps: float = 5.0,
                    max_spread_bps: float = 3.0) -> Dict[str, object]:
    """Go / no-go on HOW to enter a trade that already has a reason.
    `side` is the order side ("buy" for a long entry)."""
    imp = market_impact(snap, side, qty)
    sp = spread(snap)
    reasons = []
    if imp.unfilled > 0:
        reasons.append(f"visible book can't fill {qty:g}; {imp.unfilled:g} left")
    if imp.filled and imp.slippage_bps > max_slippage_bps:
        reasons.append(f"market order slips {imp.slippage_bps:.1f} bps > {max_slippage_bps}")
    if sp["spread_bps"] > max_spread_bps:
        reasons.append(f"spread {sp['spread_bps']:.1f} bps > {max_spread_bps}: use a limit order")
    return {"ok": not reasons, "order_type": "market" if not reasons else "limit",
            "impact": imp, "spread": sp,
            "max_qty_within_limit": max_size_within(snap, side, max_slippage_bps),
            "reasons": reasons}
