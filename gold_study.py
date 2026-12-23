"""Chronological gold comparison, independent of broker and notification code."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from gold import COST, gold_sessions


def evaluate(sessions):
    rows = []
    for session in sessions:
        for mode in ("rolling", "fixed"):
            rules = ("base", "trend", "confirmation") if session.minutes <= 5 else ("base", "trend")
            for rule in rules:
                audit = {}
                t = session.replay(mode, rule=rule, audit=audit)
                model = mode if rule == "base" else f"{mode}-{rule}"
                row = dict(date=session.flat.normalize(), model=model, start=session.start,
                           flat=session.flat, ref_high=session.high, ref_low=session.low,
                           reason=audit.get("skip", "no entry"), r=0., optimistic_r=0.)
                if t:
                    if t["reason"] == "eod":
                        raise ValueError(f"Unresolved historical session {session.start}")
                    row.update(t)
                    row["optimistic_r"] = (session.replay(mode, rule=rule, optimistic=True)["r"]
                                           if t["ambiguous"] else t["r"])
                rows.append(row)
    return pd.DataFrame(rows)


def metrics(rows, cost=COST):
    trades = rows.dropna(subset=["entry_time"]) if "entry_time" in rows else rows.iloc[:0]
    r = (trades.gross_r - cost/trades.risk_distance).to_numpy() if len(trades) else np.array([])
    equity = np.cumsum(np.r_[0., r])
    return dict(sessions=len(rows), trades=len(r), wins=int((r>0).sum()),
                win_pct=100*(r>0).mean() if len(r) else np.nan,
                net_r=r.sum(), r_per_trade=r.mean() if len(r) else np.nan,
                r_per_session=r.sum()/len(rows) if len(rows) else np.nan,
                max_drawdown_r=(np.maximum.accumulate(equity)-equity).max(),
                profit_factor=r[r>0].sum()/-r[r<0].sum() if (r<0).any() else np.nan)


def select_candidate(table):
    y = table.date.dt.year
    dev = table[y<=2015].groupby("model").r.mean()
    val = table[(y>=2016) & (y<=2020)].groupby("model").r.mean()
    choices = [m for m in dev.index.intersection(val.index) if "-" in m
               and all(x[m] > max(0, x[m.split("-")[0]]) for x in (dev, val))]
    return max(choices, key=val.get, default=None)


def paired_interval(table, candidate, baseline, seed=2297):
    """Percentile bootstrap for paired net R per eligible session. Resample whole months."""
    x = table.pivot(index="date", columns="model", values="r")
    delta = x[candidate] - x[baseline]
    if delta.isna().any():
        raise ValueError("Session sets differ")
    months = delta.groupby(delta.index.strftime("%Y-%m")).agg(["sum", "size"])
    ix = np.random.default_rng(seed).integers(len(months), size=(10000, len(months)))
    sample = months["sum"].to_numpy()[ix].sum(axis=1) / months["size"].to_numpy()[ix].sum(axis=1)
    return np.quantile(sample, [.025, .975])


def summary(table):
    rows = []
    y = table.date.dt.year
    for name, sample in (("development", table[y<=2015]), ("validation", table[y.between(2016,2020)]),
                         ("holdout", table[y>=2021]), ("all", table)):
        for model, data in sample.groupby("model"):
            rows.append(dict(period=name, model=model, **metrics(data),
                             gross_r=metrics(data, 0.)["net_r"], double_cost_r=metrics(data, 2*COST)["net_r"],
                             optimistic_r=data.optimistic_r.sum(),
                             gap_skips=(data.reason=="opened through trigger").sum()))
    return pd.DataFrame(rows)


def read_bars(path, clock="utc"):
    if path.suffix == ".parquet":
        a = pd.read_parquet(path)
        stamp = a.pop("time" if clock=="broker" else "timestamp")
        if clock=="broker":
            # Secondary archive. Offsets inferred from hourly alignment and Friday closes.
            wall = pd.to_datetime(stamp, unit="s")
            before = wall < pd.Timestamp("2011-05-09")
            central = wall.dt.tz_localize("Europe/Berlin").dt.tz_convert("UTC")
            eastern = wall.dt.tz_localize("Europe/Helsinki").dt.tz_convert("UTC")
            stamp = central.where(before, eastern)
        a.index = pd.DatetimeIndex(stamp).tz_convert("UTC")
        a.columns = a.columns.str.title()
    else:
        if clock != "utc":
            raise ValueError("CSV time must be UTC")
        a = pd.read_csv(path, index_col=0, parse_dates=True, float_precision="round_trip")
    return a[["Open", "High", "Low", "Close"]]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("bars", type=Path, help="UTC OHLC CSV or documented spot parquet")
    p.add_argument("--clock", choices=["utc","broker"], default="utc")
    p.add_argument("--minutes", type=int, choices=[1,5,60], required=True)
    p.add_argument("--since")
    p.add_argument("--until")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--hourly", type=Path, help="Optional longer hourly history for warm-up")
    args = p.parse_args()
    hours = read_bars(args.hourly) if args.hourly else None
    bars = read_bars(args.bars, args.clock)
    since = pd.Timestamp(args.since, tz="UTC") if args.since else None
    until = pd.Timestamp(args.until, tz="UTC") if args.until else None
    if until is not None:
        bars = bars[bars.index < until]
    excluded = {}
    table = evaluate(gold_sessions(bars, args.minutes, since=since, until=until,
                                   hourly=hours, exclusions=excluded))
    if table.empty:
        raise SystemExit("No complete sessions")
    args.out.mkdir(parents=True, exist_ok=True)
    table.to_csv(args.out/"sessions.csv", index=False)
    pd.Series(excluded, name="reason").rename_axis("start").to_csv(args.out/"excluded.csv")
    result = summary(table)
    result.to_csv(args.out/"summary.csv", index=False)
    print(table.date.min(), table.date.max(), "Excluded", len(excluded))
    print(result.round(4).to_string(index=False))
    print("Development and validation selection", select_candidate(table))


if __name__ == "__main__":
    main()
