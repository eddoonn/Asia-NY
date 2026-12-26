# GOLD demo forward test

[Runs and manual controls](https://github.com/eddoonn/Asia-NY/actions/workflows/gold-forward.yml) · [GitHub schedule behavior](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

This test evaluates the combined Asia GOLD signal against eToro market data. It sends Discord alerts for manual demo testing. Its broker requests are limited to instrument 18 candles and bid/ask rates. It cannot inspect your portfolio, submit an order or close a trade. The separate asia-grab workflow has its own behavior and controls.

## What a signal means

- The first check uses completed candles 75 minutes after the 17:00 Chicago open. A CLOSED result or invalid bracket ends the session. Only a check with no directional event permits subsequent checks.
- Later checks follow the original UTC schedule, usually every 15 minutes. A later signal must offer at least one unit of reward per unit of risk at the executable quote. The first check has no minimum.
- The pricing time is one minute after the check. The first fresh ask for a buy or bid for a sell must arrive within 20 seconds. A stale, unavailable or out-of-bracket quote is skipped. This is a scheduled test, not a tick-by-tick price-cross alert.
- The DEMO ENTRY alert shows the side, sampled quote, fixed TP and SL, expiry and cutoff. A manual fill can differ. Ignore expired signals or a setup whose levels have already been crossed. Plan for the 03:00 Chicago cutoff independently. The conditional reminder one minute beforehand is a convenience and cannot tell if you have already closed the trade.
- To compare the demo with the replay, record Discord arrival time, actual fill, TP and SL, exit time and price. No fill records or prices are published by the workflow.

## How scheduling works

The test can start between 15:45 and 03:00 Chicago time for an eligible session. Staggered launches give delayed runs additional chances to start. An early run exits without waiting for a future session. Only one forward workflow can run at a time. A single job covers each check up through 21:15. The handoff begins at 21:18 and gives the next job about 12 minutes to start for 21:30. A late initial launch can test the remainder directly.

Each job uses its own clock. The second receives only the session time and whether an entry was sent. Rejected and already-closed setups finish early. If a runner starts late, the test rebuilds earlier directional posts using completed candles and skips expired entries. If an alert is unconfirmed after an attempted send, the job fails without retrying the post. Cancellation or runner loss can suppress the cutoff reminder. No permanent cross-run trade ledger is stored.

GitHub can delay or drop a scheduled run. Public repositories with no activity for 60 days may have scheduled workflows disabled. Check the run summary for late launches, missing quotes or delivery failures. A successful endpoint test verifies connectivity only. It cannot prove future scheduling, mobile notification delivery or fills. The test is intended for demo evaluation.

## Controls

- The gold-demo-test environment is restricted to the master branch. Its four secret names are GOLD_ETORO_PUBLIC_KEY, GOLD_ETORO_USER_KEY, GOLD_DISCORD_WEBHOOK and GOLD_DISCORD_CHANNEL. Use a market-data-only key if available. Never paste values in a repo file or workflow input.
- The repository variable GOLD_DEMO_ENABLED must equal true to admit scheduled runs and the manual forward option. The default manual check reads data and verifies the destination without sending anything. The test option sends a labelled Discord test on a new dispatch.
- To pause, set GOLD_DEMO_ENABLED to false and cancel any active or queued forward runs. To resume, set it to true. If needed, dispatch forward once within the test window. Keep other versions of the GOLD notifier paused while this test is active.
- To revert to Windows, first pause and cancel the hosted runs. Re-enable and start the AsiaGoldCombinedDemo task on the original PC. The older AsiaGrabNotify15m task and discord-daily-signal workflow represent a different strategy.

## Health alerts and inactivity

[Monitor health](https://github.com/eddoonn/Asia-NY/actions/workflows/gold-health.yml) and [weekly reports](https://github.com/eddoonn/Asia-NY/actions/workflows/gold-report.yml) run in this repository. There is no PC dependency.

- A completed failure, timeout or cancellation of a running test triggers a separate Discord warning with a link to the run. A pending duplicate that GitHub replaces before it starts is ignored. Failure notifications use the existing Discord channel without eToro credentials.
- The forward test records public GitHub commit statuses for its session date, progress and completion. No price, side, order or Discord identifier is included. A valid no-trade decision can finish monitoring early. A log of scheduled launches alone does not count as coverage.
- A separate audit is scheduled twice an hour during the session and daily at 10:17 Chicago time. It checks the current and preceding two Chicago dates from GOLD_HEALTH_SINCE, using the market calendar. It looks for no first check by 18:30, a gap over 45 minutes or missing completion by 03:15. One coverage warning per session is recorded after Discord confirmation. The next successful audit can identify an earlier gap even if monitoring resumed.
- A scheduled [weekly report](GOLD_HEALTH.md) records real Actions and coverage counts on master. Monday publication has a Thursday fallback. A second run in the same ISO week leaves the report unchanged. The audit also warns after 35 days without a master commit. These updates reduce [GitHub's 60-day inactivity risk](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows).
- Scheduled jobs may be delayed or dropped. If all Actions schedules stop, neither the watchdog nor the weekly report can run. If Discord or its webhook fails, check the Actions logs. The monitor health workflow contains a manual test option that posts a clearly marked health check.
- Setting GOLD_DEMO_ENABLED to false deliberately pauses coverage warnings. When resuming after a long pause, set GOLD_HEALTH_SINCE to the new UTC start in ISO format before enabling. Check that all three workflows are enabled.

## Development

The CI workflow tests synthetic summer and winter sessions, handoff boundaries, fresh quotes, duplicate suppression, timeouts, channel checks and stale signals without any secrets. The live jobs install packages from the hash-locked Linux Python 3.11 requirements file. The compile command for updating that lock appears in its header. Check calendar closures before extending testing into a new year.

