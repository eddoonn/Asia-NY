"""Asia Grab gold simulation. Use completed bars and keep one local record per session.

The CLI consumes five-minute market data. ARMED prices are locked at the
Globex open by default. Rolling mode updates at completed hourly boundaries
until a fill. Results are simulated and independent of broker positions.
"""
import argparse
import json
import os
import urllib.request

import numpy as np
import pandas as pd

from backtest import load_data
from market_calendar import (SESSION_HOURS, SESSION_OPEN_HOUR,
                             closure as market_closure, next_session_open,
                             session_exit_hour, session_window, session_windows)
import discord_style as style
from strategy import day_ids, ny_levels
from gold import gold_sessions, hourly_inputs, HOUR, MINUTE, COST, RR

# The session window itself (22:00-10:00 UTC in summer, 23:00-11:00 in winter)
# comes from `market_calendar`; only the NY-late reference window and the
# strategy parameters live here.
NY_LATE = (19, 21)
BUF = 1.0
ATR_MULT = 1.0
ATR_LEN = 10
# The flatten is the session-relative 03:00 CT by default - 08:00 UTC on CDT,
# 09:00 on CST - so the flat stays two hours before the close all year.  This is
# the fixed-UTC alternative, kept for A/B runs and for reproducing the historic
# alerts; `end_session.py` reads the same calendar rule.
EXIT_HOUR = 8

# How many sessions back `strategy.find_trades` will look for a NY-late window.
REF_LOOKBACK = 7
MAX_BAR_LAG_HOURS = 2.5
STATE_PATH = os.path.join("results", "notify_state.json")

# State key for the trade-triggered alert.  It is separate from `session` so the
# once-a-day armed message and the trigger message cannot clobber each other.
TRIGGER_STATE = "triggered"

GREEN, RED, BLUE, GRAY = 0x2ECC71, 0xE74C3C, 0x3498DB, 0x95A5A6

# The two vocabularies, and the only place they meet.  `GC=F` is the futures
# feed the levels are read from; `GOLD.24-7` is what the broker lists, and a
# reader acting on a message needs the ticker their broker shows.  The eToro
# list comes from the same env var `place_orders.py` orders from, so altering
# the broker's ticker for gold alters the messages with it.
SIGNAL_OF_TICKER = {"GOLD.24-7": "GC=F", "GOLD": "GC=F"}
DEFAULT_ETORO_SYMBOLS = "GOLD.24-7,EURUSD,GBPUSD,USDJPY"


def etoro_symbols():
    """The instruments the eToro path orders, in its own order."""
    return [s.strip() for s in os.environ.get(
        "ETORO_SYMBOLS", DEFAULT_ETORO_SYMBOLS).split(",") if s.strip()]


def signal_symbol_for(broker_symbol):
    """The data symbol a broker ticker is traded from - `GOLD.24-7` -> `GC=F`.

    Lives here rather than in `place_orders.py` because the messages need the
    mapping in both directions and `place_orders` already imports this module;
    two copies would be two answers to "what is gold called".
    """
    if broker_symbol in SIGNAL_OF_TICKER:
        return SIGNAL_OF_TICKER[broker_symbol]
    s = broker_symbol.upper()
    if len(s) == 6 and s.isalpha() and "=" not in s:
        return s + "=X"
    return broker_symbol


def broker_ticker(signal):
    """What `signal` is traded as, or None when it is not in the traded list.

    An FX leg is its own ticker (`EURUSD` trades as `EURUSD`), and a signal
    nobody orders - a test run on another instrument - has no ticker to name.
    """
    for sym in etoro_symbols():
        if signal_symbol_for(sym) == signal:
            return sym
    return None


def traded_as(signal):
    """`GC=F → GOLD.24-7` - the feed, then what it is actually traded as.

    Both halves matter: the levels come from the futures symbol, the order goes
    to the broker ticker.  A signal that trades under its own name is quoted
    once, so an FX message does not read `EURUSD → EURUSD`.
    """
    ticker = broker_ticker(signal)
    if ticker and ticker != signal:
        return f"{signal} → {ticker}"
    return signal


def load_webhook(path=".env"):
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("DISCORD_WEBHOOK="):
                    return line.split("=", 1)[1]
    return os.environ.get("DISCORD_WEBHOOK")


