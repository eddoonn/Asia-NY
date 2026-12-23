import argparse
import os
import time

import pandas as pd

import discord_style as style

from config import load_env
from order_state import FILES, read_orders, save_orders
from market_calendar import (closure, london_exit_hour, session_exit_hour,
                            session_window)
from notify import load_webhook, send

# Both flats come from the calendar, expressed in CT: the Asia session at
# 03:00 CT (08:00 UTC on CDT, 09:00 on CST) and London at 12:00 CT (17:00 UTC on
# CDT, 18:00 on CST). So the workflow no longer hardcodes "08", and neither
# flatten is a summer value applied all year.
CLEANUP_HOURS = 2          # how long after the flat the cleanup cron keeps firing


def flat_hour(profile, now=None):
    """UTC hour this profile's session is flattened at."""
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    return london_exit_hour(now) if profile == "london" else session_exit_hour(now)


def which_profile(now=None):
    """Return the profile due for cleanup, or None outside both windows."""
    now = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now).tz_convert("UTC")
    for name in ("tokyo", "london"):
        hour = flat_hour(name, now)
        if hour <= now.hour < hour + CLEANUP_HOURS:
            return name
    return None


def describe_schedule(now=None):
    now = now if now is not None else pd.Timestamp.now(tz="UTC")
    window = session_window(now)
    parts = [f"tokyo flat {session_exit_hour(now):02d}:00 UTC",
             f"london flat {london_exit_hour(now):02d}:00 UTC"]
    if window is not None:
        parts.append(f"session {window[0]:%Y-%m-%d %H:%M} -> {window[1]:%H:%M} UTC")
    return " · ".join(parts)


def main():
    load_env()
    p = argparse.ArgumentParser(description="Cancel unfilled orders and close open positions (session end)")
    p.add_argument("--broker", choices=["ig", "etoro"], default=os.environ.get("BROKER", "ig"))
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--profile", choices=["tokyo", "london"], default=None,
                   help="only clean up orders for this profile (leaves other profile orders untouched)")
    p.add_argument("--auto", action="store_true",
                   help="pick the profile from the market calendar (Asia flat is 08:00 UTC on "
                        "CDT and 09:00 on CST, London is 17:00 or 18:00 UTC)")
    p.add_argument("--which-profile", action="store_true",
                   help="print the profile whose session is being flattened now, then exit")
    p.add_argument("--as-of", default=None,
                   help="pin the clock to this UTC timestamp (ISO-8601); for tests/backfill")
    args = p.parse_args()

    now = pd.Timestamp.now(tz="UTC") if not args.as_of else pd.Timestamp(args.as_of)
    if now.tzinfo is None:
        now = now.tz_localize("UTC")
    now = now.tz_convert("UTC")
    if args.which_profile:
        print(which_profile(now) or "none")
        return

    # Nothing to flatten against a shut book, and the broker would reject the
    # cancels anyway.  The every-hourly cron fires on weekends and through the
    # Friday-evening close, so this is the guard that keeps it quiet.
    block = closure(now)
    if block is not None:
        print(f"Market closed - {block.name}, reopens {block.until:%Y-%m-%d %H:%M} UTC. "
              f"Nothing to flatten.")
        print(f"DRYRUN BLOCKED market closed - {block.name}")
        return
    if args.auto and args.profile is None:
        args.profile = which_profile(now)
        if args.profile is None:
            print("No profile due for cleanup")
            return
        print(f"Auto-selected profile: {args.profile} ({describe_schedule(now)})")
    elif args.profile is None and args.broker == "etoro":
        print(f"Note: no --profile/--auto given, cleaning up every profile "
              f"({describe_schedule(now)})")

    if args.broker == "etoro":
        return run_etoro(args.dry_run, profile=args.profile)
    return run_ig(args.dry_run)


