"""Offline regression tests. Run with python -m unittest -v."""

from contextlib import redirect_stderr, redirect_stdout
import datetime as dt
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import benchmark
import collect
import gemini_client as gemini
import review


def response():
    takes = [{"text": "lesson %d" % t, "t_seconds": t} for t in (10, 20, 30)]
    return {"candidates": [{"content": {"parts": [{"text": json.dumps({"takes": takes})}]}}],
            "usageMetadata": {"totalTokenCount": 305}}


def error(code):
    return urllib.error.HTTPError("https://example.invalid", code, "", {},
                                  io.BytesIO(b"secret-value\n::error::unsafe"))


def video(number, duration=600):
    return {"video_id": "%011d" % number, "title": "Title", "duration_seconds": duration,
            "published_at": "2026-04-%02dT10:00:00Z" % number, "is_live_or_upcoming": False}


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.config = collect.load_config(Path(__file__).with_name("config.example.json"))
        self.config["channels"] = [{"name": "Channel", "min_minutes": 1, "channel_id": "UC1"}]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.day = dt.date(2026, 4, 8)
        self.logs = io.StringIO()
        self.enterContext(redirect_stderr(self.logs))
        self.enterContext(redirect_stdout(self.logs))
        self.enterContext(patch.object(gemini, "quota_day", side_effect=lambda: self.day))
        self.enterContext(patch.object(gemini.time, "sleep"))
        self.api = self.enterContext(patch.object(gemini, "_generate", return_value=response()))
        self.listing = self.enterContext(patch.object(collect, "collect_channel"))

    def run_day(self, *videos):
        self.listing.return_value = (list(videos), [])
        collect.run_daily(self.config, "yt", "test")
        return collect.load_processed()

    def test_outage_and_recovery(self):
        a, b = video(1), video(2)
        self.api.side_effect = [error(503), error(503)]
        ledger = self.run_day(a, b)
        first = ledger[a["video_id"]]
        self.assertEqual((first["attempts"], first["retry_on"]), (0, "2026-04-09"))
        self.assertEqual(ledger[b["video_id"]]["status"], "queued")
        self.assertEqual(review.gather_notes(ledger), [])
        self.assertNotIn("secret-value", self.logs.getvalue() + str(ledger))
        self.api.side_effect = None
        self.run_day(a, b)
        self.assertEqual(self.api.call_count, 3)  # only b was due
        self.run_day()
        self.assertEqual(self.api.call_count, 3)  # same cooldown off listing
        self.day += dt.timedelta(days=1)
        self.run_day()
        self.assertEqual(len(collect.load_summaries()), 2)

    def test_backoff_is_capped_even_after_many_bad_days(self):
        self.api.side_effect = TimeoutError()
        for delay in (1, 2, 4, 7, 7):
            rec = self.run_day(video(1))[video(1)["video_id"]]
            self.day += dt.timedelta(days=delay)
            self.assertEqual(rec["retry_on"], self.day.isoformat())
            self.assertEqual(rec["attempts"], 0)

    def test_old_attempts_and_reports_are_history(self):
        a = video(1)
        vid = a.pop("video_id")
        collect.save_processed({vid: dict(a, channel="Channel", status="queued",
                                          attempts=2, recovered_attempts=2, reported=True)})
        self.api.side_effect = [error(400), error(400)]
        self.assertEqual(self.run_day()[vid]["status"], "pending_retry")
        rec = self.run_day()[vid]
        self.assertEqual((rec["status"], rec["attempts"]), ("failed_permanent", 4))
        self.assertTrue(rec["reported"])
        self.assertEqual(review.gather_notes({vid: rec}), [])

    def test_new_content_failure_reported_once_and_others_continue(self):
        self.api.side_effect = [error(400), response(), error(400)]
        self.run_day(video(1), video(2))
        ledger = self.run_day()
        self.assertEqual(len(review.gather_notes(ledger)), 1)
        self.assertEqual(len(collect.load_summaries()), 1)
        self.assertEqual(self.api.call_count, 3)

    def test_daily_project_block_survives_rerun(self):
        self.api.side_effect = [error(429)]
        self.run_day(video(1), video(2))
        self.run_day()
        self.assertEqual(self.api.call_count, 1)
        self.day += dt.timedelta(days=1)
        self.api.side_effect = None
        self.run_day()
        self.assertEqual(self.api.call_count, 3)

    def test_retries_charge_both_limits_and_preserve_unstarted_work(self):
        self.api.side_effect = [error(503), response()]
        self.config.update(max_video_hours=1, daily_request_budget=3,
                           daily_video_hours_budget=1)
        self.run_day(video(1, 1600), video(2, 1000))
        meter = gemini.DailyBudget(self.config)
        self.assertEqual((meter.requests, meter.seconds), (2, 3200))
        self.assertEqual(self.run_day()[video(2)["video_id"]]["status"], "queued")
        self.assertEqual(self.api.call_count, 2)

    def test_failed_merge_uses_local_pick_and_stops_on_outage(self):
        self.api.side_effect = [response(), response(), error(503), error(503)]
        self.run_day(video(1, 3600), video(2))
        meter = gemini.DailyBudget(self.config)
        self.assertEqual((meter.requests, meter.seconds), (4, 3600))
        self.assertEqual(len(collect.load_summaries()[0]["takes"]), 3)
        self.assertEqual(self.api.call_count, 4)

    def test_budget_mid_chunk_never_uses_last_video_attempt(self):
        self.config.update(max_video_hours=1, daily_request_budget=3)
        self.api.side_effect = [error(502), response(), response()]
        self.run_day(video(1, 3600))
        self.assertEqual(len(collect.load_summaries()), 1)
        self.run_day(video(2))
        self.assertEqual(self.api.call_count, 3)

    def test_replacement_summary_never_duplicates_sent_or_unsent_work(self):
        collect.save_summaries([dict(video(i), sent=sent) for i, sent in ((1, True), (2, False))])
        self.run_day(video(1), video(2), video(3), video(3))
        self.assertEqual(self.api.call_count, 1)
        self.assertEqual([x["sent"] for x in collect.load_summaries()], [True, False, False])

    def test_selection_rotates_and_skips_over_budget_items(self):
        a, b = video(1, 15000), video(2, 15000)
        ledger = {a["video_id"]: {"recovered_attempts": 2}}
        picked = []
        for _ in range(2):
            selected, _, _, _ = collect.select_within_budgets(
                [a, b], self.config, ledger, [], gemini.DailyBudget(self.config))
            picked.extend(selected)
            self.day += dt.timedelta(days=1)
        self.assertCountEqual([v["video_id"] for v in picked], [a["video_id"], b["video_id"]])

    def test_budget_corruption_stops_before_api_call(self):
        path = Path("state/gemini_budget.json")
        path.parent.mkdir()
        path.write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.run_day(video(1))
        self.api.assert_not_called()

    def test_invalid_candidates_are_bounded_and_do_not_leak_details(self):
        self.api.return_value = {"promptFeedback": {"blockReason": "secret-value"}}
        rec = self.run_day(video(1))[video(1)["video_id"]]
        self.assertEqual(self.api.call_count, 2)
        self.assertEqual(rec["attempts"], 1)
        self.assertNotIn("secret-value", self.logs.getvalue())

    def test_benchmark_stops_after_consecutive_outages(self):
        meter = gemini.DailyBudget(self.config)
        meter.reserved_requests, meter.reserved_seconds = 12, 23200
        meter.save()
        self.api.side_effect = error(503)
        with self.assertRaises(SystemExit):
            benchmark.benchmark(self.config, [("00000000001", 500), ("00000000002", 5300)], "test")
        self.assertEqual(self.api.call_count, 2)
        self.assertIn("HTTP 503", self.logs.getvalue())
        self.assertNotIn("secret-value", self.logs.getvalue())

    def test_benchmark_reservation_isolated_and_balanced(self):
        pair = [("00000000001", 500), ("00000000002", 5300)]
        with self.assertRaises(ValueError):
            benchmark.benchmark(self.config, pair, "test")
        self.api.assert_not_called()
        meter = gemini.DailyBudget(self.config)
        meter.reserved_requests, meter.reserved_seconds = 12, 23200
        meter.save()
        before = meter.path.read_bytes()
        benchmark.benchmark(self.config, pair, "test")
        self.assertEqual(meter.path.read_bytes(), before)
        models = [call.args[0] for call in self.api.call_args_list]
        self.assertEqual(len(models), 12)
        for model in benchmark.MODELS:
            self.assertEqual(models.count(model), 6)
        self.assertFalse(Path("state/summaries.json").exists())
        self.run_day(*(video(i) for i in range(1, 6)))
        self.assertEqual(self.api.call_count, 15)
        self.assertEqual(len(collect.load_summaries()), 3)
