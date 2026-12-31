"""Bounded, serialized eToro demo worker for the two FX profiles."""

import argparse
import os
import re
import time

import pandas as pd
import requests

import reclaim_monitor as signals
from fx_broker import FX, Demo, current, now
from fx_orders import confirmed, lookup, reconcile, submit
from fx_state import Hosted, Local
from market_calendar import closure, to_ct


class Channel:
    def __init__(self):
        self.url = os.environ["DISCORD_WEBHOOK"]
        self.channel = os.environ["FX_DISCORD_CHANNEL"]
        if not self.channel.isdigit() or not re.fullmatch(
            r"https://(?:discordapp|discord)\.com/api/(?:v\d+/)?webhooks/\d+/[\w.-]+",
            self.url,
        ):
            raise ValueError("Invalid FX channel")

    def verify(self):
        r = requests.get(self.url, allow_redirects=False, timeout=6)
        if r.status_code != 200 or r.json().get("channel_id") != self.channel:
            raise ValueError("Unexpected FX channel")

    def __call__(self, embed):
        self.verify()
        r = requests.post(
            self.url + "?wait=true",
            json={"embeds": [embed], "allowed_mentions": {"parse": []}},
            allow_redirects=False,
            timeout=10,
        )
        if (
            r.status_code != 200
            or not r.json().get("id")
            or r.json().get("channel_id") != self.channel
        ):
            raise RuntimeError("Discord delivery unconfirmed")


def verify(client, journal, channel):
    """No broker writes or Discord posts in this path."""
    channel.verify()
    print("FX webhook matches the configured channel.")
    journal.verify()
    print("Verified encrypted journal read, write and read-back.")
    for symbol in sorted(FX):
        client.instrument(symbol)
        if not closure(now()):
            tick = client.quote(symbol)
            if not current(tick, now()):
                raise ValueError("Expired FX tick")
            print(
                f"{symbol} executable stream verified, age {(now() - tick[2]).total_seconds():.2f}s."
            )
        df = signals.load_data(symbol + "=X", "10d", "60m")
        if df.empty or df.index.tz is None:
            raise ValueError("Missing FX candles")
        print(symbol, "hourly candles available.")
    client.closed_trades(now().date().isoformat(), set())
    print("Demo trading history accessible.")
    cases = journal.data.get("verification", [])
    for order in cases:
        record = lookup(client, order)
        if (
            record["status"]["id"] != 4
            or record["status"].get("errorCode") != 612
            or record.get("positionExecutions")
            or confirmed(order, record)
        ):
            raise ValueError("Unexpected FX regression result")
        print(order["symbol"], "demo rejection verified. No entry alert.")
    if cases:
        for order in cases:
            journal.data["orders"].append(dict(order, done="unfilled"))
        del journal.data["verification"]
        journal.save()
    print("FX verification complete. No orders or notifications sent.")


def local_cleanup(profile, dry):
    """Windows owns only the original FX records. No historical Discord replay."""
    journal = Local(signals.STATE)
    records = [
        o
        for o in journal.data["orders"]
        if (not profile or o.get("profile") == profile)
        and not o.get("done")
        and o.get("symbol") in FX
    ]
    if dry or not records:
        print("Local FX records selected", len(records))
        return
    client = Demo()
    since = min(o["skey"].split(":")[1] for o in records)
    history = client.closed_trades(since, {str(o["order_id"]) for o in records})
    for order in records:
        try:
            reconcile(client, journal, order, None, legacy=True, history=history)
        except Exception as exc:
            # An old lookup can expire. Never infer a fill or remove that record.
            print(
                "Unresolved legacy FX record retained",
                order["symbol"],
                type(exc).__name__,
            )
            order["review"] = True
            journal.save()


