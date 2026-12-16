"""Continuous APScheduler entrypoint (Asia/Kolkata) with boot/wake catch-up for LinkedIn Assistant."""

from __future__ import annotations

import argparse
import logging
import os
import threading
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from threading import TIMEOUT_MAX
from apscheduler.schedulers.base import STATE_STOPPED
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv


class WakeSafeBlockingScheduler(BlockingScheduler):
    """Cap sleep wait to 30s and wait briefly after OS resume so catch-up runs see network ready."""

    def _main_loop(self) -> None:
        wait_seconds = TIMEOUT_MAX
        last_wall = time.time()
        while self.state != STATE_STOPPED:
            self._event.wait(min(wait_seconds, 30.0) if wait_seconds is not None else 30.0)
            self._event.clear()
            now_wall = time.time()
            if now_wall - last_wall > 90.0:
                time.sleep(12.0)
            last_wall = time.time()
            wait_seconds = self._process_jobs()

from src.database import LinkedInDatabase, current_ist_date
from src.gemini_brain import GeminiBrain
from src.linkedin_worker import LinkedInWorker, load_profile
from src.notifier import Notifier


logger = logging.getLogger("linkedin_scheduler")
_worker_lock = threading.Lock()

_WEEKDAY_MAP = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def is_active_day(now_dt: datetime, days_of_week: str = "mon-sat") -> bool:
    expr = days_of_week.strip().lower()
    if expr in ("*", "mon-sun", "sun-sat", "daily"):
        return True
    weekday = now_dt.weekday()
    if "-" in expr and "," not in expr:
        start_s, end_s = [p.strip()[:3] for p in expr.split("-", 1)]
        if start_s in _WEEKDAY_MAP and end_s in _WEEKDAY_MAP:
            s_i, e_i = _WEEKDAY_MAP[start_s], _WEEKDAY_MAP[end_s]
            return s_i <= weekday <= e_i if s_i <= e_i else (weekday >= s_i or weekday <= e_i)
    allowed = {_WEEKDAY_MAP[p.strip()[:3]] for p in expr.split(",") if p.strip()[:3] in _WEEKDAY_MAP}
    return weekday in allowed if allowed else True


def get_latest_passed_slot(now_dt: datetime, slots: list[str]) -> str | None:
    now_hhmm = now_dt.strftime("%H:%M")
    passed = [s for s in sorted(slots) if s <= now_hhmm]
    return passed[-1] if passed else None


def _do_profile_refresh(profile: dict[str, Any], db: LinkedInDatabase, force: bool = False) -> None:
    worker = LinkedInWorker(
        profile=profile,
        db=db,
        brain=None,
        notifier=Notifier(),
        chrome_profile_dir=os.getenv("CHROME_PROFILE_DIR", "data/chrome_profile"),
        headless=os.getenv("LINKEDIN_HEADLESS", "true").lower() != "false",
    )
    res = worker.refresh_profile(force=force)
    logger.info("LinkedIn profile refresh finished: %s", res)


def run_profile_refresh(force: bool = False) -> None:
    with _worker_lock:
        profile = load_profile(os.getenv("PROFILE_PATH", "profile.json"))
        db = LinkedInDatabase(os.getenv("DB_PATH", "data/linkedin.db"))
        _do_profile_refresh(profile, db, force=force)


def run_live_pass(skip_if_recent_or_slot_done: bool = True) -> None:
    with _worker_lock:
        profile = load_profile(os.getenv("PROFILE_PATH", "profile.json"))
        db = LinkedInDatabase(os.getenv("DB_PATH", "data/linkedin.db"))
        sched = profile.get("schedule", {})
        tz_name = sched.get("timezone", "Asia/Kolkata")
        now_dt = datetime.now(ZoneInfo(tz_name))
        today_str = now_dt.strftime("%Y-%m-%d")
        now_hhmm = now_dt.strftime("%H:%M")

        refresh_time = sched.get("profile_refresh_time")
        if refresh_time and now_hhmm >= refresh_time and is_active_day(now_dt, sched.get("days_of_week", "mon-sat")):
            worker_tmp = LinkedInWorker(profile, db, None, Notifier(), chrome_profile_dir=os.getenv("CHROME_PROFILE_DIR", "data/chrome_profile"))
            if worker_tmp.should_refresh_profile_today():
                _do_profile_refresh(profile, db, force=False)

        latest_slot = get_latest_passed_slot(now_dt, sched.get("daytime_runs", []))
        if skip_if_recent_or_slot_done:
            try:
                last_epoch = float(db.get_state("last_live_run_epoch", "0"))
            except ValueError:
                last_epoch = 0.0
            if time.time() - last_epoch < 900:
                logger.info("Skipping duplicate LinkedIn pass (<15m cooldown).")
                return
            if latest_slot and db.get_state("last_live_slot_done") == f"{today_str}:{latest_slot}":
                logger.info("LinkedIn slot %s already done today.", latest_slot)
                return

        worker = LinkedInWorker(
            profile=profile,
            db=db,
            brain=GeminiBrain(),
            notifier=Notifier(),
            chrome_profile_dir=os.getenv("CHROME_PROFILE_DIR", "data/chrome_profile"),
            headless=os.getenv("LINKEDIN_HEADLESS", "true").lower() != "false",
        )
        res = worker.run(mode="live")
        db.set_state("last_live_run_epoch", str(time.time()), tz_name=tz_name)
        if latest_slot:
            db.set_state("last_live_slot_done", f"{today_str}:{latest_slot}", tz_name=tz_name)
        logger.info("LinkedIn live pass finished: status=%s", res.get("status"))


