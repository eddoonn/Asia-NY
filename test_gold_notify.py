import pandas as pd
import pytest
import notify
import place_orders
from test_gold_execution import START
from strategy import find_trades, add_atr, asia_day_ids, ny_levels


def tape():
    idx = pd.date_range(START - pd.Timedelta(hours=14), periods=12*25, freq="5min")
    a = pd.DataFrame([[95.,97.,93.,95.]]*len(idx), index=idx, columns=["Open","High","Low","Close"])
    a.loc[START:START + pd.Timedelta(minutes=55)] = [95,98,92,96]
    return a


def test_live_fixed_levels_exclude_partial_bars_and_future_rows():
    a = tape()
    now = START + pd.Timedelta(minutes=61)
    a.loc[now.floor("h")] = [96,109,89,108]
    s = notify.session_state(a, now=now, minutes=5, mode="fixed")
    assert notify.session_phase(s) == "armed"
    assert s["armed_atr"] == 4
    r = notify.session_state(a, now=now, minutes=5, mode="rolling")
    assert r["armed_atr"] == pytest.approx(4.2)
    assert notify.state_key(s) != notify.state_key(r)


def test_frozen_trade_survives_revised_bars_and_closed_trigger_is_deduplicated(tmp_path):
    a = tape()
    now = START + pd.Timedelta(minutes=10)
    a.loc[START:now] = [99,102,99,101]
    s = notify.session_state(a, now=now, minutes=5, mode="fixed")
    assert notify.session_phase(s) == "open"
    path = str(tmp_path / "memo.json")
    notify.save_snapshot(s, path)
    old = notify.load_state(path)
    a.loc[START:now] = [99,100,99,100]
    a.loc[START+pd.Timedelta(minutes=15)] = [100,106,100,105]
    s2 = notify.session_state(a, now=now + pd.Timedelta(minutes=10), minutes=5,
                             mode="fixed", previous=old)
    assert s2["trade"]["entry"] == 101
    assert s2["trade"]["reason"] == "sl"
    assert notify.session_phase(s2) == "closed"
    assert notify.trigger_payload(s2)[0] == notify.state_key(s2)
    notify.save_snapshot(s2, path)
    s3 = notify.session_state(tape(), now=now + pd.Timedelta(minutes=20), minutes=5,
                              mode="fixed", previous=notify.load_state(path))
    assert s3["trade"]["reason"] == "sl"


def test_arm_and_order_levels_are_pinned_at_open_and_orders_stop_at_flat(monkeypatch):
    a = tape()
    h = a.resample("1h").agg({"Open":"first","High":"max","Low":"min","Close":"last"})
    monkeypatch.setattr(place_orders, "load_data", lambda *args: h.copy())
    assert place_orders.session_levels("GC=F", START+pd.Timedelta(minutes=10))[1] == 4
    with pytest.raises(place_orders.NoSession):
        place_orders.session_levels("GC=F", START+pd.Timedelta(hours=10))
    s = notify.session_state(a, now=START+pd.Timedelta(hours=10,minutes=10), minutes=5)
    assert notify.session_phase(s) == "flat"


def test_legacy_stop_driver_uses_prior_atr_and_rejects_pre_entry_low():
    a = tape().resample("1h").agg({"Open":"first","High":"max","Low":"min","Close":"last"})
    a.loc[START] = [95,102,94,101]
    a.loc[START+pd.Timedelta(hours=1)] = [101,107,99,105]
    add_atr(a,10)
    masks = asia_day_ids(a.index,(23,11))
    levels = ny_levels(a.index,a.High.values,a.Low.values,(19,21))
    t, = find_trades(a,*masks,levels,.75,1,1,"stop","rr",9)
    assert t["entry"] == 101 and t["reason"] == "sl"


def test_insufficient_atr_history_does_not_arm_real_orders(monkeypatch):
    a = tape().resample("1h").first().loc[START-pd.Timedelta(hours=4):]
    monkeypatch.setattr(place_orders, "load_data", lambda *args: a)
    with pytest.raises(place_orders.NoSession):
        place_orders.session_levels("GC=F", START)


def test_live_missing_session_prices_must_not_be_reconstructed_as_a_win():
    a = tape()
    a = a.drop(a.loc[START:START+pd.Timedelta(minutes=40)].index)
    a.loc[START+pd.Timedelta(minutes=50)] = [99,102,96,97]
    s = notify.session_state(a, START+pd.Timedelta(hours=1), minutes=5)
    assert notify.session_phase(s) == "stale"
    assert notify.trigger_payload(s) == (None, None)


def test_closed_replay_is_labelled_if_no_open_trade_was_recorded():
    a = tape()
    a.loc[START] = [99,102,96,97]
    s = notify.session_state(a, START+pd.Timedelta(minutes=5), minutes=5)
    assert "replay" in notify.build_embed(a, s, "GC=F")["footer"]["text"].lower()


def test_first_poll_at_open_must_not_cancel_session():
    s = notify.session_state(tape(), START, minutes=5)
    assert notify.session_phase(s) == "armed"


def test_late_order_path_refuses_an_already_swept_ladder(monkeypatch):
    h = tape().resample("1h").agg({"Open":"first","High":"max","Low":"min","Close":"last"})
    h.loc[START, "High"] = 110.
    monkeypatch.setattr(place_orders, "load_data", lambda *args: h.copy())
    with pytest.raises(place_orders.NoSession):
        place_orders.session_levels("GC=F", START + pd.Timedelta(hours=1))
