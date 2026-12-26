"""Combined GOLD forward-test rules, shared with the 2026 replay by extraction."""

from dataclasses import dataclass
from typing import NamedTuple

import numpy as np
import pandas as pd

from market_calendar import closures_between, session_windows
from strategy import atr_values

OHLC = ["Open", "High", "Low", "Close"]
HOUR = pd.Timedelta(hours=1)
MINUTE = pd.Timedelta(minutes=1)


def hourly_inputs(bars, *, native=False):
    """Compute true ranges from consecutive traded hours. Index ATR by availability."""
    i = bars.index
    if (
        not isinstance(i, pd.DatetimeIndex)
        or str(i.tz) != "UTC"
        or not i.is_monotonic_increasing
        or not i.is_unique
        or not len(i)
    ):
        raise ValueError("Expected nonempty, unique, increasing UTC timestamps")
    op, hi, lo, cl = bars[OHLC].to_numpy().T
    if (
        not all(np.isfinite(x).all() for x in (op, hi, lo, cl))
        or (lo <= 0).any()
        or (lo > np.minimum(op, cl)).any()
        or (hi < np.maximum(op, cl)).any()
    ):
        raise ValueError("Invalid OHLC")
    hourly = (
        bars
        if native
        else bars.resample("1h")
        .agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"})
        .dropna()
    )
    known = pd.Series(atr_values(hourly, 10), index=hourly.index + HOUR)
    known.iloc[:9] = np.nan
    return hourly, known


@dataclass
class Session:
    start: pd.Timestamp
    flat: pd.Timestamp
    times: pd.DatetimeIndex
    prices: np.ndarray
    high: float
    low: float
    risks: np.ndarray
    trend: float
    minutes: int