def run_evening_briefing(skip_if_done_today: bool = False) -> None:
    with _worker_lock:
        profile = load_profile(os.getenv("PROFILE_PATH", "profile.json"))
        db = LinkedInDatabase(os.getenv("DB_PATH", "data/linkedin.db"))
        tz_name = profile.get("schedule", {}).get("timezone", "Asia/Kolkata")
        today_str = current_ist_date(tz_name)
        if skip_if_done_today and db.get_state("last_briefing_date") == today_str:
            return
        summary_data = db.get_today_summary(tz_name=tz_name)
        report_md = GeminiBrain().generate_evening_summary(summary_data, profile)
        ok, path = Notifier().send_evening_briefing(report_md, report_date=summary_data["date"])
        if ok:
            db.set_state("last_briefing_date", today_str, tz_name=tz_name)
        logger.info("LinkedIn evening briefing sent=%s saved_to=%s", ok, path)


def catch_up_missed_jobs(profile: dict[str, Any] | None = None, db: LinkedInDatabase | None = None) -> list[str]:
    cfg = profile or load_profile(os.getenv("PROFILE_PATH", "profile.json"))
    job_db = db or LinkedInDatabase(os.getenv("DB_PATH", "data/linkedin.db"))
    sched = cfg.get("schedule", {})
    tz_name = sched.get("timezone", "Asia/Kolkata")
    now_dt = datetime.now(ZoneInfo(tz_name))
    if not is_active_day(now_dt, sched.get("days_of_week", "mon-sat")):
        return []

    today_str = now_dt.strftime("%Y-%m-%d")
    now_hhmm = now_dt.strftime("%H:%M")
    executed: list[str] = []

    refresh_time = sched.get("profile_refresh_time")
    worker_tmp = LinkedInWorker(cfg, job_db, None, Notifier(), chrome_profile_dir=os.getenv("CHROME_PROFILE_DIR", "data/chrome_profile"))
    if refresh_time and now_hhmm >= refresh_time and worker_tmp.should_refresh_profile_today():
        run_profile_refresh(force=False)
        executed.append("profile_refresh")

    briefing_time = sched.get("evening_briefing_time", "18:15")
    latest_slot = get_latest_passed_slot(now_dt, sched.get("daytime_runs", []))
    if latest_slot and now_hhmm < briefing_time and job_db.get_state("last_live_slot_done") != f"{today_str}:{latest_slot}":
        run_live_pass(skip_if_recent_or_slot_done=True)
        executed.append("live_pass")

    if briefing_time and now_hhmm >= briefing_time and job_db.get_state("last_briefing_date") != today_str:
        run_evening_briefing(skip_if_done_today=True)
        executed.append("evening_briefing")

    return executed


def build_scheduler(profile: dict[str, Any]) -> WakeSafeBlockingScheduler:
    sched = profile.get("schedule", {})
    tz_name = sched.get("timezone", "Asia/Kolkata")
    days_of_week = sched.get("days_of_week", "mon-sat")
    refresh_time = sched.get("profile_refresh_time")
    daytime_runs: list[str] = sched.get("daytime_runs", ["10:15", "12:30", "14:30", "16:30"])
    briefing_time: str = sched.get("evening_briefing_time", "18:15")

    scheduler = WakeSafeBlockingScheduler(timezone=tz_name)
    if refresh_time:
        rh, rm = refresh_time.split(":")
        scheduler.add_job(
            run_profile_refresh,
            trigger=CronTrigger(day_of_week=days_of_week, hour=int(rh), minute=int(rm), timezone=tz_name),
            id="linkedin_profile_refresh",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=43200,
        )

    for t in daytime_runs:
        hh, mm = t.split(":")
        scheduler.add_job(
            run_live_pass,
            kwargs={"skip_if_recent_or_slot_done": True},
            trigger=CronTrigger(day_of_week=days_of_week, hour=int(hh), minute=int(mm), timezone=tz_name),
            id=f"linkedin_live_{t.replace(':', '')}",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=43200,
        )

    bh, bm = briefing_time.split(":")
    scheduler.add_job(
        run_evening_briefing,
        kwargs={"skip_if_done_today": True},
        trigger=CronTrigger(day_of_week=days_of_week, hour=int(bh), minute=int(bm), timezone=tz_name),
        id="linkedin_evening_briefing",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=43200,
    )
    return scheduler


def main() -> None:
    load_dotenv()
    logging.basicConfig(
        level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(description="LinkedIn Autonomous Scheduler")
    parser.add_argument("--run-now", action="store_true")
    parser.add_argument("--refresh-now", action="store_true")
    parser.add_argument("--briefing-now", action="store_true")
    args = parser.parse_args()

    if args.run_now:
        run_live_pass(skip_if_recent_or_slot_done=False)
        return
    if args.refresh_now:
        run_profile_refresh(force=True)
        return
    if args.briefing_now:
        run_evening_briefing(skip_if_done_today=False)
        return

    profile = load_profile(os.getenv("PROFILE_PATH", "profile.json"))
    try:
        catch_up_missed_jobs(profile=profile)
    except Exception as exc:
        logger.exception("LinkedIn startup catch-up error: %s", exc)

    scheduler = build_scheduler(profile)
    logger.info("LinkedIn Autonomous Scheduler started (%s).", profile.get("schedule", {}).get("timezone", "Asia/Kolkata"))
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("LinkedIn Scheduler stopped cleanly.")


if __name__ == "__main__":
    main()
