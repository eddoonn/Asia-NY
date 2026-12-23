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

## Original research log

The original "Asia session hunts New York's final-hours high/low, then reverses" gold strategy — and why the naive hourly version failed — is documented below and in the research scripts.

## Logic

1. **Reference levels** – Each day's NY late window (default 18:00–22:00 UTC) produces a `high` and `low`. These are "resting liquidity" targets.
2. **Asia session** (default 00:00–09:00 UTC) sweeps one of those levels:
   - Price trades above prior NY-late high → **SHORT** at that high.
   - Price trades below prior NY-late low → **LONG** at that low.
3. **Stop loss** = entry ± `atr_mult * ATR(14)` at trigger time.
4. **Take profit** = fixed R multiple of the risk (`--rr`, default 2R).
5. **Time exit** at end of holding window (default: any bar before 09:00 UTC) if neither SL nor TP hits.

One trade per day maximum; first level touched wins. Ambiguous candles touching both levels in the same hour are skipped.

## Usage

```bash
pip install -r requirements.txt
python backtest.py                       # baseline (video-literal) config
python sweep.py                          # grid search over sessions/entries/targets
```

Tuned config (walk-forward robust winner, GC=F 365d hourly):

```bash
python backtest.py --asia 22-10 --ny-late 19-21 --entry-buffer 1.0 --atr-mult 1.0 \
  --atr-len 10 --rr 0.75 --exit-hour 8 --period 365d
```

| Window | Trades | Win rate | Total R | Profit factor | Max DD |
|---|---|---|---|---|---|
| Last 60d | 46 | 67.4% | +7.8R | 1.52 | 3.3R |
| Last 180d | 138 | 71.7% | +35.4R | 1.96 | 3.3R |
| Last 365d | 272 | 72.4% | +74.5R | 2.05 | 5.5R |
| 365d thirds | ~90 each | — | +26.5 / +28.1 / +19.2 | — | — |

## What the sweep found

| Parameter | Baseline (video-literal) | Tuned | Why |
|---|---|---|---|
| Asia window | 00:00–09:00 UTC | **22:00–10:00 UTC** | sweep starts right at 18:00 ET futures open, not midnight UTC |
| NY-late window | 18:00–22:00 | **19:00–21:00 UTC** | final 2h before futures close hold the real liquidity |
| Entry | touch of level | **level + 1.0×ATR sweep** | a mere poke isn't a grab; require deep penetration |
| Target | 2R | **0.75R** | the reversal is a quick snap-back, not a trend ride |
| Stop | 1.0×ATR14 | **1.0×ATR10** | faster ATR adapts to the post-close volatility shift |
| Baseline result | −39.8R, 27.8% WR | +74.5R, 72.4% WR | |

Methodology: 6,480-config grid; 3-segment consistency filter; then **true out-of-sample test** — sweep on first 70% of data (Jun 2025–Apr 2026), validate top 20 configs on untouched last 30% (Apr–Aug 2026), with 0.3 price-unit round-trip cost modeled.

Out-of-sample results (with costs): **20/20 configs profitable on the test set, median +16.5R in ~4 months.** Best: +17.9R, 68.7% WR, PF 1.75 over 83 test trades. The parameter neighborhood is flat (many near-identical configs cluster at the top), which indicates a real effect rather than a knife-edge fit.

Costs: `--cost 0.3` models ~3 ticks round trip (spread + slippage + fees). The strategy's edge survives: 365d net drops only from +74.5R to +68.5R (PF 1.95) because the small 0.75R targets are hit often while costs are fixed per trade.

Other engine features: `--account/--risk-pct` dollar sizing report, monthly R breakdown, win/loss streaks, avg win/loss.

Caveats: still single instrument (COMEX gold futures); hourly bars hide intrabar sweep-then-reverse sequences; Yahoo data quality during rolls/holidays is imperfect.

Note: Yahoo hourly data only reaches back ~730 days, so examples from the video (e.g., Tue Jun 14, 2022) can't be replayed with this data source.

