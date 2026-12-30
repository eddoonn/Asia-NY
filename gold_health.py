"""GOLD forward-test health checks. This file needs only Python's standard library."""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

UTC = timezone.utc
CT = ZoneInfo("America/Chicago")
REPO = "eddoonn/Asia-NY"
WEB = "https://github.com/" + REPO
RUNS = WEB + "/actions/workflows/gold-forward.yml"
FLOW = "actions/workflows/gold-forward.yml"
REPORT = "GOLD_HEALTH.md"
MIN = timedelta(minutes=1)
DAY = timedelta(days=1)
QUOTE_MISSED = "quote unavailable"


def utc():
    return datetime.now(UTC)


def parse(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class Direct(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(url, headers, body=None, method="GET"):
    headers = {
        **headers,
        "Content-Type": "application/json",
        "User-Agent": "GOLD-demo-health/1.0",
    }
    payload = json.dumps(body).encode() if body is not None else None
    req = Request(url, data=payload, headers=headers, method=method)
    with build_opener(Direct()).open(req, timeout=6) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def api(path, body=None, method="GET"):
    return request(
        "https://api.github.com/repos/" + REPO + "/" + path,
        {
            "Authorization": "Bearer " + os.environ["GH_TOKEN"],
            "Accept": "application/vnd.github+json",
        },
        body,
        method,
    )


def discord(text):
    hook = os.environ["GOLD_DISCORD_WEBHOOK"]
    channel = os.environ["GOLD_DISCORD_CHANNEL"]
    if not re.fullmatch(
        r"https://(?:discord|discordapp)\.com/api/(?:v\d+/)?webhooks/\d+/[\w.-]+", hook
    ):
        raise ValueError("Invalid webhook")
    if not channel.isdigit() or request(hook, {})["channel_id"] != channel:
        raise ValueError("Unexpected Discord channel")
    result = request(
        hook + "?wait=true",
        {},
        {"content": text, "allowed_mentions": {"parse": []}},
        "POST",
    )
    if result["channel_id"] != channel or not result.get("id"):
        raise ValueError("No delivery confirmation")
    print("Discord confirmed health notification.", flush=True)


def record(context, description):
    # This status describes a successful checkpoint, never a trade or an account.
    api(
        "statuses/" + os.environ["GITHUB_SHA"],
        {
            "state": "success",
            "context": context,
            "description": description,
            "target_url": WEB + "/actions/runs/" + os.environ["GITHUB_RUN_ID"],
        },
        "POST",
    )


def heartbeat(start, phase):
    if not os.getenv("GOLD_CAPTURE_HEALTH"):
        return
    day = start.astimezone(CT).date().isoformat()
    try:
        record("GOLD coverage " + day, phase)
    except Exception as exc:
        # Never stop pricing a live check if only GitHub's reporting API fails.
        print(
            "::warning::Heartbeat publication failed (" + type(exc).__name__ + ").",
            flush=True,
        )


def sessions(since, now):
    # Reuse the production holiday calendar. This import is only needed by the
    # scheduled coverage audit, never by the separate failure notification path.
    from market_calendar import session_open_on

    for back in range(2, -1, -1):
        day = now.astimezone(CT).date() - back * DAY
        slot = session_open_on(day)
        if slot and since <= slot[0] and now >= slot[0] + 90 * MIN:
            yield day.isoformat(), slot[0].to_pydatetime()


def coverage(start, now, points):
    """Identify a missed start, a stalled check loop, or a missing conclusion."""
    points = sorted(
        (stamp, state)
        for stamp, state in points
        if start + 75 * MIN <= stamp <= start + 615 * MIN
        and state in ("running", "done", QUOTE_MISSED)
    )
    if now < start + 90 * MIN:
        return None
    if not points:
        return "No price check was confirmed by 18:30 Chicago time."
    if points[0][0] > start + 90 * MIN:
        return "The monitor started late. It may have missed the first entry."
    previous = start + 75 * MIN
    for stamp, state in points:
        if stamp - previous > 45 * MIN:
            return "There was a gap of more than 45 minutes between monitoring updates."
        if state in ("done", QUOTE_MISSED):
            return None
        previous = stamp
    if now >= start + 615 * MIN:
        return "The monitor did not confirm completion by 03:15 Chicago time."
    if now - previous > 45 * MIN:
        return "No monitoring update for over 45 minutes. The worker may be stalled."
    return None


def runs(since):
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    return api(FLOW + "/runs?branch=master&per_page=100&created=%3E%3D" + stamp)[
        "workflow_runs"
    ]


def recent_statuses(now, days=3, coverage_url=None):
    # Workers may still be running at a previous commit when master advances.
    since = now - days * DAY
    shas = {os.environ["GITHUB_SHA"]}
    shas.update(r["head_sha"] for r in runs(since))
    shas.update(
        c["sha"]
        for c in api(
            "commits?sha=master&per_page=50&since="
            + since.strftime("%Y-%m-%dT%H:%M:%SZ")
        )
    )
    result = {}
    for sha in sorted(shas):
        for page in range(1, 5):
            items = api(f"commits/{sha}/statuses?per_page=100&page={page}")
            for status in items:
                if (status.get("creator") or {}).get("login") != "github-actions[bot]":
                    continue
                # A failure belongs only to its own run. Keep notices from all
                # commits so a coverage audit and a delayed failure can deduplicate.
                if (
                    coverage_url
                    and status["context"].startswith("GOLD coverage ")
                    and status.get("target_url") != coverage_url
                ):
                    continue
                stamp = parse(status["created_at"])
                if stamp >= since:
                    result.setdefault(status["context"], []).append(
                        (stamp, status["description"])
                    )
            if len(items) < 100 or parse(items[-1]["created_at"]) < since:
                break
    return result


def notify(key, text, seen, link=RUNS):
    if any(value == key for _, value in seen.get("GOLD health notice", [])):
        print("This incident was already reported.")
        return
    discord(
        "**GOLD demo monitor · warning**\n"
        + text
        + "\nCheck the workflow before relying on new signals.\n<"
        + link
        + ">"
    )
    record("GOLD health notice", key)


def quote_notice(day, seen, link=RUNS):
    notify(
        "quote-" + day,
        f"Session opened {day} in Chicago. No fresh GOLD quote arrived within "
        "20 seconds. No DEMO ENTRY was sent. Monitoring ended for this session.",
        seen,
        link,
    )


def failure(event):
    run = event["workflow_run"]
    if run["head_branch"] != "master" or run["head_repository"]["full_name"] != REPO:
        return
    if run["name"] not in ("GOLD demo forward test", "GOLD weekly health report"):
        return
    if run["conclusion"] in ("success", "skipped", "neutral"):
        return
    rid = int(run["id"])
    if run["conclusion"] == "cancelled":
        jobs = api(f"actions/runs/{rid}/jobs")["jobs"]
        # GitHub routinely replaces pending duplicate launches before they start.
        if not any(j.get("runner_id") and j["conclusion"] != "skipped" for j in jobs):
            print("A pending start was superseded.")
            return
    kind = (
        "Forward test"
        if run["name"] == "GOLD demo forward test"
        else "Weekly health report"
    )
    reason = {
        "failure": "failed",
        "cancelled": "was cancelled",
        "timed_out": "timed out",
    }.get(run["conclusion"], "stopped unexpectedly")
    if os.getenv("GITHUB_RUN_ATTEMPT", "1") == "1":
        if kind == "Forward test" and run["conclusion"] == "failure":
            link = f"{WEB}/actions/runs/{rid}"
            try:
                seen = recent_statuses(utc(), coverage_url=link)
            except Exception:
                # A status API outage must never silence the original failure alert.
                seen = {}
            for context, checks in seen.items():
                day = re.fullmatch(r"GOLD coverage (\d{4}-\d{2}-\d{2})", context)
                if day and any(phase == QUOTE_MISSED for _, phase in checks):
                    quote_notice(day[1], seen, link)
                    return
        discord(
            f"**GOLD demo monitor · warning**\n{kind} {reason}. Check the run before relying on new signals.\n<{WEB}/actions/runs/{rid}>"
        )


def audit(now):
    if os.getenv("GOLD_ENABLED") == "false":
        print("Monitoring is paused by configuration.")
        return
    current = api(FLOW)["state"]
    seen = recent_statuses(now)
    if os.getenv("GOLD_ENABLED") != "true":
        notify(
            "flag-" + now.date().isoformat(),
            "The GOLD enable flag is missing or invalid. Scheduled checks cannot start.",
            seen,
        )
        return
    if current != "active":
        notify(
            "disabled-" + now.date().isoformat(),
            "GitHub reports the GOLD workflow is disabled.",
            seen,
        )
        return
    since = parse(os.environ["COVERAGE_SINCE"])
    for day, start in sessions(since, now):
        points = seen.get("GOLD coverage " + day, [])
        # Allow the immediate failure handler time to post and record its notice.
        if any(phase == QUOTE_MISSED and now - t >= 10 * MIN for t, phase in points):
            quote_notice(day, seen)
        issue = coverage(start, now, points)
        if issue:
            notify(
                "coverage-" + day, f"Session opened {day} in Chicago. " + issue, seen
            )
    updated = parse(api("commits/master")["commit"]["committer"]["date"])
    if now - updated >= 35 * DAY:
        notify(
            "activity-" + now.date().isoformat(),
            "No master commit in 35 days. Inspect the weekly report before GitHub’s inactivity limit.",
            seen,
        )
    print("Checked workflow status, session coverage and repository activity.")


def weekly(now):
    # One operational report per ISO week. A second schedule catches a missed run.
    week = now.strftime("%G-W%V")
    target = "contents/" + REPORT
    previous = None
    try:
        previous = api(target + "?ref=master")
    except HTTPError as exc:
        if exc.code != 404:
            raise
    if previous and f"Week {week}" in base64.b64decode(previous["content"]).decode():
        print("This week is already recorded.")
        return
    history = runs(now - 7 * DAY)
    points = recent_statuses(now, 7)
    sessions_checked = [
        records for name, records in points.items() if name.startswith("GOLD coverage ")
    ]
    finished = sum(
        any(phase == "done" for _, phase in records) for records in sessions_checked
    )
    scheduled = [r for r in history if r["event"] == "schedule"]
    failed = sum(
        r["conclusion"]
        in ("failure", "timed_out", "startup_failure", "action_required")
        for r in history
    )
    status = api(FLOW)["state"]
    body = f"""# GOLD demo monitoring report

Week {week} · Updated {now:%Y-%m-%d %H:%M} UTC

| Last seven days | Count |
| --- | ---: |
| Scheduled launches | {len(scheduled)} |
| Manual launches | {len(history) - len(scheduled)} |
| Successful runs | {sum(r["conclusion"] == "success" for r in history)} |
| Failed or timed out | {failed} |
| Cancelled, including superseded starts | {sum(r["conclusion"] == "cancelled" for r in history)} |
| Still pending or running | {sum(r["status"] != "completed" for r in history)} |
| Sessions reporting progress | {len(sessions_checked)} |
| Sessions reporting completion | {finished} |

The workflow is **{status}**. A launch can finish outside trading hours. Counts here describe workflow execution. The session watchdog checks actual price-check updates separately.

[Run history]({RUNS}) · [What these checks cover](GOLD_FORWARD.md)
"""
    payload = {
        "branch": "master",
        "message": f"Record GOLD demo workflow reliability for {week}",
        "content": base64.b64encode(body.encode()).decode(),
    }
    if previous:
        payload["sha"] = previous["sha"]
    api(target, payload, "PUT")
    print("Published the weekly workflow report.")


def main(mode):
    if (
        os.environ.get("GITHUB_REF") != "refs/heads/master"
        or os.environ.get("GITHUB_REPOSITORY") != REPO
    ):
        raise ValueError("Unexpected branch or repo")
    if mode == "report":
        weekly(utc())
    elif mode == "failure":
        failure(
            json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf8"))
        )
    elif mode == "audit":
        audit(utc())
    elif mode == "test" and os.getenv("GITHUB_RUN_ATTEMPT") == "1":
        record("GOLD health self-test", "Testing GitHub health status publication")
        discord(
            "**TEST ONLY · GOLD monitor health**\nThe Discord failure alert path is working. This is a planned test. No outage or trading signal."
        )
    else:
        raise ValueError("Unexpected mode")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:
        # URLs in transport exceptions can contain the webhook token.
        raise SystemExit(
            "::error::Health check failed (" + type(exc).__name__ + ")."
        ) from None