def settle_order(client, order, history, default_risk):
    """Allow old resting orders and reclaim records to finish on the same path."""
    oid = order["order_id"]
    if not oid:
        raise ValueError("Missing broker order ID")
    txn = order.get("side") or order.get("transaction")
    if txn not in ("buy", "sellShort"):
        raise ValueError("Unknown order direction")
    symbol = order.get("symbol", "")
    result = {"symbol": symbol, "side": "LONG" if txn == "buy" else "SHORT"}
    risk = float(order.get("risk_amount") or default_risk)
    if risk <= 0:
        raise ValueError("Invalid order risk")
    entry = order.get("entry", order.get("trigger"))
    closed = history.get(str(oid))
    if closed is not None:
        pnl = float(closed["netProfit"])
        exit_rate = float(closed["closeRate"])
        reason = "closed at market"
        # An absolute tolerance of 1.0 mislabels almost every FX close as a stop.
        if order.get("sl") and order.get("tp"):
            sl, tp = float(order["sl"]), float(order["tp"])
            tolerance = abs(tp - sl) * 0.05
            if abs(exit_rate - sl) <= tolerance:
                reason = "stop hit"
            elif abs(exit_rate - tp) <= tolerance:
                reason = "target hit"
        return dict(result, pnl=pnl, r=pnl / risk, exit_rate=exit_rate, reason=reason,
                    open_rate=float(closed.get("openRate") or entry),
                    open_ts=closed.get("openTimestamp"), close_ts=closed.get("closeTimestamp"))

    if "close_id" not in order:
        info = client.lookup(oid, order.get("reference_id"))
        candidates = info.get("orders") or [info]
        match = [item for item in candidates if str(item.get("orderId", oid)) == str(oid)]
        if len(match) != 1:
            raise ValueError("Ambiguous order lookup")
        record = match[0]
        status = (record.get("status") or {}).get("id")
        if status in (1, 2, 11, 12):
            client.cancel_order(oid)
            return dict(result, no_fill=True)
        positions = record.get("positionExecutions") or []
        if status not in (3, 5) or len(positions) != 1:
            raise ValueError("Unresolved order or multiple fills. Check broker.")
        position = positions[0]
        actual = position.get("openingData") or {}
        order["fill"] = actual.get("avgPrice") or entry
        order["units"] = actual.get("units") or order.get("units")
        response = client.close_position(position["positionId"], order["instrument_id"])
        # Preserve the close request for retries. Never submit a second close
        # while the broker's fill confirmation is pending.
        order["close_id"] = (response.get("orderForClose") or {}).get("orderID")

    if order["close_id"] and order.get("units") and order.get("fill"):
        for attempt in range(8):
            if attempt:
                time.sleep(2)
            fills = client.close_order_info(order["close_id"]).get("positions") or []
            if fills and fills[0].get("rate"):
                rate = float(fills[0]["rate"])
                opened = float(order["fill"])
                pnl = (rate - opened) * float(order["units"]) * (1 if txn == "buy" else -1)
                if symbol.endswith("JPY"):
                    pnl /= rate
                return dict(result, open_rate=opened, exit_rate=rate, pnl=pnl, r=pnl/risk,
                            reason="closed at market", estimated=True)
    raise RuntimeError("Close submitted. Awaiting broker history.")


def run_etoro(dry, profile=None):
    from etoro_client import EtoroClient

    selected = []
    for path in FILES:
        state = read_orders(path)
        for order in state["orders"]:
            if profile is None or (order.get("profile") or "tokyo") == profile:
                selected.append((path, state, order))
    if not selected:
        print("No matching orders to clean up")
        return
    if dry:
        for _, _, order in selected:
            print(f"DRYRUN ORDER cancel/close {order.get('symbol')} {order.get('order_id')}")
        return

    client = EtoroClient()
    since = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=2)).date()
    hist = client.history(since.isoformat())
    rows = hist if isinstance(hist, list) else hist.get("items", [])
    history = {str(row["orderId"]): row for row in rows if row.get("orderId")}
    results = []
    for path, state, order in selected:
        default = state.get("risk_amount") or state.get("risk") or 100.0
        try:
            row = settle_order(client, order, history, default)
        except Exception as exc:
            # Keep this order for retry, including a pending close ID.
            row = {"symbol": order.get("symbol", "?"), "error": str(exc)}
            print(f"{row['symbol']} cleanup incomplete: {exc}")
        else:
            state["orders"].remove(order)
        save_orders(path, state)
        results.append(row)

    trades = [r for r in results if "pnl" in r]
    no_fills = [r for r in results if r.get("no_fill")]
    errors = [r for r in results if r.get("error")]
    total_pnl = sum(t["pnl"] for t in trades)
    total_r = sum(t["r"] for t in trades)
    hook = load_webhook()
    if hook:
        seg = style.rule(instrument_label(results), f"eToro {os.getenv('ETORO_MODE', 'demo')}",
                         profile or "all profiles")
        if trades or errors:
            send(hook, result_embed(trades, no_fills, errors, total_pnl, total_r,
                                   total_pnl > 0, seg))
        else:
            send(hook, no_trade_embed(seg))
    if errors:
        raise SystemExit("Unresolved orders retained for retry")


