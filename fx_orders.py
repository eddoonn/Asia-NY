"""Order lifecycle for Tokyo/London demo entries only."""

import math
import time
import uuid

import pandas as pd

import discord_style as style
from fx_broker import FX, current, now
from reclaim_monitor import digits, entry_window, flat_time, in_bracket, sweep_embed


def clock_ok(order, at):
    return entry_window(at, pd.Timestamp(order["close"])) and at < flat_time(
        order["skey"]
    )


def units_for(order, tick, usd_jpy=None):
    """USD risk budget / stop distance, with JPY losses converted to USD."""
    bid, ask, _ = tick
    if not in_bracket(order, bid, ask):
        return 0
    entry = ask if order["side"] == "buy" else bid
    conversion = 1
    if order["symbol"].endswith("JPY"):
        conversion = order["sl"] if order["symbol"] == "USDJPY" else usd_jpy
    raw = order["risk_amount"] * conversion / abs(entry - order["sl"])
    if not (math.isfinite(raw) and raw > 0):
        raise ValueError("Invalid FX size")
    return math.floor(raw * 10000) / 10000


def submit(client, journal, order):
    """Persist a client-generated lookup reference before the one permissible POST."""
    symbol = order["symbol"]
    if (
        order.get("dry")
        or symbol not in FX
        or order["side"] not in ("buy", "sellShort")
    ):
        raise ValueError("Invalid FX request")
    if not clock_ok(order, now()) or not in_bracket(
        order, order["entry"], order["entry"]
    ):
        return False
    if any(
        o["symbol"] == symbol and (o["skey"] == order["skey"] or not o.get("done"))
        for o in journal.data["orders"]
    ):
        return False
    order["instrument_id"] = client.instrument(symbol)
    conversion = (
        client.quote("USDJPY")
        if symbol.endswith("JPY") and symbol != "USDJPY"
        else None
    )
    tick = client.quote(symbol)
    if not current(tick, now()) or (conversion and not current(conversion, now())):
        return False
    units = units_for(order, tick, conversion[0] if conversion else None)
    if not units:
        return False
    order.update(units=units, reference_id=str(uuid.uuid4()), stage="reserved")
    journal.data["orders"].append(order)
    journal.save()
    # A slow checkpoint cannot extend the signal lifetime.
    at = now()
    if (
        not clock_ok(order, at)
        or not current(tick, at)
        or (conversion and not current(conversion, at))
    ):
        order["done"] = "expired"
        journal.save()
        return False
    reply = client.place_market(
        order["instrument_id"],
        order["side"],
        units,
        order["sl"],
        order["tp"],
        request_id=order["reference_id"],
    )
    if reply.get("orderId"):
        order["order_id"] = reply["orderId"]
    order["stage"] = "submitted"
    journal.save()
    return True


def lookup(client, order):
    oid = order.get("order_id")
    reply = client.lookup(oid, order.get("reference_id"))
    rows = reply.get("orders", [reply])
    match = [
        r
        for r in rows
        if r.get("orderId") and (not oid or str(r["orderId"]) == str(oid))
    ]
    if len(match) != 1:
        raise ValueError("Missing or ambiguous FX order")
    record = match[0]
    asset = record["asset"]
    if (
        record.get("action") != "open"
        or record["transaction"] != order["side"]
        or str(asset["instrumentId"]) != str(order["instrument_id"])
        or asset["symbol"].upper() != order["symbol"]
    ):
        raise ValueError("Unmatched FX order")
    return record


def confirmed(order, record):
    """Only the matching position's actual opening execution can produce an entry."""
    status = record["status"]["id"]
    positions = record.get("positionExecutions") or []
    if status not in (3, 5) or len(positions) != 1:
        return None
    pos = positions[0]
    if pos["state"].lower() != "open" or not pos.get("positionId"):
        return None
    opened = pos.get("openingData") or {}
    price = float(opened.get("avgPrice") or 0)
    size = float(opened.get("units") or 0)
    if not 0 < size < math.inf or not 0 < price < math.inf:
        return None
    actual = dict(
        order,
        confirmed=True,
        partial=status == 5,
        position_id=pos["positionId"],
        fill=price,
        filled_units=size,
        sl=float(pos.get("stopLossRate") or 0),
        tp=float(pos.get("takeProfitRate") or 0),
    )
    if not in_bracket(actual, price, price):
        return None
    return actual


