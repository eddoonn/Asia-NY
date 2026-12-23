"""Synthetic session fixtures. No historical downloads or broker calls."""
from datetime import date

import pandas as pd

from session_study import (BASE, DIAGNOSTIC, NY, replay_session, schedule,
                           select, setup)


def candles():
    idx = pd.date_range("2026-06-01 22:00", "2026-06-02 20:00", freq="h", tz="UTC")
    return pd.DataFrame(dict(Open=105., High=110., Low=100., Close=105., atr=2.), index=idx)


def simulate(df, ny=False, cost=.1):
    return {row["rule"]: row for row in replay_session(df, "USDJPY", cost, 2026, 2026, ny)}


def test_dst_and_timezones():
    # The US switches before Britain in March.
    assert [x.hour for x in schedule(date(2026, 3, 16), True)] == [8, 12, 16, 20]
    assert [x.hour for x in schedule(date(2026, 7, 2), True)] == [7, 12, 16, 20]
    assert [x.hour for x in schedule(date(2026, 1, 6), True)] == [8, 13, 17, 21]
    assert [x.hour for x in schedule(date(2026, 1, 6), False)] == [23, 8, 14, 18]


def test_ny_only_uses_preopen_london_bars():
    df = candles()
    df.loc["2026-06-02 05:00", "High"] = 125.
    df.loc["2026-06-02 12:00", ["High", "Close"]] = [112., 108.]
    df.loc["2026-06-02 13:00", "Open"] = 107.
    trade = simulate(df, ny=True)[NY]
    assert trade["entry_time"].hour == 13 and trade["side"] == "short"
    assert trade["entry"] == 107 and trade["sl"] == 112.5 and trade["tp"] == 100
    assert trade["reason"] == "tp" and trade["r"] == round(6.9 / 5.5, 3)
    df.loc["2026-06-02 10:00", "High"] = 125.
    assert not simulate(df, ny=True)


def test_no_lookahead_on_cost_and_confirmation():
    df = candles()
    df.loc["2026-06-02 07:00", ["Low", "Close"]] = [98., 101.]
    df.loc["2026-06-02 08:00", ["Open", "High"]] = [107., 109.]
    trades = simulate(df, cost=.25)
    assert trades[BASE]["entry_time"].hour == 8
    assert trades["Confirmation"]["entry_time"].hour == 9
    assert "Cost cap" not in trades  # expensive at close, cheap only at the future fill
    df.loc["2026-06-02 08:00", "High"] = 110.
    assert "Confirmation" not in simulate(df)


def test_range_freeze_and_late_entry():
    df = candles()
    df.loc["2026-06-02 07:00", ["High", "Close"]] = [113., 112.]
    df.loc["2026-06-02 08:00", ["Open", "High"]] = [112., 112.]
    trades = simulate(df)
    assert BASE not in trades and trades["Frozen range"]["entry_time"].hour == 9
    df = candles()
    df.loc["2026-06-02 15:00", "High"] = 114.
    assert not simulate(df, ny=True)  # no fills at or after noon
    assert setup(112, 98, 105, 2, 110, 100, 3) is None


def test_selection_ignores_later_periods_and_diagnostic():
    summary = pd.DataFrame([("Development", BASE, 200, -5),
                            ("Development", DIAGNOSTIC, 150, 20),
                            ("Development", "Cost cap", 102, -1),
                            ("Test", "Cost cap", 102, 500)],
                           columns=["period", "rule", "trades", "net_r"])
    assert select(summary) is None
    summary.loc[2, "net_r"] = 1
    assert select(summary) == "Cost cap"
