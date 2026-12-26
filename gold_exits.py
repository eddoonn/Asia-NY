"""Track a model position from its published quote, independent of a demo account."""

from __future__ import annotations

import base64
import json
import math
import os
import time
from dataclasses import asdict, dataclass
from decimal import Decimal
from urllib.error import HTTPError

import pandas as pd
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from gold_health import api
from gold_rules import HOUR, MINUTE, cents, offered_rr

BRANCH = "gold-demo-state"
FILE = "contents/position.enc"
AD = b"Asia-NY/GOLD demo position v1"


@dataclass
class Position:
    start: pd.Timestamp
    entered: pd.Timestamp
    side: str
    price: float
    sl: float
    tp: float
    last: pd.Timestamp
    reminded: bool = False
    incomplete: bool = False
    phase: str = "open"

    @classmethod
    def at_entry(cls, start, stamp, trade):
        return cls(
            start, stamp, trade.side, cents(trade.price), trade.sl, trade.tp, stamp
        )

    @property
    def flat(self):
        return self.start + 10 * HOUR

    @property
    def long(self):
        return self.side == "long"

    def check(self):
        offered_rr(self.side, self.price, self.sl, self.tp)
        if (
            self.phase not in ("open", "posting", "closed")
            or not self.start <= self.entered <= self.last < self.flat + MINUTE
        ):
            raise ValueError("Invalid tracking state")

    def observe(self, bid, ask, stamp):
        if self.phase != "open" or stamp <= self.last or not 0 < bid <= ask < math.inf:
            return None
        self.last = stamp
        px = bid if self.long else ask
        if stamp >= self.flat:
            if stamp >= self.flat + MINUTE:
                raise ValueError("No verified cutoff quote")
            return Outcome("TIME", cents(px), stamp)
        if px >= self.tp if self.long else px <= self.tp:
            return Outcome("TP", self.tp, stamp)
        if px <= self.sl if self.long else px >= self.sl:
            return Outcome("SL", self.sl, stamp)
        return None

    def candle(self, stamp, op, hi, lo):
        # Never include pre-entry extrema or the high/low of the cutoff minute.
        if (
            self.phase != "open"
            or stamp < self.entered
            or stamp >= self.flat + MINUTE
            or not 0 < lo <= op <= hi < math.inf
        ):
            return None
        if stamp >= self.flat:
            return Outcome("TIME", cents(op), stamp, "Recovered cutoff open")
        stop = lo <= self.sl if self.long else hi >= self.sl
        target = hi >= self.tp if self.long else lo <= self.tp
        if not stop and not target:
            return None
        if op >= self.tp if self.long else op <= self.tp:
            return Outcome("TP", self.tp, stamp, "Recovered minute open")
        if op <= self.sl if self.long else op >= self.sl:
            return Outcome("SL", cents(op), stamp, "Gap through stop at minute open")
        if stop:
            return Outcome(
                "SL",
                self.sl,
                stamp,
                "Both levels in one minute, stop assumed first"
                if target
                else "Recovered minute",
            )
        return Outcome("TP", self.tp, stamp, "Recovered minute")


@dataclass(frozen=True)
class Outcome:
    reason: str
    price: float
    stamp: pd.Timestamp
    note: str = ""

    def calc(self, pos):
        entry, close, stop = (
            Decimal(f"{n:.2f}") for n in (pos.price, self.price, pos.sl)
        )
        points = (close - entry) * (1 if pos.long else -1)
        risk = abs(entry - stop)
        return points, risk, points / risk

    def message(self, pos):
        points, risk, r = self.calc(pos)
        label = {
            "TP": "TP HIT",
            "SL": "SL HIT",
            "TIME": "SESSION CLOSE · 03:00 Chicago",
        }[self.reason]
        side = "LONG" if pos.long else "SHORT"
        warning = (
            "\nQuote coverage gap · earlier touches may have been missed."
            if pos.incomplete
            else ""
        )
        method = "\n" + self.note + "." if self.note else ""
        return (
            f"**DEMO RESULT · GOLD · {side} · {label}**\n"
            f"**{r:+.2f}R** · {points:+.2f} points · 1R = {risk:.2f} points\n"
            f"Entry **{pos.price:.2f}** <t:{int(pos.entered.timestamp())}:T> → "
            f"Exit **{self.price:.2f}** <t:{int(self.stamp.timestamp())}:T>\n"
            f"TP {pos.tp:.2f} · SL {pos.sl:.2f}{method}{warning}\n"
            "Simulated from the ENTRY alert. Your fill may differ."
        )


class State:
    """One encrypted slot on a dedicated branch. Updates use GitHub's file SHA."""

    def __init__(self, key):
        self.cipher = AESGCM(base64.urlsafe_b64decode(key))
        self.sha = None

    def _read(self):
        reply = api(FILE + "?ref=" + BRANCH)
        # The Contents endpoint can transcode binary files. Read the immutable
        # Git blob when needed, and keep new checkpoint files ASCII-only.
        data = base64.b64decode(reply["content"])
        if not data.startswith(b"gold-v1:") and data != b"empty\n":
            blob = api("git/blobs/" + reply["sha"])
            data = base64.b64decode(blob["content"])
        return reply["sha"], data

    def load(self):
        self.sha, data = self._read()
        self.initial = data == b"empty\n"
        if self.initial:
            return None
        if data.startswith(b"gold-v1:"):
            data = base64.b64decode(data[8:], validate=True)
        else:
            self.initial = True
        raw = json.loads(self.cipher.decrypt(data[:12], data[12:], AD))
        if raw is None:
            return None
        for field in ("start", "entered", "last"):
            raw[field] = pd.Timestamp(raw[field])
        pos = Position(**raw)
        pos.check()
        return pos

    def initialize(self):
        if self.load() is None and self.initial:
            self._write(None)
            if self.load() is not None:
                raise ValueError("Checkpoint validation failed")

    def save(self, pos):
        pos.check()
        self._write(asdict(pos))

    def _write(self, payload_data):
        nonce = os.urandom(12)
        data = nonce + self.cipher.encrypt(
            nonce, json.dumps(payload_data, default=str).encode(), AD
        )
        data = b"gold-v1:" + base64.b64encode(data)
        payload = {
            "branch": BRANCH,
            "sha": self.sha,
            "message": "Checkpoint GOLD forward test",
            "content": base64.b64encode(data).decode(),
        }
        # A lost response may hide a successful write. Re-read before retrying.
        for attempt in range(3):
            try:
                reply = api(FILE, payload, "PUT")
                self.sha = reply["content"]["sha"]
                return
            except (OSError, HTTPError):
                if attempt == 2:
                    raise
                time.sleep(1)
                sha, latest = self._read()
                if latest == data:
                    self.sha = sha
                    return
                if sha != self.sha:
                    raise RuntimeError("Tracking state changed") from None
