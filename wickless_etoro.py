"""eToro adapter for Wickless. Never send broker credentials to a redirect."""
from __future__ import annotations

import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

BASE = "https://public-api.etoro.com"
FX = ("EURUSD", "GBPUSD", "AUDUSD", "NZDUSD", "USDJPY", "USDCHF", "USDCAD")
SYMBOLS = (*FX, "GOLD")


class Failure(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Demo:
    def __init__(self):
        if os.environ.get("ETORO_MODE") != "demo":
            raise Failure("Only demo mode is supported")
        self.headers = {"x-api-key": os.environ["ETORO_PUBLIC_KEY"],
                        "x-user-key": os.environ["ETORO_USER_KEY"],
                        "Content-Type": "application/json", "Accept": "application/json"}
        self.opener = urllib.request.build_opener(NoRedirect)
        self.last = 0.

    def query(self, path, fields=None, *, body=None, reference=None):
        if not path.startswith(("/api/v1/market-data/", "/api/v2/market-data/",
                                "/api/v1/data/instruments/", "/api/v1/trading/info/demo/",
                                "/api/v2/trading/info/demo/", "/api/v1/trading/info/trade/demo/")):
            raise Failure("Unsupported endpoint")
        if body is not None and path != "/api/v2/trading/info/demo/eligibility":
            raise Failure("Unsupported request")
        return self._send(path, fields, body, reference)

    def _send(self, path, fields, body, reference):
        if any(x in path for x in ("..", "?", "%", "#", "\\")):
            raise Failure("Invalid endpoint")
        url = BASE + path + ("?" + urllib.parse.urlencode(fields) if fields else "")
        headers = {**self.headers, "x-request-id": str(reference or uuid.uuid4())}
        request = urllib.request.Request(url, headers=headers,
            data=None if body is None else json.dumps(body, allow_nan=False).encode())
        time.sleep(max(0, 0.65 - (time.monotonic() - self.last)))
        self.last = time.monotonic()
        try:
            with self.opener.open(request, timeout=18) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            raise Failure(f"HTTP {exc.code}") from None
        except (OSError, ValueError) as exc:
            raise Failure(type(exc).__name__) from None

    def instrument(self, symbol):
        results = self.query("/api/v1/market-data/search", {"internalSymbolFull": symbol})
        matches = [i for i in results["items"] if i.get("internalSymbolFull") == symbol]
        if len(matches) != 1:
            raise Failure("Not an exact symbol match")
        return int(matches[0]["instrumentId"])

    def candles(self, instrument, start, end, side, interval="15m"):
        return self.query(f"/api/v1/data/instruments/{int(instrument)}/candles",
            dict(interval=interval, side=side, limit=1000, **{"from": start, "to": end}))

    def rates(self, ids):
        return self.query("/api/v2/market-data/rates", {"instrumentIds": ",".join(map(str, ids))})["results"]

    def eligible(self, ids):
        return self.query("/api/v2/trading/info/demo/eligibility", body={"instrumentIds": list(ids)})

    def portfolio(self):
        return self.query("/api/v1/trading/info/demo/portfolio")


def check():
    api = Demo()
    ids = {}
    for symbol in SYMBOLS:
        try:
            ids[symbol] = api.instrument(symbol)
        except Failure as error:
            print(symbol, error)
    print("Market instruments", ids)
    rates = api.rates(ids.values())
    print("Quote types", {i["instrumentId"]: i.get("quoteType") for i in rates})
    try:
        data = api.eligible(ids.values())
        print("Eligibility fields", sorted(data))
        for value in data.values():
            if isinstance(value, list) and value and isinstance(value[0], dict):
                print("Rules", sorted(value[0]))
                for row in value:
                    print("Instrument", row.get("instrumentId"), {k:row.get(k) for k in (
                        "unitsQuantityType","minPositionAmount","maxUnitsPerOrder","leverageConfigs")})
    except Failure as exc:
        print("Eligibility", exc)
    pf = api.portfolio()
    print("Demo portfolio fields only", sorted(pf), sorted(pf.get("clientPortfolio", {})))
    for symbol, identifier in ids.items():
        for side in ("bid", "ask"):
            try:
                data = api.candles(identifier,"2025-01-02T00:00:00Z","2025-01-03T00:00:00Z",side)
                rows = data["results"]
                print(symbol, side, "first trading day", len(rows), sorted(rows[0]) if rows else [],
                      data.get("interval"), data.get("side"), data.get("pagination", {}).get("hasNext"))
            except Failure as exc:
                print(symbol, side, "history", exc)
    for side in ("bid","ask"):
        for interval in ("1m", "15m"):
            try:
                data = api.candles(ids["EURUSD"],"2026-12-28T00:00:00Z","2026-12-29T00:00:00Z",side,interval)
                print("Recent", side, interval, len(data["results"]), sorted(data["pagination"]))
            except Failure as exc:
                print("Recent", side, interval, exc)
    print("No order was submitted.")


if __name__ == "__main__":
    check()
