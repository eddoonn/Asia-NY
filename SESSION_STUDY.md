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
