"""Bounded GitHub Actions integration test of GOLD alert timing against live demo data."""

import os
import re
import sys

import gold_demo as demo
from gold_exits import State
from gold_health import QUOTE_MISSED, heartbeat
from gold_rules import HOUR, MINUTE, hourly_inputs
from market_calendar import CT, is_open, session_open_on, session_windows

# Split in the 21:15–21:30 Chicago gap, after the 21:16 quote deadline.
HANDOFF = 258 * MINUTE
LEAD = 75 * MINUTE
TEST = (
    "**TEST ONLY · GitHub Actions · eToro GOLD demo**\n"
    "The hosted forward test reached the GOLD price feed and this Discord channel. "
    "No entry signal or order. Future DEMO ENTRY alerts are for manual testing."
)


def services():
    names = ("ETORO_PUBLIC_KEY", "ETORO_USER_KEY", "DISCORD_WEBHOOK", "DISCORD_CHANNEL")
    cfg = {key: os.environ.get("GOLD_" + key, "").strip() for key in names}
    if not all(cfg.values()) or not cfg["DISCORD_CHANNEL"].isdigit():
        raise demo.Problem("Incomplete demo secrets")
    if not re.fullmatch(
        r"https://(?:discord|discordapp)\.com/api/(?:v\d+/)?webhooks/\d+/[\w.-]+",
        cfg["DISCORD_WEBHOOK"],
    ):
        raise demo.Problem("Invalid Discord destination")
    return demo.Feed(cfg), demo.Discord(cfg, cfg["DISCORD_CHANNEL"])


def window(t):
    for start, end in session_windows(t - 12 * HOUR, t + LEAD + MINUTE):
        if start - LEAD <= t < end - 2 * HOUR:
            return start
    return None


def start_timer(t):
    """Choose the shortest GitHub wait that lands in today's admission window."""
    slot = session_open_on(t.tz_convert(CT).date())
    if slot is not None:
        remaining = slot[0] - LEAD - t
        if 0 * MINUTE < remaining <= 2 * HOUR:
            return "gold-start-2h"
        if 2 * HOUR < remaining <= 4 * HOUR:
            return "gold-start-4h"
    return ""


def report(text):
    print(text, flush=True)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf8") as f:
            print(text + "\n", file=f)


def verify(feed, discord, send_test):
    discord.verify()
    report("Discord matched the configured demo channel.")
    for interval, count in [("FifteenMinutes", 900), ("OneMinute", 700)]:
        bars = feed.history(interval, count)
        hourly_inputs(bars)
        report(f"Validated {len(bars)} GOLD bars ({interval}).")
    feed.rate()
    report("GOLD bid/ask endpoint reachable. Freshness is enforced for actual entries.")
    if os.getenv("GOLD_POSITION_KEY"):
        State(os.environ["GOLD_POSITION_KEY"]).initialize()
        report("Position checkpoint is readable.")
        try:
            if feed.stream.read(seconds=6) is None:
                raise demo.Problem("Could not verify GOLD stream")
            report("GOLD stream authenticated and bid/ask snapshot received.")
            decision = demo.now()
            if is_open(decision):
                tick = demo.entry_quote(feed, decision)
                if tick is None:
                    raise demo.Problem("No fresh quote during the entry pricing check")
                age = (demo.now() - tick[2]).total_seconds()
                report(f"Verified demo entry pricing. Quote age {age:.2f} seconds.")
        finally:
            feed.stream.close()
    if send_test:
        if os.getenv("GITHUB_RUN_ATTEMPT") != "1":
            raise demo.Problem("A rerun cannot send another test")
        discord.send(TEST)
        report("Discord confirmed the labelled delivery test.")


