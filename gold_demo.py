"""Read-only GOLD data and Discord demo signals. No broker execution or portfolio access."""

import logging
import math
import sqlite3
import time
import uuid
from dataclasses import dataclass

import pandas as pd
import requests

from gold_rules import (
    HOUR,
    MINUTE,
    OHLC,
    Archive,
    cents,
    gold_sessions,
    hourly_inputs,
    market_hours,
    offered_rr,
    trigger_posts,
    workflow,
)
from market_calendar import next_session_open, session_window

SEC = pd.Timedelta(seconds=1)
GRACE = 20 * SEC
BASE = "https://public-api.etoro.com"


class Problem(Exception):
    """Only fixed messages without request headers, tokens, or URLs."""


def now():
    return pd.Timestamp.now(tz="UTC")


def until(stamp):
    while (left := (stamp - now()).total_seconds()) > 0:
        time.sleep(min(left, 3))


class Feed:
    def __init__(self, cfg):
        self.headers = {
            "x-api-key": cfg["ETORO_PUBLIC_KEY"],
            "x-user-key": cfg["ETORO_USER_KEY"],
        }
        self.previous = None
        self.last = 0.0

    def get(self, path):
        time.sleep(max(0.0, 1.1 - (time.monotonic() - self.last)))
        self.last = time.monotonic()
        resp = requests.get(
            BASE + path,
            headers={**self.headers, "x-request-id": str(uuid.uuid4())},
            allow_redirects=False,
            timeout=(3, 5),
        )
        if resp.status_code != 200:
            raise Problem(f"GOLD data HTTP {resp.status_code}")
        return resp.json()

    def history(self, interval, count):
        reply = self.get(
            f"/api/v1/market-data/instruments/18/history/candles/desc/{interval}/{count}"
        )
        (block,) = reply["candles"]
        df = pd.DataFrame(block["candles"])
        if (
            reply["interval"] != interval
            or block["instrumentId"] != 18
            or not (df.instrumentID == 18).all()
        ):
            raise Problem("Unexpected candle series")
        df.index = pd.to_datetime(df.pop("fromDate"), utc=True)
        freq = "min" if interval == "OneMinute" else "15min"
        if not df.index.is_unique or not df.index.equals(df.index.floor(freq)):
            raise Problem("Invalid candle timestamps")
        return df.rename(columns=str.title)[OHLC].astype(float).sort_index()

    def candles(self, start, poll):
        # 15-minute history preserves partial holiday hours and covers the weekend.
        if self.previous is None or self.previous[0] != start:
            seed = self.history("FifteenMinutes", 900)
            seed = market_hours(seed.loc[seed.index < start])
            if len(seed) < 40 or start - seed.index[-1] > 4 * 24 * HOUR:
                raise Problem("Prior GOLD hours unavailable")
            self.previous = start, seed
        recent = self.history("OneMinute", 700)
        return self.previous[1], recent.loc[
            (recent.index >= start) & (recent.index < poll)
        ]

    def rate(self):
        (item,) = self.get("/api/v2/market-data/rates?instrumentIds=18")["results"]
        if item["instrumentId"] != 18 or str(item["quoteType"]).lower() != "realtime":
            raise Problem("Unexpected GOLD quote type")
        bid, ask = float(item["bid"]), float(item["ask"])
        stamp = pd.to_datetime(item["date"], utc=True)
        if not (0 < bid <= ask < math.inf) or pd.isna(stamp):
            raise Problem("Invalid GOLD quote")
        return bid, ask, stamp


class Discord:
    def __init__(self, cfg, channel):
        self.url = cfg["DISCORD_WEBHOOK"]
        self.channel = channel

    def verify(self):
        reply = requests.get(self.url, timeout=(3, 5), allow_redirects=False)
        if reply.status_code != 200 or reply.json()["channel_id"] != self.channel:
            raise Problem(
                f"Cannot verify Discord destination (HTTP {reply.status_code})"
            )

    def send(self, text):
        reply = requests.post(
            self.url,
            params={"wait": "true"},
            timeout=(3, 6),
            allow_redirects=False,
            json={"content": text, "allowed_mentions": {"parse": []}},
        )
        if reply.status_code != 200:
            raise Problem(f"Discord send HTTP {reply.status_code}")
        item = reply.json()
        if item["channel_id"] != self.channel or not item.get("id"):
            raise Problem("Discord did not confirm delivery to the expected channel")
        return item["id"]


def checks(start):
    return [n for n in workflow(start) if n >= 75]


def first_post(seed, recent, start, poll):
    """Reconstruct earlier checks too. Never turn an earlier missed post into a new alert."""
    if (
        recent.empty
        or recent.index[-1] != poll - MINUTE
        or recent.index[0] < start
        or recent.index[0] > start + 15 * MINUTE
        or recent.index.to_series().diff().max() > 15 * MINUTE
        or len(recent) < 0.9 * ((poll - start) / MINUTE)
    ):
        raise Problem("Missing or late session candles")
    if seed.empty or seed.index[-1] >= start:
        raise Problem("Bad warmup boundary")
    full = pd.concat([seed, recent])
    hours, _ = hourly_inputs(full)
    session = next(gold_sessions(recent, 1, since=start, live=True, hourly=hours), None)
    if session is None or session.start != start:
        raise Problem("Cannot construct session or reference")
    book = Archive(full, 1, hourly=hours).session(session)
    offsets = [n for n in checks(start) if start + n * MINUTE <= poll]
    return next(trigger_posts(book, offsets, lag=0), None)


@dataclass(frozen=True)
class Entry:
    side: str
    price: float
    sl: float
    tp: float
    rr: float


