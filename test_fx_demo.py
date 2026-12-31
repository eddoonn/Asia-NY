"""Synthetic broker and clock. No network, Discord or order credentials."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

import fx_broker as broker
import fx_orders as fx
import fx_worker as worker
import reclaim_monitor as s
from etoro_client import EtoroClient
from fx_state import Local
from test_order_path import RECLAIM, frame


class DemoTests(unittest.TestCase):
    def setUp(self):
        self.t = pd.Timestamp("2026-12-31 09:05Z")
        self.enterContext(patch.object(fx, "now", side_effect=lambda: self.t))
        self.enterContext(patch.object(fx.time, "sleep"))
        self.client = Mock()
        self.client.quote.side_effect = lambda _: (1.05865, 1.05870, self.t)
        self.client.instrument.return_value = 1
        self.client.place_market.return_value = {"orderId": 77}
        self.o = dict(
            symbol="EURUSD",
            profile="london",
            skey="london:2026-12-31",
            side="buy",
            close="2026-12-31T09:00:00Z",
            entry=1.058649,
            sl=1.05594,
            tp=1.06045,
            risk_amount=100,
        )
        self.p = dict(
            positionId=81,
            state="open",
            openingData={"avgPrice": 1.05871, "units": 1000},
            stopLossRate=1.05594,
            takeProfitRate=1.06045,
        )
        self.record = dict(
            orderId=77,
            transaction="buy",
            asset=dict(instrumentId=1, symbol="EURUSD"),
            action="open",
            status={"id": 3},
            positionExecutions=[self.p],
        )
        self.client.lookup.return_value = self.record
        self.post = Mock()
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "journal.json"
        self.j = Local(self.path)

    def submit(self):
        self.assertTrue(fx.submit(self.client, self.j, self.o))

    def check(self):
        fx.reconcile(self.client, self.j, self.o, self.post)

    def test_incident_late_entries_never_submit(self):
        self.t = pd.Timestamp("2026-12-31 09:55:43Z")
        self.assertFalse(fx.submit(self.client, self.j, self.o))
        self.client.quote.assert_not_called()
        self.client.place_market.assert_not_called()

    def test_expired_during_checkpoint(self):
        self.j.save = lambda: setattr(self, "t", self.t + pd.Timedelta(seconds=11))
        self.assertFalse(fx.submit(self.client, self.j, self.o))
        self.client.place_market.assert_not_called()

    def test_wrong_side_target_and_move_since_close(self):
        bad = dict(self.o, symbol="GBPJPY", entry=206.38, sl=205.601, tp=206.308)
        self.assertFalse(fx.submit(self.client, self.j, bad))
        for bid, ask in [
            (1.06052, 1.06053),
            (1.05594, 1.056),
            (1.05, 1.07),
            (1.0589, 1.0587),
        ]:
            self.client.quote.side_effect = None
            self.client.quote.return_value = bid, ask, self.t
            self.assertFalse(fx.submit(self.client, self.j, self.o))
        self.client.place_market.assert_not_called()

    def test_invalid_short_bracket(self):
        order = dict(self.o, side="sellShort")
        self.assertFalse(s.in_bracket(order, 1.058, 1.059))
        order.update(sl=1.061, tp=1.055)
        self.assertTrue(s.in_bracket(order, 1.058, 1.059))
        self.assertFalse(s.in_bracket(order, 1.058, 1.061))

    def test_rate_precision_sent_to_demo_only(self):
        with (
            patch.dict("os.environ", ETORO_PUBLIC_KEY="test", ETORO_USER_KEY="test"),
            patch("etoro_client.requests.post") as http,
        ):
            http.return_value.status_code = 200
            for sl, tp in [(1.05594, 1.06045), (1.26598, 1.27037), (205.601, 206.308)]:
                EtoroClient("demo").place_market(
                    1, "buy", 10, sl, tp, request_id="example"
                )
                args = http.call_args
                self.assertIn("/demo/", args.args[0])
                self.assertEqual(
                    (
                        args.kwargs["json"]["stopLossRate"],
                        args.kwargs["json"]["takeProfitRate"],
                    ),
                    (sl, tp),
                )
                self.assertEqual(args.kwargs["headers"]["x-request-id"], "example")

    def test_units_use_ask_and_usd_conversion_for_crosses(self):
        self.assertEqual(
            fx.units_for(
                dict(self.o, symbol="GBPJPY", sl=202, tp=209), (205.9, 206, self.t), 158
            ),
            3950,
        )
        self.assertAlmostEqual(
            fx.units_for(self.o, (1.0586, 1.0587, self.t)),
            100 / (1.05870 - 1.05594),
            places=3,
        )

    def test_stale_future_or_closed_stream(self):
        for age in [11, -3]:
            self.assertFalse(
                broker.current((1, 2, self.t - pd.Timedelta(seconds=age)), self.t)
            )
        ws = Mock()
        ws.recv.return_value = json.dumps(
            {
                "messages": [
                    {
                        "topic": "instrument:1",
                        "type": "Snapshot",
                        "content": json.dumps(
                            {
                                "InstrumentID": 1,
                                "Date": str(self.t),
                                "IsMarketOpen": "false",
                                "Bid": 1,
                                "Ask": 2,
                            }
                        ),
                    }
                ]
            }
        )
        with self.assertRaises(ValueError):
            broker.stream_quote(ws, 1)

    def test_only_latest_finished_bar_can_trigger(self):
        at = pd.Timestamp("2026-09-09 02:05Z")

        def candidate(t, bars):
            return s.check_signal(
                None,
                s.PROFILES[0],
                "USDJPY",
                "USDJPY=X",
                100,
                t,
                self.j.data,
                True,
                bars=bars,
            )

        self.assertIsNotNone(candidate(at, frame(RECLAIM)))
        self.assertIsNone(candidate(at, frame(RECLAIM[:-1])))
        self.assertIsNone(candidate(at + pd.Timedelta(minutes=5), frame(RECLAIM)))
        self.assertIsNone(candidate(at - pd.Timedelta(minutes=6), frame(RECLAIM)))
        self.assertIsNone(candidate(at + pd.Timedelta(hours=6), frame(RECLAIM)))

    def test_dst_and_calendar_cutoffs(self):
        for name, day, hour in [
            ("tokyo", "2026-12-30", 9),
            ("london", "2026-12-31", 18),
            ("tokyo", "2026-07-21", 8),
            ("london", "2026-07-22", 17),
        ]:
            flat = s.flat_time(name + ":" + day)
            self.assertEqual(flat.hour, hour)
            self.assertEqual(
                (flat.date() - pd.Timestamp(day).date()).days, int(name == "tokyo")
            )
        self.assertFalse(
            s.entry_window(
                pd.Timestamp("2026-12-31 23:04Z"), pd.Timestamp("2026-12-31 23:00Z")
            )
        )

    def test_rejections_are_silent_and_deduplicated(self):
        self.submit()
        self.record.update(status={"id": 4, "errorCode": 612}, positionExecutions=[])
        self.check()
        self.post.assert_not_called()
        self.assertEqual(Local(self.path).data["orders"][0]["done"], "unfilled")
        self.assertFalse(fx.submit(self.client, Local(self.path), self.o.copy()))
        self.client.place_market.assert_called_once()

    def test_inflight_not_announced_until_confirmed(self):
        self.submit()
        self.client.lookup.side_effect = [
            dict(self.record, status={"id": 1}, positionExecutions=[]),
            self.record,
        ]
        fx.reconcile(self.client, self.j, self.o, self.post, poll=True)
        self.post.assert_called_once()
        field = self.post.call_args.args[0]["fields"][0]["value"]
        self.assertIn("1.05871", field)
        self.assertIn("1.06045", field)
        self.client.lookup.side_effect = None
        j = Local(self.path)
        fx.reconcile(self.client, j, j.data["orders"][0], self.post)
        self.post.assert_called_once()

    def test_partial_fill_must_have_position_price_and_units(self):
        self.submit()
        self.record["status"] = {"id": 5}
        self.p["openingData"]["avgPrice"] = None
        with self.assertRaises(ValueError):
            self.check()
        self.post.assert_not_called()
        self.p["openingData"]["avgPrice"] = 1.05872
        self.check()
        self.assertIn("partial", self.post.call_args.args[0]["fields"][0]["name"])

    def test_dry_rejected_and_id_only_never_render(self):
        self.assertIsNone(
            s.sweep_embed(
                [self.o, dict(self.o, order_id=77), dict(self.o, dry=True)], 100
            )
        )

    def test_mismatched_id_or_symbol_never_announced(self):
        self.submit()
        for record in [
            dict(self.record, orderId=78),
            dict(self.record, transaction="sellShort"),
            dict(self.record, asset={"symbol": "GBPUSD", "instrumentId": 1}),
        ]:
            self.client.lookup.return_value = record
            with self.assertRaises(ValueError):
                self.check()
        self.post.assert_not_called()
        self.client.close_position.assert_not_called()

    def test_lost_response_recovered_by_reference_without_resubmitting(self):
        self.client.place_market.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            fx.submit(self.client, self.j, self.o)
        j = Local(self.path)
        record = j.data["orders"][0]
        self.assertFalse(fx.submit(self.client, j, self.o.copy()))
        fx.reconcile(self.client, j, record, self.post)
        self.client.lookup.assert_called_once_with(None, self.o["reference_id"])
        self.client.place_market.assert_called_once()
        self.post.assert_called_once()

    def test_unavailable_journal_blocks_submission(self):
        self.j.save = Mock(side_effect=RuntimeError)
        with self.assertRaises(RuntimeError):
            fx.submit(self.client, self.j, self.o)
        self.client.place_market.assert_not_called()

    def test_uncertain_discord_delivery_is_not_repeated(self):
        self.submit()
        self.post.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.check()
        self.check()
        self.post.assert_called_once()

    def test_pending_expiry_cancels_once_then_waits(self):
        self.submit()
        self.record.update(status={"id": 2}, positionExecutions=[])
        self.t += pd.Timedelta(minutes=10)
        self.check()
        self.check()
        self.client.cancel_order.assert_called_once_with(77)
        self.assertNotIn("done", self.o)
        self.post.assert_not_called()

    def test_close_at_cutoff_once_require_history_before_pnl(self):
        self.submit()
        self.check()
        self.t = s.flat_time(self.o["skey"])
        self.check()
        self.check()
        self.client.close_position.assert_called_once_with(81, 1)
        self.p["state"] = "closed"
        self.client.closed_trades.return_value = []
        with self.assertRaises(ValueError):
            self.check()
        self.assertNotIn("done", self.o)
        self.post.assert_called_once()
        self.client.closed_trades.return_value = [
            dict(
                orderId=77,
                positionId=81,
                instrumentId=1,
                isBuy=True,
                netProfit=36.21,
                openRate=1.05871,
                closeRate=1.05969,
                closeTimestamp=str(self.t),
            )
        ]
        self.check()
        self.check()
        self.assertEqual(self.post.call_count, 2)
        self.assertIn("+0.36R", self.post.call_args.args[0]["fields"][0]["value"])

    def test_local_legacy_schema_and_unresolved_preserved(self):
        self.j.data["orders"] = [
            dict(self.o, order_id=77, instrument_id=1),
            dict(self.o, order_id=79, instrument_id=1),
            dict(self.o, profile="tokyo", order_id=78),
        ]
        self.j.save()
        self.client.closed_trades.return_value = []
        self.client.lookup.side_effect = [
            dict(self.record, status={"id": 4}, positionExecutions=[]),
            TimeoutError,
        ]
        with (
            patch.object(s, "STATE", self.path),
            patch.object(worker, "Demo", return_value=self.client),
        ):
            worker.local_cleanup("london", False)
        a, b, c = Local(self.path).data["orders"]
        self.assertEqual(a["done"], "unfilled")
        self.assertTrue(b["review"])
        self.assertNotIn("done", c)
        self.client.close_position.assert_not_called()

    def test_verification_does_not_trade_or_post(self):
        self.j.verify = Mock()
        self.j.data["verification"] = [dict(self.o, order_id=77, instrument_id=1)]
        self.record.update(status={"id": 4, "errorCode": 612}, positionExecutions=[])
        with (
            patch.object(worker, "now", return_value=self.t),
            patch.object(s, "load_data", return_value=frame(RECLAIM)),
        ):
            worker.run(self.client, self.j, self.post, "check")
        self.post.verify.assert_called_once()
        self.post.assert_not_called()
        self.client.place_market.assert_not_called()
        self.client.close_position.assert_not_called()
        self.client.cancel_order.assert_not_called()
