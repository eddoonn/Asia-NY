"""Research-only hourly replays for London and New York. See SESSION_STUDY.md."""
import argparse
import functools
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from backtest import load_data
from backtest_monitor import simulate_exit
from deep_verify import LONDON
from market_calendar import is_open
from strategy import add_atr

ARCHIVE = ("https://huggingface.co/datasets/Rogendo/forex-dukas-copy/resolve/"
           "3507e5e8e906213e1502d45480f60a1cb0104967/data")
SECOND = ("https://huggingface.co/datasets/keeprich/oanda-forex-m30-data/resolve/"
          "3cafafbc12c767d4931080db8164a3cb676b97ea/raw/oanda_m30")
BASE = "London"
NY = "New York"
CANDIDATES = ("Frozen range", "Cost cap", "Confirmation", "Tokyo buffers")
DIAGNOSTIC = "Drop 04 CT"
PERIODS = {"Development": (2015, 2019), "Validation": (2020, 2022),
           "Test": (2023, 2025), "Yahoo": (2026, 2026)}


def prices(folder, name, ticker, yahoo):
    path = folder / (name + ".csv")
    if not path.exists():
        folder.mkdir(parents=True, exist_ok=True)
        if yahoo:
            data = load_data(ticker, None, "60m", start=pd.Timestamp("2025-12-23", tz="UTC"),
                             end=pd.Timestamp("2026-12-23", tz="UTC"))
            data.to_csv(path)
        else:
            response = requests.get(f"{ARCHIVE}/{name}_1H.csv", timeout=90)
            response.raise_for_status()
            path.write_bytes(response.content)
    frame = pd.read_csv(path, index_col=0, float_precision="round_trip")
    frame.index = pd.to_datetime(frame.index, utc=True)
    frame.columns = frame.columns.str.title()
    frame = frame[["Open", "High", "Low", "Close"]]
    frame = frame.loc["2025-12-23":"2026-12-22"] if yahoo else frame.loc["2014-12":"2025"]
    if (frame.empty or not frame.index.is_monotonic_increasing or frame.index.has_duplicates
            or not np.isfinite(frame.values).all() or (frame.Low > frame.High).any()):
        raise ValueError(f"Bad input file {path}")
    return add_atr(frame, 10)


def local(day, hour, zone):
    return (pd.Timestamp(day) + pd.Timedelta(hours=hour)).tz_localize(zone).tz_convert("UTC")


def second_feed(folder, symbol):
    key = f"{symbol[:3]}_{symbol[3:]}".lower()
    path = folder / (key + ".csv")
    if not path.exists():
        folder.mkdir(parents=True, exist_ok=True)
        response = requests.get(f"{SECOND}/{key}_m30_2020-01-01_2026-07-31.csv", timeout=90)
        response.raise_for_status()
        path.write_bytes(response.content)
    df = pd.read_csv(path, index_col="time", parse_dates=True, float_precision="round_trip")
    if not df.index.is_monotonic_increasing or df.index.has_duplicates:
        raise ValueError(f"Invalid timestamps for {key}")
    df = df.loc["2020":"2025", ["open", "high", "low", "close"]]
    hourly = df.resample("h").agg(dict(open="first", high="max", low="min", close="last"))
    hourly = hourly[df.resample("h").size() == 2]
    hourly.columns = hourly.columns.str.title()
    return add_atr(hourly, 10)


@functools.lru_cache(maxsize=10000)
def schedule(day, ny):
    """All boundaries in UTC. Day is a weekday date."""
    if ny:
        return (local(day, 8, "Europe/London"), local(day, 8, "America/New_York"),
                local(day, 12, "America/New_York"), local(day, 16, "America/New_York"))
    chicago = "America/Chicago"
    return (local(day, -7, chicago), local(day, 2, chicago),
            local(day, 8, chicago), local(day, 12, chicago))


