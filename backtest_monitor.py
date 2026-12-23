"""Replay the scheduled FX signal checks without broker or Discord calls.

Use a completed hour for the signal and the next open as a fill proxy. Exit the
remaining position at the open of the scheduled flat hour. Attached stops and
targets are active immediately, with the stop first on ambiguous hourly bars.
"""
import argparse
import os
from pathlib import Path

import pandas as pd

from backtest import load_data
from deep_verify import LONDON, TOKYO
from end_session import flat_hour
from market_calendar import is_open
from reclaim_monitor import PROFILES, active_windows, check_signal, session_key
from strategy import summarize


def simulate_exit(df, start, deadline, direction, stop, target):
    for i in range(start, len(df)):
        bar = df.iloc[i]
        if bar.name >= deadline:
            return bar.name, bar.Open, "time"
        if (bar.Low <= stop if direction == 1 else bar.High >= stop):
            return bar.name, stop, "sl"
        if (bar.High >= target if direction == 1 else bar.Low <= target):
            return bar.name, target, "tp"
    return df.index[-1], df.Close.iloc[-1], "eod"


def replay(df, profile, name, symbol, cost, year):
    previous = None
    for i, now in enumerate(df.index):
        if now.year != year or not is_open(now):
            continue
        windows = active_windows(profile, now)
        if not windows:
            continue
        key = session_key(now, windows[0])
        if key == previous:
            continue
        signal = check_signal(None, profile, name, symbol, 100, now, {"orders": []},
                              dry=True, bars=df.iloc[max(0, i - 240):i])
        if not signal:
            continue
        stop, target, fill = signal["sl"], signal["tp"], df.Open.iloc[i]
        direction = 1 if signal["side"] == "buy" else -1
        risk = direction * (fill - stop)
        if risk <= 0 or direction * (target - fill) <= 0:
            continue
        previous = key
        deadline = now.normalize() + pd.Timedelta(hours=flat_hour(profile["name"], now))
        if deadline <= now:
            deadline += pd.Timedelta(days=1)
        ts, price, reason = simulate_exit(df, i, deadline, direction, stop, target)
        yield dict(profile=profile["name"], symbol=name, side="long" if direction == 1 else "short",
                   entry_time=now, entry=fill, sl=stop, tp=target, exit_time=ts, exit=price,
                   reason=reason, cost=cost, risk_distance=risk,
                   r=round((direction * (price - fill) - cost) / risk, 3))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--until", help="exclusive UTC cutoff, defaults to today at 00:00 UTC")
    args = parser.parse_args()
    end = pd.to_datetime(args.until, utc=True) if args.until else pd.Timestamp.now(tz="UTC").normalize()
    start = end - pd.Timedelta(days=365)
    os.environ["SKIP_SUNDAY"] = "1"  # scheduled workflow setting
    costs = {name: cost for cfg in (TOKYO, LONDON) for name, _, cost in cfg["instruments"]}
    data, trades = {}, []
    for profile in PROFILES:
        for name, symbol in profile["pairs"]:
            if symbol not in data:
                data[symbol] = load_data(symbol, None, "60m", start=start, end=end)
            trades.extend(replay(data[symbol], profile, name, symbol, costs[name],
                                 (end - pd.Timedelta(seconds=1)).year))
    trades.sort(key=lambda t: (t["entry_time"], t["profile"], t["symbol"]))
    print(summarize(trades))
    Path("results").mkdir(exist_ok=True)
    pd.DataFrame(trades).to_csv("results/monitor_trades.csv", index=False)


if __name__ == "__main__":
    main()