def send(webhook, embed, content=None):
    payload = {"embeds": [embed]}
    if content:
        payload["content"] = content
    req = urllib.request.Request(
        webhook, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "User-Agent": "AsiaGrabBot/1.0 (backtest notifier)"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status


def session_day_id(window):
    """Epoch-day id of a session's trade date, numbered as `strategy.asia_day_ids`.

    A session opens in the UTC evening, so its opening day id plus one is the
    day its daytime half falls on - the number `find_trades` keys its NY-late
    lookup off, so the notifier has to use the same numbering.
    """
    return int(day_ids(pd.DatetimeIndex([window[0]]))[0]) + 1


def session_ids(index):
    """(mask, ids) grouping bars into Globex Asia sessions.

    Drop-in for `strategy.asia_day_ids`: `ids` holds each session's trade-date
    day id, and -1 for bars outside every window (the idle half of the Globex
    day, the weekend and holidays).  The boundaries come from the calendar, so
    they move with DST instead of assuming a 22:00 UTC open.
    """
    index = pd.DatetimeIndex(index)
    mask = np.zeros(len(index), dtype=bool)
    ids = np.full(len(index), -1, dtype=np.int64)
    if len(index) == 0:
        return mask, ids
    for window in session_windows(index[0] - pd.Timedelta(days=2),
                                  index[-1] + pd.Timedelta(days=2)):
        sel = (index >= window[0]) & (index < window[1])
        if not sel.any():
            continue
        mask |= sel
        ids[sel] = session_day_id(window)
    return mask, ids


def reference_levels(levels, index, window):
    """NY-late high/low the strategy arms this session from, or None.

    Mirrors `strategy.find_trades`: walk back from the session's own day id and
    take the first NY-late window that closed before the session's first bar.
    Requiring `lv[2] < first_pos` is what keeps a session from arming off a
    window that has not finished yet - and it makes the weekend case honest,
    because a Sunday-opening session really does arm from Friday, the last
    NY-late window before the weekly close.
    """
    first_pos = int(index.searchsorted(window[0]))
    did = session_day_id(window)
    for p in range(did - 1, did - 1 - REF_LOOKBACK, -1):
        lv = levels.get(p)
        if lv is not None and lv[2] < first_pos:
            return lv
    return None


def data_lag_hours(index, now):
    return float((now - index[-1]) / pd.Timedelta(hours=1))


def gold_history(df, minutes, now, mode, exit_hour=None, saved=None, *, completed=False):
    """Build only from the tape available at the snapshot. Hourly inputs are
    legacy snapshots. Sub-hour feeds must complete a bar before it can fill.
    """
    tape = df.loc[df.index + minutes * MINUTE <= now] if minutes < 60 else df.loc[:now]
    if tape.empty:
        return tape, pd.Series(dtype=float), {}, [], {}
    hours, known = hourly_inputs(tape, native=minutes == 60)
    complete = hours[hours.index + HOUR <= now]
    # Only complete two-hour reference windows count.
    refs = complete[complete.index.minute == 0]
    refs = refs[refs.index.hour.isin([19, 20])]
    if minutes < 60:
        counts = tape.Close.resample("1h").size()
        refs = refs[counts.reindex(refs.index).values >= 30 // minutes]
    refs = refs[refs.groupby(refs.index.normalize()).Close.transform("size") == 2]
    levels = ny_levels(refs.index, refs.High.values, refs.Low.values, NY_LATE)
    for k, v in list(levels.items()):
        levels[k] = (*v[:2], int(tape.index.searchsorted(refs.index[v[2]])), *v[3:])
    trades, skipped = [], {}
    for session in gold_sessions(tape, minutes, live=not completed, exit_hour=exit_hour,
                                 exclusions=skipped):
        audit = {}
        held = None
        if saved and saved.get("start") == session.start.isoformat() and mode == saved.get("mode"):
            session.high, session.low = saved["high"], saved["low"]
            if mode == "fixed":
                session.risks[:] = saved["atr"]
            else:
                for hour, value in saved.get("levels", {}).items():
                    stamp = pd.Timestamp(hour)
                    mask = (session.times >= stamp) & (session.times < stamp + HOUR)
                    session.risks[mask] = value
            held = saved.get("trade")
            if held:
                held = dict(held)
                for k in ("entry_time", "trigger_time", "exit_time"):
                    if held[k] is not None:
                        held[k] = pd.Timestamp(held[k])
                if held["reason"] != "eod":
                    trades.append(held)
                    continue
            if saved.get("skip"):
                skipped[session.start] = saved["skip"]
                continue
        trade = session.replay(mode=mode, audit=audit, held=held)
        if trade is not None:
            trades.append(trade)
        if audit:
            skipped[session.start] = audit["skip"]
    return tape, known, levels, trades, skipped


def session_state(df, now=None, max_lag_hours=MAX_BAR_LAG_HOURS, exit_hour=None,
                  *, minutes=60, mode="fixed", previous=None, symbol="GC=F"):
    now = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now).tz_convert("UTC")
    window = session_window(now)
    saved = (previous or {}).get("gold", {})
    if (not window or saved.get("start") != window[0].isoformat()
            or saved.get("mode") != mode or saved.get("symbol") != symbol):
        saved = {}
    tape, known, levels, trades, skipped = gold_history(df, minutes, now, mode, exit_hour, saved)
    exit_hour = session_exit_hour(now) if exit_hour is None else exit_hour
    lag = data_lag_hours(tape.index, now) if not tape.empty else float("inf")
    gap = False
    if minutes < 60 and window:
        points = tape.loc[window[0]:window[1]-2*HOUR].index
        gap = ((len(points) > 0 and points[0] > window[0] + 15*MINUTE)
               or (len(points) > 1 and (points[1:] - points[:-1]).max() > 15*MINUTE))
    state = dict(now=now, window=window, market=market_closure(now), ref=None,
                 trade=None, lag_hours=lag, stale=gap or lag > max_lag_hours,
                 gap=gap, exit_hour=exit_hour,
                 trades=trades, levels=levels, mode=mode, symbol=symbol, armed_atr=None,
                 last=tape.iloc[-1].Close if not tape.empty else None,
                 last_bar=tape.index[-1] if not tape.empty else now, saved=saved)
    if window is not None and not market_blocks(state) and not state["stale"]:
        start, end = window
        state["flat"] = end.normalize() + exit_hour*HOUR
        ref = reference_levels(levels, tape.index, window)
        stamp = start if mode == "fixed" else now.floor("h")
        history = known.loc[:stamp].dropna()
        if ref and not history.empty and stamp - history.index[-1] <= pd.Timedelta(days=4):
            state["ref"] = (saved["high"], saved["low"]) if saved else ref
            state["armed_atr"] = float(history.iloc[-1])
            if saved:
                state["armed_atr"] = (saved["atr"] if mode == "fixed" else
                                      saved.get("levels", {}).get(stamp.isoformat(), state["armed_atr"]))
        state["trade"] = session_signal(state)
        if skipped.get(start) in ("opened through trigger", "both directions"):
            state["skip"] = skipped[start]
    return state


def save_snapshot(state, path):
    """Persist prices independently of webhook delivery or duplicate suppression."""
    if not state.get("ref") or not state.get("armed_atr"):
        return
    levels = dict(state["saved"].get("levels", {}))
    levels[state["now"].floor("h").isoformat()] = state["armed_atr"]
    trade = state["trade"]
    if trade:
        trade = {k: (v.isoformat() if isinstance(v, pd.Timestamp) else v)
                 for k, v in trade.items()}
    saved = dict(start=state["window"][0].isoformat(), mode=state["mode"],
                 symbol=state["symbol"], high=state["ref"][0], low=state["ref"][1],
                 atr=state["armed_atr"], trade=trade, skip=state.get("skip"), levels=levels)
    remember("gold", saved, path)


def market_blocks(state):
    """True when a closure - not the feed - is why nothing is tradeable.

    The daily maintenance break is deliberately not blocking: it is a one-hour
    gap inside the 12-hour session, and in winter the scheduled 22:10 UTC run
    lands inside it.  It is reported as a note instead.
    """
    found = state["market"]
    return found is not None and found.kind in ("weekly-close", "holiday")


def market_note(state):
    found = state["market"]
    if found is None or found.kind != "daily-break":
        return None
    return f"Globex maintenance break until {found.until:%H:%M} UTC"


def session_phase(state):
    """One of: market-closed, idle, stale, no-ref, armed, open, closed."""
    if market_blocks(state):
        return "market-closed"
    if state["window"] is None:
        return "idle"
    if state["stale"]:
        return "stale"
    if state["ref"] is None:
        return "no-ref"
    trade = state["trade"]
    if trade is None:
        if state.get("skip") or ("flat" in state and state["now"] >= state["flat"]):
            return "flat"
        return "armed"
    if trade_is_live(trade) and "flat" in state and state["now"] >= state["flat"]:
        return "pending"
    return "open" if trade_is_live(trade) else "closed"


def state_key(state):
    """Identity of what this message is about - stable across price ticks."""
    parts = [session_phase(state), state.get("symbol", "GC=F"), state.get("mode", "fixed")]
    if parts[0] == "armed" and state.get("mode") == "rolling":
        parts.append(state["now"].floor("h").isoformat())
    if market_blocks(state):
        parts.append(f"reopens={state['market'].until.isoformat()}")
    if state["window"] is not None:
        parts.append(f"session={state['window'][0].isoformat()}")
    if state["ref"] is not None and parts[0] == "armed":
        parts.append(f"ref={state['ref'][0]:.2f}/{state['ref'][1]:.2f}")
    return "|".join(parts)


def build_embed(df, state, symbol):
    """The daily message: the session as the clock finds it."""
    last_px = state.get("last", df["Close"].iloc[-1])
    last_bar = state.get("last_bar", df.index[-1])
    phase = session_phase(state)
    note = market_note(state)

    if phase == "market-closed":
        found = state["market"]
        return {
            "title": style.title(traded_as(symbol), "MARKET CLOSED"),
            "color": GRAY,
            "description": (f"{found.name} · reopens "
                            f"{found.until:%a %Y-%m-%d %H:%M} UTC"),
        }

    if phase == "stale":
        if state.get("gap"):
            return {"title": style.title(traded_as(symbol), "FEED STALE"), "color": GRAY,
                    "description": "Missing session prices prevent a reliable replay."}
        return {
            "title": style.title(traded_as(symbol), "FEED STALE"),
            "color": GRAY,
            "description": (f"Last bar {last_bar:%Y-%m-%d %H:%M} UTC, "
                            f"{state['lag_hours']:.1f}h behind.\n"
                            "Not arming from a stale level set."),
        }

    if phase == "idle":
        nxt = next_session_open(state["now"])
        description = (f"The Asia window is the first {SESSION_HOURS}h of the "
                       f"Globex day, from {SESSION_OPEN_HOUR:02d}:00 CT.\n"
                       f"Next session opens {nxt:%Y-%m-%d %H:%M} UTC")
        if note:
            description += f"\n{note}"
        return {
            "title": style.title(traded_as(symbol), "NO SESSION"),
            "color": GRAY,
            "description": description,
        }

    start, end = state["window"]

    if phase == "pending":
        return {"title": style.title(traded_as(symbol), "PENDING"), "color": GRAY,
                "description": "Awaiting a confirmed cutoff price."}

    if phase == "flat":
        return {"title": style.title(traded_as(symbol), "FLAT"), "color": GRAY,
                "description": state.get("skip") or "Entry window finished."}

    if phase == "no-ref":
        return {
            "title": style.title(traded_as(symbol), "NOT ARMED"),
            "color": GRAY,
            "description": (f"No NY-late ({NY_LATE[0]:02d}:00-{NY_LATE[1]:02d}:00 UTC) "
                            f"range for the {start:%Y-%m-%d} session.\n"
                            f"It runs to {end:%H:%M} UTC with nothing to sweep."),
        }

    trade = state["trade"]

    if trade is not None:
        return trade_embed(state, trade, symbol, last_px=last_px)

    ref = state["ref"]
    atr_now = state["armed_atr"]
    return {
        "title": style.title(traded_as(symbol), "ARMED"),
        "color": GRAY,
        "description": ("Simulated levels fixed at the session open." if state["mode"] == "fixed"
                        else "Simulated levels update hourly until entry."),
        "fields": [
            {"name": "SHORT if above",
             "value": f"{ref[0] + BUF * atr_now:.2f}", "inline": True},
            {"name": "LONG if below",
             "value": f"{ref[1] - BUF * atr_now:.2f}", "inline": True},
            {"name": "NY-late range",
             "value": f"{ref[0]:.2f} / {ref[1]:.2f}", "inline": True},
            {"name": "Last price", "value": f"{last_px:.2f}", "inline": True},
            {"name": "Session", "inline": False,
             "value": style.rule(f"{start:%Y-%m-%d}",
                                 f"{start:%H:%M}-{end:%H:%M} UTC",
                                 f"flat {state['exit_hour']:02d}:00 UTC")},
        ],
        "footer": {"text": style.rule(f"tape to {last_bar:%H:%M} UTC", note)},
    }


def session_signal(state):
    """Match a reconstructed or persisted trade by session open."""
    window = state["window"]
    if window is None:
        return None
    start, end = window
    found = [t for t in state["trades"] if start <= t["entry_time"] < end]
    return found[-1] if found else None


def trigger_key(state, trade):
    """Both alert paths share one key per session and lifecycle phase."""
    return state_key(dict(state, trade=trade))


def trade_is_live(trade):
    """An unresolved simulation carries no realized return."""
    return trade["reason"] == "eod"


def trade_embed(state, trade, symbol, last_px=None, alert=False, test=False):
    """The one trade message.

    The entry alert, the daily result and the channel test are the same builder
    on purpose: a trade read at 06:00 and again at 08:10 has to look like one
    event, not two.  `alert` only picks the state word - `ENTRY` as it fills,
    otherwise `OPEN` or the outcome - because the title is all a phone shows.

    The level is derived from the trade (`entry -/+ 1xATR10`) rather than looked
    up in the session's reference, so the line always adds up and the message
    never depends on the feed still holding the arming window.
    """
    live = trade_is_live(trade)
    if live:
        word = "ENTRY" if alert else "OPEN"
        color = BLUE
    else:
        word = (f"CLOSED {trade['r']:+.2f}R "
                f"({style.reason_words(trade['reason'])})")
        color = GREEN if trade["r"] > 0 else RED

    level, _atr = style.trade_level(trade)
    window = state["window"]
    deadline = f"Flat {state['exit_hour']:02d}:00 UTC"
    if live and window is not None and not test:
        flat = state["now"].normalize() + pd.Timedelta(hours=state["exit_hour"])
        if state["now"].hour >= state["exit_hour"]:
            flat += pd.Timedelta(days=1)
        left = flat - state["now"]
        if pd.Timedelta(0) < left < pd.Timedelta(hours=14):
            deadline += (f" ({int(left.total_seconds() // 3600)}h"
                         f"{int(left.total_seconds() % 3600 // 60):02d}m left)")

    foot = []
    if window is not None:
        foot.append(f"session {window[0]:%Y-%m-%d}")
    foot.append(style.stamp(trade["entry_time"]))
    if not live and not state.get("saved", {}).get("trade"):
        foot.append("replay · first seen after exit")
    if last_px is not None:
        foot.append(f"last {last_px:.2f}")
    if state["stale"] and not test:
        # A test is sent out of hours by design, so the lag line would be an
        # artefact of when it was asked for, not a property of the trade.
        foot.append(f"feed {state['lag_hours']:.1f}h behind")
    if test:
        foot.append("TEST - sample, not a fill")

    return {
        "title": style.title(
            traded_as(symbol),
            f"{trade['side'].upper()} {word}" + (" (TEST)" if test else "")),
        "color": color,
        "description": style.swept_line(trade, level),
        "fields": [
            {"name": "Entry", "value": f"{trade['entry']:.2f}", "inline": True},
            {"name": "Stop", "value": f"{trade['sl']:.2f}", "inline": True},
            {"name": "Target", "value": f"{trade['tp']:.2f}", "inline": True},
            {"name": "Session", "inline": False,
             "value": style.rule(deadline, f"TP {RR}R", "1 trade/session")},
        ],
        "footer": {"text": " · ".join(foot)},
    }


def entry_embed(state, trade, symbol="GC=F", last_px=None, test=False):
    """The entry alert: the trade message as it arrives, at the entry bar."""
    return trade_embed(state, trade, symbol, last_px=last_px, alert=True,
                       test=test)


def hello_embed():
    """The webhook handshake: what lands here, and when the night is."""
    return {
        "title": style.title("webhook test"),
        "color": GREEN,
        "description": ("Armed levels, entry alerts and results land here.\n"
                        "One message per session; the night is 22:00-10:00 UTC "
                        "(23:00-11:00 in winter)."),
    }


def trigger_payload(state, symbol="GC=F", last_px=None):
    """(key, embed) for "a trade just triggered", or (None, None).

    Called from the hourly monitor runs, so it must stay quiet whenever nothing
    new has happened: no session, no trade this session, or a shut book.
    """
    if state["window"] is None or market_blocks(state) or state["stale"]:
        return None, None
    trade = session_signal(state)
    if trade is None or (trade_is_live(trade) and state["now"] >= state["flat"]):
        return None, None
    return (trigger_key(state, trade),
            entry_embed(state, trade, symbol, last_px=last_px))


def sample_trigger_payload(state, symbol="GC=F", last_px=None):
    """(key, embed) for a sample entry alert, for testing the channel.

    Built from the most recent entry the re-derivation actually found, so every
    number is real tape and the layout is the live layout; only the `(TEST)`
    marker and the key are synthetic.  Works at any hour and on a closed market,
    because it describes a session that has already printed rather than one that
    is running - which is the point, since a trade may not sweep for days.
    """
    trades = state["trades"]
    if not trades:
        return None, None
    # An entry that is still on shows the message as it arrives at the entry
    # bar - the common case when this is run inside a session.
    still_on = [t for t in trades if trade_is_live(t)]
    trade = still_on[-1] if still_on else trades[-1]
    key = (f"test|{trade['side']}|{trade['entry_time'].isoformat()}"
           f"|{trade['entry']:.2f}")
    return key, entry_embed(state, trade, symbol, last_px=last_px, test=True)


def run_trigger(state, symbol, webhook, state_path=STATE_PATH, force=False,
                dry_run=False, last_px=None):
    """Send the trigger alert at most once per trade.

    Returns `(key, embed, sent)`.  `key` is None when no trade has triggered,
    `embed` is None when this trigger was already posted, and `sent` is False
    for a dry run so a caller can tell the two apart.
    """
    key, embed = trigger_payload(state, symbol, last_px)
    if key is None:
        return None, None, False
    previous = load_state(state_path)
    if not force and key in (previous.get(TRIGGER_STATE), previous.get("session")):
        return key, None, False
    if dry_run:
        return key, embed, False
    send(webhook, embed, content="Simulated signal from market data")
    # `trigger_session`, not `session`: the daily message owns that name, and the
    # whole point of the named-key state file is that one message cannot unsend
    # another one's record.
    remember(TRIGGER_STATE, key, state_path,
             triggered_at=state["now"].isoformat(),
             trigger_session=state["window"][0].isoformat())
    return key, embed, True


def load_state(path=STATE_PATH):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(payload, path=STATE_PATH):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    temporary = f"{path}.{os.getpid()}.tmp"
    with open(temporary, "w") as f:
        json.dump(payload, f, indent=2)
    os.replace(temporary, path)


def remember(name, value, path=STATE_PATH, **extra):
    """Record one named key without clobbering the others in the same file."""
    state = load_state(path)
    state[name] = value
    state.update(extra)
    save_state(state, path)
    return state


def main():
    p = argparse.ArgumentParser(description="Send daily Asia-grab signal to Discord")
    p.add_argument("--symbol", default="GC=F")
    p.add_argument("--mode", choices=["fixed", "rolling"], default="fixed")
    p.add_argument("--test", action="store_true",
                   help=("with --trigger: post a sample entry alert built from "
                         "the most recent real entry, labelled as a test and "
                         "without touching the state file; alone: the webhook "
                         "hello"))
    p.add_argument("--force", action="store_true",
                   help="post even if this exact session state was already posted")
    p.add_argument("--no-state", action="store_true",
                   help="ignore the state file and always post")
    p.add_argument("--state-path", default=STATE_PATH)
    p.add_argument("--max-lag-hours", type=float, default=0.5)
    p.add_argument("--exit-hour", type=int, default=None,
                   help=("UTC hour the strategy flattens at (default: the "
                         "session-relative 03:00 CT, i.e. 08:00 UTC on CDT "
                         f"and 09:00 on CST; {EXIT_HOUR} pins the old fixed hour)"))
    p.add_argument("--digest", action="store_true",
                   help="send the weekly digest instead of the session state")
    p.add_argument("--trigger", action="store_true",
                   help=("post the trade-triggered alert if a sweep has filled "
                         "since the last run, and post nothing otherwise - safe "
                         "to run every hour through the session"))
    p.add_argument("--as-of", default=None,
                   help='reference time for --digest, e.g. "2026-09-12 09:00" (UTC)')
    p.add_argument("--dry-run", action="store_true",
                   help="render the message and print it without sending")
    args = p.parse_args()

    webhook = load_webhook()
    if not webhook and not args.dry_run:
        raise SystemExit("No webhook found. Put DISCORD_WEBHOOK=... in .env")

    if args.test and not args.trigger:
        if args.dry_run:
            print(json.dumps(hello_embed(), indent=2))
            return
        status = send(webhook, hello_embed())
        print(f"Test sent, HTTP {status}")
        return

    if args.exit_hour is not None and not 0 <= args.exit_hour < 12:
        p.error("Gold exit hour must be a UTC morning hour")

    if args.digest:
        from weekly_digest import run_digest
        return run_digest(args, webhook)

    df = load_data(args.symbol, "12d", "5m")
    previous = {} if args.no_state or args.test else load_state(args.state_path)
    state = session_state(df, max_lag_hours=args.max_lag_hours, minutes=5,
                          mode=args.mode, previous=previous, symbol=args.symbol,
                          exit_hour=args.exit_hour)
    if not (args.test or args.dry_run or args.no_state):
        save_snapshot(state, args.state_path)

    if args.trigger and args.test:
        # The channel test: post the entry alert now, whatever the clock says.
        # Nothing is written, so it cannot consume the real trigger's slot.
        key, embed = sample_trigger_payload(
            state, args.symbol, last_px=state["last"])
        if key is None:
            print("Trigger test: no entry in the loaded window to sample "
                  "- nothing sent")
            return
        if args.dry_run:
            print(f"DRY RUN (TEST) — {key}")
            print(json.dumps(embed, indent=2, default=str))
            return
        status = send(webhook, embed)
        print(f"Trigger test sent, HTTP {status} - {key}")
        return

    if args.trigger:
        key, embed, _sent = run_trigger(
            state, args.symbol, webhook, args.state_path, force=args.force,
            dry_run=args.dry_run, last_px=state["last"])
        if key is None:
            # Say which of the quiet cases it is: this line is the hourly cron's
            # only output, and "no sweep yet" is success, not silence.
            if state["window"] is None:
                why = "no session running"
            elif market_blocks(state):
                why = f"market closed ({state['market'].name})"
            elif session_signal(state) is None:
                why = "armed, no sweep yet"
            else:
                why = "nothing to send"
            print(f"Trigger: {why} - nothing sent")
            return
        if embed is None:
            print(f"Trigger already posted ({key}) - skipping")
            return
        if args.dry_run:
            print(f"DRY RUN — {key}")
            print(json.dumps(embed, indent=2, default=str))
            return
        print(f"Trigger sent - {key}")
        return

    key = state_key(state)

    if not args.force and key in (previous.get("session"), previous.get(TRIGGER_STATE)):
        print(f"No change since last post ({key}) - skipping")
        return

    embed = build_embed(df, state, args.symbol)
    if args.dry_run:
        print(f"DRY RUN — {key}")
        print(json.dumps(embed, indent=2, default=str))
        return
    status = send(webhook, embed, content="Simulated signal from market data")
    print(f"Signal sent, HTTP {status} - {key}")

    if not args.no_state:
        # NB: extra field is `window`, NOT `session` - remember() does
        # state[name]=value then state.update(extra), so an extra named
        # `session` would clobber the dedup key just stored and every run
        # would re-send (this caused the repeated ARMED/NO SESSION spam).
        remember("session", key, args.state_path,
                 posted_at=state["now"].isoformat(),
                 window=(state["window"][0].isoformat()
                         if state["window"] is not None else None))


if __name__ == "__main__":
    main()