def setup(high, low, close, atr, top, bottom, digits, tokyo=False):
    """Return signed direction, stop and target from a completed bar."""
    if not np.isfinite(atr) or atr <= 0:
        return None
    depth, pad = (1., .5) if tokyo else (.5, .25)
    above, below = high >= top + depth * atr, low <= bottom - depth * atr
    if above == below:
        return None
    if above and close < top:
        side, stop, target = -1, high + pad * atr, bottom
    elif below and close > bottom:
        side, stop, target = 1, low - pad * atr, top
    else:
        return None
    stop, target = round(float(stop), digits), round(float(target), digits)
    if side * (close - stop) > 0 and side * (target - close) > 0:
        return side, stop, target


def replay_session(df, symbol, cost, start_year, end_year, ny=False):
    """One trade per symbol, rule and session. Evaluate costs before the next open."""
    idx = df.index
    o, h, l, c, atr = (df[k].to_numpy() for k in ("Open", "High", "Low", "Close", "atr"))
    digits = 3 if symbol.endswith("JPY") else 5
    hour = pd.Timedelta(hours=1)
    variants = (NY,) if ny else (BASE, *CANDIDATES)
    for day in pd.bdate_range(f"{start_year}-01-01", f"{end_year}-12-31").date:
        ref_start, start, end, flat = schedule(day, ny)
        if start > idx[-1] or end <= idx[0]:
            continue
        a, b, z = (int(idx.searchsorted(t)) for t in (ref_start, start, end))
        # The London monitor extends its overnight reference to 05:00 Chicago.
        ref_end = b if ny else int(idx.searchsorted(start + 3 * hour))
        taken = set()
        for i in range(b, z):
            if i + 1 >= z or idx[i + 1] != idx[i] + hour:
                continue
            for rule in variants:
                if rule in taken:
                    continue
                bound = b if rule == "Frozen range" else min(i, ref_end)
                if bound <= a:
                    continue
                top, bottom = h[a:bound].max(), l[a:bound].min()
                signal = setup(h[i], l[i], c[i], atr[i], top, bottom, digits,
                               tokyo=rule == "Tokyo buffers")
                if signal is None:
                    continue
                side, stop, target = signal
                if rule == "Cost cap" and cost > .05 * abs(c[i] - stop):
                    continue
                j = i + 1
                if rule == "Confirmation":
                    if not (bottom < c[j] < top and min(stop, target) < l[j]
                            and h[j] < max(stop, target)):
                        continue
                    j += 1
                    if j >= z or idx[j] != idx[i] + 2 * hour:
                        continue
                if not is_open(idx[j]):
                    continue
                fill = o[j]
                risk = side * (fill - stop)
                if risk <= 0 or side * (target - fill) <= 0:
                    continue
                taken.add(rule)
                ts, price, reason = simulate_exit(df, j, flat, side, stop, target)
                gross = side * (price - fill) / risk
                row = dict(rule=rule, symbol=symbol, side="long" if side == 1 else "short",
                           signal_time=idx[i], entry_time=idx[j], entry=fill,
                           sl=stop, tp=target, exit_time=ts, exit=price, reason=reason,
                           risk_distance=risk, cost=cost, gross_r=gross, cost_r=cost / risk,
                           r=round(gross - cost / risk, 3), double_r=round(gross - 2 * cost / risk, 3))
                yield row
                if rule == BASE and idx[j].tz_convert("America/Chicago").hour != 4:
                    yield dict(row, rule=DIAGNOSTIC)


def metrics(frame):
    returns = frame.r.to_numpy()
    pnl = np.r_[0., returns.cumsum()]
    losses = -returns[returns < 0].sum()
    return dict(trades=len(returns), win_pct=(returns > 0).mean() * 100,
                net_r=returns.sum(), mean_r=returns.mean(), double_r=frame.double_r.sum(),
                gross_r=frame.gross_r.sum(), cost_r=frame.cost_r.sum(),
                profit_factor=returns[returns > 0].sum() / losses if losses else np.nan,
                drawdown_r=(np.maximum.accumulate(pnl) - pnl).max())


