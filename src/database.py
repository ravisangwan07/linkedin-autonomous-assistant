"""SQLite persistence layer for LinkedIn jobs, connections, DMs, feed posts, emails, and circuit breaker."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


def current_ist_date(tz_name: str = "Asia/Kolkata") -> str:
    return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")


def current_ist_month(tz_name: str = "Asia/Kolkata") -> str:
    return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m")


def current_ist_timestamp(tz_name: str = "Asia/Kolkata") -> str:
    return datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds")


class LinkedInDatabase:
    """Manages SQLite persistence in data/linkedin.db."""

    def __init__(self, db_path: str | Path = "data/linkedin.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT UNIQUE NOT NULL,
                    title TEXT,
                    company TEXT,
                    location TEXT,
                    url TEXT,
                    apply_type TEXT DEFAULT 'unknown',
                    status TEXT NOT NULL,
                    match_score INTEGER,
                    reason TEXT,
                    jd_snippet TEXT,
                    applied_date TEXT,
                    applied_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_li_jobs_status_date ON jobs (status, applied_date);

                CREATE TABLE IF NOT EXISTS connections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_key TEXT UNIQUE NOT NULL,
                    name TEXT,
                    headline TEXT,
                    company TEXT,
                    profile_url TEXT,
                    used_note INTEGER NOT NULL DEFAULT 0,
                    note_text TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    action_date TEXT NOT NULL,
                    action_month TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_li_conn_date ON connections (status, action_date);
                CREATE INDEX IF NOT EXISTS idx_li_conn_month ON connections (status, used_note, action_month);

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    profile_key TEXT NOT NULL,
                    recipient_name TEXT,
                    profile_url TEXT,
                    source TEXT NOT NULL,
                    message_text TEXT,
                    status TEXT NOT NULL,
                    action_date TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_li_msg_date ON messages (status, action_date);

                CREATE TABLE IF NOT EXISTS feed_posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    post_urn TEXT UNIQUE NOT NULL,
                    author_name TEXT,
                    author_url TEXT,
                    post_text TEXT,
                    match_score INTEGER,
                    is_hiring_post INTEGER NOT NULL DEFAULT 0,
                    extracted_emails TEXT DEFAULT '[]',
                    liked INTEGER NOT NULL DEFAULT 0,
                    dm_sent INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    reason TEXT DEFAULT '',
                    action_date TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS emails_sent (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recipient_email TEXT NOT NULL,
                    subject TEXT,
                    body TEXT,
                    post_urn TEXT DEFAULT '',
                    company_hint TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    error_message TEXT DEFAULT '',
                    action_date TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_li_email_recip ON emails_sent (recipient_email, status);

                CREATE TABLE IF NOT EXISTS screening_qa (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    job_title TEXT,
                    company TEXT,
                    question TEXT NOT NULL,
                    answer_text TEXT,
                    confidence TEXT NOT NULL,
                    missing_fact_note TEXT DEFAULT '',
                    submitted INTEGER NOT NULL DEFAULT 0,
                    logged_date TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS worker_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS error_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    component TEXT NOT NULL,
                    error_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    context TEXT DEFAULT '',
                    logged_date TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.commit()

    # --- Jobs ---
    def is_job_seen(self, job_id: str, ignore_statuses: tuple[str, ...] = ("dry_run",)) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            return False
        return row["status"] not in ignore_statuses

    def record_job(
        self,
        job_id: str,
        title: str,
        company: str,
        url: str,
        status: str,
        location: str = "",
        apply_type: str = "unknown",
        match_score: int | None = None,
        reason: str = "",
        jd_snippet: str = "",
        tz_name: str = "Asia/Kolkata",
    ) -> None:
        now_ts = current_ist_timestamp(tz_name)
        today_str = current_ist_date(tz_name)
        applied_at = now_ts if status == "applied" else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, title, company, location, url, apply_type, status,
                    match_score, reason, jd_snippet, applied_date, applied_at,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    title = excluded.title,
                    company = excluded.company,
                    location = excluded.location,
                    url = excluded.url,
                    apply_type = excluded.apply_type,
                    status = excluded.status,
                    match_score = excluded.match_score,
                    reason = excluded.reason,
                    jd_snippet = excluded.jd_snippet,
                    applied_date = excluded.applied_date,
                    applied_at = COALESCE(excluded.applied_at, jobs.applied_at),
                    updated_at = excluded.updated_at
                """,
                (
                    job_id, title, company, location, url, apply_type, status,
                    match_score, reason, jd_snippet[:1000], today_str, applied_at, now_ts, now_ts,
                ),
            )
            conn.commit()

    def can_apply_today(self, daily_cap: int | None, tz_name: str = "Asia/Kolkata") -> tuple[bool, int]:
        today_str = current_ist_date(tz_name)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM jobs WHERE status = 'applied' AND applied_date = ?",
                (today_str,),
            ).fetchone()
        cnt = int(row["cnt"]) if row else 0
        if daily_cap is None or daily_cap <= 0:
            return True, cnt
        return cnt < daily_cap, cnt

    # --- Connections (daily, weekly, and LinkedIn Free monthly note limits) ---
    def is_connection_seen(self, profile_key: str, ignore_statuses: tuple[str, ...] = ("dry_run",)) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT status FROM connections WHERE profile_key = ?", (profile_key,)).fetchone()
        if row is None:
            return False
        return row["status"] not in ignore_statuses

    def record_connection(
        self,
        profile_key: str,
        name: str,
        headline: str,
        profile_url: str,
        status: str,
        company: str = "",
        used_note: bool = False,
        note_text: str = "",
        tz_name: str = "Asia/Kolkata",
    ) -> None:
        now_ts = current_ist_timestamp(tz_name)
        today_str = current_ist_date(tz_name)
        month_str = current_ist_month(tz_name)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO connections (
                    profile_key, name, headline, company, profile_url, used_note,
                    note_text, status, action_date, action_month, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_key) DO UPDATE SET
                    name = excluded.name,
                    headline = excluded.headline,
                    company = excluded.company,
                    profile_url = excluded.profile_url,
                    used_note = excluded.used_note,
                    note_text = excluded.note_text,
                    status = excluded.status,
                    action_date = excluded.action_date,
                    action_month = excluded.action_month,
                    updated_at = excluded.updated_at
                """,
                (
                    profile_key, name, headline, company, profile_url,
                    1 if used_note else 0, note_text, status, today_str, month_str, now_ts, now_ts,
                ),
            )
            conn.commit()

    def can_connect_today(
        self,
        daily_cap: int | None,
        weekly_cap: int | None,
        tz_name: str = "Asia/Kolkata",
    ) -> tuple[bool, int, int]:
        now_dt = datetime.now(ZoneInfo(tz_name))
        today_str = now_dt.strftime("%Y-%m-%d")
        week_start_str = (now_dt - timedelta(days=6)).strftime("%Y-%m-%d")
        with self._connect() as conn:
            day_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM connections WHERE status = 'connected' AND action_date = ?",
                (today_str,),
            ).fetchone()
            week_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM connections WHERE status = 'connected' AND action_date >= ?",
                (week_start_str,),
            ).fetchone()
        day_cnt = int(day_row["cnt"]) if day_row else 0
        week_cnt = int(week_row["cnt"]) if week_row else 0
        day_ok = True if not daily_cap or daily_cap <= 0 else day_cnt < daily_cap
        week_ok = True if not weekly_cap or weekly_cap <= 0 else week_cnt < weekly_cap
        return (day_ok and week_ok), day_cnt, week_cnt

    def can_send_note_this_month(
        self,
        monthly_note_cap: int | None,
        tz_name: str = "Asia/Kolkata",
    ) -> tuple[bool, int]:
        month_str = current_ist_month(tz_name)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM connections WHERE status = 'connected' AND used_note = 1 AND action_month = ?",
                (month_str,),
            ).fetchone()
        cnt = int(row["cnt"]) if row else 0
        if monthly_note_cap is None:
            return True, cnt
        if monthly_note_cap <= 0:
            return False, cnt
        return cnt < monthly_note_cap, cnt

    # --- Messages / DMs ---
    def has_messaged_profile(self, profile_key: str, ignore_statuses: tuple[str, ...] = ("dry_run",)) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM messages WHERE profile_key = ? ORDER BY id DESC LIMIT 1",
                (profile_key,),
            ).fetchone()
        if row is None:
            return False
        return row["status"] not in ignore_statuses

    def record_message(
        self,
        profile_key: str,
        recipient_name: str,
        profile_url: str,
        source: str,
        message_text: str,
        status: str,
        tz_name: str = "Asia/Kolkata",
    ) -> None:
        now_ts = current_ist_timestamp(tz_name)
        today_str = current_ist_date(tz_name)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO messages (profile_key, recipient_name, profile_url, source, message_text, status, action_date, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (profile_key, recipient_name, profile_url, source, message_text, status, today_str, now_ts),
            )
            conn.commit()

    def can_dm_today(self, daily_cap: int | None, tz_name: str = "Asia/Kolkata") -> tuple[bool, int]:
        today_str = current_ist_date(tz_name)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE status = 'sent' AND action_date = ?",
                (today_str,),
            ).fetchone()
        cnt = int(row["cnt"]) if row else 0
        if daily_cap is None or daily_cap <= 0:
            return True, cnt
        return cnt < daily_cap, cnt

    # --- Feed Posts ---
    def is_post_seen(self, post_urn: str, ignore_statuses: tuple[str, ...] = ("dry_run",)) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT status FROM feed_posts WHERE post_urn = ?", (post_urn,)).fetchone()
        if row is None:
            return False
        return row["status"] not in ignore_statuses

    def record_feed_post(
        self,
        post_urn: str,
        author_name: str,
        author_url: str,
        post_text: str,
        match_score: int,
        is_hiring_post: bool,
        extracted_emails: list[str],
        liked: bool,
        dm_sent: bool,
        status: str,
        reason: str = "",
        tz_name: str = "Asia/Kolkata",
    ) -> None:
        now_ts = current_ist_timestamp(tz_name)
        today_str = current_ist_date(tz_name)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO feed_posts (
                    post_urn, author_name, author_url, post_text, match_score,
                    is_hiring_post, extracted_emails, liked, dm_sent, status,
                    reason, action_date, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(post_urn) DO UPDATE SET
                    match_score = excluded.match_score,
                    is_hiring_post = excluded.is_hiring_post,
                    extracted_emails = excluded.extracted_emails,
                    liked = excluded.liked,
                    dm_sent = excluded.dm_sent,
                    status = excluded.status,
                    reason = excluded.reason,
                    action_date = excluded.action_date,
                    updated_at = excluded.updated_at
                """,
                (
                    post_urn, author_name, author_url, post_text[:1500], match_score,
                    1 if is_hiring_post else 0, json.dumps(extracted_emails),
                    1 if liked else 0, 1 if dm_sent else 0, status, reason,
                    today_str, now_ts, now_ts,
                ),
            )
            conn.commit()

    def can_like_today(self, daily_cap: int | None, tz_name: str = "Asia/Kolkata") -> tuple[bool, int]:
        today_str = current_ist_date(tz_name)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM feed_posts WHERE liked = 1 AND status != 'dry_run' AND action_date = ?",
                (today_str,),
            ).fetchone()
        cnt = int(row["cnt"]) if row else 0
        if daily_cap is None or daily_cap <= 0:
            return True, cnt
        return cnt < daily_cap, cnt

    # --- Cold Emails ---
    def has_emailed_recipient(self, recipient_email: str, ignore_statuses: tuple[str, ...] = ("dry_run", "failed")) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM emails_sent WHERE LOWER(recipient_email) = LOWER(?) ORDER BY id DESC LIMIT 1",
                (recipient_email,),
            ).fetchone()
        if row is None:
            return False
        return row["status"] not in ignore_statuses

    def record_email(
        self,
        recipient_email: str,
        subject: str,
        body: str,
        status: str,
        post_urn: str = "",
        company_hint: str = "",
        error_message: str = "",
        tz_name: str = "Asia/Kolkata",
    ) -> None:
        now_ts = current_ist_timestamp(tz_name)
        today_str = current_ist_date(tz_name)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO emails_sent (
                    recipient_email, subject, body, post_urn, company_hint,
                    status, error_message, action_date, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (recipient_email, subject, body, post_urn, company_hint, status, error_message, today_str, now_ts),
            )
            conn.commit()

    def can_email_today(self, daily_cap: int | None, tz_name: str = "Asia/Kolkata") -> tuple[bool, int]:
        today_str = current_ist_date(tz_name)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM emails_sent WHERE status = 'sent' AND action_date = ?",
                (today_str,),
            ).fetchone()
        cnt = int(row["cnt"]) if row else 0
        if daily_cap is None or daily_cap <= 0:
            return True, cnt
        return cnt < daily_cap, cnt

    # --- Screening Q&A ---
    def log_screening_qa(
        self,
        job_id: str,
        job_title: str,
        company: str,
        question: str,
        answer_text: str,
        confidence: str,
        missing_fact_note: str = "",
        submitted: bool = False,
        tz_name: str = "Asia/Kolkata",
    ) -> None:
        now_ts = current_ist_timestamp(tz_name)
        today_str = current_ist_date(tz_name)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO screening_qa (
                    job_id, job_title, company, question, answer_text,
                    confidence, missing_fact_note, submitted, logged_date, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id, job_title, company, question, answer_text,
                    confidence, missing_fact_note, 1 if submitted else 0, today_str, now_ts,
                ),
            )
            conn.commit()

    # --- State & Circuit Breaker ---
    def set_state(self, key: str, value: str, tz_name: str = "Asia/Kolkata") -> None:
        now_ts = current_ist_timestamp(tz_name)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO worker_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, now_ts),
            )
            conn.commit()

    def get_state(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM worker_state WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def get_consecutive_selector_failures(self) -> int:
        try:
            return int(self.get_state("consecutive_selector_failures", "0"))
        except ValueError:
            return 0

    def increment_selector_failures(self, reason: str = "") -> int:
        new_count = self.get_consecutive_selector_failures() + 1
        self.set_state("consecutive_selector_failures", str(new_count))
        if reason:
            self.log_error("linkedin_worker", "selector_failure", reason)
        return new_count

    def reset_selector_failures(self) -> None:
        if self.get_consecutive_selector_failures() != 0:
            self.set_state("consecutive_selector_failures", "0")

    def is_worker_paused(self) -> tuple[bool, str]:
        return self.get_state("paused", "false").lower() == "true", self.get_state("pause_reason", "")

    def pause_worker(self, reason: str) -> None:
        self.set_state("paused", "true")
        self.set_state("pause_reason", reason)
        self.log_error("linkedin_worker", "circuit_breaker_pause", reason)

    def resume_worker(self) -> None:
        self.set_state("paused", "false")
        self.set_state("pause_reason", "")
        self.set_state("consecutive_selector_failures", "0")

    def log_error(
        self,
        component: str,
        error_type: str,
        message: str,
        context: str = "",
        tz_name: str = "Asia/Kolkata",
    ) -> None:
        now_ts = current_ist_timestamp(tz_name)
        today_str = current_ist_date(tz_name)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO error_logs (component, error_type, message, context, logged_date, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (component, error_type, message, context[:1000], today_str, now_ts),
            )
            conn.commit()

    def get_today_summary(self, tz_name: str = "Asia/Kolkata") -> dict[str, Any]:
        today_str = current_ist_date(tz_name)
        month_str = current_ist_month(tz_name)
        with self._connect() as conn:
            jobs = [
                dict(r) for r in conn.execute(
                    "SELECT job_id, title, company, location, url, status, match_score, reason, applied_at "
                    "FROM jobs WHERE applied_date = ? ORDER BY updated_at DESC",
                    (today_str,),
                ).fetchall()
            ]
            conns = [
                dict(r) for r in conn.execute(
                    "SELECT name, headline, profile_url, used_note, status FROM connections "
                    "WHERE action_date = ? ORDER BY updated_at DESC",
                    (today_str,),
                ).fetchall()
            ]
            month_notes_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM connections WHERE status = 'connected' AND used_note = 1 AND action_month = ?",
                (month_str,),
            ).fetchone()
            msgs = [
                dict(r) for r in conn.execute(
                    "SELECT recipient_name, profile_url, source, status FROM messages "
                    "WHERE action_date = ? ORDER BY id DESC",
                    (today_str,),
                ).fetchall()
            ]
            posts = [
                dict(r) for r in conn.execute(
                    "SELECT author_name, match_score, liked, dm_sent, extracted_emails, status "
                    "FROM feed_posts WHERE action_date = ? ORDER BY updated_at DESC",
                    (today_str,),
                ).fetchall()
            ]
            emails = [
                dict(r) for r in conn.execute(
                    "SELECT recipient_email, subject, status, error_message FROM emails_sent "
                    "WHERE action_date = ? ORDER BY id DESC",
                    (today_str,),
                ).fetchall()
            ]
            qa_rows = [
                dict(r) for r in conn.execute(
                    "SELECT job_id, job_title, company, question, confidence, missing_fact_note "
                    "FROM screening_qa WHERE logged_date = ? AND confidence = 'low' ORDER BY id DESC",
                    (today_str,),
                ).fetchall()
            ]
            errors = [
                dict(r) for r in conn.execute(
                    "SELECT component, error_type, message, created_at FROM error_logs "
                    "WHERE logged_date = ? ORDER BY id DESC LIMIT 10",
                    (today_str,),
                ).fetchall()
            ]

        job_counts: dict[str, int] = {}
        for j in jobs:
            job_counts[j["status"]] = job_counts.get(j["status"], 0) + 1

        paused, pause_reason = self.is_worker_paused()
        return {
            "date": today_str,
            "job_counts": job_counts,
            "applied_jobs": [j for j in jobs if j["status"] == "applied"],
            "dry_run_jobs": [j for j in jobs if j["status"] == "dry_run"],
            "connections_sent": [c for c in conns if c["status"] == "connected"],
            "connections_dry_run": [c for c in conns if c["status"] == "dry_run"],
            "month_notes_used": int(month_notes_row["cnt"]) if month_notes_row else 0,
            "dms_sent": [m for m in msgs if m["status"] == "sent"],
            "dms_dry_run": [m for m in msgs if m["status"] == "dry_run"],
            "posts_liked": sum(1 for p in posts if p["liked"] and p["status"] != "dry_run"),
            "posts_dry_run": [p for p in posts if p["status"] == "dry_run"],
            "emails_sent": [e for e in emails if e["status"] == "sent"],
            "emails_dry_run": [e for e in emails if e["status"] == "dry_run"],
            "low_confidence_questions": qa_rows,
            "errors": errors,
            "worker_paused": paused,
            "pause_reason": pause_reason,
        }
