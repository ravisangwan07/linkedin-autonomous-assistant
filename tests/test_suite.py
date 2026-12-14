"""Automated unit and live integration tests for LinkedIn Autonomous Assistant."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

import main as scheduler_main
from main import build_scheduler, catch_up_missed_jobs
from src.database import LinkedInDatabase
from src.email_sender import GmailSender
from src.gemini_brain import FeedPostEvaluation, GeminiBrain, JDEvaluation, OutreachDraft, ScreeningAnswer
from src.linkedin_worker import (
    CircuitBreakerTripped,
    LinkedInWorker,
    extract_emails_from_text,
    extract_job_id,
    extract_profile_key,
    is_priority_recruiter,
    load_profile,
)
from src.notifier import Notifier


class TestLinkedInDatabase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = LinkedInDatabase(Path(self.tmp.name) / "li_test.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_job_dedup_and_daily_apply_cap(self) -> None:
        self.db.record_job("j1", "Python Dev", "Acme", "https://linkedin.com/jobs/view/j1", "dry_run", match_score=85)
        self.assertFalse(self.db.is_job_seen("j1", ignore_statuses=("dry_run",)))
        self.db.record_job("j1", "Python Dev", "Acme", "https://linkedin.com/jobs/view/j1", "applied", match_score=85)
        self.assertTrue(self.db.is_job_seen("j1"))

        can_apply, cnt = self.db.can_apply_today(daily_cap=1)
        self.assertFalse(can_apply)
        self.assertEqual(cnt, 1)

    def test_free_tier_monthly_note_and_weekly_connect_caps(self) -> None:
        for i in range(5):
            self.db.record_connection(f"hr-{i}", f"HR {i}", "Technical Recruiter", f"https://linkedin.com/in/hr-{i}", "connected", used_note=True, note_text="Hi!")
        can_note, notes_used = self.db.can_send_note_this_month(monthly_note_cap=5)
        self.assertFalse(can_note)
        self.assertEqual(notes_used, 5)

        can_conn, day_cnt, week_cnt = self.db.can_connect_today(daily_cap=12, weekly_cap=70)
        self.assertTrue(can_conn)
        self.assertEqual(day_cnt, 5)
        self.assertEqual(week_cnt, 5)

    def test_email_deduplication_and_cap(self) -> None:
        self.assertFalse(self.db.has_emailed_recipient("hr@company.com"))
        self.db.record_email("hr@company.com", "Application", "Body", "sent")
        self.assertTrue(self.db.has_emailed_recipient("HR@Company.com"))
        can_em, cnt = self.db.can_email_today(daily_cap=1)
        self.assertFalse(can_em)
        self.assertEqual(cnt, 1)


class TestWorkerHelpersAndSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = LinkedInDatabase(Path(self.tmp.name) / "cb.db")
        profile_path = "profile.json" if Path("profile.json").exists() else "profile.example.json"
        self.profile = load_profile(profile_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_extractors(self) -> None:
        self.assertEqual(extract_job_id("https://www.linkedin.com/jobs/view/4123456789/?trk=abc"), "4123456789")
        self.assertEqual(extract_profile_key("https://www.linkedin.com/in/Jane-Doe/?miniProfile=1"), "jane-doe")
        emails = extract_emails_from_text("Send CV to hr@startup.ai or careers@tech.in! Ignore noreply@linkedin.com.")
        self.assertEqual(emails, ["hr@startup.ai", "careers@tech.in"])
        self.assertTrue(is_priority_recruiter("Senior Technical Recruiter @ AI Lab"))
        self.assertFalse(is_priority_recruiter("Software Intern"))

    def test_best_effort_screening_fallbacks(self) -> None:
        candidate = self.profile["candidate"]
        self.assertEqual(GeminiBrain._fallback_screening_answer("Middle name", candidate), "N/A")
        self.assertEqual(GeminiBrain._fallback_screening_answer("How many years of experience with Rust?", candidate), "2")
        self.assertEqual(GeminiBrain._fallback_screening_answer("Have you previously applied to Infosys?", candidate), "No")
        self.assertEqual(
            GeminiBrain._fallback_screening_answer("Preferred base city?", candidate, ["Pune", "Gurugram", "Bengaluru"]),
            "Gurugram",
        )

    def test_circuit_breaker_trips_at_three(self) -> None:
        notifier = MagicMock(spec=Notifier)
        worker = LinkedInWorker(self.profile, self.db, None, notifier, chrome_profile_dir=Path(self.tmp.name) / "chrome")
        worker._record_selector_failure("fail 1")
        worker._record_selector_failure("fail 2")
        with self.assertRaises(CircuitBreakerTripped):
            worker._record_selector_failure("fail 3")
        paused, _ = self.db.is_worker_paused()
        self.assertTrue(paused)
        notifier.send_urgent_alert.assert_called_once()

    def test_gmail_sender_dry_run_validation(self) -> None:
        pdf_path = Path(self.tmp.name) / "Resume.pdf"
        pdf_path.write_bytes(b"%PDF-1.4 test")
        sender = GmailSender("candidate@example.com", "abcd efgh ijkl mnop", pdf_path)
        ok, msg = sender.send_email("hr@example.com", "Test", "Hello", attach_resume=True, dry_run=True)
        self.assertTrue(ok)
        self.assertIn("dry_run", msg)

    def test_scheduler_and_catchup_order(self) -> None:
        scheduler = build_scheduler(self.profile)
        ids = {j.id for j in scheduler.get_jobs()}
        # 10:15 refresh + 10:15, 12:30, 14:30, 16:30 runs + 18:15 briefing = 6 jobs
        self.assertEqual(len(ids), 6)
        self.assertIn("linkedin_profile_refresh", ids)
        self.assertIn("linkedin_evening_briefing", ids)

        order: list[str] = []
        fake_now = datetime(2026, 12, 9, 13, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
        with (
            patch.object(scheduler_main, "datetime") as mock_dt,
            patch.object(scheduler_main, "run_profile_refresh", side_effect=lambda **kw: order.append("refresh")),
            patch.object(scheduler_main, "run_live_pass", side_effect=lambda **kw: order.append("live")),
            patch.object(scheduler_main, "run_evening_briefing", side_effect=lambda **kw: order.append("briefing")),
        ):
            mock_dt.now.return_value = fake_now
            executed = catch_up_missed_jobs(profile=self.profile, db=self.db)
        self.assertEqual(executed, ["profile_refresh", "live_pass"])
        self.assertEqual(order, ["refresh", "live"])


@unittest.skipUnless(os.getenv("RUN_LIVE_TESTS") == "1", "Set RUN_LIVE_TESTS=1 for live Gemini, Telegram, and Gmail tests")
class TestLiveIntegrations(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        load_dotenv()
        cls.profile = load_profile("profile.json")
        cls.brain = GeminiBrain()
        cls.notifier = Notifier()
        cls.gmail = GmailSender()

    def test_gemini_jd_feed_outreach_and_qa(self) -> None:
        jd_eval = self.brain.evaluate_jd(
            "Python & GenAI Engineer",
            "Acme AI",
            "Noida (Hybrid)",
            "2+ years Python, FastAPI, PostgreSQL, Docker, Generative AI / LLM APIs.",
            self.profile,
        )
        self.assertIsInstance(jd_eval, JDEvaluation)
        self.assertGreaterEqual(jd_eval.match_score, 75)

        feed_eval = self.brain.evaluate_feed_post(
            "Priya Sharma (Tech Recruiter)",
            "We are hiring a Python + FastAPI + GenAI Engineer (2-4 yrs) in Noida/Remote! Send resume to hiring@acmeai.in",
            ["hiring@acmeai.in"],
            self.profile,
        )
        self.assertIsInstance(feed_eval, FeedPostEvaluation)
        self.assertTrue(feed_eval.is_relevant_hiring_post)
        self.assertIn("hiring@acmeai.in", [e.lower() for e in feed_eval.extracted_emails])

        draft = self.brain.draft_outreach("Priya Sharma", "Hiring Python + GenAI Engineer", self.profile)
        self.assertIsInstance(draft, OutreachDraft)
        self.assertLessEqual(len(draft.connection_note), 280)

        listed_qa = self.brain.answer_screening_question("How many years of experience do you have in FastAPI?", self.profile)
        self.assertIsInstance(listed_qa, ScreeningAnswer)
        self.assertEqual(listed_qa.confidence, "high")

        unknown_qa = self.brain.answer_screening_question("How many years of experience do you have in Rust?", self.profile)
        self.assertEqual(unknown_qa.confidence, "high")
        self.assertTrue(bool(unknown_qa.answer_text.strip()))

    def test_gmail_self_test_with_resume(self) -> None:
        ok, msg = self.gmail.send_self_test()
        self.assertTrue(ok, f"Gmail self-test failed: {msg}")

    def test_telegram_notification(self) -> None:
        ok = self.notifier.send_message("✅ LinkedIn Assistant Phase 3 live integration test (Gemini + Gmail SMTP + Telegram) passed!")
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main(verbosity=2)
