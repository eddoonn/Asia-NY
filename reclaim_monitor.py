import math
import os
from datetime import datetime, timezone

import discord_style as style

import pandas as pd

from backtest import load_data
from config import load_env
from market_calendar import (closure, london_hour_window, session_exit_hour,
                             session_hour_window, session_window, to_ct)
from notify import load_webhook, reference_levels, send
from order_state import RECLAIM, read_orders, save_orders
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
    {"name": "tokyo", "trigger": GLOBEX, "reference": (19, 21),
     "entry_buffer": 1.0, "wick_buffer": 0.5,
     "pairs": [("USDJPY", "USDJPY=X"), ("EURJPY", "EURJPY=X"),
               ("GBPJPY", "GBPJPY=X"), ("AUDJPY", "AUDJPY=X")]},
    # London trades the London morning against the overnight Asia range, so its
    # reference window is the same Globex session - and by design it overlaps
    # the trigger window, which is strategy.find_trades' dynamic-reference case.
    {"name": "london", "trigger": LONDON, "reference": GLOBEX,
     "entry_buffer": 0.5, "wick_buffer": 0.25,
     "pairs": [("EURUSD", "EURUSD=X"), ("GBPUSD", "GBPUSD=X"),
               ("USDJPY", "USDJPY=X")]},
]



def resolve_window(value, day=None):
    """`globex`/`london` -> the season-correct UTC hour pair; else literal."""
    if value == GLOBEX:
        return session_hour_window(day)
    if value == LONDON:
        return london_hour_window(day)
    return value


