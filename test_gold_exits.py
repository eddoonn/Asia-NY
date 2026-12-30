"""Exercise actual exit logic without hitting Discord or an account."""

import base64
import json
import os
import unittest
from copy import deepcopy
from decimal import Decimal
from unittest.mock import Mock, patch

import pandas as pd

import gold_demo as g
import gold_forward as f
from gold_exits import Position, State
from gold_prices import Prices


class ExitTests(unittest.TestCase):
    def setUp(self):
        self.s = pd.Timestamp("2026-12-17 23:00Z")
        self.t = self.s + 76 * g.MINUTE + 3 * g.SEC
        self.p = Position.at_entry(
            self.s, self.t, g.Entry("long", 100.0, 98.0, 103.0, 1.5)
        )
        self.short = Position.at_entry(
            self.s, self.t, g.Entry("short", 100.0, 104.0, 97.0, 0.75)
        )
        self.feed = g.Feed({"ETORO_PUBLIC_KEY": "x", "ETORO_USER_KEY": "y"})
        self.feed.stream = Mock()
        self.feed.stream.read.return_value = None
        self.feed.stream.gap = False
        self.send = Mock()
        self.send.send.return_value = "msgid"
        self.db = Mock()
        self.db.load.return_value = None
        self.db.save.side_effect = lambda p: setattr(
            self.db.load, "return_value", deepcopy(p)
        )
        self.enterContext(patch.object(f, "report"))
        self.enterContext(patch.object(f, "heartbeat"))

    def test_long_uses_bid_short_uses_ask_and_tp_at_fixed_level(self):
        for pos, wrong, through, expected in [
            (self.p, (102.90, 103.10), (103.5, 103.7), "1.5"),
            (self.short, (96.9, 97.1), (96.5, 96.6), "0.75"),
        ]:
            self.assertIsNone(pos.observe(*wrong, self.t + g.SEC))
            hit = pos.observe(*through, self.t + 2 * g.SEC)
            self.assertEqual((hit.reason, hit.price), ("TP", pos.tp))
            self.assertEqual(hit.calc(pos)[2], Decimal(expected))
            self.assertIn(f"+{Decimal(expected):.2f}R", hit.message(pos))

    def test_sl_is_one_r_for_both_sides(self):
        for pos, px in [(self.p, (98.0, 98.1)), (self.short, (103.9, 104.0))]:
            hit = pos.observe(*px, self.t + g.SEC)
            self.assertEqual(hit.reason, "SL")
            self.assertEqual(hit.calc(pos)[2], -1)
            self.assertIn("-1.00R", hit.message(pos))

    def test_time_uses_liquidation_quote_with_signed_return(self):
        close = self.short.observe(100.8, 101.0, self.short.flat)
        self.assertEqual(close.reason, "TIME")
        self.assertIn("-0.25R", close.message(self.short))
        self.assertIn(
            "+0.50R", self.p.observe(101.0, 101.2, self.p.flat).message(self.p)
        )
        self.assertEqual(self.p.observe(102.0, 103.0, self.p.flat), None)

    def test_cutoff_has_priority_over_bar_range(self):
        self.assertIsNone(self.p.candle(self.t.floor("min"), 100.0, 104.0, 97.0))
        close = self.p.candle(self.p.flat, 101.0, 106.0, 80.0)
        self.assertEqual((close.reason, close.price), ("TIME", 101.0))
        self.assertIsNone(self.p.observe(96.0, 96.3, self.t))
        self.assertIsNone(self.p.observe(101.0, 100.0, self.t + g.SEC))

    def test_recovered_double_touch_and_stop_gap(self):
        hit = self.short.candle(self.t.ceil("min"), 100.0, 105.0, 90.0)
        self.assertEqual(hit.reason, "SL")
        self.assertIn("stop assumed", hit.message(self.short))
        gap = self.p.candle(self.t.ceil("min"), 97.0, 99.0, 95.0)
        self.assertIn("-1.50R", gap.message(self.p))

    def test_websocket_partial_updates(self):
        ws = Prices({})

        def post(topic, kind, fields):
            ws.ingest(
                {
                    "messages": [
                        {"topic": topic, "type": kind, "content": json.dumps(fields)}
                    ]
                }
            )

        post("instrument:1", "Snapshot", dict(Bid="99", Ask="100", Date=str(self.t)))
        self.assertFalse(ws.updates)
        post("instrument:18", "Snapshot", dict(Bid="99", Ask="100", Date=str(self.t)))
        post("instrument:18", "Trading.Instrument.Rate", dict(Date=str(self.t + g.SEC)))
        post(
            "instrument:18",
            "Trading.Instrument.Rate",
            dict(Ask="101", Date=str(self.t + g.SEC)),
        )
        post(
            "instrument:18",
            "Trading.Instrument.Rate",
            dict(Bid="100", Date=str(self.t + 2 * g.SEC)),
        )
        post(
            "instrument:18", "Trading.Instrument.Rate", dict(Bid="95", Date=str(self.t))
        )
        self.assertEqual(
            [(x, y) for x, y, _ in ws.updates], [(99, 100), (99, 101), (100, 101)]
        )

    def test_short_recovery_never_substitutes_bid(self):
        self.feed.get = Mock(
            return_value={
                "instrumentId": 18,
                "side": "ask",
                "interval": "1m",
                "pagination": {"hasNext": False},
                "results": [
                    {
                        "time": str(self.t.ceil("min")),
                        "open": 100,
                        "high": 101,
                        "low": 96,
                        "close": 99,
                    }
                ],
            }
        )
        hit = self.feed.recover(self.short, self.t + g.MINUTE)
        self.assertEqual(hit.reason, "TP")
        self.assertIn("side=ask", self.feed.get.call_args.args[0])
        self.feed.get.side_effect = TimeoutError()
        self.assertIsNone(self.feed.recover(self.short, self.t + 2 * g.MINUTE))
        self.assertTrue(self.short.incomplete)

    def test_reminder_only_if_open_and_no_duplicate_across_restart(self):
        self.db.load.return_value = deepcopy(self.short)
        self.feed.next_exit = Mock(
            return_value=self.short.observe(96.0, 97.0, self.t + g.SEC)
        )
        with patch.object(g, "now", return_value=self.t + g.MINUTE):
            for _ in range(2):
                self.assertEqual(
                    f.run_part(
                        self.s, self.short.flat, self.feed, self.send, True, self.db
                    ),
                    "done",
                )
        self.send.send.assert_called_once()
        self.assertIn("TP HIT", self.send.send.call_args.args[0])
        self.assertEqual(self.db.load.return_value.phase, "closed")

    def test_failure_never_posts_unconfirmed_result_twice(self):
        self.db.load.return_value = deepcopy(self.p)
        self.feed.next_exit = Mock(
            return_value=self.p.observe(98.0, 98.1, self.t + g.SEC)
        )
        self.send.send.side_effect = TimeoutError()
        with patch.object(g, "now", return_value=self.t + 2 * g.SEC):
            for _ in range(2):
                with self.assertRaises(g.Problem):
                    f.run_part(self.s, self.p.flat, self.feed, self.send, True, self.db)
        self.send.send.assert_called_once()
        self.assertEqual(self.db.load.return_value.phase, "posting")

    def test_channel_check_retry_preserves_first_touch(self):
        self.db.load.return_value = deepcopy(self.p)
        self.send.verify.side_effect = [TimeoutError(), None]
        self.feed.next_exit = Mock(
            return_value=self.p.observe(103.0, 103.2, self.t + g.SEC)
        )
        j = g.Journal(":memory:", self.db)
        j.restore(self.s)
        with self.assertRaises(TimeoutError):
            g.track(self.t, self.feed, self.send, j)
        g.track(self.t, self.feed, self.send, j)
        self.feed.next_exit.assert_called_once()
        self.assertIn("TP HIT", self.send.send.call_args.args[0])

    def test_encrypted_checkpoint_and_exact_file_update(self):
        raw = {"content": base64.b64encode(b"empty\n").decode(), "sha": "original"}

        def api(path, body=None, method="GET"):
            if method == "GET":
                self.assertTrue(path.endswith("?ref=gold-demo-state"))
                return raw
            self.assertEqual(
                (body["sha"], body["branch"]), (raw["sha"], "gold-demo-state")
            )
            raw.update(content=body["content"], sha=raw["sha"] + "x")
            return {"content": raw}

        with patch("gold_exits.api", side_effect=api):
            key = base64.urlsafe_b64encode(os.urandom(32)).decode()
            db = State(key)
            db.initialize()
            self.assertIsNone(db.load())
            db.save(self.p)
            self.assertEqual(State(key).load(), self.p)
            checkpoint = base64.b64decode(raw["content"])
            self.assertTrue(checkpoint.isascii() and checkpoint.startswith(b"gold-v1:"))
            self.assertNotIn(b'"price"', checkpoint)
            # A text conversion in the file endpoint must not affect the Git blob.
            original = base64.b64decode(checkpoint[8:])
            with patch(
                "gold_exits.api",
                side_effect=[
                    {"sha": "original", "content": base64.b64encode(b"transcoded")},
                    {"content": base64.b64encode(original)},
                ],
            ):
                self.assertEqual(State(key).load(), self.p)

    def test_no_position_without_confirmed_entry(self):
        self.send.send.side_effect = TimeoutError()
        journal = g.Journal(":memory:", self.db)
        q = Mock(status="ENTRY", side="long", entry=100.0, tp=103.0, sl=98.0)
        self.feed.rate = Mock(return_value=(99.0, 100.0, self.t))
        with (
            patch.object(g, "now", return_value=self.t),
            patch.object(g, "snapshot", return_value=(75, q)),
        ):
            with self.assertRaises(TimeoutError):
                g.evaluate(
                    self.s, self.s + 75 * g.MINUTE, self.feed, self.send, journal
                )
        self.db.save.assert_not_called()
        self.assertIsNone(journal.position)

    def test_late_recovery_uses_only_archived_exit_price(self):
        self.db.load.return_value = deepcopy(self.p)
        self.feed.recover = Mock(
            return_value=self.p.candle(self.p.flat, 101.0, 107.0, 92.0)
        )
        with patch.object(g, "now", return_value=self.p.flat + 30 * g.MINUTE):
            for _ in range(2):
                f.forward("first", self.feed, self.send, self.db)
        self.feed.recover.assert_called_once()
        self.send.send.assert_called_once()
        self.assertIn("+0.50R", self.send.send.call_args.args[0])
        self.assertEqual(self.db.load.return_value.phase, "closed")

    def test_missing_cutoff_does_not_invent_an_exit(self):
        self.db.load.return_value = deepcopy(self.p)
        self.feed.recover = Mock(return_value=None)
        with patch.object(g, "now", return_value=self.p.flat + 30 * g.MINUTE):
            with self.assertRaises(g.Problem):
                f.forward("first", self.feed, self.send, self.db)
        self.send.send.assert_not_called()
