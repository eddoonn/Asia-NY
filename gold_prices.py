"""Read-only eToro instrument 18 WebSocket. Rate messages can be deltas."""

import json
import math
import time
import uuid
from collections import deque

import pandas as pd
from websockets.sync.client import connect

TOPIC = "instrument:18"


class Prices:
    def __init__(self, headers):
        self.headers = headers
        self.ws = None
        self.book = {}
        self.updates = deque()
        self.next_try = 0.0
        self.gap = False

    def close(self):
        if self.ws is not None:
            self.ws.close()
        self.ws = None
        self.book.clear()
        self.updates.clear()

    def failed(self):
        self.close()
        self.gap = True
        self.next_try = time.monotonic() + 15

    def ingest(self, packet):
        for item in packet.get("messages", []):
            if item.get("topic") != TOPIC or item.get("type") not in (
                "Snapshot",
                "Trading.Instrument.Rate",
            ):
                continue
            fields = json.loads(item["content"])
            if str(fields.get("InstrumentID", "18")) != "18":
                raise ValueError("Unexpected rate instrument")
            if item["type"] == "Snapshot":
                self.book.clear()
            if "Date" not in fields or not ("Bid" in fields or "Ask" in fields):
                continue
            stamp = pd.to_datetime(fields["Date"], utc=True)
            if pd.isna(stamp) or ("time" in self.book and stamp < self.book["time"]):
                continue
            for key in ("Bid", "Ask"):
                if key in fields:
                    self.book[key] = float(fields[key])
            self.book["time"] = stamp
            if "Bid" in self.book and "Ask" in self.book:
                b, a = self.book["Bid"], self.book["Ask"]
                if not 0 < b <= a < math.inf:
                    raise ValueError("Invalid rate")
                self.updates.append((b, a, stamp))

    def receive(self, deadline):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        data = self.ws.recv(timeout=left)
        if data in (b"\x00", b"", ""):
            return {}
        packet = json.loads(data)
        self.ingest(packet)
        return packet

    def open(self):
        if self.ws is not None or time.monotonic() < self.next_try:
            return
        try:
            self.ws = connect(
                "wss://ws.etoro.com/ws", open_timeout=3, close_timeout=1, max_queue=512
            )
            deadline = time.monotonic() + 4
            for op, values in [
                (
                    "Authenticate",
                    {
                        "apiKey": self.headers["x-api-key"],
                        "userKey": self.headers["x-user-key"],
                    },
                ),
                ("Subscribe", {"topics": [TOPIC], "snapshot": True}),
            ]:
                self.ws.send(
                    json.dumps(
                        {"id": str(uuid.uuid4()), "operation": op, "data": values}
                    )
                )
                while True:
                    response = self.receive(deadline)
                    if response.get("operation") == op:
                        if response.get("success") is not True:
                            raise ValueError("GOLD stream unavailable")
                        break
        except Exception:
            self.failed()

    def read(self, seconds=3):
        self.open()
        if self.ws is None:
            return None
        try:
            deadline = time.monotonic() + seconds
            while not self.updates:
                self.receive(deadline)
            return self.updates.popleft()
        except TimeoutError:
            return None
        except Exception:
            self.failed()
            return None