def parse_as_of(value):
    """`--as-of` -> tz-aware UTC datetime; None -> the wall clock."""
    if not value:
        return datetime.now(timezone.utc)
    ts = pd.Timestamp(value)
    return (ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")).to_pydatetime()


def profile_windows(profile, day=None):
    """(trigger, reference) UTC hour windows for a profile."""
    return (resolve_window(profile["trigger"], day),
            resolve_window(profile["reference"], day))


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


def active_windows(profile, now):
    trigger, reference = profile_windows(profile, day=to_ct(now).date())
    if not in_window(now, trigger):
        return None
    if profile["trigger"] == GLOBEX:
        window = session_window(now)
        if window is None or session_exit_hour(now) <= now.hour < trigger[1]:
            return None
        if os.environ.get("SKIP_SUNDAY") == "1" and to_ct(window[0]).weekday() == 6:
            return None
    return trigger, reference


def reference_for(profile, levels, idx, now):
    """The sweep level set this profile should be trading against."""
    if profile["trigger"] == GLOBEX:
        # Same rule as strategy.find_trades: the reference window must have
        # closed before the session's first bar, so a half-formed Asia range
        # can never be armed against.
        window = session_window(now)
        return None if window is None else reference_levels(levels, idx, window)
    # London deliberately references the Asia range while it is still forming
    # (find_trades' dynamic reference), so key it on the most recent day id.
    cur_id = int(day_ids(idx)[-1])
    return levels.get(cur_id)


def check_signal(client, profile, name, sym, risk, now, state, dry, *, bars=None):
    windows = active_windows(profile, now)
    if not windows:
        return None
    trigger, reference = windows
    skey = f"{profile['name']}:{session_key(now, trigger)}"
    if any((o.get("profile") == profile["name"] or o.get("skey") == skey) and o["symbol"] == name
           for o in state["orders"]):
        return None
    df = load_data(sym, "10d", "60m") if bars is None else bars
    # The only candidate is the bar that just closed. Never replay a stale
    # signal or include an incomplete or future candle in the reference.
    expected = pd.Timestamp(now).floor("h") - pd.Timedelta(hours=1)
    df = df.loc[:expected].copy()
    if len(df) < 2 or df.index[-1] != expected or not in_window(expected, trigger):
        return None
    add_atr(df, 10)
    bar = df.iloc[-1]
    bar_ts = df.index[-1]

    df_lvl = df.iloc[:-1]
    idx_lvl = df_lvl.index
    levels = ny_levels(idx_lvl, df_lvl["High"].values, df_lvl["Low"].values, reference,
                       opens=df_lvl["Open"].values, closes=df_lvl["Close"].values)
    ref = reference_for(profile, levels, idx_lvl, now)
    if ref is None:
        return None
    rh, rl = ref[0], ref[1]

    bar_h, bar_l, bar_c = (float(bar[k]) for k in ("High", "Low", "Close"))
    atr = float(df["atr"].iloc[-1])
    buf = float(profile.get("entry_buffer", 1.0)) * atr
    wick_buf = float(profile.get("wick_buffer", 0.25))

    if not math.isfinite(atr) or atr <= 0 or (bar_h >= rh + buf and bar_l <= rl - buf):
        return None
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

    jpy = name.endswith("JPY")
    digits = 3 if jpy else 5
    sl, tp = round(sl, digits), round(tp, digits)
    if not (sl < bar_c < tp if side == "buy" else tp < bar_c < sl):
        return None
    risk_dist = abs(sl - bar_c)
    units = round(risk * bar_c / risk_dist, 2) if jpy else round(risk / risk_dist, 4)
    order = {"symbol": name, "skey": skey, "profile": profile["name"],
             "side": side, "entry": bar_c, "sl": sl, "tp": tp, "units": units,
             "risk_amount": risk, "bar_time": bar_ts.isoformat()}
    if dry:
        return dict(order, dry=True)
    print(f"[{profile['name']}] {name}: {side} on {bar_ts} - entry ~{bar_c:.5f} "
          f"SL {sl:.5f} TP {tp:.5f} | window {trigger[0]:02d}-{trigger[1]:02d} UTC")
    instrument_id = client.resolve(name)["instrumentId"]
    response = client.place_market(instrument_id, side, units, sl, tp, leverage=10)
    if not response.get("orderId"):
        raise RuntimeError("No order ID returned. Reconcile with the broker before retrying.")
    return dict(order, order_id=response["orderId"], reference_id=response.get("referenceId"),
                instrument_id=instrument_id)


def sweep_embed(signals, risk):
    """The "n orders submitted" message: one field per leg, profile named."""
    opened = [o for o in signals if not o.get("dry")]
    fields = [{"name": f"{o['profile']} · {o['symbol']} {o['side'].upper()}",
               "inline": True,
               "value": f"Signal {o['entry']:.5f}\nSL {o['sl']:.5f} · TP {o['tp']:.5f}"}
              for o in opened]
    names = sorted({o["profile"] for o in opened})
    windows = " · ".join(
        f"{p['name']} {profile_windows(p)[0][0]:02d}-{profile_windows(p)[0][1]:02d} UTC"
        for p in PROFILES if p["name"] in names)
    return {
        "title": style.title(f"{len(fields)} orders submitted"),
        "color": style.BLUE,
        "description": "Hourly reclaim confirmed. Fill prices pending.",
        "fields": fields,
        "footer": {"text": style.rule("eToro " + os.getenv("ETORO_MODE", "demo"), windows, f"risk {risk:.0f}/trade")},
    }


def main():
    import argparse

    p = argparse.ArgumentParser(description="Hourly sweep-reclaim monitor (Tokyo + London)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true", help="accepted for compatibility, session checks always apply")
    p.add_argument("--as-of", default=None,
                   help="pin the clock to this UTC timestamp (ISO-8601); for tests/backfill")
    args = p.parse_args()

    load_env()
    now = parse_as_of(args.as_of)

    block = closure(now)
    if block is not None:
        print(f"DRYRUN BLOCKED market closed - {block.name}, reopens "
              f"{block.until:%Y-%m-%d %H:%M} UTC")
        return
    state = read_orders(RECLAIM)

    account = float(os.environ.get("ACCOUNT_SIZE", "10000"))
    risk_pct = float(os.environ.get("RISK_PCT", "1.0"))
    risk_mode = os.environ.get("RISK_MODE", "each").lower()
    risk_total = account * risk_pct / 100.0
    # Validated sizing is per-instrument (RISK_MODE=each). Only divide if explicitly split.
    risk = risk_total if risk_mode == "each" else risk_total / 4.0

    client = None
    signals = []
    failed = False
    for profile in PROFILES:
        if not active_windows(profile, now):
            continue
        for name, sym in profile["pairs"]:
            try:
                dry = args.dry_run
                if not dry and client is None:
                    from etoro_client import EtoroClient
                    client = EtoroClient(mode=os.environ.get("ETORO_MODE", "demo"))
                r = check_signal(client, profile, name, sym, risk, now, state, dry)
            except Exception as e:
                print(f"[{profile['name']}] {name}: ERROR {e}")
                failed = True
                continue
            if r:
                signals.append(r)
                if not dry:
                    state["orders"].append(r)
                    save_orders(RECLAIM, state)

    if args.dry_run:
        for s in signals:
            print(f"DRY: [{s['profile']}] {s['symbol']} {s['side']} entry {s['entry']:.4f} "
                  f"SL {s['sl']:.4f} TP {s['tp']:.4f}")
            print(f"DRYRUN ORDER place {s['symbol']} {s['side']} "
                  f"SL {s['sl']:.4f} TP {s['tp']:.4f}")
        if not signals:
            print("No confirmed reclaim signals this hour")
        return

    if signals and (hook := load_webhook()):
        send(hook, sweep_embed(signals, risk))
    if failed:
        raise SystemExit("Some instruments could not be checked")


if __name__ == "__main__":
    main()
