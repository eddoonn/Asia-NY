"""Simulate the forward-test clock and both hosted jobs. No network access."""

import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

import gold_demo as g
import gold_forward as f
from gold_rules import Quote


class ForwardTests(unittest.TestCase):
    def setUp(self):
        self.start = pd.Timestamp("2026-12-17 23:00Z")
        self.t = self.start - f.LEAD
        self.client = Mock()
        self.client.send.return_value = "id"
        self.feed = Mock()
        self.feed.stream.read.return_value = None
        self.feed.rate.side_effect = lambda: (100.0, 100.25, self.t)
        self.feed.next_exit.side_effect = self.tick
        self.slot = Mock()
        self.slot.load.return_value = None
        self.slot.save.side_effect = lambda pos: setattr(
            self.slot.load, "return_value", deepcopy(pos)
        )
        self.q = Quote("long", 1, 100.0, 98.0, 103.0, "ENTRY")
        self.enterContext(patch.object(g, "now", side_effect=lambda: self.t))
        self.enterContext(patch.object(g, "until", side_effect=self.wait))
        self.snap = self.enterContext(patch.object(g, "snapshot", return_value=None))
        self.enterContext(patch.object(f, "report"))
        self.pulse = self.enterContext(patch.object(f, "heartbeat"))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.output = Path(folder) / "outputs"
        self.enterContext(patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.output)}))

    def wait(self, t):
        self.assertGreaterEqual(t, self.t)
        self.t = t

    def tick(self, pos, restore):
        next_events = [self.t + 10 * g.MINUTE, pos.flat]
        for moment in (pos.start + f.HANDOFF, pos.flat - g.MINUTE):
            if self.t < moment:
                next_events.append(moment)
        if self.t < pos.flat and self.t != pos.flat - g.MINUTE:
            self.t = min(next_events)
        elif pos.reminded:
            self.t = pos.flat
        return pos.observe(100.5, 100.75, self.t)

    def test_full_evening_and_cutoff(self):
        self.snap.return_value = (75, self.q)
        f.forward("first", self.feed, self.client, self.slot)
        values = dict(i.split("=", 1) for i in self.output.read_text().splitlines())
        self.assertEqual(values, dict(previous="sent", session=self.start.isoformat()))
        self.assertEqual(self.t, self.start + f.HANDOFF)
        self.t += g.MINUTE
        with patch.dict(
            os.environ, {"SESSION": values["session"], "PREVIOUS": values["previous"]}
        ):
            f.forward("second", self.feed, self.client, self.slot)
        self.assertEqual(self.client.send.call_count, 3)
        self.assertIn("DEMO ENTRY", self.client.send.call_args_list[0].args[0])
        self.assertIn("time exit", self.client.send.call_args_list[1].args[0])
        self.assertIn("SESSION CLOSE", self.client.send.call_args_list[-1].args[0])
        self.assertIn("+0.11R", self.client.send.call_args_list[-1].args[0])
        self.assertEqual(self.t, self.start + 600 * g.MINUTE)
        self.assertEqual(self.pulse.call_args.args, (self.start, "done"))
        self.assertGreater(self.pulse.call_count, 20)

    def test_all_checks_covered_once_across_handoff_and_dst(self):
        for s in ["2026-12-17 23:00Z", "2026-07-09 22:00Z"]:
            start = pd.Timestamp(s)
            self.snap.reset_mock()
            self.t = start - f.LEAD
            f.forward("first", self.feed, self.client)
            self.t += g.MINUTE
            with patch.dict(
                os.environ, {"SESSION": start.isoformat(), "PREVIOUS": "continue"}
            ):
                f.forward("second", self.feed, self.client)
            self.assertEqual(
                [call.args[-1] for call in self.snap.call_args_list],
                [start + n * g.MINUTE for n in g.checks(start)],
            )
            self.client.send.assert_not_called()
            self.pulse.assert_called_with(start, "done")

    def test_closed_first_check_counts_as_healthy_no_trade(self):
        self.snap.return_value = (75, self.q._replace(status="CLOSED"))
        f.forward("first", self.feed, self.client)
        self.client.send.assert_not_called()
        self.pulse.assert_called_once_with(self.start, "done")

    def test_late_job_does_not_replay_alert(self):
        self.t = self.start + 76 * g.MINUTE + g.SEC
        self.snap.return_value = (75, self.q)
        f.forward("first", self.feed, self.client)
        self.client.send.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_second_half_launch_and_no_duplicate(self):
        self.t = self.start + 300 * g.MINUTE
        self.snap.return_value = (300, self.q)
        f.forward("first", self.feed, self.client)
        f.forward("first", self.feed, self.client)
        self.assertEqual(self.client.send.call_count, 3)
        self.assertFalse(self.output.exists())

    def test_both_feeds_stale_end_session_without_entry_or_retry(self):
        self.t = self.start + 375 * g.MINUTE
        self.snap.return_value = (375, self.q)
        self.feed.stream.ws = None
        self.feed.rate.side_effect = lambda: (100.0, 100.25, self.t - g.MINUTE)
        with self.assertRaisesRegex(g.Problem, "No fresh quote"):
            f.forward("first", self.feed, self.client)
        self.assertEqual(self.t, self.start + 376 * g.MINUTE + g.GRACE)
        self.pulse.assert_called_once_with(self.start, f.QUOTE_MISSED)
        self.client.send.assert_not_called()
        self.assertFalse(self.output.exists())

    def test_live_check_reads_price_without_sending_an_entry(self):
        self.t = self.start + 10 * g.MINUTE
        self.feed.history.return_value = []
        self.feed.stream.read.return_value = (100.0, 100.25, self.t)
        with (
            patch.dict(os.environ, {"GOLD_POSITION_KEY": "test"}),
            patch.object(f, "State"),
            patch.object(f, "hourly_inputs"),
        ):
            f.verify(self.feed, self.client, False)
        self.assertEqual(self.feed.stream.read.call_count, 2)
        self.feed.stream.close.assert_called_once()
        self.client.send.assert_not_called()

    def test_ambiguous_timeout_stops(self):
        self.snap.return_value = (75, self.q)
        self.client.send.side_effect = TimeoutError()
        with self.assertRaises(g.Problem):
            f.forward("first", self.feed, self.client)
        self.client.send.assert_called_once()

    def test_weekend_and_limits(self):
        self.assertIsNone(f.window(pd.Timestamp("2026-12-26 02:00Z")))
        self.assertIsNone(f.window(self.start - f.LEAD - g.SEC))
        self.assertEqual(f.window(self.start - f.LEAD), self.start)
        self.assertIsNone(f.window(self.start + 600 * g.MINUTE))
        with self.assertRaises(g.Problem):
            f.forward("second", self.feed, self.client)

    def test_early_arrivals_reach_first_poll_on_both_incident_nights(self):
        for actual, hours, opening in [
            ("2026-12-27 20:57:38Z", 2, "2026-12-27 23:00Z"),
            ("2026-12-28 17:56:26Z", 4, "2026-12-28 23:00Z"),
        ]:
            with self.subTest(actual=actual):
                self.t = pd.Timestamp(actual)
                start = pd.Timestamp(opening)
                self.assertIsNone(f.window(self.t))
                self.assertEqual(f.start_timer(self.t), f"gold-start-{hours}h")
                self.t += hours * g.HOUR
                self.assertEqual(f.window(self.t), start)
                self.snap.reset_mock()
                self.pulse.reset_mock()
                self.snap.return_value = (75, self.q._replace(status="CLOSED"))
                f.forward("first", self.feed, self.client)
                self.assertEqual(self.snap.call_args.args[-1], start + 75 * g.MINUTE)
                self.assertEqual(self.t, start + 75 * g.MINUTE + 2 * g.SEC)
                self.pulse.assert_called_once_with(start, "done")
                self.client.send.assert_not_called()

    def test_start_timer_boundaries_and_summer_time(self):
        for start in (self.start, pd.Timestamp("2026-07-09 22:00Z")):
            earliest = start - f.LEAD
            for mins, timer in [
                (-241, ""),
                (-240, "gold-start-4h"),
                (-121, "gold-start-4h"),
                (-120, "gold-start-2h"),
                (-1, "gold-start-2h"),
                (0, ""),
                (150, ""),
            ]:
                self.assertEqual(f.start_timer(earliest + mins * g.MINUTE), timer)
        for stamp in ("2026-12-24 19:00Z", "2026-12-26 20:00Z", "2026-12-31 19:00Z"):
            self.assertEqual(f.start_timer(pd.Timestamp(stamp)), "")

    def test_plan_does_not_access_monitor_or_delay_manual_runs(self):
        self.t = pd.Timestamp("2026-12-28 17:56Z")
        for event, expected in [
            ("schedule", "gold-start-4h"),
            ("workflow_dispatch", ""),
        ]:
            self.output.write_text("")
            with (
                patch.dict(
                    os.environ,
                    {"GITHUB_REF": "refs/heads/master", "GITHUB_EVENT_NAME": event},
                ),
                patch.object(f, "services") as services,
            ):
                f.main("plan")
                services.assert_not_called()
            self.assertEqual(self.output.read_text().strip(), "timer=" + expected)

    def test_protected_ref_and_test_retry(self):
        with patch.dict(os.environ, {"GITHUB_REF": "refs/heads/no"}):
            with self.assertRaises(g.Problem):
                f.main("test")
        with (
            patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "2"}),
            patch.object(f, "hourly_inputs"),
        ):
            self.feed.history.return_value = []
            with self.assertRaises(g.Problem):
                f.verify(self.feed, self.client, True)
            self.client.send.assert_not_called()

    def test_synthetic_completed_bars(self):
        # A single upside sweep leaves a fresh short inside the levels.
        seed = pd.DataFrame(
            [[100.0, 101.0, 99.0, 100.0]] * 128,
            index=pd.date_range(end=self.start - 2 * g.HOUR, periods=128, freq="15min"),
            columns=g.OHLC,
        )
        recent = pd.DataFrame(
            [[100.0, 101.0, 99.0, 100.0]] * 75,
            index=pd.date_range(self.start, periods=75, freq="min"),
            columns=g.OHLC,
        )
        recent.iloc[60:] = [103.0, 103.3, 102.9, 103.1]
        n, q = g.first_post(seed, recent, self.start, self.start + 75 * g.MINUTE)
        self.assertEqual((n, q.status, q.side), (75, "ENTRY", "short"))
        self.assertIsInstance(g.qualify(q, n, 103.0, 103.1), g.Entry)


if __name__ == "__main__":
    unittest.main()