def scan(at, journal, client, channel, dry=False):
    close = at.floor("h")
    if (
        not signals.entry_window(at, close)
        or journal.data.get("last_scan") == close.isoformat()
    ):
        return
    account = float(os.environ.get("ACCOUNT_SIZE", "10000"))
    risk = account * float(os.environ.get("RISK_PCT", "1.0")) / 100
    if os.environ.get("RISK_MODE", "each") != "each":
        risk /= 4
    if not dry:
        channel.verify()
    failures = 0
    for profile in signals.PROFILES:
        trigger, _ = signals.profile_windows(profile, to_ct(at).date())
        if not signals.in_window(at, trigger):
            continue
        for name, sym in profile["pairs"]:
            try:
                order = signals.check_signal(
                    client, profile, name, sym, risk, at, journal.data, dry
                )
                if not order:
                    continue
                if dry:
                    print("Dry FX candidate", name)
                elif submit(client, journal, order):
                    reconcile(client, journal, order, channel, poll=True)
            except Exception as exc:
                print("FX check failed", name, type(exc).__name__)
                failures += 1
    if failures:
        raise RuntimeError("Some FX checks failed. Inspect the monitor.")
    if not dry:
        journal.data["last_scan"] = close.isoformat()
        journal.data["orders"] = [
            o
            for o in journal.data["orders"]
            if not o.get("done")
            or signals.flat_time(o["skey"]) > at - pd.Timedelta(days=7)
        ]
        journal.save()
        print("Checked completed hourly FX candle", close.isoformat())


def reconcile_all(client, journal, channel):
    failed = False
    for order in journal.data["orders"]:
        if order.get("done"):
            continue
        try:
            reconcile(client, journal, order, channel)
        except Exception as exc:
            print("FX reconciliation deferred", order["symbol"], type(exc).__name__)
            failed = True
    if failed:
        raise RuntimeError("FX records retained for retry")


def next_wake(at, active):
    hour = at.floor("h")
    candidates = [hour + pd.Timedelta(hours=1)]
    if at < hour + pd.Timedelta(minutes=1):
        candidates.append(hour + pd.Timedelta(minutes=1))
    if active:
        candidates.append(at + pd.Timedelta(minutes=5))
    return min(candidates)


def run(client, journal, channel, mode):
    if mode == "check":
        verify(client, journal, channel)
        return
    if journal.data.get("verification"):
        raise RuntimeError("Complete FX verification before starting")
    start = now()
    deadline = start + pd.Timedelta(minutes=275)
    while (at := now()) < deadline:
        if not closure(at):
            reconcile_all(client, journal, channel)
            if mode != "end":
                scan(now(), journal, client, channel)
        if mode != "scheduled":
            return
        active = any(not o.get("done") for o in journal.data["orders"])
        if not active and closure(at) and closure(at).until > deadline:
            return
        wake = min(deadline, next_wake(at, active))
        # Also wake on the hourly boundary if a scan ran across it.
        while (left := (wake - now()).total_seconds()) > 0:
            time.sleep(min(left, 60))


def main():
    p = argparse.ArgumentParser()
    p.add_argument(
        "--mode", choices=["scheduled", "monitor", "end", "check"], default="check"
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--as-of")
    p.add_argument(
        "--force",
        action="store_true",
        help="Compatibility only. Never bypasses timing checks.",
    )
    args = p.parse_args()
    if args.dry_run:
        at = pd.Timestamp(args.as_of) if args.as_of else now()
        at = at.tz_localize("UTC") if at.tzinfo is None else at.tz_convert("UTC")
        if closure(at):
            print("DRYRUN BLOCKED market closed")
            return
        scan(at, Local(signals.STATE), None, None, True)
        return
    if (
        args.as_of
        or os.getenv("ETORO_MODE") != "demo"
        or os.getenv("GITHUB_ACTIONS") != "true"
    ):
        raise RuntimeError("FX automation requires the hosted demo workflow")
    if args.mode != "check" and os.getenv("FX_ENABLED") != "true":
        raise RuntimeError("FX monitor is paused")
    run(Demo(), Hosted(), Channel(), args.mode)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(
            "::error::FX workflow failed (" + type(exc).__name__ + ")."
        ) from None