def instrument_label(results, fallback="GOLD.24-7"):
    """The tickers this session actually touched, in the order it touched them.

    Read off the results rather than hardcoded: the same script closes the FX
    monitor's Tokyo session of JPY crosses, and a footer that named gold for it
    would be a lie.  The fallback only applies to a session with no fills at
    all, when the caller's own default is the honest answer.
    """
    seen = []
    for r in results:
        sym = (r or {}).get("symbol")
        if sym and sym not in seen:
            seen.append(sym)
    return " · ".join(seen) if seen else fallback


def result_embed(trades, no_fills, errors, total_pnl, total_r, win, seg):
    """The session result: the headline in the title, one field per trade."""
    if errors and not trades:
        return {"title": style.title("cleanup incomplete"), "color": style.RED,
                "description": "Unresolved orders retained for retry.",
                "fields": [{"name": e["symbol"], "value": e["error"]} for e in errors],
                "footer": {"text": seg}}
    fields = []
    for t in trades:
        line = (f"Entry {t.get('open_rate', 0):,.5f} → Exit {t.get('exit_rate', 0):,.5f}\n"
                f"P&L **{t['pnl']:+,.2f} USD** ({t['r']:+.2f}R) · "
                f"{style.reason_words(t.get('reason', ''))}")
        if t.get("open_ts") and t.get("close_ts"):
            line += f"\n{t['open_ts'][11:16]} → {t['close_ts'][11:16]} UTC"
        fields.append({"name": f"{t.get('symbol', '')} {t['side']}",
                       "value": line, "inline": False})
    for n in no_fills:
        fields.append({"name": f"{n.get('symbol', '')} {n['side']} order",
                       "value": "Never triggered · cancelled, no loss",
                       "inline": False})
    for e in errors:
        fields.append({"name": "Error", "value": e["error"], "inline": False})

    description = f"{len(trades)} position(s) closed"
    if any(t.get("estimated") for t in trades):
        description += " · includes estimated P&L before fees"
    if errors:
        description += " · cleanup incomplete"
    if no_fills:
        description += f" · {len(no_fills)} never filled"
    return {
        "title": style.title(f"result {total_pnl:+,.2f} USD ({total_r:+.2f}R)"),
        "color": style.GREEN if win and not errors else style.RED,
        "description": description,
        "fields": fields,
        "footer": {"text": seg},
    }


def no_trade_embed(seg):
    return {"title": style.title("no trade this session"), "color": style.GRAY,
            "description": ("Neither level was swept.\n"
                            "Orders cancelled, capital untouched."),
            "footer": {"text": seg}}


def cleanup_embed(cancelled, closed, epic):
    return {"title": style.title("session end"),
            "color": style.BLUE if (cancelled or closed) else style.GRAY,
            "description": (f"{len(cancelled)} order(s) cancelled, "
                            f"{len(closed)} position(s) closed on {epic}.")}


def run_ig(dry):
    epic = os.environ.get("IG_EPIC", "CS.D.USGLD.CFD.IP")

    if dry:
        print("DRY RUN — would cancel unfilled working orders and close open positions on", epic)
        print(f"DRYRUN ORDER cancel/close {epic}")
        return

    from ig_client import IGClient
    ig = IGClient()
    ig.login()

    cancelled = []
    wo = ig.working_orders().get("workingOrders", [])
    for w in wo:
        if w["marketData"]["epic"] == epic:
            deal_id = w["workingOrderData"]["dealId"]
            ig.delete_working_order(deal_id)
            cancelled.append(deal_id)
            print(f"Cancelled working order {deal_id}")

    closed = []
    pos = ig.positions().get("positions", [])
    for pt in pos:
        m = pt["market"]
        if m["epic"] == epic:
            d = pt["position"]
            direction = "SELL" if d["direction"] == "BUY" else "BUY"
            r = ig.close_position(d["dealId"], epic, direction, abs(float(d["size"])))
            closed.append((d["dealId"], d["direction"], d["size"]))
            print(f"Closed {d['direction']} {d['size']} -> {r}")

    hook = load_webhook()
    if hook:
        send(hook, cleanup_embed(cancelled, closed, epic))


if __name__ == "__main__":
    main()
