"""Regression checks using synthetic candles, mock brokers and temporary state."""
import sys
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

import end_session
import etoro_client
import order_state as state
import place_orders
import reclaim_monitor as monitor
from backtest import run_config
from backtest_monitor import replay, simulate_exit
from test_order_path import RECLAIM, frame, ts


def simulate(side="long", open_px=101, exit_type="tp", mode="reclaim", target="opposite"):
    # Long sweeps 98, makes a low of 96, then enters at 101 with a stop at 95.
    # Mirror about 100 for the corresponding short.
    bars = np.array([[104, 110, 100, 105], [105, 106, 96, 102],
                     [open_px, open_px + 0.25, open_px - 0.25, open_px],
                     {"tp": [102, 111, 101, 110], "sl": [102, 103, 94, 96],
                      "time": [102, 105, 101, 104]}[exit_type]], dtype=float)
    if side == "short":
        bars = 200 - bars[:, [0, 2, 1, 3]]
    idx = pd.to_datetime(["2026-01-06 19:00", "2026-01-06 22:00",
                          "2026-01-06 23:00", "2026-01-07 00:00"], utc=True)
    df = pd.DataFrame(bars, index=idx, columns=["Open", "High", "Low", "Close"])
    return run_config(df, (22, 0), (19, 21), 1.5, 1, 1, mode, target, 0,
                      atr=np.full(4, 2.), cost=.3, sl_mode="wick", wick_buffer=.5,
                      entry_bar_tp=False)[1]


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("reason, expected", [("tp", 1.45), ("sl", -1.05), ("time", .45)])
def test_fill_based_r(side, reason, expected):
    trade, = simulate(side, exit_type=reason)
    assert trade["risk_distance"] == 6
    assert trade["r"] == expected
    assert trade["reason"] == reason
    assert trade["side"] == side


def test_invalid_gaps_and_resting_order_risk():
    assert not simulate(open_px=95)
    assert not simulate("short", open_px=111)
    trade, = simulate(mode="stop")
    assert trade["entry"] == 98 and trade["risk_distance"] == 3
    trade, = simulate(mode="stop-next", target="rr")
    assert trade["tp"] == trade["entry"] + 1.5 * trade["risk_distance"]