def notify_once(journal, order, key, embed, post):
    if key in order or not embed:
        return
    # A lost Discord response must not cause a duplicate on the next worker.
    order[key] = "reserved"
    journal.save()
    post(embed)
    order[key] = "confirmed"
    journal.save()


def result(order, rows):
    """Only broker history can establish a realized outcome. Never estimate a fill."""
    found = [
        t
        for t in rows
        if str(t.get("orderId")) == str(order.get("order_id"))
        and str(t.get("instrumentId")) == str(order["instrument_id"])
        and t.get("isBuy") is (order["side"] == "buy")
    ]
    if not found:
        return None
    if order.get("position_id") and not any(
        str(t.get("positionId")) == str(order["position_id"]) for t in found
    ):
        return None
    pnl = sum(float(row["netProfit"]) for row in found)
    if not math.isfinite(pnl) or any(
        not x.get("closeTimestamp") or not x.get("positionId") for x in found
    ):
        return None
    symbol = order["symbol"]
    risk = float(order["risk_amount"])
    value = f"Net {pnl:+.2f} USD · {pnl / risk:+.2f}R"
    if len(found) == 1:
        row = found[0]
        d = digits(symbol)
        value += f"\nEntry {float(row['openRate']):.{d}f} → Exit {float(row['closeRate']):.{d}f}"
    return {
        "title": style.title("FX demo", "CLOSED"),
        "color": style.GREEN if pnl >= 0 else style.RED,
        "fields": [
            {
                "name": f"{order['profile']} · {symbol} · {order['side'].upper()}",
                "value": value,
            }
        ],
        "footer": {"text": "eToro demo · confirmed trading history"},
    }


def reconcile(client, journal, order, post, *, poll=False, legacy=False, history=None):
    if order.get("done"):
        return
    if order["symbol"] not in FX or order["profile"] not in ("tokyo", "london"):
        raise ValueError("Unexpected FX record")
    if order.get("order_id") and history is not None and legacy:
        if result(order, history):
            # Previously completed legacy orders never generate historical alerts.
            order["done"] = "archived"
            journal.save()
            return
    for attempt in range(5 if poll else 1):
        if attempt:
            time.sleep(1.2)
        record = lookup(client, order)
        status = record["status"]["id"]
        positions = record.get("positionExecutions") or []
        if status not in (1, 2, 11, 12) and (positions or status not in (3, 5)):
            break
    if not order.get("order_id"):
        order["order_id"] = record["orderId"]
        journal.save()
    due = now() >= flat_time(order["skey"])
    if not positions:
        if status == 4 or record["status"].get("name", "").lower() in (
            "cancelled",
            "canceled",
            "expired",
        ):
            order["done"] = "unfilled"
            journal.save()
        elif status in (1, 2, 11, 12):
            if (
                due or not order.get("close") or not clock_ok(order, now())
            ) and not order.get("cancel_requested"):
                order["cancel_requested"] = True
                journal.save()
                client.cancel_order(order["order_id"])
        else:
            raise ValueError("No confirmed execution")
        return
    active = [p for p in positions if p["state"].lower() == "open"]
    if active:
        if status not in (3, 5, 10):
            raise ValueError("Inconsistent FX position status")
        if due:
            # Only close exact position IDs from a matched demo FX order.
            if client.instrument(order["symbol"]) != order["instrument_id"]:
                raise ValueError("Instrument mismatch at cutoff")
            for pos in active:
                pid = pos["positionId"]
                if not pid or pid in order.get("close_requested", []):
                    continue
                order.setdefault("close_requested", []).append(pid)
                journal.save()
                client.close_position(pid, order["instrument_id"])
            return
        if not legacy and not order.get("notice") and clock_ok(order, now()):
            fill = confirmed(order, record)
            if not fill:
                raise ValueError("Incomplete FX fill details")
            order.update(fill)
            notify_once(
                journal, order, "notice", sweep_embed([fill], fill["risk_amount"]), post
            )
        return
    if any(p.get("state", "").lower() != "closed" for p in positions):
        raise ValueError("Unrecognized FX position state")
    if history is None:
        history = client.closed_trades(
            order["skey"].split(":")[1], {str(order["order_id"])}
        )
    embed = result(order, history)
    if not embed or any(
        str(p["positionId"]) not in {str(r.get("positionId")) for r in history}
        for p in positions
    ):
        raise ValueError("Awaiting confirmed FX history")
    if not legacy:
        notify_once(journal, order, "result_notice", embed, post)
    order["done"] = "closed"
    journal.save()
