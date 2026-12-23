# Asia Grab gold study

**Keep the strategy in simulation.** Fixed levels reduced losses relative to the corrected rolling rule. Neither baseline nor either proposed change passed the profitability checks. Historical simulations assume fixed risk per trade, without compounding. One R is the planned distance from entry to stop, before costs.

## Method

* Use the most recent complete pair of 19:00 and 20:00 UTC hours within seven days. Trade from 17:00 Chicago time to 03:00 the next morning, allowing for daylight saving. The calendar has a finite holiday table. Missing sessions are screened separately.
* The short trigger is the range high plus the mean true range of ten completed hourly bars. The long trigger is the low minus that distance. Fixed holds the opening pair all night. Rolling refreshes hourly until entry. Both lock each fill, stop and target, take one trade at most, risk one ATR and target 0.75R.
* Require a price crossing. Skip the entire session if the first bar opens through the trigger or both directions fire together. In the entry bar require the open at the trigger or a close through the target to prove a post-entry target. Otherwise wait for another bar. Charge the stop first on a tie and use the adverse open for a gap through a held stop. The optimistic sensitivity gives ambiguous targets priority. The time exit uses the first open at the cutoff or up to five minutes later. Unresolved positions have no realized return.
* Count net R as signed price change less 0.30 price units, divided by initial risk distance. Also test 0 and 0.60. Costs are assumptions. Bid/ask depth, contract roll adjustments, tick rounding, actual slippage, commissions and notification latency are not individually modeled. Single-bar OHLC cannot establish every touch sequence. Hourly futures have particularly wide outcome uncertainty.
* Both reference hours need at least half their expected bars. Require at least 90% coverage during the trading window, start within 15 minutes, no gaps over 15 minutes (one hour for hourly bars), and a cutoff quote. These are common retrospective coverage screens across models. Untraded eligible sessions contribute zero R. They are excluded from the win rate. Results are dated by cutoff in UTC.
* Confirmation waits for a completed five-minute close back inside the trigger, cancels on an intervening stop and buys or sells the next five-minute open only if still inside the trigger and short of the original target. Stop and reward are then measured from the new fill using the original ATR. The trend filter accepts only trades aligned with the prior 24-hour-bar price change as of the session open. Neither variant is enabled for alerts.

## Results

The design and acceptance criteria were recorded before the study in 79ddefe. Commit 5e77d95 recorded the decision to adopt no alternative after development through 2015 and validation in 2016–20. All four changes lost money in validation. The final window is a historical holdout for the new experiments. The original strategy and the recent Discord examples were previously known.

| Primary one-minute spot sample | Trades | Win rate | Net R | 2021 onward | 2021 onward at double cost |
|---|---:|---:|---:|---:|---:|
| rolling | 3,616 | 52.5% | -586.86 | -102.45 | -189.38 |
| fixed | 2,651 | 51.6% | -317.42 | -39.21 | -81.09 |
| rolling-confirmation | 2,826 | 54.6% | -319.18 | -82.27 | -153.71 |
| fixed-confirmation | 2,119 | 51.9% | -195.37 | -51.53 | -88.11 |
| rolling-trend | 1,685 | 53.8% | -216.12 | -33.81 | -76.23 |
| fixed-trend | 1,183 | 51.6% | -126.75 | -7.45 | -27.00 |

On 1,445 held-out sessions, fixed improved net R per eligible session by 0.044 versus rolling. A paired bootstrap resampling whole months 10,000 times gave a 95% interval of +0.010 to +0.080R per session. That is a relative improvement. Fixed earned 2.67R gross and lost 39.21R net. The fixed trend variant had the smallest holdout loss at 7.45R, on 412 trades. Its 12.10R gross failed to cover 19.55R of modeled costs. The secondary archive also showed a loss for that variation, 13.33R in its holdout. No parameter search followed the holdout.

| Feed and resolution | Eligible sessions | Rolling net R | Fixed net R |
|---|---:|---:|---:|
| Dukascopy XAUUSD, Jan 2008 to Aug 2026, 1m | 4,755 | −586.86 | −317.42 |
| Secondary XAUUSD, May 2011 to Jan 2026, 1m | 3,564 | −411.65 | −169.25 |
| GC=F, Dec 27 2024 to Dec 23 2026, 1h | 482 | −33.93 | −24.62 |
| GC=F, Oct 26 to Dec 23 2026, 5m | 41 | −0.15 | +2.49 |
| GC=F, Nov 25 to Dec 23 2026, 1m | 19 | +0.70 | +3.23 |

The market histories overlap and must not be added together. The two spot archives are proxies. The longer futures replay can reach +123.89R for fixed and +165.41R for rolling if every ambiguous bar goes in the trader's favor. This large range makes hourly data inconclusive. The minute and five-minute futures outcomes agreed in all 19 shared sessions. Fixed on five-minute futures skipped three gaps. A hypothetical extra 1R loss on each would erase the short sample's gain. This test uses the ladder calculable at session open. The earlier Discord audit used the first posted ARMED price, sometimes minutes or hours later.

## Reproduction

Use Python 3.11 with the repository dependencies and pyarrow for parquet. The two spot downloads are pinned to exact snapshots.

* [Dukascopy archive](https://huggingface.co/datasets/Rogendo/forex-dukas-copy/resolve/3507e5e8e906213e1502d45480f60a1cb0104967/cache/XAUUSD_1min_20080101_20260812.parquet) has 6,676,711 minute rows with UTC timestamps. Save as duka.parquet.
* [Secondary archive](https://huggingface.co/datasets/zaidsheikh0315/xauusd-historical-candles-2004-2026/resolve/f2456ad068ea1e3fb0944a6f0f01197c018d6152/1m.parquet) has 6,789,606 rows, starting June 2004. Save as long.parquet. The clock is inferred from Friday closes and alignment with the primary series. Use Berlin wall time before May 9 2011 and Helsinki wall time thereafter. The earlier years lack sufficient coverage for the overnight strategy. On the overlap, the median weekly hourly price-change correlation after alignment was 0.998. This check is not an independent market.
* [Yahoo GC=F](https://finance.yahoo.com/quote/GC%3DF/) via yfinance, auto_adjust disabled. CSV timestamps are UTC bar starts with Open, High, Low, Close. The hourly download starts 2024-12-24, the five-minute one starts 2026-10-25, and the one-minute one starts 2026-11-24. All end before 2026-12-23 12:00 UTC. Use completed hourly futures prices for indicator history with both fine resolutions. Yahoo intraday history rolls off and may be revised. Reproducing those dates later requires an archived feed.

```bash
python -m pip install -r requirements.txt pyarrow
python gold_study.py duka.parquet --minutes 1 --until 2021-01-01 --out results/dev
python gold_study.py duka.parquet --minutes 1 --out results/primary
python gold_study.py long.parquet --minutes 1 --clock broker --out results/secondary
python gold_study.py 60m-full.csv --minutes 60 --out results/final60
python gold_study.py 5m-full.csv --minutes 5 --hourly 60m-full.csv --out results/final5
python gold_study.py 1m-full.csv --minutes 1 --hourly 60m-full.csv --out results/final1
```

Each run writes summary.csv, sessions.csv and excluded.csv. The session ledger includes entry and exit times, prices, risk distance, resolution of each exit, the conservative result and the optimistic sensitivity. Use paired_interval in gold_study.py on the same eligible sessions to compare two models. Period labels in the CLI use the primary calendar split on all inputs. The futures data is diagnostic only.