@pytest.fixture
def broker(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ETORO_USER_KEY", "synthetic-test-only")
    monkeypatch.setenv("ETORO_MODE", "demo")
    monkeypatch.setenv("SKIP_SUNDAY", "1")
    fake = Mock()
    fake.resolve.return_value = {"instrumentId": 42}
    fake.place_market.return_value = {"orderId": 123}
    fake.history.return_value = []
    monkeypatch.setattr(etoro_client, "EtoroClient", lambda **kwargs: fake)
    monkeypatch.setattr(monitor, "load_data", lambda *a: frame(RECLAIM))
    monkeypatch.setattr(monitor, "PROFILES", [dict(monitor.PROFILES[0], pairs=[("USDJPY", "USDJPY=X")])])
    monkeypatch.setattr(monitor, "load_webhook", lambda: "mock")
    monkeypatch.setattr(monitor, "send", Mock())
    monkeypatch.setattr(end_session, "load_webhook", lambda: "mock")
    monkeypatch.setattr(end_session, "send", Mock())
    monkeypatch.setattr(sys, "argv", ["reclaim_monitor.py", "--as-of", "2026-09-09T02:05Z"])
    return fake


def test_monitor_restore_deduplicate_then_flatten(broker):
    monitor.main()
    order, = state.read_orders(state.RECLAIM)["orders"]
    assert order["side"] == "buy" and order["units"] > 0
    assert order["entry"] == 89.5
    assert "submitted" in monitor.send.call_args.args[1]["title"]
    london = dict(order, profile="london", order_id=456)
    state.save_orders(state.RECLAIM, {"orders": [order, london]})
    state.sync("save")
    encrypted = state.BUNDLE.read_bytes()
    assert b"USDJPY" not in encrypted
    state.RECLAIM.unlink()
    state.sync("restore")
    monitor.main()
    broker.place_market.assert_called_once()
    monitor.send.assert_called_once()
    state.sync("save")
    assert state.BUNDLE.read_bytes() == encrypted
    broker.lookup.return_value = {"status": {"id": 3}, "positionExecutions": [
        {"positionId": 99, "openingData": {"avgPrice": 90, "units": 1000}}]}
    broker.close_position.return_value = {"orderForClose": {"orderID": 789}}
    broker.close_order_info.return_value = {"positions": [{"rate": 100}]}
    end_session.run_etoro(False, "tokyo")
    broker.close_position.assert_called_once_with(99, 42)
    assert "+100.00 USD" in end_session.send.call_args.args[1]["title"]
    assert state.read_orders(state.RECLAIM)["orders"] == [london]
    broker.lookup.return_value = {"status": {"id": 1}}
    end_session.run_etoro(False, "london")
    broker.cancel_order.assert_called_once_with(456)
    state.sync("save")
    assert not state.BUNDLE.exists()


def test_pending_close_is_retried_without_resubmission(broker):
    monitor.main()
    broker.lookup.return_value = {"status": {"id": 3}, "positionExecutions": [{"positionId": 9}]}
    broker.close_position.return_value = {"orderForClose": {"orderID": 87}}
    broker.close_order_info.side_effect = TimeoutError("broker timeout")
    with pytest.raises(SystemExit):
        end_session.run_etoro(False, "tokyo")
    assert state.read_orders(state.RECLAIM)["orders"][0]["close_id"] == 87
    assert "incomplete" in end_session.send.call_args.args[1]["title"]
    broker.close_order_info.side_effect = None
    broker.close_order_info.return_value = {"positions": [{"rate": 91}]}
    end_session.run_etoro(False, "tokyo")
    broker.close_position.assert_called_once()
    assert not state.RECLAIM.exists()


def test_legacy_fields_and_broker_history(broker):
    state.save_orders(state.RESTING, {"orders": [dict(order_id=10, transaction="sellShort",
                      trigger=1.15, symbol="EURUSD", sl=1.16, tp=1.14, risk_amount=100)]})
    broker.history.return_value = [{"orderId": "10", "closeRate": 1.14, "netProfit": 20}]
    end_session.run_etoro(False, "tokyo")
    assert not state.RESTING.exists()
    assert "+0.20R" in end_session.send.call_args.args[1]["title"]
    broker.lookup.assert_not_called()


def test_monitor_respects_flat_and_sunday(broker):
    tokyo = monitor.PROFILES[0]
    assert not monitor.active_windows(tokyo, ts("2026-09-09 08:05"))
    assert not monitor.active_windows(tokyo, ts("2026-12-09 09:05"))
    assert not monitor.active_windows(tokyo, ts("2026-09-07 02:05"))
    assert monitor.active_windows(tokyo, ts("2026-12-09 08:05"))
    assert end_session.which_profile(ts("2026-12-09 17:05")) is None
    assert end_session.which_profile(ts("2026-12-09 18:05")) == "london"
    assert end_session.which_profile(ts("2026-12-09 20:05")) is None
    assert end_session.which_profile(ts("2026-09-09 17:05")) == "london"


def test_london_during_spring_transition():
    london = monitor.PROFILES[1]
    assert monitor.active_windows(london, ts("2026-03-08 23:05")) is None
    assert monitor.active_windows(london, ts("2026-03-09 08:05"))[0] == (7, 13)


def test_resting_orders_persist_and_do_not_duplicate(broker, monkeypatch):
    monkeypatch.setenv("ETORO_SYMBOLS", "EURUSD")
    monkeypatch.setattr(place_orders, "load_webhook", lambda: None)
    monkeypatch.setattr(place_orders, "session_levels",
                        lambda *a, **kw: ((1.12345, 1.12123), 0.00113, None))
    broker.portfolio.return_value = {}
    broker.place_mit.side_effect = [{"orderId": 12}, {"orderId": 13}]
    for _ in range(2):
        place_orders.run_etoro(10000, 1, False, now=ts("2026-09-09 02:05"))
    assert broker.place_mit.call_count == 2
    orders = state.read_orders(state.RESTING)["orders"]
    assert [o["order_id"] for o in orders] == [12, 13]
    assert orders[0]["entry"] == 1.12458


def test_replay_uses_next_open_and_scheduled_exit(broker):
    bars = frame(RECLAIM + [("2026-09-09 02:00", 90, 91, 89, 90),
                            ("2026-09-09 08:00", 92, 97, 89, 93)])
    trade, = replay(bars, monitor.PROFILES[0], "USDJPY", "USDJPY=X", .005, 2026)
    assert trade["entry"] == 90
    assert trade["reason"] == "time" and trade["exit"] == 92
    assert trade["r"] == round((2 - .005) / (90 - trade["sl"]), 3)
    broker.place_market.assert_not_called()
    monitor.send.assert_not_called()
    assert simulate_exit(bars, 5, bars.index[-1], 1, 85, 90)[-1] == "sl"


def test_changed_key_stops_restore(broker, monkeypatch):
    from cryptography.fernet import InvalidToken
    monitor.main()
    state.sync("save")
    state.RECLAIM.unlink()
    monkeypatch.setenv("ETORO_USER_KEY", "different-test-key")
    with pytest.raises(InvalidToken):
        state.sync("restore")
    assert not state.RECLAIM.exists()