def qualify(q, offset, bid, ask):
    if q.status != "ENTRY":
        return "closed first"
    sl, tp, quoted = map(cents, (q.sl, q.tp, q.entry))
    direction = 1 if q.side == "long" else -1
    if not (0 < bid <= ask < math.inf) or not all(
        direction * sl < direction * x < direction * tp for x in (bid, ask, quoted)
    ):
        return "outside levels"
    price = ask if direction == 1 else bid
    rr = offered_rr(q.side, price, sl, tp)
    if offset != 75 and rr + 1e-10 < 1:
        return "below minimum"
    return Entry(q.side, price, sl, tp, rr)


def fresh(stamp, decision, current):
    return (
        decision <= stamp <= current + 2 * SEC
        and current - stamp <= 10 * SEC
        and decision <= current <= decision + GRACE
    )


def message(trade, offset, stamp, flat, deadline):
    buy = trade.side == "long"
    side = "BUY / LONG" if buy else "SELL / SHORT"
    kind = "75-minute check" if offset == 75 else "Later check"
    rule = ""
    if offset != 75:
        # Conservative cent rounding so the displayed limit still offers 1R.
        total = round(trade.sl * 100) + round(trade.tp * 100)
        midpoint = (total if buy else total + 1) // 2 / 100
        rule = f" Skip if {'ask above' if buy else 'bid below'} {midpoint:.2f}."
    return (
        f"**DEMO ENTRY · GOLD · {side}**\n"
        f"eToro · {kind} · {'ask' if buy else 'bid'} **{trade.price:.2f}** · {trade.rr:.2f}R to target\n"
        f"**TP {trade.tp:.2f}   |   SL {trade.sl:.2f}**\n"
        f"Quote <t:{int(stamp.timestamp())}:T> · expires <t:{int(deadline.timestamp())}:T>.{rule}\n"
        "Manual demo only. Skip if either level has passed. No order submitted.\n"
        f"If still open, exit by <t:{int(flat.timestamp())}:f> (03:00 Chicago)."
    )


class Journal:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS events "
            "(session TEXT, kind TEXT, at TEXT, result TEXT, body TEXT, PRIMARY KEY(session,kind))"
        )

    def lookup(self, key, kind):
        row = self.db.execute(
            "SELECT result FROM events WHERE session=? AND kind=?", (str(key), kind)
        ).fetchone()
        return row[0] if row else None

    def record(self, key, kind, result, body=""):
        with self.db:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO events VALUES (?,?,?,?,?)",
                (str(key), kind, str(now()), result, body),
            )
        return bool(cur.rowcount)

    def deliver(self, key, kind, text, messenger, deadline):
        # Reserve before the POST. Ambiguous timeouts must not duplicate a signal on restart.
        if now() >= deadline or not self.record(key, kind, "unconfirmed", text):
            return
        result = "sent " + messenger.send(text)
        with self.db:
            self.db.execute(
                "UPDATE events SET result=? WHERE session=? AND kind=?",
                (result, str(key), kind),
            )
        logging.info("Discord delivery confirmed")
        return result


def safe_error(exc):
    return str(exc) if isinstance(exc, Problem) else type(exc).__name__


def snapshot(feed, start, poll):
    seed, recent = feed.candles(start, poll)
    return first_post(seed, recent, start, poll)


def evaluate(start, poll, feed, discord, journal):
    flat = start + 10 * HOUR
    decision = poll + MINUTE
    deadline = decision + GRACE
    event = snapshot(feed, start, poll)
    if event is None:
        journal.record(start, str(poll), "no signal")
        return
    offset, q = event
    if start + offset * MINUTE != poll or q.status != "ENTRY":
        journal.record(
            start,
            "entry",
            "missed earlier post"
            if start + offset * MINUTE != poll
            else "closed first",
        )
        return
    # Confirm the channel in advance rather than adding a round trip at signal time.
    discord.verify()
    # If the feed comes back too late, never deliver an old signal.
    until(decision)
    while now() <= deadline:
        bid, ask, stamp = feed.rate()
        if fresh(stamp, decision, now()):
            trade = qualify(q, offset, bid, ask)
            if isinstance(trade, str):
                journal.record(start, "entry", trade)
            else:
                text = message(trade, offset, stamp, flat, decision + MINUTE)
                journal.deliver(start, "entry", text, discord, deadline)
            return
        time.sleep(1.1)
    journal.record(start, "entry", "no fresh quote")


def step(current, feed, discord, journal):
    window = session_window(current)
    if not window:
        return next_session_open(current) + 75 * MINUTE
    start, end = window
    flat = end - 2 * HOUR
    result = journal.lookup(start, "entry")
    if result is not None:
        if result.startswith("sent ") and journal.lookup(start, "cutoff") is None:
            if current < flat - MINUTE:
                return flat - MINUTE
            if current < flat + MINUTE:
                discord.verify()
                journal.deliver(
                    start,
                    "cutoff",
                    f"**GOLD · Demo time exit**\nIf your Asia demo trade is still open, "
                    f"the cutoff is <t:{int(flat.timestamp())}:T> (03:00 Chicago). "
                    "Ignore if already closed. No order submitted.",
                    discord,
                    flat + MINUTE,
                )
        return next_session_open(current) + 75 * MINUTE
    for n in checks(start):
        poll = start + n * MINUTE
        if current < poll + 2 * SEC:
            return poll + 2 * SEC
        if current < poll + MINUTE + GRACE and journal.lookup(start, str(poll)) is None:
            evaluate(start, poll, feed, discord, journal)
            return now() + SEC
    return next_session_open(current) + 75 * MINUTE
