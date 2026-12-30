"""Offline health logic, including expected idle nights and superseded checks."""

import base64
import os
import unittest
from unittest.mock import patch

import gold_health as h


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.s = h.parse("2026-12-17T23:00:00Z")
        self.t = self.s + 95 * h.MIN
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GITHUB_SHA": "a" * 40,
                    "GITHUB_RUN_ID": "321",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GOLD_ENABLED": "true",
                    "COVERAGE_SINCE": self.s.isoformat(),
                },
            )
        )
        self.api = self.enterContext(patch.object(h, "api"))
        self.api.return_value = {
            "state": "active",
            "commit": {"committer": {"date": self.s.isoformat()}},
        }
        self.post = self.enterContext(patch.object(h, "discord"))

    def test_late_stalled_gap_and_finish(self):
        p = lambda minute: (self.s + minute * h.MIN, "running")
        for minutes, checks, expected in [
            (89, [], None),
            (90, [], "No price"),
            (106, [p(92)], "started late"),
            (107, [p(76)], None),
            (123, [p(76)], "45 minutes"),
            (140, [p(76), p(130)], "45 minutes"),
            (615, [p(i) for i in range(76, 600, 15)], "completion"),
            (630, [(p(76)[0], "done")], None),
        ]:
            with self.subTest(minutes=minutes):
                text = h.coverage(self.s, self.s + minutes * h.MIN, checks)
                if expected:
                    self.assertIn(expected, text)
                else:
                    self.assertIsNone(text)

    def test_weekends_and_holidays(self):
        since = h.parse("2026-12-24T20:00:00Z")
        self.assertEqual(list(h.sessions(since, h.parse("2026-12-26T12:30:00Z"))), [])
        self.assertEqual(
            list(h.sessions(since, h.parse("2026-12-28T00:30:00Z"))),
            [("2026-12-27", h.parse("2026-12-27T23:00:00Z"))],
        )
        self.assertEqual(list(h.sessions(self.t, self.t)), [])

    def test_missing_then_deduplicate_across_status_records(self):
        seen = {}
        with patch.object(h, "recent_statuses", return_value=seen):
            h.audit(self.t)
            self.post.assert_called_once()
            self.assertIn("No price check", self.post.call_args.args[0])
            seen["GOLD health notice"] = [(self.t, "coverage-2026-12-17")]
            h.audit(self.t + h.MIN)
            self.post.assert_called_once()

    def test_healthy_without_trade_is_quiet(self):
        with patch.object(
            h,
            "recent_statuses",
            return_value={"GOLD coverage 2026-12-17": [(self.s + 76 * h.MIN, "done")]},
        ):
            h.audit(self.s + 620 * h.MIN)
            self.post.assert_not_called()

    def test_pause_and_disabled(self):
        with patch.dict(os.environ, {"GOLD_ENABLED": "false"}):
            h.audit(self.t)
            self.post.assert_not_called()
        self.api.return_value = {"state": "disabled_inactivity"}
        with patch.object(h, "recent_statuses", return_value={}):
            h.audit(self.t)
            self.assertIn("disabled", self.post.call_args.args[0])

    def test_no_prior_activity_warning_before_35_days(self):
        now = self.s + 36 * h.DAY
        with (
            patch.object(h, "recent_statuses", return_value={}),
            patch.object(h, "sessions", return_value=[]),
        ):
            h.audit(now)
            self.assertIn("35 days", self.post.call_args.args[0])

    def test_failed_runs_and_queue_cancellation(self):
        run = {
            "name": "GOLD demo forward test",
            "id": 1234,
            "head_branch": "master",
            "head_repository": {"full_name": h.REPO},
            "conclusion": "cancelled",
        }
        self.api.return_value = {
            "jobs": [{"runner_id": None, "conclusion": "cancelled"}]
        }
        h.failure({"workflow_run": run})
        self.post.assert_not_called()
        self.api.return_value = {"jobs": [{"runner_id": 1, "conclusion": "cancelled"}]}
        h.failure({"workflow_run": run})
        self.assertIn("cancelled", self.post.call_args.args[0])
        for conclusion in ["failure", "timed_out"]:
            h.failure({"workflow_run": dict(run, conclusion=conclusion)})
            self.assertIn("/actions/runs/1234", self.post.call_args.args[0])
        self.assertEqual(self.post.call_count, 3)
        h.failure({"workflow_run": dict(run, conclusion="success")})
        h.failure(
            {"workflow_run": dict(run, head_repository={"full_name": "another/fork"})}
        )
        self.assertEqual(self.post.call_count, 3)

    def test_quote_failure_then_audit_one_notice_even_after_45_minutes(self):
        context = "GOLD coverage 2026-12-17"
        checks = [(self.s + n * h.MIN, "running") for n in range(75, 361, 15)]
        missed = self.s + 376 * h.MIN
        checks.append((missed, h.QUOTE_MISSED))
        seen = {context: checks}
        run = {
            "name": "GOLD demo forward test",
            "id": 1234,
            "head_branch": "master",
            "head_repository": {"full_name": h.REPO},
            "conclusion": "failure",
        }
        with patch.object(h, "recent_statuses", return_value=seen):
            h.failure({"workflow_run": run})
            notice = self.post.call_args.args[0]
            self.assertIn("No DEMO ENTRY", notice)
            self.assertIn("/actions/runs/1234", notice)
            payload = self.api.call_args.args[1]
            self.assertEqual(payload["description"], "quote-2026-12-17")
            seen[payload["context"]] = [(missed, payload["description"])]
            h.audit(missed + 62 * h.MIN)
            h.audit(self.s + 630 * h.MIN)
            self.post.assert_called_once()

    def test_audit_recovers_unreported_quote_failure(self):
        missed = self.s + 76 * h.MIN
        seen = {"GOLD coverage 2026-12-17": [(missed, h.QUOTE_MISSED)]}
        with patch.object(h, "recent_statuses", return_value=seen):
            h.audit(missed + 50 * h.MIN)
        self.post.assert_called_once()
        self.assertIn("No fresh GOLD quote", self.post.call_args.args[0])

    def test_failure_cannot_inherit_a_different_runs_missed_quote(self):
        status = {
            "creator": {"login": "github-actions[bot]"},
            "created_at": self.t.isoformat(),
            "context": "GOLD coverage 2026-12-17",
            "description": h.QUOTE_MISSED,
            "target_url": h.WEB + "/actions/runs/4321",
        }
        notice = dict(
            status, context="GOLD health notice", description="quote-2026-12-17"
        )
        with patch.object(h, "runs", return_value=[]):
            self.api.side_effect = [[], [status, notice]]
            filtered = h.recent_statuses(
                self.t, coverage_url=h.WEB + "/actions/runs/1234"
            )
        self.assertEqual(
            filtered, {"GOLD health notice": [(self.t, "quote-2026-12-17")]}
        )

    def test_weekly_idempotence(self):
        old = {"sha": "aaa", "content": base64.b64encode(b"Week 2026-W01").decode()}
        self.api.side_effect = [old, {"state": "active"}, None]
        with (
            patch.object(h, "runs", return_value=[]),
            patch.object(h, "recent_statuses", return_value={}),
        ):
            h.weekly(self.t)
        file, payload, method = self.api.call_args.args
        self.assertEqual(
            (file, method, payload["branch"]),
            ("contents/GOLD_HEALTH.md", "PUT", "master"),
        )
        self.api.reset_mock()
        self.api.side_effect = [payload]
        h.weekly(self.t + h.DAY)
        self.assertEqual(self.api.call_count, 1)

    def test_publication_failure_does_not_stop_pricing(self):
        with patch.dict(os.environ, {"GOLD_CAPTURE_HEALTH": "1"}):
            self.api.side_effect = TimeoutError()
            with patch("builtins.print") as warning:
                h.heartbeat(self.s, "running")
                self.assertIn("Heartbeat publication failed", warning.call_args.args[0])
            self.api.assert_called_once()
            self.post.assert_not_called()

    def test_scan_across_commits_preserves_session(self):
        status = {
            "creator": {"login": "github-actions[bot]"},
            "created_at": self.t.isoformat(),
            "context": "GOLD coverage 2026-12-17",
            "description": "done",
        }

        def reply(path):
            if path.startswith("commits?"):
                return []
            if path.startswith("commits/b"):
                return [status]
            return []

        self.api.side_effect = reply
        with patch.object(h, "runs", return_value=[{"head_sha": "b" * 40}]):
            self.assertEqual(
                h.recent_statuses(self.t), {status["context"]: [(self.t, "done")]}
            )
