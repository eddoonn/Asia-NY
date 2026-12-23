import pandas as pd
import pytest
from gold import replay_session, hourly_inputs, gold_sessions

T = pd.Timestamp("2026-11-04 23:00", tz="UTC")
C = ["Open", "High", "Low", "Close"]


def frame(rows):
    return pd.DataFrame(rows, columns=C, index=pd.date_range(T, periods=len(rows), freq="5min"))


def run(rows, **kwargs):
    return replay_session(frame(rows), T, T + pd.Timedelta(hours=1),
                          100., 90., pd.Series([4.], index=[T]), **kwargs)


def test_open_past_level_or_both_sides_swept_cancels_session():
    for first in [(105., 107., 100., 102.), (92., 105., 85., 94.)]:
        assert run([first, (93., 94., 85., 93.)]) is None


def test_adverse_gap_fills_beyond_stop():
    t = run([(100., 105., 99., 104.), (110., 111., 99., 102.)])
    assert t["exit"] == 110 and t["r"] == pytest.approx(-1.575)


def test_confirmation_waits_for_five_minute_close_and_next_open():
    rows = [(100., 105., 99., 104.5), (104., 105., 102., 103.)]
    assert run(rows, rule="confirmation") is None
    t = run(rows + [(103.5, 104., 100., 101.)], rule="confirmation")
    assert t["entry"] == 103.5 and t["entry_time"] == T + pd.Timedelta(minutes=10)
    assert t["sl"] == 107.5 and t["reason"] == "tp"
    assert run(rows + [(100., 105., 99., 102.)], rule="confirmation") is None


def test_trend_filter_rejects_first_signal_and_does_not_switch_sides():
    rows = [(100., 105., 99., 103.), (92., 95., 84., 93.)]
    assert run(rows, rule="trend", trend=1) is None
    assert run(rows, rule="trend", trend=-1)["side"] == "short"


def test_atr_is_only_known_after_a_full_hour():
    rows = [(95., 97., 93., 96.)] * 120 + [(95., 150., 50., 95.)] * 12
    hourly, known = hourly_inputs(frame(rows))
    assert known.loc[T + pd.Timedelta(hours=10)] == 4.
    assert known.loc[T + pd.Timedelta(hours=11)] > 4.
    assert known.first_valid_index() == T + pd.Timedelta(hours=10)
    with pytest.raises(ValueError):
        hourly_inputs(frame(rows).iloc[::-1])


def test_skips_incomplete_reference_and_missing_hour():
    rows = [(95., 97., 93., 96.)] * (36*12)
    a = frame(rows)
    start = T + pd.Timedelta(days=1)
    assert len(list(gold_sessions(a, minutes=5))) == 1
    for hour in [-3, 3]:
        gap = a.index.floor("h") == start + pd.Timedelta(hours=hour)
        assert not list(gold_sessions(a.loc[~gap], minutes=5))


def test_half_hour_holiday_daytime_bar_never_appears_early():
    idx = pd.date_range(T - pd.Timedelta(hours=12), periods=24, freq="h").tolist()
    idx[3] += pd.Timedelta(minutes=30)
    a = pd.DataFrame([(95., 97., 93., 96.)]*24, index=idx, columns=C)
    assert len(list(gold_sessions(a, minutes=60))) == 1

