"""Chronological gold fills on synthetic, start-labelled five-minute bars."""
import pandas as pd
import pytest

from gold import replay_session


START = pd.Timestamp("2026-11-04 23:00", tz="UTC")
FLAT = START + pd.Timedelta(hours=2)
QUIET = (95, 96, 94, 95)


def replay(rows, *, levels=(100, 90), atr=(4, 4), mode="rolling"):
    bars = pd.DataFrame(rows, columns=["Open", "High", "Low", "Close"],
                        index=pd.date_range(START, periods=len(rows), freq="5min"))
    known = pd.Series(atr, index=pd.date_range(START, periods=len(atr), freq="h"))
    return replay_session(bars, START, FLAT, *levels, known, mode=mode, cost=0.30)


def test_november_5_short_cannot_claim_a_target_before_entry():
    # The hourly low would credit 4082.36 before the 4095.14 short even existed.
    rows = [(4075, 4077, 4073, 4075)] * 12 + [
        (4075, 4085, 4073, 4084),
        (4084, 4091, 4083, 4090),
        (4090, 4104, 4089, 4100),
        (4100, 4124, 4098, 4120),
    ]
    t = replay(rows, levels=(4078.10, 4066), atr=(17.04, 17.04))
    assert t["side"] == "short" and t["reason"] == "sl"
    assert t["entry_time"] == START + pd.Timedelta(minutes=70)
    assert t["exit_time"] == START + pd.Timedelta(minutes=75)
    assert t["r"] == pytest.approx(-1 - 0.30 / 17.04, abs=0.0005)


def test_unordered_target_on_entry_bar_stays_open_until_a_later_touch():
    rows = [(90, 91, 85, 87)]  # Long at 86, target 89, stop 82.
    t = replay(rows)
    assert t["reason"] == "eod" and t["r"] is None
    t = replay(rows + [(87, 90, 86, 88)])
    assert t["reason"] == "tp"
    assert t["exit_time"] == START + pd.Timedelta(minutes=5)
    assert t["r"] == pytest.approx(0.75 - 0.30 / 4)


def test_close_past_target_confirms_reversal_but_a_stop_takes_priority():
    assert replay([(90, 91, 85, 90)])["reason"] == "tp"
    assert replay([(90, 91, 81, 90)])["reason"] == "sl"


def test_rolling_refreshes_only_until_entry_and_fixed_keeps_armed_levels():
    rows = [QUIET] * 12 + [(101, 103, 101, 102), (102, 105, 102, 104)]
    rolling = replay(rows, atr=(4, 2))
    fixed = replay(rows, atr=(4, 2), mode="fixed")
    assert (rolling["entry"], rolling["sl"], rolling["tp"]) == (102, 104, 100.5)
    assert (fixed["entry"], fixed["sl"], fixed["tp"]) == (104, 108, 101)
    assert rolling["entry_time"] == START + pd.Timedelta(hours=1)
    assert fixed["entry_time"] == START + pd.Timedelta(minutes=65)
    held = replay([QUIET] * 11 + [(103, 105, 102, 104), (104, 105, 100, 102)],
                  atr=(4, 2))
    assert (held["entry"], held["sl"], held["tp"]) == (104, 108, 101)
    assert held["reason"] == "tp"


def test_flatten_uses_cutoff_open_and_never_enters_at_or_after_cutoff():
    late = [(103, 115, 90, 110), (110, 116, 108, 115)]
    assert replay([QUIET] * 24 + late) is None
    t = replay([QUIET] * 23 + [(103, 105, 102, 104)] + late)
    assert t["reason"] == "time" and t["exit_time"] == FLAT
    assert t["r"] == pytest.approx((104 - 103 - 0.30) / 4)
