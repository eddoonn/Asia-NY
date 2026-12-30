# GOLD demo forward test

[Runs and manual controls](https://github.com/eddoonn/Asia-NY/actions/workflows/gold-forward.yml) · [GitHub schedule behavior](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

This test evaluates the combined Asia GOLD signal against eToro market data. It sends Discord alerts for manual demo testing. Its broker requests are limited to instrument 18 candles and bid/ask rates. It cannot inspect your portfolio, submit an order or close a trade. The separate asia-grab workflow has its own behavior and controls.

## What a signal means

- The first check uses completed candles 75 minutes after the 17:00 Chicago open. A CLOSED result or invalid bracket ends the session. Only a check with no directional event permits subsequent checks.
- Later checks follow the original UTC schedule, usually every 15 minutes. A later signal must offer at least one unit of reward per unit of risk at the executable quote. The first check has no minimum.
- Pricing starts one minute after the check. The monitor opens the GOLD stream 12 seconds early and discards quotes from before pricing starts. It uses the first fresh ask for a buy or bid for a sell. If the stream is quiet or stale, the HTTP rates endpoint can supply the quote. Both sources must meet the same 20-second deadline, 10-second maximum age and two-second clock tolerance. An ineligible first fresh quote ends the session.
- The DEMO ENTRY alert shows the side, sampled quote, fixed TP and SL, expiry and cutoff. A manual fill can differ. Ignore expired signals or a setup whose levels have already been crossed. Plan for the 03:00 Chicago cutoff independently. The conditional reminder one minute beforehand is a convenience and cannot tell if you have already closed the trade.
- To compare the demo with the replay, record Discord arrival time, actual fill, TP and SL, exit time and price. No fill records or prices are published by the workflow.

## How the result is calculated

Only a confirmed DEMO ENTRY starts a simulated trade. The monitor uses the [eToro GOLD rate stream](https://api-portal.etoro.com/core/websocket/notifications/market-data-feeds-rates/instrument-rates) and the alert's fixed entry, target and stop. Long exits use the bid. Short exits use the ask. The first observed touch closes at the posted level. A position still open at 03:00 Chicago closes at the first fresh exit-side quote in that minute. The one-minute reminder is sent only if the signal is still open.

Each DEMO RESULT includes TP HIT, SL HIT or SESSION CLOSE, direction, prices, times, point change and signed R. One R is the absolute distance between the entry and stop. Divide exit minus entry by that distance for a long, or entry minus exit for a short. A target can be worth less or more than 1R. Results describe the signal and exclude account-specific fills, financing, fees and slippage.

The monitor tries to recover missed intervals from one-minute candles on the exit side. A recovered opening gap through a stop uses the worse opening price. When both levels were crossed in a single recovered minute with no known order, the result explicitly assumes the stop came first. Unavailable quotes and sampling gaps are flagged on the result because an earlier touch could have been missed. A delayed run can recover a result for up to six hours after cutoff. Missing cutoff prices trigger a monitoring failure rather than an invented result.

## How scheduling works

The price monitor can start between 15:45 and 03:00 Chicago time for an eligible session. A scheduled run that reaches the planner earlier on the same day can now use a [GitHub environment wait timer](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments#wait-timer) before the monitor starts. An additional launch is requested at 12:47 Chicago time. Only one forward workflow can run at a time.

| Planner arrival in Chicago | Action on a session day |
| --- | --- |
| 11:45 up to 13:45 | Use `gold-start-4h` with a 240-minute wait |
| 13:45 up to 15:45 | Use `gold-start-2h` with a 120-minute wait |
| All other times, holidays and manual dispatches | Skip the timer and apply the ordinary session and recovery checks |

The planner reads the Chicago exchange calendar. The timer job has no token permissions and waits for GitHub to release it before a runner starts. Both timer environments must stay restricted to the `master` branch with no secrets, no required reviewers and the exact wait times above. Leave the separate `gold-demo-test` environment unchanged. A waiting or successful timer is not a price check. Look for the dated GOLD coverage status after 18:15 Chicago time. A valid no-trade decision can finish the session immediately.

The monitor rechecks the actual time after release. The first monitor job covers each check up through 21:15. The handoff begins at 21:18 and gives the next job about 12 minutes to start for 21:30. A late initial launch can test the remainder directly. To undo the timer change, revert the scheduling commit before removing either environment. Cancel any queued or waiting runs of the old version before deleting the environments.

Each job uses its own clock. Rejected and already-closed setups finish early. If a runner starts late, the test rebuilds earlier directional posts using completed candles and skips expired entries. A dedicated gold-demo-state branch holds an encrypted position checkpoint. Only the protected workflow reads and updates it. The next job can continue an open signal or recognize one already closed. The checkpoint is marked before sending the result. If delivery is uncertain the job stops and raises a health alert to avoid sending a duplicate. Cancellation or runner loss can suppress the cutoff reminder.

GitHub can delay or drop a scheduled run. Public repositories with no activity for 60 days may have scheduled workflows disabled. Check the run summary for late launches, missing quotes or delivery failures. A successful endpoint test verifies connectivity only. It cannot prove future scheduling, mobile notification delivery or fills. The test is intended for demo evaluation.

## Controls

- The gold-demo-test environment is restricted to the master branch. It holds GOLD_ETORO_PUBLIC_KEY, GOLD_ETORO_USER_KEY, GOLD_DISCORD_WEBHOOK, GOLD_DISCORD_CHANNEL and GOLD_POSITION_KEY. The last key protects the checkpoint. Keep it when updating the workflow. Rotating it requires migrating the checkpoint first. Use a market-data-only key if available. Never paste values in a repo file or workflow input.
- The repository variable GOLD_DEMO_ENABLED must equal true to admit scheduled runs and the manual forward option. The default manual check verifies the destination and reads market data without sending a signal. During market hours it exercises the entry pricing window and logs the source and quote age. The test option sends a labelled Discord test on a new dispatch.
- To pause, set GOLD_DEMO_ENABLED to false and cancel any active or queued forward runs. To resume, set it to true. If needed, dispatch forward once within the test window. Keep other versions of the GOLD notifier paused while this test is active.
- To revert to Windows, first pause and cancel the hosted runs. Re-enable and start the AsiaGoldCombinedDemo task on the original PC. The older AsiaGrabNotify15m task and discord-daily-signal workflow represent a different strategy.

## Health alerts and inactivity

[Monitor health](https://github.com/eddoonn/Asia-NY/actions/workflows/gold-health.yml) and [weekly reports](https://github.com/eddoonn/Asia-NY/actions/workflows/gold-report.yml) run in this repository. There is no PC dependency.

- A completed failure, timeout or cancellation of a running test triggers a separate Discord warning with a link to the run. A pending duplicate that GitHub replaces before it starts is ignored. Failure notifications use the existing Discord channel without eToro credentials.
- If neither feed supplies a fresh price before the deadline, the worker records `quote unavailable` and fails without sending an entry. This ends the session, so the watchdog stops expecting updates. The failure handler and the audit share one notice per session for this incident. After ten minutes the audit can send the warning if delivery has not been recorded.
- The forward test records public GitHub commit statuses for its session date, progress and completion. No price, side, order or Discord identifier is included. A valid no-trade decision can finish monitoring early. A log of scheduled launches alone does not count as coverage.
- A separate audit is scheduled twice an hour during the session and daily at 10:17 Chicago time. It checks the current and preceding two Chicago dates from GOLD_HEALTH_SINCE, using the market calendar. It looks for no first check by 18:30, a gap over 45 minutes or missing completion by 03:15. One coverage warning per session is recorded after Discord confirmation. The next successful audit can identify an earlier gap even if monitoring resumed.
- A scheduled [weekly report](GOLD_HEALTH.md) records real Actions and coverage counts on master. Monday publication has a Thursday fallback. A second run in the same ISO week leaves the report unchanged. The audit also warns after 35 days without a master commit. These updates reduce [GitHub's 60-day inactivity risk](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows).
- Scheduled jobs may be delayed or dropped. If all Actions schedules stop, neither the watchdog nor the weekly report can run. If Discord or its webhook fails, check the Actions logs. The monitor health workflow contains a manual test option that posts a clearly marked health check.
- Setting GOLD_DEMO_ENABLED to false deliberately pauses coverage warnings. When resuming after a long pause, set GOLD_HEALTH_SINCE to the new UTC start in ISO format before enabling. Check that all three workflows are enabled.

## Development

The CI workflow tests synthetic summer and winter sessions, handoff boundaries, fresh quotes, duplicate suppression, timeouts, channel checks and stale signals without any secrets. The live jobs install packages from the hash-locked Linux Python 3.11 requirements file. The compile command for updating that lock appears in its header. Check calendar closures before extending testing into a new year.

