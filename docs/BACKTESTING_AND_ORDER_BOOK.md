# NEVAREP — Backtesting and Order Book

These two modules come from the Agora Circle *Backtesting Starter Guide* and *How to Read an Order Book*.

- `backtest/engine.py`: a System Card driven backtester with costs, the guide's metrics and automatic red flags.
- `analysis/orderbook.py`: market-depth reads, coded to their honest meaning. It's mainly an execution gate.

## 1. Backtesting

### The System Card

The guide's first rule is that a system has to be written as rules clear enough that two people make the same call. In NEVAREP the card is a dataclass (`SystemCard`). Every field is a setting, and nothing is implied.

**The MTF strategy as a System Card (defaults):**

| Field | Value |
|---|---|
| Instrument | NIFTY futures (BANKNIFTY, CRUDEOIL supported) |
| Decision timeframe | 3-minute closes |
| Setup / filter | 4H trend defined, 15m structure agrees, 5m OB/FVG in trend direction |
| Long entry | 3m candle taps a bull zone and closes above the previous high |
| Short entry | Mirror of long |
| Stop-loss | 0.25 × ATR(3m) beyond the zone |
| Target | Nearest 1H level with R:R ≥ 2 |
| Breakeven | Off (`breakeven_at_r=1.0` turns it on) |
| Entry window | 09:20–14:30 |
| Time exit | 15:15 |
| Max trades per day | 2 |
| Position size | 1% of equity at risk, in whole lots (`lot_size=65`; check NSE's current size) |
| Costs | ₹20 per order + 1 point slippage per side + 0.03% of turnover per side (STT, exchange, stamp, GST approximation; **verify current rates**) |
| Test period | At least 2 years |

### How the tricky cases are handled

The guide asks for these to be stated up front.

- **Stop and target in the same 1m candle:** the stop wins. This is the conservative choice.
- **Gap through the stop:** the trade fills at the candle's open, so it can lose more than 1R.
- **Signal on the last candle of the window or day:** ignored. Fills always happen on the *next* candle's open, never at the signal close.
- **Data ends before the time exit:** the trade closes at the last candle and is labelled as such.

### Results

`run_backtest()` reports results for all trades, the **train** part (first 70% of dates) and the **test** part (last 30%, the "final exam").

Metrics: total trades, win rate, average win and loss, profit factor, net profit, max drawdown, max consecutive losses, average R, and total costs. The trade log has entry and exit times, side, prices, P&L, costs, R multiple, exit reason and signal reason.

**Automatic red flags:**

- Fewer than 30 trades means don't trust the result. Fewer than 100 means the sample is still small.
- Costs set to zero.
- Profit factor above 3, which suggests lookahead or overfitting.
- Max drawdown above 25%.
- Profitable on train but losing on test, which suggests overfitting.
- Test period shorter than 2 years.

```bash
python run.py backtest --csv data/nifty_1m.csv --index NIFTY --stride 1
# trade log + equity curve → data/backtests/
```

`--stride N` asks for a signal only every Nth 3m bar. It's faster and fine for a rough scan, but use `1` for real results.

### What the first runs already show

With tight MTF stops (about 15–20 NIFTY points) and 1% risk sizing, **costs are close to the size of a full 1R loss.** The engine shows this in the `costs` column of every trade. The order-book module helps decide between limit and market entries, and the cost assumptions must be checked before believing any result.

### What stays manual

Bar Replay practice and the four-question journal from the guide are human routines, and the code doesn't replace them. Use TradingView's Bar Replay on the same days as the trade log, and compare what you would have done with what the engine did.

## 2. Order book

> The book shows intent that can be cancelled, not commitment. Read depth together with trades, never alone.

| Function | What it reads | Honest use |
|---|---|---|
| `depth_imbalance(snap, 5)` | Top-5 bid size vs ask size | Weak. It flips in seconds and is easy to fake. Log it as a feature, but don't trade on it. |
| `spread(snap)`, `spread_widening(snaps)` | Spread, and jumps above its recent median | Market makers stepping back (news or event). A reason to stand aside. |
| `market_impact(snap, side, qty)` | Walks the visible book: average fill, worst price, slippage | **Core execution read.** Size off what actually rests in the book. |
| `max_size_within(snap, side, bps)` | Largest market order within a slippage limit | Position cap for thin books. |
| `detect_pulled_liquidity(snaps, trades)` | Large level vanishes near price with no prints | Spoof or moved order. No print means no proof. |
| `detect_icebergs(snaps, trades)` | Level keeps refilling while prints hit it | **The most reliable pattern here**, because fills prove the size. |
| `absorption_or_exhaustion(snaps, trades)` | Heavy selling into a bid that holds, or that collapses | Absorption means a buyer is taking supply. Exhaustion is the opposite reading of the same tape. |
| `classify_aggressor(trades, snaps)` | Buyer- or seller-initiated prints (quote rule, then tick rule) | Needed when the feed doesn't tag the aggressor. |
| `execution_check(snap, side, qty)` | Go/no-go and market vs limit order | The gate between an MTF signal and order placement. |

### Where it fits

```
MTF engine (has a reason to trade)
      │ signal: long, entry, stop, target, qty
      ▼
orderbook.execution_check()  →  market order, limit order, or reduce size
      │
      ▼
paper / live order
```

The book decides **how** to enter, not **whether** to enter. Icebergs and absorption at an MTF zone can be logged as confirmation features for the forecaster. Like every feature, they must earn their place in walk-forward validation.

### Data

Order-book reads need live depth snapshots plus trade prints.

- Zerodha Kite WebSocket in "full" mode gives 5-level depth.
- TrueData or GDFL give 20-level depth.

Even 20 levels miss undisclosed queued orders, so every read is on a partial book. Historical depth is rarely available, so these features can only be backtested on depth that NEVAREP records itself, starting now.