## Outputs

- `results/trades.csv` – every trade with entry/exit, side, reason (sl/tp/time), R multiple
- `results/equity_curve.png` – cumulative R curve

## Legacy resting orders (manual, eToro or IG)

This separate workflow uses resting orders and requires a session cleanup run.

- `place_orders.py` (~23:05 London): computes the two sweep triggers and places resting entry orders with attached SL (1×ATR10) and TP (0.75R), sized to risk 1%
- `end_session.py` (~09:05 London): cancels unfilled orders and closes anything still open (the backtest's time exit)
- Both post confirmations to Discord

Set `BROKER=etoro` or `BROKER=ig` in `.env` (or pass `--broker`).

### eToro

Uses the public API (https://api-portal.etoro.com): **MIT (market-if-touched) orders** with `triggerRate` = server-side sweep entry; SL/TP attached at creation. Gold = CFD (no spread betting → CGT applies; eToro gold spread ~0.45–0.65, backtest still profitable at 0.5 cost: +64R/yr, PF 1.88).

```bash
# .env: ETORO_MODE=demo, ETORO_PUBLIC_KEY=..., ETORO_USER_KEY=... (account settings, verified account)
python place_orders.py --broker etoro --dry-run
python place_orders.py --broker etoro
```

Sizing: units (oz) = risk$ ÷ stop distance. `end_session.py` looks up each order: pending → cancel; filled → market-close the position.

### IG

Spread betting (tax-free) via REST API; stop orders with attached SL/TP. See `.env.example` for IG_* keys; epic search snippet below.

```python
from config import load_env; load_env()
from ig_client import IGClient
ig = IGClient(); ig.login()
for m in ig.search("GOLD")["markets"]: print(m["epic"], m["instrumentName"])
```

Sizing: `size = risk£ / stop_distance` (£ per point) for spread bets; for CFDs set `IG_CURRENCY=USD` and check contract size/min deal size.

### Schedule (Task Scheduler, local time — 23:05 BST / 22:05 GMT place, 09:05 London end)

```powershell
schtasks /Create /SC DAILY /ST 23:05 /TR "python \"C:\...\asia-gold-reversal\place_orders.py\"" /F
schtasks /Create /SC DAILY /ST 09:05 /TR "python \"C:\...\asia-gold-reversal\end_session.py\"" /F
```

**Run the demo account for at least 4 weeks.** Verify: sweep fills match the backtest's stop-order fill assumption, spread at 23:00–02:00 is near the modeled cost, and TP fills aren't slipping. Leveraged CFDs are high risk — most retail accounts lose money.

## Optional simulated gold alerts

`notify.py` posts the current session state to a Discord channel via webhook:

- **Armed** (gray): NY-late high/low + exact sweep trigger prices for the session
- **Triggered/Open** (blue): sweep happened — entry/stop/target
- **Closed** (green/red): result in R

```bash
echo DISCORD_WEBHOOK=... > .env   # webhook URL, gitignored
python notify.py --test           # verify delivery
python notify.py                  # post current session state
```

For an independent gold simulation, schedule it with Task Scheduler (run at/after 22:10 UTC for the armed message, and optionally again ~08:10 UTC for the result):

```powershell
schtasks /Create /SC DAILY /ST 18:10 /TR "python \"C:\Users\Test Edon\Desktop\MatchForecast codes\asia-gold-reversal\notify.py\"" /F
```

(`/ST` is local time — 18:10 EDT = 22:10 UTC; adjust for your timezone. Re-running later in the session updates the message to Triggered/Closed.)

## Tuning ideas

- `--asia-start/--asia-end` to match your broker's Asia hours (e.g., Tokyo 9am JST = 00:00 UTC)
- `--ny-late-start/--ny-late-end` for what counts as "NY's final hours" (e.g., 19–21 UTC covers post-2pm ET)
- `--rr` and `--atr-mult` for payoff vs. stop tightness
