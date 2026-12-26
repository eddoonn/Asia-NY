"""Bounded GitHub Actions integration test of GOLD alert timing against live demo data."""

import os
import re
import sys

import gold_demo as demo
from gold_health import heartbeat
from gold_rules import HOUR, MINUTE, hourly_inputs
from market_calendar import session_windows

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
    if send_test:
        if os.getenv("GITHUB_RUN_ATTEMPT") != "1":
            raise demo.Problem("A rerun cannot send another test")
        discord.send(TEST)
        report("Discord confirmed the labelled delivery test.")


def run_part(start, end, feed, discord, sent=False):
    """No signal replay after a delayed start. No persisted credentials or public fills."""
    journal = demo.Journal(":memory:")
    if sent:
        journal.record(start, "entry", "sent earlier")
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
                journal.lookup(start, k) == "unconfirmed" for k in ("entry", "cutoff")
            ):
                raise demo.Problem(
                    "Delivery unconfirmed. Suppressing duplicate."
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
                raise demo.Problem(
                    "No fresh quote inside the pricing window. Signal skipped."
                )
            report("First directional event resolved without an eligible demo entry.")
            if result != "missed earlier post":
                heartbeat(start, "done")
            return "done"
        if journal.lookup(start, "cutoff"):
            heartbeat(start, "done")
            report("Time reminder delivered.")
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
        demo.until(min(wake, end, demo.now() + 15 * MINUTE))
    if journal.lookup(start, "entry"):
        if end >= start + 10 * HOUR:
            raise demo.Problem("Check the time reminder. Its delivery window ended.")
        return "sent"
    return "continue"


def forward(mode, feed, discord):
    current = demo.now()
    start = window(current)
    if start is None:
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
    state = run_part(start, end, feed, discord, sent)
    if end == split and state != "done":
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf8") as f:
            print("session=" + start.isoformat(), file=f)
            print("previous=" + state, file=f)
        report("Session handed off for the remaining scheduled checks.")


def main(mode):
    if os.getenv("GITHUB_REF") != "refs/heads/master":
        raise demo.Problem("Only the default branch can run this integration test")
    if mode in {"check", "test"}:
        verify(*services(), send_test=mode == "test")
    elif mode in {"first", "second"}:
        forward(mode, *services())
    else:
        raise demo.Problem("Unknown mode")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:
        raise SystemExit("::error::" + demo.safe_error(exc)) from None
