import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

import gold_demo as g
from gold_rules import Quote


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.start = pd.Timestamp("2026-12-17 23:00:00Z")
        self.poll = self.start + 75 * g.MINUTE
        self.decision = self.poll + g.MINUTE
        self.q = Quote("long", 1, 100.0, 99.0, 100.75, "ENTRY")
        self.j = g.Journal(":memory:")
        self.addCleanup(self.j.db.close)
        self.feed = Mock()
        self.feed.stream.read.return_value = None
        self.feed.next_exit.return_value = None
        self.feed.rate.return_value = (100.0, 100.1, self.decision)
        self.d = Mock()
        self.d.send.return_value = "123"

    def test_combination(self):
        self.assertEqual(g.qualify(self.q, 75, 100.0, 100.1).price, 100.1)
        self.assertEqual(g.qualify(self.q, 90, 100.0, 100.1), "below minimum")
        self.assertEqual(g.qualify(self.q, 90, 99.7, 99.87).price, 99.87)
        self.assertEqual(g.qualify(self.q, 75, 98.9, 99.02), "outside levels")
        self.assertEqual(g.qualify(self.q, 75, 100.11, 100.10), "outside levels")
        self.assertEqual(g.qualify(self.q, 75, 100.0, 100.75), "outside levels")
        self.assertEqual(
            g.qualify(self.q._replace(status="CLOSED"), 75, 100.0, 100.1),
            "closed first",
        )
        short = Quote("short", 1, 100.0, 101.0, 99.0, "ENTRY")
        self.assertEqual(g.qualify(short, 90, 100.0, 100.1).price, 100.0)
        self.assertEqual(g.qualify(short, 90, 99.99, 100.1), "below minimum")

    def test_stale_or_future(self):
        t = self.decision
        self.assertTrue(g.fresh(t, t, t + g.SEC))
        for stamp, current in [
            (t - g.SEC, t),
            (t, t + 11 * g.SEC),
            (t + 4 * g.SEC, t),
            (t + g.GRACE, t + g.GRACE),
            (t + 21 * g.SEC, t + 21 * g.SEC),
        ]:
            self.assertFalse(g.fresh(stamp, t, current))

    def test_first_fresh_stream_price_after_warmup_and_next_tick_for_exit(self):
        t = self.decision
        next_tick = (100.80, 100.90, t + 2 * g.SEC)
        self.feed.stream.read.side_effect = [
            (99.50, 99.60, t - g.SEC),
            (100.01, 100.12, t),
            next_tick,
        ]
        with (
            patch.object(g, "now", return_value=t + g.SEC),
            patch.object(g, "snapshot", return_value=(75, self.q)),
        ):
            g.evaluate(self.start, self.poll, self.feed, self.d, self.j)
        self.feed.rate.assert_not_called()
        self.d.send.assert_called_once()
        self.assertEqual(self.j.position.price, 100.12)
        self.assertEqual(self.j.position.entered, t)
        self.assertEqual(self.feed.stream.read(), next_tick)

    def test_first_fresh_quote_is_final_even_if_ineligible(self):
        t = self.decision
        self.feed.stream.read.return_value = (100.74, 100.76, t)
        with (
            patch.object(g, "now", return_value=t),
            patch.object(g, "snapshot", return_value=(75, self.q)),
        ):
            g.evaluate(self.start, self.poll, self.feed, self.d, self.j)
        self.assertEqual(self.j.lookup(self.start, "entry"), "outside levels")
        self.feed.rate.assert_not_called()
        self.d.send.assert_not_called()

    def test_stale_http_then_socket_recovers_inside_window(self):
        t = self.decision
        good = (100, 100.1, t)
        self.feed.stream.read.side_effect = [None, None, good]
        self.feed.rate.side_effect = [g.Problem("HTTP 503"), (100, 100.1, t - g.MINUTE)]
        with patch.object(g, "now", return_value=t):
            self.assertEqual(g.entry_quote(self.feed, t), good)
        self.assertEqual(self.feed.rate.call_count, 2)

    def test_continuous_stale_stream_cannot_block_fresh_http(self):
        t = self.decision
        with patch.object(g, "now", return_value=t) as clock:

            def old_price(seconds):
                clock.return_value += g.SEC
                return (99.90, 99.95, t - g.MINUTE)

            self.feed.stream.read.side_effect = old_price
            self.assertEqual(g.entry_quote(self.feed, t), self.feed.rate.return_value)
        self.assertEqual(self.feed.stream.read.call_count, 2)
        self.feed.rate.assert_called_once()

    def test_fallback_response_at_deadline_cannot_be_sent(self):
        t = self.decision
        with patch.object(g, "now", return_value=t) as clock:

            def slow():
                clock.return_value = t + g.GRACE
                return (100, 100.1, clock.return_value)

            self.feed.rate.side_effect = slow
            self.assertIsNone(g.entry_quote(self.feed, t))
        self.feed.rate.assert_called_once()

    def test_weekend_and_dst(self):
        for start in [self.start, pd.Timestamp("2026-06-04 22:00Z")]:
            self.assertEqual(
                g.step(start, self.feed, self.d, self.j),
                start + 75 * g.MINUTE + 2 * g.SEC,
            )
        sat = pd.Timestamp("2026-12-26 12:00Z")
        self.assertEqual(
            g.step(sat, self.feed, self.d, self.j), pd.Timestamp("2026-12-28 00:15Z")
        )
        self.d.send.assert_not_called()

    def test_entry_once_and_reminder_once(self):
        with (
            patch.object(g, "now", return_value=self.decision),
            patch.object(g, "snapshot", return_value=(75, self.q)),
        ):
            for _ in range(2):
                g.step(self.decision, self.feed, self.d, self.j)
        self.d.send.assert_called_once()
        body = self.d.send.call_args.args[0]
        self.assertIn("TP 100.75", body)
        self.assertIn("SL 99.00", body)
        t = self.start + 599 * g.MINUTE
        with patch.object(g, "now", return_value=t):
            g.step(t, self.feed, self.d, self.j)
            g.step(t, self.feed, self.d, self.j)
        self.assertEqual(self.d.send.call_count, 2)
        self.assertIn("Demo time exit", self.d.send.call_args.args[0])

    def test_no_replaying_missed_alert(self):
        with patch.object(g, "snapshot", return_value=(75, self.q)):
            g.step(self.decision + 15 * g.MINUTE, self.feed, self.d, self.j)
        self.feed.rate.assert_not_called()
        self.d.send.assert_not_called()
        self.assertEqual(self.j.lookup(self.start, "entry"), "missed earlier post")

    def test_no_second_delivery_after_ambiguous_timeout_or_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "events.sqlite"
            self.d.send.side_effect = TimeoutError
            j = g.Journal(path)
            with self.assertRaises(TimeoutError):
                j.deliver(self.start, "entry", "text", self.d, g.now() + g.MINUTE)
            j.db.close()
            j = g.Journal(path)
            j.deliver(self.start, "entry", "text", self.d, g.now() + g.MINUTE)
            j.db.close()
        self.d.send.assert_called_once()

    def test_wrong_channel_stops_post(self):
        with patch.object(g, "snapshot", return_value=(75, self.q)):
            self.d.verify.side_effect = g.Problem("wrong channel")
            with self.assertRaises(g.Problem):
                g.step(self.decision, self.feed, self.d, self.j)
        self.d.send.assert_not_called()

    def test_transient_outage_recovered_inside_poll(self):
        with (
            patch.object(g, "now", return_value=self.decision),
            patch.object(
                g, "snapshot", side_effect=[g.Problem("missing"), (75, self.q)]
            ),
        ):
            with self.assertRaises(g.Problem):
                g.step(self.decision, self.feed, self.d, self.j)
            g.step(self.decision, self.feed, self.d, self.j)
        self.d.send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