def run_part(start, end, feed, discord, sent=False, store=None):
    """Resume the encrypted model position across jobs. Never replay a missed entry."""
    journal = demo.Journal(":memory:", store)
    journal.restore(start)
    if journal.lookup(start, "exit"):
        report("This session has already been settled.")
        return "done"
    if sent and not journal.position:
        raise demo.Problem("Missing encrypted position at handoff")
    admission = demo.now()
    polls = [start + n * MINUTE for n in demo.checks(start)]
    # Only a worker already present before the pricing minute may send a signal.
    # On restart, the first directional post is reconstructed from completed candles.
    for poll in polls:
        if admission >= poll + MINUTE:
            journal.record(start, str(poll), "missed")
    checked = 0
    published = None
    retries = 0
    while (t := demo.now()) < end:
        try:
            wake = demo.step(t, feed, discord, journal)
        except Exception as exc:
            if any(
                journal.lookup(start, k) == "unconfirmed"
                for k in ("entry", "cutoff", "exit")
            ):
                raise demo.Problem(
                    "Delivery unconfirmed. Suppressing duplicate."
                ) from None
            if journal.position and journal.position.phase != "open":
                raise demo.Problem(
                    "Exit checkpoint needs review. Suppressing duplicate."
                ) from None
            retries += 1
            if retries == 1:
                report("::warning::Retrying a demo check after " + demo.safe_error(exc))
            if retries >= 16:
                raise demo.Problem("Demo endpoints unavailable after retries") from None
            demo.until(min(end, demo.now() + 4 * demo.SEC))
            continue
        retries = 0
        result = journal.lookup(start, "entry")
        if result == "unconfirmed":
            raise demo.Problem("Unconfirmed entry")
        if result and not result.startswith("sent "):
            if result == "no fresh quote":
                heartbeat(start, QUOTE_MISSED)
                raise demo.Problem(
                    "No fresh quote inside the pricing window. Signal skipped."
                )
            report("First directional event resolved without an eligible demo entry.")
            if result != "missed earlier post":
                heartbeat(start, "done")
            return "done"
        if journal.lookup(start, "exit"):
            heartbeat(start, "done")
            report("Discord confirmed the final simulated result.")
            return "done"
        n = sum(journal.lookup(start, str(p)) == "no signal" for p in polls)
        progressed = n != checked
        if n != checked:
            checked = n
            print("Completed scheduled checks:", n, flush=True)
        if wake > start + 10 * HOUR and not result:
            if checked:
                heartbeat(start, "done")
            report("No further checks this session.")
            return "done"
        if (progressed or result) and (
            published is None or t - published >= 14 * MINUTE
        ):
            heartbeat(start, "running")
            published = t
        # Bound every wait to this test segment. Escalate a missed cutoff at the end.
        delay = min(wake, end, demo.now() + 15 * MINUTE)
        if delay > demo.now():
            demo.until(delay)
    if journal.lookup(start, "entry"):
        if end >= start + 10 * HOUR:
            raise demo.Problem("No verified exit. Check the position and cutoff.")
        journal.save()
        return "sent"
    return "continue"


def forward(mode, feed, discord, store=None):
    current = demo.now()
    start = window(current)
    if start is None:
        # A delayed launch can still settle an acknowledged position from historical
        # exit-side candles. A current quote is never a substitute for the cutoff.
        if store is not None:
            journal = demo.Journal(":memory:", store)
            pos = store.load()
            if (
                pos
                and pos.phase == "open"
                and pos.flat <= current < pos.flat + 6 * HOUR
            ):
                journal.position = pos
                journal.outcome = feed.recover(pos, pos.flat)
                if not journal.outcome:
                    raise demo.Problem(
                        "No recoverable cutoff price. Review the open signal."
                    )
                demo.track(current, feed, discord, journal)
                heartbeat(pos.start, "done")
                report("Delivered the recovered session result.")
                return
        report("Outside the scheduled Asia forward-test window.")
        return
    split, last = start + HANDOFF, start + 10 * HOUR + MINUTE
    sent = False
    if mode == "second":
        if os.environ.get("SESSION") != start.isoformat() or current < split:
            raise demo.Problem("Invalid or expired session handoff")
        sent = os.environ.get("PREVIOUS") == "sent"
    elif mode != "first":
        raise demo.Problem("Unexpected test phase")
    # A late initial launch can cover the remainder on a single runner.
    end = split if current < split else last
    if end - current > 345 * MINUTE:
        raise demo.Problem("Test window exceeds runner budget")
    report(
        f"Testing the session opened {start.isoformat()} through {end.isoformat()} UTC."
    )
    if current > start + 76 * MINUTE and mode == "first":
        report(
            "::warning::Late startup. Earlier entries cannot be delivered retroactively."
        )
    try:
        state = run_part(start, end, feed, discord, sent, store)
    finally:
        feed.stream.close()
    if end == split and state != "done":
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf8") as f:
            print("session=" + start.isoformat(), file=f)
            print("previous=" + state, file=f)
        report("Session handed off for the remaining scheduled checks.")


def main(mode):
    if os.getenv("GITHUB_REF") != "refs/heads/master":
        raise demo.Problem("Only the default branch can run this integration test")
    if mode == "plan":
        scheduled = os.getenv("GITHUB_EVENT_NAME") == "schedule"
        timer = start_timer(demo.now()) if scheduled else ""
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf8") as f:
            print("timer=" + timer, file=f)
        report(f"Early launch. Using {timer}." if timer else "No start timer needed.")
    elif mode in {"check", "test"}:
        verify(*services(), send_test=mode == "test")
    elif mode in {"first", "second"}:
        forward(mode, *services(), store=State(os.environ["GOLD_POSITION_KEY"]))
    else:
        raise demo.Problem("Unknown mode")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:
        raise SystemExit("::error::" + demo.safe_error(exc)) from None
