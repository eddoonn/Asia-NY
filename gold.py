"""Gold-only simulation. All timestamps are UTC bar starts. No broker access."""
from dataclasses import dataclass
import numpy as np
import pandas as pd

from market_calendar import session_windows
from strategy import atr_values

OHLC = ["Open", "High", "Low", "Close"]
HOUR = pd.Timedelta(hours=1)
MINUTE = pd.Timedelta(minutes=1)
COST = .30
RR = .75


def hourly_inputs(bars, *, native=False):
    """Compute true ranges from consecutive traded hours. Index ATR by availability."""
    i = bars.index
    if (not isinstance(i, pd.DatetimeIndex) or str(i.tz) != "UTC" or
            not i.is_monotonic_increasing or not i.is_unique or not len(i)):
        raise ValueError("Expected nonempty, unique, increasing UTC timestamps")
    op, hi, lo, cl = bars[OHLC].to_numpy().T
    if (not all(np.isfinite(x).all() for x in (op, hi, lo, cl)) or
            (lo <= 0).any() or (lo > np.minimum(op, cl)).any() or
            (hi < np.maximum(op, cl)).any()):
        raise ValueError("Invalid OHLC")
    hourly = bars if native else bars.resample("1h").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
    known = pd.Series(atr_values(hourly, 10), index=hourly.index + HOUR)
    known.iloc[:9] = np.nan
    return hourly, known


def _fill(times, prices, flat, rh, rl, risk, cost, rule, trend, optimistic,
          minutes, audit, held=None):
    """Simulate the first crossing only. Prices are never revised after entry."""
    op, hi, lo, cl = prices.T
    n = int(times.searchsorted(flat))
    if held:
        side = held["side"]
        sign = 1 if side == "long" else -1
        entry, distance = held["entry"], held["risk_distance"]
        trigger_time = held["trigger_time"]
        entry_time = held["entry_time"]
        pos = int(times.searchsorted(entry_time))
    else:
        short = hi[:n] >= rh + risk[:n]
        long = lo[:n] <= rl - risk[:n]
        hits = np.flatnonzero(short | long)
        if not len(hits):
            return None
        pos = int(hits[0])
        if short[pos] and long[pos]:
            audit["skip"] = "both directions"
            return None
        sign = 1 if long[pos] else -1
        side = "long" if sign == 1 else "short"
        if rule == "trend" and not sign * trend > 0:
            audit["skip"] = "trend"
            return None
        distance = float(risk[pos])
        entry = (rl if sign > 0 else rh) - sign * distance
        trigger_time = times[pos]
        if sign * (op[pos] - entry) < -1e-9:
            audit["skip"] = "opened through trigger"
            return None
        if rule == "confirmation":
            if minutes not in (1, 5):
                raise ValueError("Confirmation needs 1m or 5m bars")
            # A lost confirmation or a breached original stop cancels the setup.
            while pos < n:
                adverse = lo[pos] if sign > 0 else hi[pos]
                if sign * (adverse - entry) <= -distance:
                    return None
                if (times[pos].minute + minutes) % 5 == 0 and sign * (cl[pos] - entry) > 0:
                    break
                pos += 1
            pos += 1
            if (pos >= n or times[pos] - times[pos-1] != minutes * MINUTE or
                    not 0 < sign * (op[pos] - entry) < RR * distance):
                return None
            entry = float(op[pos])
        entry_time = times[pos]
    sl = entry - sign * distance
    tp = entry + sign * RR * distance
    exit_price = exit_time = None
    reason = "eod"
    ambiguous = False
    for j in range(pos, n):
        low, high = (lo[j], hi[j]) if sign == 1 else (hi[j], lo[j])
        stop = sign * (low - sl) <= 0
        target = sign * (high - tp) >= 0
        first = times[j] == entry_time
        if not first and sign * (op[j] - sl) <= 0:
            exit_price, reason = float(op[j]), "sl"
        elif not first and sign * (op[j] - tp) >= 0:
            exit_price, reason = tp, "tp"
        else:
            unknown = (first and rule != "confirmation" and sign * (op[j]-entry) > 0
                       and sign * (cl[j]-tp) < 0)
            ambiguous |= bool(target and (stop or unknown))
            if stop and not (optimistic and target):
                exit_price, reason = sl, "sl"
            elif target and (optimistic or not unknown):
                exit_price, reason = tp, "tp"
        if exit_price is not None:
            exit_time = times[j]
            break
    if exit_time is None and n < len(times) and times[n] <= flat + 5 * MINUTE:
        exit_price, exit_time, reason = float(op[n]), times[n], "time"
    gross = None if exit_price is None else sign * (exit_price - entry) / distance
    return dict(side=side, trigger_time=trigger_time, entry_time=entry_time,
                entry=float(entry), sl=float(sl), tp=float(tp), risk_distance=distance,
                exit_time=exit_time, exit=exit_price, reason=reason, gross_r=gross,
                r=None if gross is None else gross-cost/distance, ambiguous=ambiguous)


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

    def replay(self, mode="rolling", cost=COST, rule="base", optimistic=False,
               audit=None, held=None):
        if mode not in ("rolling", "fixed") or rule not in ("base", "trend", "confirmation"):
            raise ValueError("Unknown gold model")
        if cost < 0 or not np.isfinite(cost):
            raise ValueError("Expected finite nonnegative cost")
        risk = self.risks if mode == "rolling" else np.full(len(self.times), self.risks[0])
        return _fill(self.times, self.prices, self.flat, self.high, self.low, risk, cost,
                     rule, self.trend, optimistic, self.minutes, {} if audit is None else audit, held)


