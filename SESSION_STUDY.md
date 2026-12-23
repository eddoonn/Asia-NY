# London and New York session study

## Design fixed before viewing historical returns

The 2026 Yahoo London replay is already known. It is a diagnostic sample, including the loss concentration at 04:00 Chicago. The repository also used some 2025 data in its original research. No part of this exercise is a prospective test.

Use the same three pairs, costs, ATR(10), one trade per pair per session, hourly stop-first resolution and fill-based R as the corrected monitor. Compare 2015–19, 2020–22 and 2023–25 separately on the [Rogendo Dukascopy archive](https://huggingface.co/datasets/Rogendo/forex-dukas-copy). Start in 2015 to avoid earlier years with irregular bar counts. Keep 2026 Yahoo separate. Run all variants unchanged. No parameter search, pair selection or rule combinations.

Use 2015–19 to nominate at most one London change by total net R, requiring at least 100 trades, positive net R and an improvement over baseline. Report all candidates. A deployment candidate should beat baseline and make money in both later blocks, remain positive at twice costs and when dropping any single pair over 2020–25, and have positive lower 95% weekly bootstrap bounds on both net return and improvement. Otherwise keep changes in research only.

- Baseline uses the monitor's moving Asia reference, sweep of 0.5 ATR, stop padding of 0.25 ATR and opposite boundary target.
- Freeze the overnight range at the opening of the London window, eliminating overlap.
- Require the planned round-trip cost to be at most 5% of signal-close risk. The next open is unknown at decision time.
- Wait for another completed candle to close inside the same range. Reject a setup that already hit either boundary of the order or would enter too late.
- Use Tokyo's existing 1.0 ATR sweep and 0.5 ATR wick padding as one unchanged preset.
- Report dropping the 04:00 Chicago hour as a post-hoc diagnostic only. It cannot win selection.

For New York, use the fixed high and low from 08:00 London local time to 08:00 New York local time. Look for the same 0.5 ATR sweep and reclaim during the New York morning, with the 0.25 ATR stop padding. Like the London monitor, both the signal bar and the fill must be inside the window. Entries are 09:00, 10:00 or 11:00 New York time and remaining positions exit at 16:00. Evaluate this one preset independently of London. No session combination is assumed.

## Results

No London candidate earned selection in 2015–19. The later blocks below show how each rule behaved without further tuning. All numbers are net R. The Yahoo sample ends on December 22, 2026.

| Rule | 2015–19 | 2020–22 | 2023–25 | 2026 | 2026 trades |
|---|---:|---:|---:|---:|---:|
| London | −44.129 | −92.921 | −52.567 | −16.385 | 128 |
| Frozen range | −65.234 | −70.355 | −83.651 | −21.297 | 191 |
| Cost cap | −29.763 | −23.102 | +9.183 | −12.441 | 37 |
| Confirmation | −18.545 | −34.189 | −28.425 | −7.939 | 66 |
| Tokyo buffers | −29.788 | −2.648 | +0.170 | −5.629 | 20 |
| Drop 04 CT, diagnostic | −39.848 | −76.393 | −17.452 | +6.651 | 93 |
| New York | −33.869 | −25.266 | +3.387 | +3.645 | 146 |

London lost money before costs in each year from 2020 through 2026. In 2026 its 73 stops cost 80.138R net, 32 targets returned 47.952R and 23 time exits returned 15.801R. The 25 positions closed within the entry hour lost 19.764R, a pattern that also appears in 2015–25. Whether a trade will close that quickly is unknowable at entry. Requiring another confirming hour still lost 62.614R over 2020–25.

All 128 London trades matched the corrected monitor replay. The old fixed-hour research model returned +6.086R on 181 London trades. The 125 matching entries returned −15.131R under research exits and −13.218R in the monitor. The 56 research-only entries contributed +21.217R, while the three monitor-only trades lost 3.167R. This points to differences in entry eligibility, particularly the seasonal hours and end-of-window cutoff.

New York's 2026 win rate of 57.53% translated into +3.645R. Doubling costs changed the result to −4.782R. Over 2020–25 the 1,005 trades made 17.734R gross and lost 21.879R net. A second run on [OANDA half-hour data archived by keeprich](https://huggingface.co/datasets/keeprich/oanda-forex-m30-data) aggregated to complete hours returned −7.207R for New York and −152.289R for London. These are overlapping dates. A weekly bootstrap of the first feed gave 95% ranges of −76.82R to +35.58R for New York and −213.80R to −75.54R for London.

## Reproduce

```bash
python -m pip install -r requirements.txt pytest
python -m pytest -q
python session_study.py --cross-check results/oanda
```

The script downloads the two pinned archives and uses Yahoo Finance for the 2026 replay. Use `--archive` and `--yahoo` for directories containing cached SYMBOL.csv files. The results under `results/study/` include all trades, period metrics and checks using 10,000 resamples of calendar weeks. Each draw keeps all instruments and variants together. The intervals are descriptive and assume weeks can be resampled independently.

Prices are hourly proxies. Entry is the next open. A stop wins if an hour includes both stop and target. Costs per trade are 0.00010 EURUSD, 0.00015 GBPUSD and 0.005 USDJPY, subtracted before dividing by fill-to-stop distance. Each trade rounds to 0.001R. The calendar uses the existing Globex gate, whose specific holiday entries start in 2026. The work leaves all scheduled jobs, broker settings and alert rules unchanged.
