# Asia-NY · Tokyo and London sweep reclaims

The scheduled GitHub Actions job monitors hourly FX bars, submits eToro demo orders on a failed breakout and posts submissions and session results to Discord. The older gold signal is available manually and is labelled as a simulation.

| Profile | Instruments | Reference | Sweep depth | Stop beyond wick | Scheduled exit |
|---|---|---|---|---|---|
| Tokyo | USDJPY, EURJPY, GBPJPY, AUDJPY | Previous 19–21 UTC range | 1 ATR | 0.5 ATR | 03:00 Chicago |
| London | EURUSD, GBPUSD, USDJPY | Asia range through the previous bar | 0.5 ATR | 0.25 ATR | 12:00 Chicago |

A signal requires an hourly close back across the swept boundary. The target is the other end of the range. Both profiles use ATR(10). The monitor skips ambiguous two-sided sweeps, stale candles, Tokyo sessions opening Sunday and new Tokyo entries once cleanup starts.

## Risk correction and historical results

One R is the distance from the simulated fill to its protective stop. Net R equals signed price change minus the configured round-trip cost, divided by this distance. The old wick-stop calculation used the sweep threshold as its starting point even though a reclaim fills at the next open. This understated risk on many trades.

The original 2026 study through August 24 included 17 London gold trades. Holding all 207 entries, exits and costs fixed changes **+202.739R to +20.945R**. The win rate stays at 55.56%. Tokyo changes from +45.679R to +11.242R and London from +157.060R to +9.703R. These results supersede the previous claims.

The corrected research scripts also remove gold and reject entries already outside the stop and target. A later valid setup in the session can still qualify. Three targets had already been passed in the August sample and one session produced another valid signal.

| 2026 sample from January 1 | Trades | Win rate | Net R | Max drawdown |
|---|---:|---:|---:|---:|
| FX research through Aug 24 | 188 | 58.51% | +25.684 | 11.862R |
| FX research through Dec 22 | 300 | 54.33% | +13.773 | 23.246R |
| FX monitor replay through Dec 22 | 184 | 48.91% | −11.163 | 18.602R |

The fixed-UTC research model preserves the original session hours, suppresses entry-bar targets and exits on the close of the specified exit bar. Doubling costs reduces the 300-trade result to −3.518R. The separate monitor replay uses the calendar, the monitor's entry cutoffs, immediate attached targets and the flat hour's opening price. It approximates fills with hourly prices and assumes checks run on time. Neither series measures broker P&L. Results depend on Yahoo Finance historical data, which may change.

## Reproducing the FX backtests

Use Python 3.11. The cutoff is exclusive and both verifications use a 365-day data window. Run the report after each verification to read the most recent run.

```bash
python -m pip install -r requirements.txt
python deep_verify.py --until 2026-08-24T21:00Z
python deep_report.py
python deep_verify.py --until 2026-12-23
python deep_report.py
python backtest_monitor.py --until 2026-12-23
```

The verification double-runs each configuration and checks individual fills, stops, targets and returns against hourly bars. The monitor replay writes `results/monitor_trades.csv`. Run the offline suite with `python -m pip install pytest`, `python -m pytest -q` and `python smoke_workflows.py`. Running `test_e2e.py` directly submits a broker order using the configured account.

## Scheduled operations

- `asiagrab.yml` serializes runs. It uses demo mode, a configured account size of 10,000 and 1% per trade. The monitor and cleanup share the same working copy. Cleanup checks Chicago time and retries in the following hour. Manual `end` handles all tracked profiles. Manual `place` uses the older resting-order strategy.
- `order_state.py` restores and saves the encrypted `state/orders.enc` bundle. Readable order records stay under ignored `results/`. The encryption key is derived from the existing `ETORO_USER_KEY` and mode. Resolve open sessions before rotating the key. A failed restore stops trading. A failed push needs reconciliation against the broker before retrying. The first run cannot recover positions whose records were never saved.
- Order submission messages use the signal price. Broker history supplies confirmed results. The report marks estimates based on close prices. Unresolved orders stay in state for retry.
- `discord-notify.yml` is manual only. Any separately configured local task running `notify.py` continues to send simulated gold messages until disabled.
- The scripts use the repository's Globex calendar, including its metals holiday table. Check instrument-specific trading hours separately. Workflow delays, data gaps and broker fills can all change outcomes.

## Gold simulation and backtests

The old hourly gold performance claims have been withdrawn. An hourly target could be counted before a simulated fill, and recalculating volatility during the entry bar changed the quoted prices. Use [the corrected study](GOLD_STUDY.md) and [the prespecified comparisons](GOLD_PLAN.md). The standalone backtest and historical tuning scripts have different defaults and are unsuitable for reproducing this study.

```bash
python gold_study.py bars.csv --minutes 5 --out results/gold
python notify.py --dry-run
python notify.py --mode rolling --dry-run
python notify.py --digest --dry-run
```

The gold simulation defaults to fixed ARMED prices. Both modes use completed five-minute bars and report simulated results. The weekly digest reconstructs sessions from history. Late results are labelled as replays when no opening trade was recorded. The local runner now uses its own checkout and calls the notifier once. Keep one writer, one model and one persistent state path per alert stream. A manual workflow with --no-state is a standalone snapshot and cannot deduplicate across machines or separate invocations. The repository does not enable scheduled gold signals on this branch.

## Legacy resting orders (manual, eToro or IG)

This separate workflow uses resting orders and requires a session cleanup run.

- `place_orders.py` (~23:05 London): computes the two sweep triggers and places resting entry orders with attached SL (1×ATR10) and TP (0.75R), sized to risk 1%
- `end_session.py` (~09:05 London): cancels unfilled orders and closes anything still open (the backtest's time exit)
- Both post confirmations to Discord

Set `BROKER=etoro` or `BROKER=ig` in `.env` (or pass `--broker`).

### eToro

The eToro adapter submits resting market-if-touched entries and attaches the stop and target. Prices and costs may differ from the futures feed. The manual gold path pins the opening ladder and declines late, already swept setups. The simulation assumes only one side can fill. A pair of resting broker orders can behave differently.

```bash
python place_orders.py --broker etoro --dry-run
```

### IG

Review the instrument, currency and point value in the IG configuration before modelling risk. See .env.example for the adapter settings.