def replay_session(bars, start, flat, ref_high, ref_low, atr, mode="rolling", cost=COST,
                   *, rule="base", trend=0, minutes=5, optimistic=False):
    """Replay one supplied session. atr timestamps denote when levels become known."""
    data = bars.loc[start:flat+5*MINUTE]
    if data.empty:
        return None
    times = data.index
    risks = atr.reindex(times.floor("h"), method="ffill").to_numpy(dtype=float)
    if not np.isfinite(risks).all() or (risks <= 0).any():
        raise ValueError("Missing or invalid prior ATR")
    return Session(start, flat, times, data[OHLC].to_numpy(), ref_high, ref_low,
                   risks, trend, minutes).replay(mode, cost, rule, optimistic)


def gold_sessions(bars, minutes, *, since=None, until=None, exclusions=None,
                  live=False, exit_hour=None, hourly=None):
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
    ref = hours.loc[((hours.index.hour == 19) | (hours.index.hour == 20)) &
                    (hours.index.minute == 0)]
    ref = ref.loc[counts.reindex(ref.index).values >= max(1, 30 // minutes)]
    ref = ref.groupby(ref.index.normalize()).agg({"High": "max", "Low": "min", "Open": "size"})
    ref = ref.loc[ref.Open == 2]
    prices = bars[OHLC].to_numpy(dtype=float)
    atr = known.to_numpy()
    close = hours.Close.to_numpy()
    first = max(i[0], since - 2*pd.Timedelta(days=1)) if since is not None else i[0]
    end = min(i[-1] + HOUR, until) if until is not None else i[-1] + HOUR
    for start, finish in session_windows(first, end):
        flat = finish - 2*HOUR if exit_hour is None else finish.normalize() + exit_hour*HOUR
        if (since is not None and flat < since) or (until is not None and flat >= until):
            continue
        def skip(reason):
            if exclusions is not None:
                exclusions[start] = reason
        p = ref.index.searchsorted(start.normalize(), side="right") - 1
        if p < 0 or start.normalize() - ref.index[p] >= pd.Timedelta(days=7):
            skip("reference")
            continue
        a = known.index.searchsorted(start, side="right") - 1
        if a < 9 or not np.isfinite(atr[a]) or start-known.index[a] > 4*pd.Timedelta(days=1):
            skip("warmup")
            continue
        left, stop, right = i.searchsorted([start, flat, flat+6*MINUTE])
        if left == stop or (not live and stop == right):
            skip("missing session or cutoff")
            continue
        times = i[left:right]
        if not live:
            count = stop-left
            if (count < .9 * ((flat-start)/(minutes*MINUTE)) or
                    times[0] > start+15*MINUTE or
                    (times[1:]-times[:-1]).max() > max(15, minutes)*MINUTE):
                skip("incomplete")
                continue
        pos = known.index.searchsorted(times, side="right") - 1
        risks = atr[pos].copy()
        if (risks <= 0).any() or not np.isfinite(risks).all():
            skip("ATR")
            continue
        trend = close[a]-close[a-24] if a >= 24 else np.nan
        yield Session(start, flat, times, prices[left:right], float(ref.High.iloc[p]),
                      float(ref.Low.iloc[p]), risks, trend, minutes)
