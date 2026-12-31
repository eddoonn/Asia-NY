# Tokyo and London FX demo

The `asia-grab` monitor uses the eToro demo account. The separate GOLD monitor has its own workflows, secrets and state.

## Entry checks

The original hourly sweep and reclaim uses Yahoo Finance hourly FX candles. Only the immediately preceding bar can qualify. The worker checks one minute after the hour and discards any candidate ten minutes or more after the close. Tokyo stops taking entries at 03:00 Chicago time. London entries use the existing London window and positions flatten at 12:00 Chicago time.

The worker checks the signal close, live bid and live ask against the rounded stop and target. It uses three decimals for JPY pairs and five for EURUSD and GBPUSD. A quote can be at most ten seconds old with two seconds of clock tolerance. Size is based on the executable ask for buys or bid for shorts and the planned USD risk. JPY crosses use the live USDJPY conversion rate. Spreads, currency conversion and slippage can affect actual risk.

## Confirmation and recovery

The worker saves an order reference before submitting once. It checks the matching eToro order and position execution for the instrument, direction, price and size. Discord shows the actual fill and broker levels. Partial fills are identified. An order ID alone, an expired signal, or a rejection never triggers an entry message. A late confirmation remains eligible for cleanup. Realized USD and R come from broker history. R uses the planned risk per order.

The dedicated `fx-demo-state` branch stores an encrypted journal. Preserve `FX_STATE_KEY` and the branch together. A stale write or unreadable journal blocks submission. A notification is reserved before posting, so an ambiguous timeout may suppress a message. Check the broker and the workflow if confirmation is missing. A pending cancellation or close request stays recorded for reconciliation. Never resubmit an ambiguous order manually without checking its status.

## Operations

- The default manual `check` verifies the encrypted journal, market data, demo history and Discord destination. It sends no orders or Discord messages.
- `FX_DEMO_ENABLED=true` enables scheduled cycles. Each worker runs for up to 275 minutes. GitHub serializes them. Delays or skipped launches can still leave gaps.
- Manual `monitor` can trade during a valid window. Manual `end` checks for due exits. The separate legacy `place` option is outside this FX path.
- Keep the Windows FX entry task paused when GitHub owns entries. Windows cleanup uses only the old local FX ledger. Completed legacy records are retained silently. Unresolved records are flagged for review.
- Run `python -m unittest test_fx_demo`, `python test_order_path.py` and `python test_message_style.py` for offline checks.