def summarize(trades):
    rows = []
    for period, (start, end) in PERIODS.items():
        for name, frame in trades[trades.entry_time.dt.year.between(start, end)].groupby("rule"):
            rows.append(dict(period=period, rule=name, **metrics(frame)))
    return pd.DataFrame(rows)


def select(summary):
    dev = summary[summary.period == "Development"].set_index("rule")
    eligible = dev[dev.index.isin(CANDIDATES) & (dev.trades >= 100)
                   & (dev.net_r > max(0., dev.loc[BASE, "net_r"]))]
    return None if eligible.empty else eligible.net_r.idxmax()


def weekly_check(trades, iterations=10000):
    """Resample whole weeks across all symbols and rules with identical draws."""
    sample = trades[trades.entry_time.dt.year.between(2020, 2025)]
    weeks = sample.pivot_table(index=pd.Grouper(key="entry_time", freq="W-SUN"),
                               columns="rule", values="r", aggfunc="sum", fill_value=0.)
    weeks = weeks.reindex(pd.date_range("2020-01-05", "2026-01-04", freq="W-SUN",
                                        tz="UTC"), fill_value=0.)
    rng = np.random.default_rng(734)
    draws = rng.integers(len(weeks), size=(iterations, len(weeks)))
    base = weeks[BASE].to_numpy()[draws].sum(axis=1)
    rows = []
    for name in weeks:
        sims = weeks[name].to_numpy()[draws].sum(axis=1)
        lo, hi = np.percentile(sims, [2.5, 97.5])
        dlo, dhi = np.percentile(sims - base, [2.5, 97.5])
        part = sample[sample.rule == name]
        leave_out = part.r.sum() - part.groupby("symbol").r.sum().max()
        rows.append(dict(rule=name, **metrics(part), lower=lo, upper=hi,
                         delta_lower=dlo, delta_upper=dhi, worst_leave_one_out=leave_out))
    return pd.DataFrame(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=Path("results/history"))
    parser.add_argument("--yahoo", type=Path, default=Path("results/yahoo"))
    parser.add_argument("--out", type=Path, default=Path("results/study"))
    parser.add_argument("--cross-check", type=Path, help="cache for a second 2020–25 feed")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    records = []
    for yahoo, first, last in [(False, 2015, 2025), (True, 2026, 2026)]:
        for symbol, ticker, cost in LONDON["instruments"]:
            df = prices(args.yahoo if yahoo else args.archive, symbol, ticker, yahoo)
            for ny in (False, True):
                records.extend(replay_session(df, symbol, cost, first, last, ny))
    trades = pd.DataFrame(records).sort_values(["entry_time", "symbol", "rule"])
    summary = summarize(trades)
    checks = weekly_check(trades)
    print("Development selection:", select(summary))
    print(summary.round(3).to_string(index=False))
    print(checks.round(3).to_string(index=False))
    trades.to_csv(args.out / "sessions.csv", index=False)
    summary.round(4).to_csv(args.out / "periods.csv", index=False)
    checks.round(4).to_csv(args.out / "weekly.csv", index=False)
    if args.cross_check:
        other = []
        for symbol, _, cost in LONDON["instruments"]:
            df = second_feed(args.cross_check, symbol)
            for ny in (False, True):
                other.extend(replay_session(df, symbol, cost, 2020, 2025, ny))
        other = pd.DataFrame(other).sort_values(["entry_time", "symbol", "rule"])
        other.to_csv(args.out / "other_feed.csv", index=False)
        second = weekly_check(other)
        print("Secondary quote feed (same dates, no new independent years)")
        print(second.round(3).to_string(index=False))
        second.round(4).to_csv(args.out / "other_weekly.csv", index=False)


if __name__ == "__main__":
    main()