def gold_sessions(
    bars,
    minutes,
    *,
    since=None,
    until=None,
    exclusions=None,
    live=False,
    exit_hour=None,
    hourly=None,
):
    """Build comparable sessions. Date bounds apply to the cutoff, end exclusive.

    The quality screen is shared by all models. Historical gaps are never filled
    with synthetic prices. Live callers supply only completed bars.
    """
    if minutes not in (1, 5, 60):
        raise ValueError("Expected 1m, 5m or 60m")
    i = bars.index
    # A few Yahoo holiday daytime hours begin at :30. Retain their actual close
    # time for ATR and never include partial hours in the reference.
    if minutes != 60 and not i.equals(i.floor(f"{minutes}min")):
        raise ValueError("Bar not aligned to interval")
    hours, known = hourly_inputs(bars, native=minutes == 60)
    counts = bars.Close.resample("1h").size()
    if hourly is not None:
        hours, known = hourly_inputs(hourly, native=True)
        counts = hourly.Close.resample("1h").size() * (60 // minutes)
    # Require both hours of the reference on one date. Never combine two days.
    ref = hours.loc[
        ((hours.index.hour == 19) | (hours.index.hour == 20))
        & (hours.index.minute == 0)
    ]
    ref = ref.loc[counts.reindex(ref.index).values >= max(1, 30 // minutes)]
    ref = ref.groupby(ref.index.normalize()).agg(
        {"High": "max", "Low": "min", "Open": "size"}
    )
    ref = ref.loc[ref.Open == 2]
    prices = bars[OHLC].to_numpy(dtype=float)
    atr = known.to_numpy()
    close = hours.Close.to_numpy()
    first = max(i[0], since - 2 * pd.Timedelta(days=1)) if since is not None else i[0]
    end = min(i[-1] + HOUR, until) if until is not None else i[-1] + HOUR
    for start, finish in session_windows(first, end):
        flat = (
            finish - 2 * HOUR
            if exit_hour is None
            else finish.normalize() + exit_hour * HOUR
        )
        if (since is not None and flat < since) or (
            until is not None and flat >= until
        ):
            continue

        def skip(reason):
            if exclusions is not None:
                exclusions[start] = reason

        p = ref.index.searchsorted(start.normalize(), side="right") - 1
        if p < 0 or start.normalize() - ref.index[p] >= pd.Timedelta(days=7):
            skip("reference")
            continue
        a = known.index.searchsorted(start, side="right") - 1
        if (
            a < 9
            or not np.isfinite(atr[a])
            or start - known.index[a] > 4 * pd.Timedelta(days=1)
        ):
            skip("warmup")
            continue
        left, stop, right = i.searchsorted([start, flat, flat + 6 * MINUTE])
        if left == stop or (not live and stop == right):
            skip("missing session or cutoff")
            continue
        times = i[left:right]
        if not live:
            count = stop - left
            if (
                count < 0.9 * ((flat - start) / (minutes * MINUTE))
                or times[0] > start + 15 * MINUTE
                or (times[1:] - times[:-1]).max() > max(15, minutes) * MINUTE
            ):
                skip("incomplete")
                continue
        pos = known.index.searchsorted(times, side="right") - 1
        risks = atr[pos].copy()
        if (risks <= 0).any() or not np.isfinite(risks).all():
            skip("ATR")
            continue
        trend = close[a] - close[a - 24] if a >= 24 else np.nan
        yield Session(
            start,
            flat,
            times,
            prices[left:right],
            float(ref.High.iloc[p]),
            float(ref.Low.iloc[p]),
            risks,
            trend,
            minutes,
        )


class Quote(NamedTuple):
    side: str
    hour: int
    entry: float
    sl: float
    tp: float
    status: str


def advance(q, hour, high, low, risk, rh, rl):
    """Legacy hourly state only. A CLOSED status never books follower P&L."""
    if q is None:
        if not np.isfinite(risk) or risk <= 0:
            return None
        short, long = high >= rh + risk, low <= rl - risk
        if short == long:
            return None
        sign = 1 if long else -1
        entry = rl - risk if long else rh + risk
        q = Quote(
            "long" if long else "short",
            hour,
            entry,
            entry - sign * risk,
            entry + sign * 0.75 * risk,
            "ENTRY",
        )
    if q.status == "CLOSED":
        return q
    if low <= min(q.sl, q.tp) or high >= max(q.sl, q.tp):
        return q._replace(status="CLOSED")
    return q


def workflow(start):
    """Old UTC cron, restricted to the ten hours before the stated flat time."""
    polls = {22 * 60 + 10, 8 * 60 + 10, 9 * 60 + 10}
    polls.update(range(23 * 60, 24 * 60, 15))
    polls.update(range(0, 9 * 60, 15))
    offsets = [(p - start.hour * 60) % 1440 for p in polls]
    return sorted(k for k in offsets if k < 600)


class Archive:
    def __init__(self, bars, minutes, hourly=None):
        self.minutes = minutes
        h, atr = hourly_inputs(
            bars if hourly is None else hourly,
            native=hourly is not None or minutes == 60,
        )
        self.stamps = h.index
        self.values = h[OHLC].to_numpy(dtype=float)
        self.atr = atr.to_numpy()
        prev = h.Close.shift()
        tr = pd.concat(
            [h.High - h.Low, (h.High - prev).abs(), (h.Low - prev).abs()], axis=1
        )
        self.nine = tr.max(axis=1).rolling(9).sum().to_numpy()
        # The legacy code accepts even one of the two reference hours.
        ref = h[h.index.hour.isin([19, 20])]
        ref = ref.groupby(ref.index.normalize()).agg({"High": "max", "Low": "min"})
        self.days = ref.index
        self.refs = ref.to_numpy()

    def session(self, session):
        return Book(self, session)


class Book:
    """Completed prefixes plus cumulative intrahour ranges. Indexed in minutes after open."""

    def __init__(self, archive, session):
        s = self.s = session
        self.minute = np.asarray((s.times - s.start) / MINUTE, dtype=int)
        ref_pos = archive.days.searchsorted(s.start.normalize(), side="right") - 1
        if ref_pos < 0 or s.start.normalize() - archive.days[ref_pos] >= 7 * 24 * HOUR:
            raise ValueError("Missing legacy reference")
        self.rh, self.rl = archive.refs[ref_pos]
        self.prefix = [None]
        self.count = [0]
        self.prev, self.tr9 = [], []
        self.high = np.empty(len(s.times))
        self.low = np.empty(len(s.times))
        edges = np.arange(0, 601, 60)
        pos = archive.stamps.searchsorted(s.start + edges * MINUTE)
        bars = self.minute.searchsorted(edges)
        self.left = bars
        for j, i in enumerate(pos[:-1]):
            if i < 9:
                raise ValueError("Missing hourly warmup")
            self.prev.append(archive.values[i - 1, 3])
            self.tr9.append(archive.nine[i - 1])
            a, b = bars[j : j + 2]
            self.high[a:b] = np.maximum.accumulate(s.prices[a:b, 1])
            self.low[a:b] = np.minimum.accumulate(s.prices[a:b, 2])
            state = self.prefix[-1]
            n = self.count[-1]
            for k in range(i, pos[j + 1]):
                if archive.stamps[k].minute:
                    raise ValueError("Unexpected partial session hour")
                state = advance(
                    state, j, *archive.values[k, 1:3], archive.atr[k], self.rh, self.rl
                )
                n += 1
            self.prefix.append(state)
            self.count.append(n)

    def snapshot(self, visible):
        """Only candles ending by visible are known. No unresolved trade is a fill."""
        if visible < 60 or visible > 600:
            return None
        j, part = divmod(int(visible), 60)
        state = self.prefix[j]
        count = self.count[j]
        if part:
            last = self.minute.searchsorted(visible - self.s.minutes, side="right") - 1
            if last >= self.left[j]:
                hi, lo = self.high[last], self.low[last]
                tr = max(hi, self.prev[j]) - min(lo, self.prev[j])
                state = advance(
                    state, j, hi, lo, (self.tr9[j] + tr) / 10, self.rh, self.rl
                )
                count += 1
        return state if count >= 2 else None


def trigger_posts(book, polls, lag=10):
    """Replay one trigger writer's dedup key within the pre-cutoff window."""
    previous = None
    for offset in sorted(polls):
        if not 0 <= offset < 600:
            continue
        q = book.snapshot(offset - lag)
        if q is None:
            continue
        key = (q.side, q.hour, f"{q.entry:.2f}")
        if key != previous:
            previous = key
            yield offset, q


def market_hours(x):
    """Preserve original session and hourly ATR windows even if broker trades weekends."""
    at = x.index.tz_convert("America/Chicago")
    hour = at.hour
    day = at.weekday
    mask = (
        ((day < 4) & (hour != 16))
        | ((day == 4) & (hour < 16))
        | ((day == 6) & (hour >= 17))
    )
    for start, end, _ in closures_between(x.index[0], x.index[-1]):
        mask &= ~((x.index >= start) & (x.index < end))
    return x.loc[mask]


def cents(x):
    return float(f"{x:.2f}")


def offered_rr(side, price, stop, target):
    """Reward per unit of risk on an executable quote with fixed alert levels."""
    if side not in ("long", "short"):
        raise ValueError("Invalid side")
    sign = 1 if side == "long" else -1
    reward, risk = sign * (target - price), sign * (price - stop)
    if not (reward > 0 and risk > 0 and np.isfinite(reward + risk)):
        raise ValueError("Invalid order levels")
    return reward / risk
