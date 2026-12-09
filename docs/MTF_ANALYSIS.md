# NEVAREP — Multi-Timeframe Analysis and Technical Studies

This adds two analysis modules to NEVAREP:

- `analysis/mtf.py`: a top-down multi-timeframe (MTF) read that produces a checklist, a trade signal and features for the forecaster.
- `analysis/indicators.py`: the standard Bloomberg chart studies (SMA 50/100/200, RSI, MACD, ATR).

Both are deterministic code. Per the NEVAREP rule, the LLM layer may narrate the MTF report (`report.to_dict()`), but it never makes the trade decision.

## The MTF framework

Analysis always runs from the higher timeframe (HTF) down to the lower timeframe (LTF). A trade is proposed only when every layer agrees.

| Timeframe | Job | How the code decides |
|---|---|---|
| **4H** | Major trend: overall market direction | Structure first: higher highs plus higher lows gives bull, lower highs plus lower lows gives bear. The 20 EMA (price on one side, EMA sloping the same way) breaks ties. If price has lost the EMA against the structure, the result is `range`. |
| **1H** | Key levels: support, resistance and liquidity | 1H swing highs and lows are clustered within 0.15%. Clusters with 2 or more touches (equal highs or lows) and the previous day's high and low (PDH/PDL) are flagged as **liquidity**, where stop orders sit. |
| **15m** | Structure shift | A close beyond the latest confirmed swing is a break. A break in the same direction as the prior bias is a **BOS** (continuation). A break against it is a **CHoCH** (reversal). |
| **5m** | Setup formation | **FVG**: a three-candle gap, where candle 3's low is above candle 1's high (bull), or the mirror for bear. **Order block**: the last opposite-colour candle before a move of at least 1.5 ATR within 3 bars. A zone is dropped once a later close goes through it. |
| **3m** | Precise entry | The latest 3m candle taps a 5m zone in the trend direction and closes as confirmation (a bull close above the previous high, or the mirror). The stop goes 0.25 × ATR(3m) beyond the zone. The target is the nearest 1H level giving **R:R ≥ 2**. |

The checklist in every report:

1. 4H trend defined
2. 1H levels found
3. 15m structure agrees with the 4H trend
4. 5m zone in the trend direction
5. 3m entry with minimum R:R

All thresholds are in `MTFConfig` and should be tuned on training data only.

### No lookahead

At any `asof` time the module uses only **closed** bars:

- HTF bars still in progress are dropped.
- The NSE 13:15 4H bar closes at 15:30, the session end.
- A swing counts only after the `n` bars that confirm it have closed.

`tests/test_mtf.py::test_no_lookahead` checks that adding future data never changes a past report. This makes the module safe to call bar by bar inside the walk-forward backtester.

### Sessions

| Symbol | Session | Bar alignment |
|---|---|---|
| NIFTY, BANKNIFTY | 09:15–15:30 | 4H bars: 09:15, 13:15 |
| CRUDEOIL (MCX) | 09:00–23:30 | 4H bars from 09:00 |

### Usage

```bash
python run.py mtf --csv data/nifty_1m.csv --index NIFTY --asof "2026-12-08 13:33"
```

```python
from analysis.mtf import analyze, load_candles_csv

report = analyze(load_candles_csv("data/nifty_1m.csv"), "NIFTY")
report.checklist    # which layers passed
report.signal       # Signal(direction, entry, stop, target, rr, zone, time) or None
report.features()   # mtf_* numeric features for LightGBM
report.to_dict()    # JSON for storage and LLM narration
```

### Data needed

This needs 1-minute OHLC. NSE bhavcopy is end-of-day only. Possible sources:

- Zerodha Kite historical API, which gives about 60 days of 1m data per request window
- TrueData or GDFL for deeper history and live candles
- MCX via the same vendors for crude

### Honest caveats

- Order blocks and FVGs come from popular "smart money" trading content. They are not proven edges. Treat `mtf_*` as **candidate features**: they go into the forecaster and must pass the walk-forward gate before any signal reaches paper or live trading.
- A 3m entry with a tight stop is sensitive to slippage and brokerage. The backtester must charge real costs per trade.
- Each call to `analyze()` takes about 75 ms on 40 days of 1m data. That's fine for live 3m decisions. For a full backtest, resample once and slice instead of rerunning per bar.

## Bloomberg training manual → NEVAREP

The Bloomberg Terminal training booklet lists the functions analysts rely on. These are the ones that matter for an Indian index and crude system, mapped to NEVAREP modules.

| Bloomberg function | What it does | NEVAREP equivalent | Status |
|---|---|---|---|
| **TECH / G / GP**: SMA 50/100/200, RSI, MACD | Custom technical charts | `analysis/indicators.py` → `standard_studies()` | **Added** |
| Chart timeframes (1m to yearly; 5m, daily, weekly most used) | Multi-period charts | `analysis/mtf.py` resampler (3m, 5m, 15m, 1H, 4H) | **Added** |
| **Event flags on charts** (earnings, news) | Overlay corporate events | Tag MTF reports with the event calendar (expiry, RBI, CPI) | Planned |
| **ECO**: economic calendar, custom calendars | Upcoming releases (CPI, PPI, jobs) | `scrapers/` calendar: RBI policy, India CPI/WPI/IIP, US CPI/FOMC/NFP as `STATIC` inputs | Planned |
| **FOMC / BTMM**: Fed and money markets | Rate decisions, T-bills, 10Y | FRED `US_10Y`/`US_2Y` (in config) plus FOMC dates | Partial |
| **WEI**: world equity indices | Global markets by region | `YF_TICKERS` (S&P, Nasdaq, Nikkei, Hang Seng, DAX, FTSE) → overnight tone feature | Partial |
| **GLCO / CL1 / CO1**: commodities | Crude, gold and metals board | `YF_TICKERS` Brent, gold, copper; add WTI (`CL=F`) and MCX crude | Partial |
| **FXC / FXIP**: currency matrix | Cross rates | `USDINR`, `DXY` in config | Partial |
| **MOST / LVI / MOV**: most active, top movers | Volume and price leaders | Daily movers in NIFTY constituents from CM bhavcopy (breadth feature) | Planned |
| **NSE / TOP / NI ERN**: filtered news | News by topic | Tier 3 news layer (keyword-filtered feeds → structured events) | Planned |
| **EQS / RV / ERN / ANR / OWN / SPLC** | Stock screener and fundamentals | Out of scope for an index/crude engine. Revisit if stock options are added. | — |
| **WB / YAS / SECF**: bonds | Sovereign curves, bond pricing | Only the India 10Y and US yields matter as macro features | Partial |

The useful takeaway from the manual is the **workflow**, not the screens: global board (WEI, GLCO, FXC) → calendar (ECO) → news (TOP) → chart studies (G). NEVAREP's daily pipeline should run in that same order before the open.
