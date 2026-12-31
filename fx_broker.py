"""eToro demo FX. Read the executable side directly from an instrument stream."""

import json
import math
import time
import uuid

import pandas as pd
import requests
from websockets.sync.client import connect

from etoro_client import BASE, EtoroClient

FX = {"USDJPY", "GBPJPY", "EURJPY", "AUDJPY", "EURUSD", "GBPUSD"}


def now():
    return pd.Timestamp.now(tz="UTC")


def current(tick, at):
    bid, ask, stamp = tick
    return 0 < bid <= ask < math.inf and -2 <= (at - stamp).total_seconds() <= 10


def stream_quote(ws, instrument):
    topic = f"instrument:{instrument}"
    deadline = time.monotonic() + 10
    book = {}
    while (left := deadline - time.monotonic()) > 0:
        raw = ws.recv(timeout=left)
        if raw in (b"\x00", b"", ""):
            continue
        packet = json.loads(raw)
        if packet.get("success") is False:
            raise ValueError("FX subscription failed")
        for item in packet.get("messages", []):
            if item.get("topic") != topic or item.get("type") not in (
                "Snapshot",
                "Trading.Instrument.Rate",
            ):
                continue
            data = json.loads(item["content"])
            if int(data.get("InstrumentID", instrument)) != instrument:
                raise ValueError("Unexpected instrument")
            if item["type"] == "Snapshot":
                book.clear()
            stamp = pd.to_datetime(data.get("Date"), utc=True)
            if pd.isna(stamp) or ("Date" in book and stamp < book["Date"]):
                continue
            book.update(
                {
                    k: data[k]
                    for k in ("Bid", "Ask", "IsMarketOpen", "IsInstrumentActive")
                    if k in data
                }
            )
            book["Date"] = stamp
            if not all(
                str(book.get(k, "true")).lower() == "true"
                for k in ("IsMarketOpen", "IsInstrumentActive")
            ):
                raise ValueError("Closed FX market")
            if ("Bid" in data or "Ask" in data) and {"Bid", "Ask"} <= book.keys():
                tick = float(book["Bid"]), float(book["Ask"]), stamp
                if current(tick, now()):
                    return tick
    raise TimeoutError("Stale FX stream")


class Demo(EtoroClient):
    def __init__(self):
        super().__init__(mode="demo")
        self.ids = {}

    def instrument(self, symbol):
        if symbol not in FX:
            raise ValueError("Unsupported FX symbol")
        if symbol not in self.ids:
            try:
                self.ids[symbol] = int(self.resolve(symbol)["instrumentId"])
            except SystemExit as exc:
                raise ValueError("FX symbol unavailable") from exc
        return self.ids[symbol]

    def quote(self, symbol):
        instrument = self.instrument(symbol)
        with connect("wss://ws.etoro.com/ws", open_timeout=4, close_timeout=1) as ws:
            for op, data in [
                (
                    "Authenticate",
                    {
                        "apiKey": self.headers["x-api-key"],
                        "userKey": self.headers["x-user-key"],
                    },
                ),
                (
                    "Subscribe",
                    {"topics": [f"instrument:{instrument}"], "snapshot": True},
                ),
            ]:
                ws.send(
                    json.dumps({"id": str(uuid.uuid4()), "operation": op, "data": data})
                )
                if op == "Authenticate":
                    end = time.monotonic() + 5
                    while (left := end - time.monotonic()) > 0:
                        raw = ws.recv(timeout=left)
                        if raw in (b"\x00", b"", ""):
                            continue
                        reply = json.loads(raw)
                        if reply.get("operation") == op:
                            if reply.get("success") is not True:
                                raise ValueError("FX authentication failed")
                            break
                    else:
                        raise TimeoutError("No FX authentication reply")
            return stream_quote(ws, instrument)

    def closed_trades(self, since, ids):
        """Limit reconciliation to this worker's orders, even on a shared account."""
        found = []
        for page in range(1, 11):
            response = requests.get(
                BASE + "/api/v1/trading/info/trade/demo/history",
                headers={**self.headers, "x-request-id": self._rid()},
                params={"minDate": since, "pageSize": 100, "page": page},
                timeout=12,
                allow_redirects=False,
            )
            if response.status_code != 200:
                raise RuntimeError("FX history unavailable")
            h = response.json()
            rows = h if isinstance(h, list) else h["items"]
            found.extend(r for r in rows if str(r.get("orderId")) in ids)
            if len(rows) < 100 or {str(i["orderId"]) for i in found} == ids:
                break
        return found
