"""FX signal calculation. Trading and session management live in fx_worker."""

import math

import pandas as pd

import discord_style as style
from backtest import load_data
from market_calendar import (
    closure,
    london_hour_window,
    session_hour_window,
    session_window,
    to_ct,
)
from notify import reference_levels
from strategy import add_atr, day_ids, ny_levels

# A window is either a fixed UTC hour pair, or one of the named windows that the
# market calendar resolves for the season. Globex reopens at 17:00 CT, so GLOBEX
# is 22:00-10:00 UTC on CDT and 23:00-11:00 UTC on CST; LONDON is 07:00-13:00 on
# CDT and 08:00-14:00 on CST. Neither is a constant in UTC.
GLOBEX = "globex"
LONDON = "london"

PROFILES = [
    # Tokyo trades the Asia session itself, and references the NY-late window
    # that closed just before it.
    {
        "name": "tokyo",
        "trigger": GLOBEX,
        "reference": (19, 21),
        "entry_buffer": 1.0,
        "wick_buffer": 0.5,
        "pairs": [
            ("USDJPY", "USDJPY=X"),
            ("EURJPY", "EURJPY=X"),
            ("GBPJPY", "GBPJPY=X"),
            ("AUDJPY", "AUDJPY=X"),
        ],
    },
    # London trades the London morning against the overnight Asia range, so its
    # reference window is the same Globex session - and by design it overlaps
    # the trigger window, which is strategy.find_trades' dynamic-reference case.
    {
        "name": "london",
        "trigger": LONDON,
        "reference": GLOBEX,
        "entry_buffer": 0.5,
        "wick_buffer": 0.25,
        "pairs": [
            ("EURUSD", "EURUSD=X"),
            ("GBPUSD", "GBPUSD=X"),
            ("USDJPY", "USDJPY=X"),
        ],
    },
]
STATE = "results/reclaim_session.json"


def resolve_window(value, day=None):
    """`globex`/`london` -> the season-correct UTC hour pair; else literal."""
    if value == GLOBEX:
        return session_hour_window(day)
    if value == LONDON:
        return london_hour_window(day)
    return value


def profile_windows(profile, day=None):
    """(trigger, reference) UTC hour windows for a profile."""
    return (
        resolve_window(profile["trigger"], day),
        resolve_window(profile["reference"], day),
    )


def in_window(now, trigger):
    h = now.hour
    s, e = trigger
    if s <= e:
        return s <= h < e
    return h >= s or h < e


def session_key(now, trigger):
    s, _ = trigger
    if now.hour >= s:
        return str(now.date())
    return str((now - pd.Timedelta(days=1)).date())


def digits(name):
    return 3 if name.endswith("JPY") else 5


def flat_time(key):
    profile, day = key.split(":")
    date = pd.Timestamp(day) + pd.Timedelta(days=int(profile == "tokyo"))
    hour = {"tokyo": 3, "london": 12}[profile]
    return (
        (date + pd.Timedelta(hours=hour))
        .tz_localize("America/Chicago")
        .tz_convert("UTC")
    )


def in_bracket(order, bid, ask):
    lo, hi = (
        (order["sl"], order["tp"])
        if order["side"] == "buy"
        else (order["tp"], order["sl"])
    )
    return 0 < lo < bid <= ask < hi < math.inf


def entry_window(now, close):
    return not closure(now) and pd.Timedelta(minutes=1) <= now - close < pd.Timedelta(
        minutes=10
    )


def check_signal(client, profile, name, sym, risk, now, state, dry, *, bars=None):
    """Only return a candidate. Submission requires the worker's durable reservation."""
    now = pd.Timestamp(now)
    close = now.floor("h")
    trigger, reference = profile_windows(profile, to_ct(now).date())
    expected = close - pd.Timedelta(hours=1)
    if (
        not entry_window(now, close)
        or not in_window(now, trigger)
        or not in_window(expected, trigger)
    ):
        return None
    skey = f"{profile['name']}:{session_key(now, trigger)}"
    if now >= flat_time(skey) or any(
        o["symbol"] == name and (o["skey"] == skey or not o.get("done"))
        for o in state["orders"]
    ):
        return None
    df = load_data(sym, "10d", "60m") if bars is None else bars
    if not df.index.is_monotonic_increasing or not df.index.is_unique:
        return None
    df = df.loc[:expected].copy()
    if len(df) < 2 or df.index[-1] != expected:
        return None
    add_atr(df, 10)
    bar = df.iloc[-1]
    df_lvl = df.iloc[:-1]
    idx_lvl = df_lvl.index
    levels = ny_levels(
        idx_lvl,
        df_lvl["High"].values,
        df_lvl["Low"].values,
        reference,
        opens=df_lvl["Open"].values,
        closes=df_lvl["Close"].values,
    )
    if profile["trigger"] == GLOBEX:
        window = session_window(now)
        ref = reference_levels(levels, idx_lvl, window) if window else None
    else:
        ref = levels.get(int(day_ids(pd.DatetimeIndex([now]))[0]))
    if ref is None:
        return None
    rh, rl = ref[0], ref[1]

    bar_h, bar_l, bar_c = (float(bar[k]) for k in ("High", "Low", "Close"))
    atr = float(df["atr"].iloc[-1])
    buf = float(profile.get("entry_buffer", 1.0)) * atr
    wick_buf = float(profile.get("wick_buffer", 0.25))

    side = sl = tp = None
    if bar_h >= rh + buf and bar_c < rh:
        side = "sellShort"
        sl = bar_h + wick_buf * atr
        tp = rl
    elif bar_l <= rl - buf and bar_c > rl:
        side = "buy"
        sl = bar_l - wick_buf * atr
        tp = rh
    if side is None:
        return None

    if not (math.isfinite(atr) and atr > 0 and math.isfinite(risk) and risk > 0):
        return None
    order = dict(
        symbol=name,
        skey=skey,
        profile=profile["name"],
        side=side,
        entry=bar_c,
        sl=round(float(sl), digits(name)),
        tp=round(float(tp), digits(name)),
        risk_amount=risk,
        close=close.isoformat(),
        dry=dry,
    )
    return order if in_bracket(order, bar_c, bar_c) else None


def sweep_embed(signals, risk):
    """Render only broker-confirmed executions. A submitted order is insufficient."""
    fields = []
    for o in signals:
        if (
            o.get("dry")
            or not o.get("confirmed")
            or not o.get("position_id")
            or not o.get("fill")
        ):
            continue
        d = digits(o["symbol"])
        side = "BUY" if o["side"] == "buy" else "SELL"
        label = " · partial" if o.get("partial") else ""
        fields.append(
            {
                "name": f"{o['profile']} · {o['symbol']} {side}{label}",
                "inline": True,
                "value": f"Filled {o['fill']:.{d}f}\nSL {o['sl']:.{d}f} · TP {o['tp']:.{d}f}",
            }
        )
    if not fields:
        return None
    return {
        "title": style.title("FX demo", "FILLED"),
        "color": style.BLUE,
        "description": "eToro confirmed the execution.",
        "fields": fields,
        "footer": {"text": f"eToro demo · planned risk {risk:.2f} USD per order"},
    }


if __name__ == "__main__":
    from fx_worker import main

    main()
