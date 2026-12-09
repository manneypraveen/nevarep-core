"""NEVAREP CLI entry point."""

import argparse
from datetime import datetime


def main():
    parser = argparse.ArgumentParser(
        description="NEVAREP — Indian Financial Intelligence Engine",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Commands:
  backfill     Run full historical data backfill
  daily        Run daily pipeline (all 4 jobs)
  predict      Generate today's prediction
  backtest     Run walk-forward backtest
  quality      Run data quality checks
  mtf          Multi-timeframe analysis on 1m candles (--csv)
        """,
    )
    parser.add_argument("command", choices=[
        "backfill", "daily", "predict", "backtest", "quality", "mtf",
    ])
    parser.add_argument("--start", type=str, help="Start date YYYY-MM-DD")
    parser.add_argument("--end", type=str, help="End date YYYY-MM-DD")
    parser.add_argument("--index", type=str, default="NIFTY",
                        help="Index: NIFTY, BANKNIFTY, SENSEX, CRUDEOIL")
    parser.add_argument("--csv", type=str, help="1m candles CSV (for mtf)")
    parser.add_argument("--asof", type=str, help="Analyse as of 'YYYY-MM-DD HH:MM'")

    args = parser.parse_args()

    if args.command == "backfill":
        print("🚀 Starting NEVAREP historical backfill...")
        print("   This will take several hours.")
        # TODO: Import and run backfill pipeline
    elif args.command == "daily":
        print("📊 Running NEVAREP daily pipeline...")
        # TODO: Import and run daily orchestrator
    elif args.command == "predict":
        print("🔮 Generating today's prediction...")
        # TODO: Import and run prediction engine
    elif args.command == "backtest":
        print("📈 Running walk-forward backtest...")
        # TODO: Import and run backtester
    elif args.command == "quality":
        print("✅ Running data quality checks...")
        # TODO: Import and run quality monitor
    elif args.command == "mtf":
        run_mtf(args)


def run_mtf(args):
    """Top-down 4H → 1H → 15m → 5m → 3m read on a 1m candle file."""
    import json
    import pandas as pd
    from analysis.mtf import analyze, load_candles_csv

    if not args.csv:
        raise SystemExit("mtf needs --csv path/to/1m_candles.csv")
    df = load_candles_csv(args.csv)
    asof = pd.Timestamp(args.asof) if args.asof else None
    report = analyze(df, args.index, asof=asof)
    print(json.dumps(report.to_dict(), indent=2, default=str))


if __name__ == "__main__":
    main()
