"""Playwright LinkedIn automation worker (--login-only, --dry-run, --live, --refresh-profile, --resume)."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import re
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from src.database import LinkedInDatabase, current_ist_date
from src.email_sender import GmailSender
from src.gemini_brain import GeminiBrain
from src.notifier import Notifier


logger = logging.getLogger("linkedin_worker")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
LINKEDIN_LOGIN_URL = "https://www.linkedin.com/login"
LINKEDIN_FEED_URL = "https://www.linkedin.com/feed/"
LINKEDIN_RECOMMENDED_JOBS_URL = "https://www.linkedin.com/jobs/collections/recommended/"

EMAIL_IN_TEXT_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")

SECURITY_GATE_PHRASES = (
    "security verification",
    "let's do a quick security check",
    "verify your identity",
    "account has been restricted",
    "temporarily restricted",
    "unusual activity",
)

JOB_CARD_SELECTORS = [
    "li.jobs-search-results__list-item",
    "div.job-card-container",
    "li.scaffold-layout__list-item[data-occludable-job-id]",
    "[data-job-id]",
]

JD_CONTAINER_SELECTORS = [
    "div.jobs-description__content",
    "div#job-details",
    "article.jobs-description__container",
    "[class*='jobs-description']",
    "main",
]

PEOPLE_CARD_SELECTORS = [
    "[role='listitem']",
    "li.reusable-search__result-container",
    "div[data-chameleon-result-urn]",
    "li.scaffold-layout__list-item",
]

FEED_POST_SELECTORS = [
    "div.feed-shared-update-v2[data-urn]",
    "div[data-urn^='urn:li:activity:']",
    "div.occludable-update",
    "[role='listitem']",
]

PRIORITY_RECRUITER_TERMS = (
    "recruiter",
    "talent",
    "hiring",
    "hr",
    "human resources",
    "acquisition",
    "engineering manager",
    "founder",
    "cto",
    "head of",
    "tech lead",
    "ai lead",
)


class SecurityGateTriggered(RuntimeError):
    """Raised when LinkedIn presents a CAPTCHA, checkpoint, login wall, or restriction."""


class CircuitBreakerTripped(RuntimeError):
    """Raised when consecutive DOM selector failures hit the configured threshold."""


def load_profile(profile_path: str | Path = "profile.json") -> dict[str, Any]:
    return json.loads(Path(profile_path).read_text(encoding="utf-8"))


def build_job_search_url(keyword: str, location: str = "", easy_apply_only: bool = True) -> str:
    params: dict[str, str] = {"keywords": keyword, "f_TPR": "r604800"}
    if location:
        params["location"] = location
    if easy_apply_only:
        params["f_AL"] = "true"
    return f"https://www.linkedin.com/jobs/search/?{urlencode(params)}"


def build_people_search_url(keyword: str) -> str:
    return f"https://www.linkedin.com/search/results/people/?{urlencode({'keywords': keyword})}"


def build_content_search_url(keyword: str) -> str:
    return f"https://www.linkedin.com/search/results/content/?{urlencode({'keywords': keyword, 'sortBy': '\"date_posted\"'})}"


def extract_job_id(url: str, raw_attr: str | None = None) -> str:
    if raw_attr and raw_attr.strip():
        return raw_attr.strip()
    match = re.search(r"/jobs/view/(\d+)", url)
    if match:
        return match.group(1)
    match2 = re.search(r"currentJobId=(\d+)", url)
    if match2:
        return match2.group(1)
    return re.sub(r"[^a-zA-Z0-9_-]", "_", url)[:100]


def extract_profile_key(url: str) -> str:
    match = re.search(r"/in/([^/?#]+)", url)
    if match:
        return match.group(1).strip().lower()
    return re.sub(r"[^a-zA-Z0-9_-]", "_", url)[:100]


def extract_emails_from_text(text: str) -> list[str]:
    found = EMAIL_IN_TEXT_RE.findall(text or "")
    cleaned: list[str] = []
    seen: set[str] = set()
    for e in found:
        low = e.lower().rstrip(".,;:")
        if any(skip in low for skip in ("noreply", "no-reply", "example.com", "sentry.io", "linkedin.com")):
            continue
        if low not in seen:
            seen.add(low)
            cleaned.append(low)
    return cleaned


def is_priority_recruiter(headline: str) -> bool:
    low = (headline or "").lower()
    return any(term in low for term in PRIORITY_RECRUITER_TERMS)


def first_line(text: str | None, default: str = "") -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[0] if lines else default


def human_delay(min_sec: float, max_sec: float) -> float:
    dur = random.uniform(min_sec, max_sec)
    time.sleep(dur)
    return dur


class LinkedInWorker:
    """Playwright LinkedIn automation engine with conservative anti-ban guardrails."""

    def __init__(
        self,
        profile: dict[str, Any],
        db: LinkedInDatabase,
        brain: GeminiBrain | None,
        notifier: Notifier,
        email_sender: GmailSender | None = None,
        chrome_profile_dir: str | Path = "data/chrome_profile",
        headless: bool = True,
    ) -> None:
        self.profile = profile
        self.db = db
        self.brain = brain
        self.notifier = notifier
        self.email_sender = email_sender or GmailSender()
        self.chrome_profile_dir = Path(chrome_profile_dir)
        self.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
        self.headless = headless

        limits = profile.get("limits", {})
        self.daily_apply_cap: int = int(limits.get("daily_apply_cap", 12))
        self.daily_connect_cap: int = int(limits.get("daily_connect_cap", 12))
        self.weekly_connect_cap: int = int(limits.get("weekly_connect_cap", 70))
        self.monthly_note_cap: int = int(limits.get("monthly_note_cap", 5))
        self.daily_dm_cap: int = int(limits.get("daily_dm_cap", 8))
        self.daily_like_cap: int = int(limits.get("daily_like_cap", 10))
        self.daily_email_cap: int = int(limits.get("daily_email_cap", 15))
        self.min_match_score: int = int(limits.get("min_match_score", 75))
        self.min_action_delay: float = float(limits.get("min_action_delay_seconds", 12.0))
        self.max_action_delay: float = float(limits.get("max_action_delay_seconds", 28.0))
        self.min_click_delay: float = float(limits.get("min_click_delay_seconds", 3.0))
        self.max_click_delay: float = float(limits.get("max_click_delay_seconds", 7.0))
        self.max_selector_failures: int = int(limits.get("max_consecutive_selector_failures", 3))
        self.profile_refresh_days: int = int(limits.get("profile_refresh_interval_days", 7))
        self.dry_run_max_items: int = int(limits.get("dry_run_max_items", 3))

    def _launch_context(self, playwright: Any, headless: bool) -> BrowserContext:
        return playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.chrome_profile_dir),
            channel="chromium",
            headless=headless,
            user_agent=DEFAULT_USER_AGENT,
            viewport={"width": 1366, "height": 860},
            args=["--disable-blink-features=AutomationControlled"],
        )

    @staticmethod
    def _safe_click(locator: Any, timeout_ms: int = 5000) -> bool:
        """Click an element, falling back to a DOM JS click if overlays (e.g. #interop-outlet) intercept pointer events."""
        try:
            locator.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        try:
            locator.click(timeout=timeout_ms)
            return True
        except Exception as exc:
            logger.debug("Normal click intercepted/failed (%s); retrying JS click", exc)
            try:
                locator.evaluate("el => el.click()")
                return True
            except Exception as js_exc:
                logger.warning("Click failed even after JS fallback: %s", js_exc)
                return False

    def _record_selector_failure(self, reason: str) -> None:
        count = self.db.increment_selector_failures(reason)
        logger.warning("Selector failure %d/%d: %s", count, self.max_selector_failures, reason)
        if count >= self.max_selector_failures:
            msg = f"LinkedIn worker paused after {count} consecutive DOM selector failures: {reason}"
            self.db.pause_worker(msg)
            self.notifier.send_urgent_alert("LinkedIn DOM Selectors Failed 3x", msg)
            raise CircuitBreakerTripped(msg)

    def _check_security_gate(self, page: Page) -> None:
        """Stop immediately if LinkedIn shows login wall, checkpoint, CAPTCHA, or restriction."""
        url = (page.url or "").lower()
        if any(token in url for token in ("/checkpoint", "/authwall", "uas/login", "/login")):
            msg = f"LinkedIn redirected to auth/checkpoint URL ({page.url}). Manual review or --login-only required."
            self.db.pause_worker(msg)
            self.notifier.send_urgent_alert("LinkedIn Checkpoint / Login Required", msg)
            raise SecurityGateTriggered(msg)
        # Only scan page title, headings (h1/h2), or short gate pages so job descriptions never false-trigger
        try:
            gate_text = page.evaluate(
                """() => {
                    const headings = [...document.querySelectorAll('h1, h2')].map(e => e.innerText).join(' ');
                    const bodyText = document.body ? document.body.innerText : '';
                    const shortBody = bodyText.length < 1200 ? bodyText : '';
                    return (document.title + ' ' + headings + ' ' + shortBody).toLowerCase();
                }"""
            )
        except Exception:
            gate_text = ""
        for phrase in SECURITY_GATE_PHRASES:
            if phrase in gate_text:
                msg = f"LinkedIn security gate detected ('{phrase}') at {page.url}. Worker paused."
                self.db.pause_worker(msg)
                self.notifier.send_urgent_alert("LinkedIn Security Gate Detected", msg)
                raise SecurityGateTriggered(msg)

    def _first_visible(self, root: Any, selectors: list[str], timeout_ms: int = 3500) -> Any | None:
        for sel in selectors:
            try:
                loc = root.locator(sel).first
                if loc.count() > 0:
                    loc.wait_for(state="visible", timeout=timeout_ms)
                    return loc
            except Exception:
                continue
        return None

    def login_only(self, wait_timeout_seconds: int = 600) -> None:
        """Open headed Chromium to LinkedIn login page so user logs in manually once."""
        logger.info("Launching headed browser for manual LinkedIn login at %s", LINKEDIN_LOGIN_URL)
        with sync_playwright() as p:
            context = self._launch_context(p, headless=False)
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(LINKEDIN_LOGIN_URL, wait_until="domcontentloaded", timeout=45000)

            print("\n=== MANUAL LINKEDIN LOGIN REQUIRED ===")
            print("1. Complete login / 2FA / CAPTCHA manually in the Chromium window.")
            print("2. Once your LinkedIn Feed loads, close the browser window or wait here.")
            print("   Session cookies will be saved automatically to:", self.chrome_profile_dir)

            deadline = time.time() + wait_timeout_seconds
            try:
                while time.time() < deadline:
                    if page.is_closed():
                        break
                    cur = (page.url or "").lower()
                    if "linkedin.com/feed" in cur or "linkedin.com/in/" in cur:
                        logger.info("Detected logged-in LinkedIn page (%s); waiting 5s to flush cookies...", cur)
                        time.sleep(5)
                        break
                    time.sleep(2)
            except KeyboardInterrupt:
                logger.info("Login wait interrupted by user; closing browser.")
            finally:
                try:
                    context.close()
                except Exception:
                    pass

    def should_refresh_profile_today(self) -> bool:
        last_str = self.db.get_state("last_profile_refresh_date", "")
        if not last_str:
            return True
        try:
            last_dt = datetime.strptime(last_str, "%Y-%m-%d").date()
            today_dt = datetime.now(ZoneInfo("Asia/Kolkata")).date()
            return (today_dt - last_dt).days >= self.profile_refresh_days
        except ValueError:
            return True

    def refresh_profile(self, force: bool = False) -> dict[str, Any]:
        """Light weekly touch on LinkedIn About/Headline to keep profile fresh."""
        if not force and not self.should_refresh_profile_today():
            return {"status": "skipped_interval", "reason": f"Refreshed within last {self.profile_refresh_days} days"}

        profile_url = self.profile.get("candidate", {}).get("linkedin_url", "").strip()
        if not profile_url:
            return {"status": "failed", "reason": "candidate.linkedin_url missing in profile.json"}

        logger.info("Refreshing LinkedIn profile at %s", profile_url)
        with sync_playwright() as p:
            context = self._launch_context(p, headless=self.headless)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                page.goto(profile_url, wait_until="domcontentloaded", timeout=45000)
                human_delay(self.min_click_delay, self.max_click_delay)
                self._check_security_gate(page)

                edit_btn = self._first_visible(
                    page,
                    [
                        "a[aria-label='Edit about']",
                        "a[href*='edit/forms/summary']",
                        "a[href*='edit/intro']",
                        "button[aria-label*='Edit intro']",
                    ],
                    timeout_ms=6000,
                )
                if edit_btn is None:
                    msg = "Could not find LinkedIn Edit About/Intro button on profile."
                    self.db.log_error("linkedin_worker", "profile_refresh_selector_failure", msg)
                    return {"status": "failed", "reason": msg}

                edit_btn.click()
                human_delay(2.5, 4.0)

                text_box = self._first_visible(
                    page,
                    [
                        "textarea",
                        "div[contenteditable='true']",
                    ],
                    timeout_ms=5000,
                )
                if text_box is None:
                    return {"status": "failed", "reason": "Could not locate editable About/Headline field"}

                tag_name = text_box.evaluate("el => el.tagName.toLowerCase()")
                cur_val = (text_box.input_value() if tag_name in ("textarea", "input") else text_box.inner_text() or "").strip()
                if not cur_val:
                    cur_val = self.profile.get("candidate", {}).get("resume_summary", "")
                new_val = cur_val[:-1].rstrip() if cur_val.endswith(".") else f"{cur_val}."
                if tag_name in ("textarea", "input"):
                    text_box.fill(new_val)
                else:
                    text_box.click()
                    page.keyboard.press("Control+A")
                    page.keyboard.type(new_val, delay=15)
                human_delay(1.5, 3.0)

                save_btn = self._first_visible(
                    page,
                    ["button:has-text('Save')", "button[type='submit']:has-text('Save')"],
                    timeout_ms=4000,
                )
                if save_btn is None:
                    return {"status": "failed", "reason": "Could not locate Save button in profile modal"}

                save_btn.click()
                human_delay(2.5, 4.5)
                today_str = current_ist_date()
                self.db.set_state("last_profile_refresh_date", today_str)
                return {"status": "refreshed", "date": today_str, "length": len(new_val)}
            finally:
                try:
                    context.close()
                except Exception:
                    pass

    def _collect_jobs_from_url(self, page: Page, url: str) -> list[dict[str, str]]:
        logger.info("Scanning LinkedIn jobs URL: %s", url)
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        human_delay(self.min_click_delay, self.max_click_delay)
        self._check_security_gate(page)

        cards = None
        for sel in JOB_CARD_SELECTORS:
            try:
                page.wait_for_selector(sel, timeout=3000)
                loc = page.locator(sel)
                if loc.count() > 0:
                    cards = loc
                    break
            except PlaywrightTimeoutError:
                continue

        if cards is not None:
            self.db.reset_selector_failures()
            items: list[dict[str, str]] = []
            for idx in range(min(cards.count(), 15)):
                card = cards.nth(idx)
                link_loc = self._first_visible(card, ["a.job-card-list__title", "a[href*='/jobs/view/']", "a"], timeout_ms=1500)
                if link_loc is None:
                    continue
                href = link_loc.get_attribute("href") or ""
                if href.startswith("/"):
                    href = f"https://www.linkedin.com{href}"
                title = first_line(link_loc.inner_text(timeout=1500), "Untitled Role")
                raw_id = card.get_attribute("data-occludable-job-id") or card.get_attribute("data-job-id")
                job_id = extract_job_id(href, raw_id)
                comp_loc = self._first_visible(card, [".job-card-container__primary-description", ".artdeco-entity-lockup__subtitle"], timeout_ms=1000)
                loc_loc = self._first_visible(card, [".job-card-container__metadata-item", ".artdeco-entity-lockup__caption"], timeout_ms=1000)
                items.append({
                    "job_id": job_id,
                    "title": title,
                    "company": (comp_loc.inner_text(timeout=1000) or "").strip() if comp_loc else "Unknown Company",
                    "location": (loc_loc.inner_text(timeout=1000) or "").strip() if loc_loc else "",
                    "url": href.split("?")[0] if "/jobs/view/" in href else f"https://www.linkedin.com/jobs/view/{job_id}/",
                })
            return items

        # LinkedIn 2026 SDUI job cards (main div[role='button'] left-pane cards)
        sdui_cards: list[dict[str, str]] = []
        role_btns = page.locator("main div[role='button']")
        seen_ids: set[str] = set()
        for idx in range(role_btns.count()):
            if len(sdui_cards) >= 12:
                break
            btn = role_btns.nth(idx)
            try:
                raw_text = (btn.inner_text(timeout=1000) or "").strip()
            except Exception:
                continue
            lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
            if len(lines) < 3:
                continue
            if any(skip in lines[0].lower() for skip in ("experience level", "date posted", "easy apply", "sort by")):
                continue
            try:
                btn.click(timeout=3000)
                time.sleep(0.8)
            except Exception:
                continue
            job_id_match = re.search(r"currentJobId=(\d+)", page.url or "")
            if not job_id_match:
                link_view = page.locator("a[href*='/jobs/view/']").first
                if link_view.count() > 0:
                    job_id_match = re.search(r"/jobs/view/(\d+)", link_view.get_attribute("href") or "")
            if not job_id_match:
                continue
            job_id = job_id_match.group(1)
            if job_id in seen_ids:
                continue
            seen_ids.add(job_id)
            clean_lines = [
                ln.replace("Selected, ", "").replace(" (Verified job)", "").strip()
                for ln in lines
            ]
            title = clean_lines[1] if len(clean_lines) >= 2 and clean_lines[0] == clean_lines[1] else clean_lines[0]
            company = clean_lines[2] if len(clean_lines) >= 3 and clean_lines[0] == clean_lines[1] else (clean_lines[1] if len(clean_lines) >= 2 else "Unknown Company")
            location = clean_lines[3] if len(clean_lines) >= 4 and clean_lines[0] == clean_lines[1] else (clean_lines[2] if len(clean_lines) >= 3 else "")
            sdui_cards.append({
                "job_id": job_id,
                "title": title,
                "company": company,
                "location": location,
                "url": f"https://www.linkedin.com/jobs/view/{job_id}/",
            })

        if sdui_cards:
            self.db.reset_selector_failures()
            return sdui_cards

        body_low = (page.locator("body").inner_text(timeout=3000) or "").lower()
        if any(phrase in body_low for phrase in ("no matching jobs found", "0 results", "don't have enough information", "don’t have enough information")):
            return []
        self._record_selector_failure(f"No job cards matched on {url}")
        return []

    @staticmethod
    def _get_tailored_resume_path(title: str, company: str, jd_text: str) -> Path | None:
        """Generate or reuse a cached JD-tailored PDF resume via career-ops-assistant (fallback None on error)."""
        career_dir = Path(__file__).resolve().parents[2] / "career-ops-assistant"
        py_bin = career_dir / ".venv/bin/python"
        cli = career_dir / "resume_cli.py"
        if not py_bin.exists() or not cli.exists():
            return None
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8", delete=False) as tf:
                tf.write(jd_text or title)
                tmp_path = Path(tf.name)
            proc = subprocess.run(
                [str(py_bin), str(cli), "--title", title or "Software Engineer", "--company", company or "", "--jd-file", str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=45,
                check=False,
            )
            if proc.returncode == 0:
                out = Path((proc.stdout or "").strip().splitlines()[-1])
                if out.exists():
                    return out
        except Exception as exc:
            logger.debug("Tailored resume fallback to default Resume.pdf: %s", exc)
        finally:
            if tmp_path and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        return None

    @staticmethod
    def _select_option_fuzzy(sel_inp: Any, opts: list[str], desired: str) -> str | None:
        """Select the best matching <option> label using exact, normalized, or partial matching."""
        target = (desired or "").strip()
        if not opts:
            return None
        for opt in opts:
            if opt == target:
                sel_inp.select_option(label=opt)
                return opt
        low_target = target.lower()
        for opt in opts:
            if opt.strip().lower() == low_target:
                sel_inp.select_option(label=opt)
                return opt
        for opt in opts:
            opt_low = opt.strip().lower()
            if low_target and (low_target in opt_low or opt_low in low_target):
                sel_inp.select_option(label=opt)
                return opt
        for opt in opts:
            if opt.strip().lower() in ("yes", "yes, i do", "yes, i have"):
                sel_inp.select_option(label=opt)
                return opt
        sel_inp.select_option(label=opts[0])
        return opts[0]

    def _resolve_easy_apply_modal(self, page: Page, anchor_btn: Any) -> Any:
        """Locate the full Easy Apply dialog container instead of a narrow footer wrapper."""
        root = self._first_visible(
            page,
            [
                "div[data-test-modal-id='easy-apply-modal']",
                "div.jobs-easy-apply-modal",
                "div.artdeco-modal[role='dialog']",
                "div[role='dialog']",
            ],
            timeout_ms=2000,
        )
        if root is not None:
            return root
        return anchor_btn.locator("xpath=ancestor::div[6]")

    def _handle_easy_apply_modal(self, page: Page, job: dict[str, str], tailored_resume_path: Path | None = None) -> str:
        """Step through Easy Apply modal answering questions from profile.json and candidate defaults."""
        assert self.brain is not None
        action_btn_sel = (
            "button:has-text('Submit application'), button[aria-label*='Submit application'], "
            "button:has-text('Review'), button[aria-label*='Review your application'], "
            "button:has-text('Next'), button[aria-label*='Continue to next step']"
        )
        anchor_btn = self._first_visible(page, [action_btn_sel], timeout_ms=5000)
        if anchor_btn is None:
            return "failed"

        uploaded_tailored = False
        for step_idx in range(12):
            anchor_btn = self._first_visible(page, [action_btn_sel], timeout_ms=3500)
            if anchor_btn is None:
                break
            modal = self._resolve_easy_apply_modal(page, anchor_btn)
            if not uploaded_tailored and tailored_resume_path and tailored_resume_path.exists():
                try:
                    file_inp = modal.locator("input[type='file']").first
                    if file_inp.count() > 0:
                        file_inp.set_input_files(str(tailored_resume_path))
                        uploaded_tailored = True
                        logger.info("Uploaded tailored resume PDF %s for %s", tailored_resume_path.name, job["title"])
                        human_delay(1.0, 2.0)
                except Exception as exc:
                    logger.debug("Easy Apply file upload skipped: %s", exc)

            # 1. Empty text / number / textarea inputs
            text_inputs = modal.locator("input:not([type]), input[type='text'], input[type='number'], textarea")
            for idx in range(text_inputs.count()):
                inp = text_inputs.nth(idx)
                try:
                    if not inp.is_visible() or inp.is_disabled():
                        continue
                    cur = (inp.input_value(timeout=800) or "").strip()
                    if cur:
                        continue
                    block_text = ""
                    for anc in ("xpath=ancestor::div[3]", "xpath=ancestor::div[2]", "xpath=ancestor::div[1]"):
                        try:
                            candidate = (inp.locator(anc).inner_text(timeout=1000) or "").strip()
                        except Exception:
                            candidate = ""
                        q_lines = [
                            ln.strip() for ln in candidate.splitlines()
                            if ln.strip()
                            and not re.search(r"\bof \d+ characters\b", ln.lower())
                            and "invalid input" not in ln.lower()
                            and not ln.lower().startswith("enter a valid")
                            and not ln.lower().startswith("please enter")
                            and not re.match(r"^\d+/\d+$", ln.strip())
                        ]
                        if q_lines:
                            block_text = "\n".join(q_lines)
                            break
                    q_text = " ".join(block_text.splitlines())[:300]
                    if not q_text or any(skip in q_text.lower() for skip in ("email address", "mobile phone", "phone number", "first name", "last name")):
                        continue
                    ans = self.brain.answer_screening_question(q_text, self.profile, job_title=job["title"], company=job["company"])
                    if ans.confidence == "low" and not (ans.answer_text or "").strip():
                        self.db.log_screening_qa(job["job_id"], job["title"], job["company"], q_text, "", "low", ans.missing_fact_note, False)
                        self._dismiss_modal(page)
                        return "skipped_low_confidence"
                    inp.fill(ans.answer_text)
                    self.db.log_screening_qa(job["job_id"], job["title"], job["company"], q_text, ans.answer_text, "high", "", True)
                except Exception:
                    continue

            # 2. Unselected dropdown <select> inputs
            selects = modal.locator("select")
            for idx in range(selects.count()):
                sel_inp = selects.nth(idx)
                try:
                    if not sel_inp.is_visible() or sel_inp.is_disabled():
                        continue
                    cur_val = (sel_inp.input_value(timeout=800) or "").strip().lower()
                    if cur_val and "select an option" not in cur_val:
                        continue
                    raw_block = ""
                    for anc in ("xpath=ancestor::div[3]", "xpath=ancestor::div[2]"):
                        try:
                            raw_block = (sel_inp.locator(anc).inner_text(timeout=1000) or "").strip()
                            if raw_block:
                                break
                        except Exception:
                            continue
                    sel_lines = [
                        ln.strip() for ln in raw_block.splitlines()
                        if ln.strip()
                        and "invalid input" not in ln.lower()
                        and not ln.lower().startswith("enter a valid")
                        and not ln.lower().startswith("please make a selection")
                        and not re.match(r"^\d+/\d+$", ln.strip())
                    ]
                    block_text = "\n".join(sel_lines).strip()
                    opts = [
                        (sel_inp.locator("option").nth(i).inner_text(timeout=600) or "").strip()
                        for i in range(sel_inp.locator("option").count())
                    ]
                    opts = [o for o in opts if o and "select an option" not in o.lower()]
                    q_text = (block_text.splitlines()[0] if block_text else "").strip()
                    if not q_text or not opts or any(skip in q_text.lower() for skip in ("phone country", "email")):
                        continue
                    ans = self.brain.answer_screening_question(q_text, self.profile, options=opts, job_title=job["title"], company=job["company"])
                    if ans.confidence == "low" and not (ans.answer_text or "").strip():
                        self.db.log_screening_qa(job["job_id"], job["title"], job["company"], q_text, "", "low", ans.missing_fact_note, False)
                        self._dismiss_modal(page)
                        return "skipped_low_confidence"
                    chosen = self._select_option_fuzzy(sel_inp, opts, ans.answer_text)
                    self.db.log_screening_qa(job["job_id"], job["title"], job["company"], q_text, chosen or ans.answer_text, "high", "", True)
                except Exception:
                    continue

            # 3. Unchecked radio fieldsets
            fieldsets = modal.locator("fieldset")
            for idx in range(fieldsets.count()):
                fs = fieldsets.nth(idx)
                try:
                    radios = fs.locator("input[type='radio']")
                    if radios.count() < 2:
                        continue
                    any_checked = any(radios.nth(r).is_checked() for r in range(radios.count()))
                    if any_checked:
                        continue
                    q_loc = fs.locator("legend, span").first
                    q_text = (q_loc.inner_text(timeout=800) or "").strip() if q_loc.count() else ""
                    lbls = fs.locator("label")
                    opts = [(lbls.nth(i).inner_text(timeout=600) or "").strip() for i in range(lbls.count())]
                    if not q_text or not opts:
                        continue
                    ans = self.brain.answer_screening_question(q_text, self.profile, options=opts, job_title=job["title"], company=job["company"])
                    if ans.confidence == "low" and not (ans.answer_text or "").strip():
                        self.db.log_screening_qa(job["job_id"], job["title"], job["company"], q_text, "", "low", ans.missing_fact_note, False)
                        self._dismiss_modal(page)
                        return "skipped_low_confidence"
                    matched = False
                    ans_low = ans.answer_text.strip().lower()
                    for i in range(lbls.count()):
                        lbl_txt = (lbls.nth(i).inner_text(timeout=600) or "").strip().lower()
                        if lbl_txt == ans_low or (ans_low and ans_low in lbl_txt):
                            try:
                                lbls.nth(i).click(force=True)
                            except Exception:
                                radios.nth(i).check(force=True)
                            matched = True
                            break
                    if not matched and radios.count() > 0:
                        try:
                            lbls.first.click(force=True)
                        except Exception:
                            radios.first.check(force=True)
                    self.db.log_screening_qa(job["job_id"], job["title"], job["company"], q_text, ans.answer_text, "high", "", True)
                except Exception:
                    continue

            # 4. Unchecked required/consent/acknowledgment checkboxes inside modal
            checkboxes = modal.locator("input[type='checkbox']")
            for idx in range(checkboxes.count()):
                cb = checkboxes.nth(idx)
                try:
                    if not cb.is_visible() or cb.is_checked():
                        continue
                    cb_id = cb.get_attribute("id") or ""
                    lbl_txt = ""
                    if cb_id:
                        lbl = modal.locator(f"label[for='{cb_id}']").first
                        if lbl.count() > 0:
                            lbl_txt = (lbl.inner_text(timeout=600) or "").strip()
                    if not lbl_txt:
                        try:
                            lbl_txt = (cb.locator("xpath=ancestor::div[1]").inner_text(timeout=600) or "").strip()
                        except Exception:
                            lbl_txt = ""
                    if "follow" in lbl_txt.lower():
                        continue
                    cb.check(force=True)
                except Exception:
                    continue

            human_delay(1.5, 3.0)
            submit_btn = self._first_visible(page, ["button[aria-label*='Submit application']", "button:has-text('Submit application')"], timeout_ms=1500)
            if submit_btn is not None:
                submit_btn.click()
                human_delay(2.5, 4.0)
                self._dismiss_modal(page)
                return "applied"

            next_btn = self._first_visible(
                page,
                [
                    "button[aria-label*='Continue to next step']",
                    "button[aria-label*='Review your application']",
                    "button:has-text('Next')",
                    "button:has-text('Review')",
                ],
                timeout_ms=1500,
            )
            if next_btn is not None:
                next_btn.click()
                human_delay(1.5, 3.0)
                continue
            logger.warning("Easy Apply stalled at step %d for %s (%s): no Next/Review/Submit button", step_idx, job["title"], job["job_id"])
            break

        logger.warning("Easy Apply failed cleanly for %s (%s); dismissing modal.", job["title"], job["job_id"])
        self._dismiss_modal(page)
        return "failed"

    @staticmethod
    def _dismiss_modal(page: Page) -> None:
        try:
            for sel in ("button[aria-label='Dismiss']", "button:has-text('Dismiss')", "button:has-text('Done')", "button[aria-label='Close']"):
                close_btn = page.locator(sel).first
                if close_btn.count() > 0 and close_btn.is_visible():
                    close_btn.click()
                    time.sleep(1)
                    break
            discard_btn = page.locator("button:has-text('Discard')").first
            if discard_btn.count() > 0 and discard_btn.is_visible():
                discard_btn.click()
        except Exception:
            pass

    def _run_jobs(self, page: Page, mode: str, max_items: int | None) -> list[dict[str, Any]]:
        assert self.brain is not None
        search_cfg = self.profile.get("search", {})
        keywords: list[str] = search_cfg.get("job_keywords", [])
        locations: list[str] = search_cfg.get("locations", [""]) or [""]
        easy_only = bool(search_cfg.get("easy_apply_only", True))
        # Rotate across ALL configured locations (Noida, Gurugram, Delhi NCR, Remote) so runs don't stall on a single city
        hour_offset = datetime.now(ZoneInfo("Asia/Kolkata")).hour % len(locations)
        rotated_locs = locations[hour_offset:] + locations[:hour_offset]
        urls: list[str] = []
        seen_urls: set[str] = set()
        for loc in rotated_locs[:3]:
            for k in keywords:
                u = build_job_search_url(k, loc, easy_only)
                if u not in seen_urls:
                    seen_urls.add(u)
                    urls.append(u)
                if len(urls) >= 8:
                    break
            if len(urls) >= 8:
                break
        if search_cfg.get("include_recommended_jobs", True):
            urls.append(LINKEDIN_RECOMMENDED_JOBS_URL)

        limit = max_items if max_items is not None else (self.dry_run_max_items if mode == "dry-run" else None)
        evaluated = 0
        results: list[dict[str, Any]] = []

        for url in urls:
            if limit is not None and evaluated >= limit:
                break
            can_apply, _ = self.db.can_apply_today(self.daily_apply_cap)
            if mode == "live" and not can_apply:
                break

            cards = self._collect_jobs_from_url(page, url)
            for job in cards:
                if limit is not None and evaluated >= limit:
                    break
                ignore = () if mode == "dry-run" else ("dry_run",)
                if self.db.is_job_seen(job["job_id"], ignore_statuses=ignore):
                    continue
                can_apply, _ = self.db.can_apply_today(self.daily_apply_cap)
                if mode == "live" and not can_apply:
                    break

                try:
                    page.goto(job["url"], wait_until="domcontentloaded", timeout=45000)
                except Exception as exc:
                    logger.warning("Failed loading job URL %s: %s", job["url"], exc)
                    continue
                human_delay(self.min_click_delay, self.max_click_delay)
                self._check_security_gate(page)

                jd_loc = self._first_visible(page, JD_CONTAINER_SELECTORS, timeout_ms=6000)
                if jd_loc is None:
                    self._record_selector_failure(f"JD container missing at {job['url']}")
                    continue
                self.db.reset_selector_failures()
                jd_text = (jd_loc.inner_text(timeout=3000) or "").strip()

                if self._first_visible(page, ["span:text-is('Applied')", ".jobs-s-apply span:text-is('Applied')"], timeout_ms=1000) is not None:
                    self.db.record_job(job["job_id"], job["title"], job["company"], job["url"], "already_applied", job["location"], "easy_apply")
                    continue

                easy_btn = self._first_visible(
                    page,
                    [
                        "button.jobs-apply-button",
                        "button[aria-label*='Easy Apply']",
                        "button:has-text('Easy Apply')",
                        "a[role='button']:has-text('Easy Apply')",
                        "a:has-text('Easy Apply')",
                    ],
                    timeout_ms=2500,
                )
                if easy_btn is None:
                    self.db.record_job(job["job_id"], job["title"], job["company"], job["url"], "skipped_external", job["location"], "external", jd_text=jd_text)
                    continue

                btn_text = (easy_btn.inner_text(timeout=1000) or "").lower()
                if "easy apply" not in btn_text and "apply" not in btn_text:
                    self.db.record_job(job["job_id"], job["title"], job["company"], job["url"], "skipped_external", job["location"], "external", jd_text=jd_text)
                    continue

                try:
                    ev = self.brain.evaluate_jd(job["title"], job["company"], job["location"], jd_text, self.profile)
                except Exception as exc:
                    logger.error("Gemini JD evaluation failed for %s (%s): %s", job["title"], job["job_id"], exc)
                    self.db.log_error("gemini_brain", "evaluate_jd_error", str(exc), context=job["url"])
                    continue
                evaluated += 1

                if mode == "dry-run":
                    sim_q = "How many years of work experience do you have with Python?"
                    sim_ans = self.brain.answer_screening_question(sim_q, self.profile, job_title=job["title"], company=job["company"])
                    self.db.log_screening_qa(job["job_id"], job["title"], job["company"], f"[DRY-RUN] {sim_q}", sim_ans.answer_text, sim_ans.confidence, sim_ans.missing_fact_note, False)
                    self.db.record_job(job["job_id"], job["title"], job["company"], job["url"], "dry_run", job["location"], "easy_apply", ev.match_score, ev.reason, jd_text)
                    results.append({**job, "match_score": ev.match_score, "should_apply": ev.should_apply, "reason": ev.reason, "simulated_qa": sim_ans.model_dump()})
                    human_delay(self.min_click_delay, self.max_click_delay)
                    continue

                if not ev.should_apply or ev.match_score < self.min_match_score:
                    self.db.record_job(job["job_id"], job["title"], job["company"], job["url"], "skipped_score", job["location"], "easy_apply", ev.match_score, ev.reason, jd_text)
                    continue

                tailored_pdf = self._get_tailored_resume_path(job["title"], job["company"], jd_text)
                human_delay(self.min_action_delay, self.max_action_delay)
                easy_btn.click()
                human_delay(2.0, 4.0)
                outcome = self._handle_easy_apply_modal(page, job, tailored_resume_path=tailored_pdf)
                self.db.record_job(job["job_id"], job["title"], job["company"], job["url"], outcome, job["location"], "easy_apply", ev.match_score, ev.reason, jd_text)
                results.append({**job, "match_score": ev.match_score, "status": outcome, "reason": ev.reason})

        return results

    def _run_recruiters(self, page: Page, mode: str, max_items: int | None) -> list[dict[str, Any]]:
        assert self.brain is not None
        keywords: list[str] = self.profile.get("search", {}).get("recruiter_keywords", [])
        limit = max_items if max_items is not None else (self.dry_run_max_items if mode == "dry-run" else None)
        processed = 0
        results: list[dict[str, Any]] = []
        account_tier = self.profile.get("candidate", {}).get("account_tier", "free").lower()

        for kw in keywords:
            if limit is not None and processed >= limit:
                break
            can_conn, _, _ = self.db.can_connect_today(self.daily_connect_cap, self.weekly_connect_cap)
            if mode == "live" and not can_conn:
                break

            url = build_people_search_url(kw)
            logger.info("Searching LinkedIn recruiters: %s", url)
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            human_delay(self.min_click_delay, self.max_click_delay)
            self._check_security_gate(page)

            cards = None
            for sel in PEOPLE_CARD_SELECTORS:
                try:
                    page.wait_for_selector(sel, timeout=6000)
                    loc = page.locator(sel)
                    if loc.count() > 0:
                        cards = loc
                        break
                except PlaywrightTimeoutError:
                    continue

            if cards is None:
                continue

            for idx in range(min(cards.count(), 10)):
                if limit is not None and processed >= limit:
                    break
                card = cards.nth(idx)
                link = self._first_visible(card, ["a[href*='/in/']"], timeout_ms=1500)
                if link is None:
                    continue
                prof_url = (link.get_attribute("href") or "").split("?")[0]
                if prof_url.startswith("/"):
                    prof_url = f"https://www.linkedin.com{prof_url}"
                pkey = extract_profile_key(prof_url)
                name = first_line(link.inner_text(timeout=1000))
                if not name or "linkedin member" in name.lower():
                    continue
                sub = self._first_visible(card, [".entity-result__primary-subtitle", ".artdeco-entity-lockup__subtitle"], timeout_ms=800)
                if sub is not None:
                    headline = (sub.inner_text(timeout=1000) or "").strip()
                else:
                    card_lines = [ln.strip() for ln in (card.inner_text(timeout=1000) or "").splitlines() if ln.strip()]
                    headline = ""
                    for ln in card_lines[1:6]:
                        if not ln.startswith("•") and ln not in ("Connect", "Message", "Follow", "Pending"):
                            headline = ln
                            break

                ignore = () if mode == "dry-run" else ("dry_run",)
                if self.db.is_connection_seen(pkey, ignore_statuses=ignore):
                    continue

                can_note, _ = self.db.can_send_note_this_month(self.monthly_note_cap)
                use_note = bool(can_note and (account_tier != "free" or is_priority_recruiter(headline)))
                draft = None
                if use_note:
                    try:
                        draft = self.brain.draft_outreach(name, headline or kw, self.profile)
                    except Exception as exc:
                        logger.warning("Gemini outreach draft failed for %s; falling back to blank connect: %s", name, exc)
                        use_note = False
                note_text = draft.connection_note if draft else ""
                processed += 1

                if mode == "dry-run":
                    self.db.record_connection(pkey, name, headline, prof_url, "dry_run", used_note=use_note, note_text=note_text)
                    results.append({"name": name, "headline": headline, "profile_url": prof_url, "mode": "note" if use_note else "blank", "note_preview": note_text})
                    continue

                connect_btn = self._first_visible(
                    card,
                    [
                        "button:text-is('Connect')",
                        "a:text-is('Connect')",
                        "[role='button']:text-is('Connect')",
                        "button[aria-label*='Invite'][aria-label*='connect']",
                        "a[aria-label*='Invite'][aria-label*='connect']",
                    ],
                    timeout_ms=1500,
                )
                if connect_btn is None:
                    # Already connected -> optional DM if Message button exists
                    msg_btn = self._first_visible(
                        card,
                        [
                            "button:text-is('Message')",
                            "a:text-is('Message')",
                            "[role='button']:text-is('Message')",
                            "button[aria-label^='Message ']",
                        ],
                        timeout_ms=1000,
                    )
                    can_dm, _ = self.db.can_dm_today(self.daily_dm_cap)
                    if msg_btn is not None and can_dm and not self.db.has_messaged_profile(pkey):
                        dm_draft = draft or self.brain.draft_outreach(name, headline or kw, self.profile)
                        if self._send_dm_from_button(page, msg_btn, dm_draft.dm_text):
                            self.db.record_message(pkey, name, prof_url, "recruiter_search", dm_draft.dm_text, "sent")
                    continue

                can_conn, _, _ = self.db.can_connect_today(self.daily_connect_cap, self.weekly_connect_cap)
                if not can_conn:
                    break

                try:
                    human_delay(self.min_action_delay, self.max_action_delay)
                    if not self._safe_click(connect_btn):
                        continue
                    human_delay(1.5, 3.0)

                    body_low = (page.locator("body").inner_text(timeout=1500) or "").lower()
                    if "weekly invitation limit" in body_low:
                        self.notifier.send_urgent_alert("LinkedIn Weekly Invite Limit Reached", "Paused connections for this run.")
                        break

                    sent_with_note = False
                    if use_note and note_text:
                        add_note_btn = self._first_visible(page, ["button:has-text('Add a note')", "button[aria-label*='Add a note']"], timeout_ms=2000)
                        if add_note_btn is not None:
                            try:
                                if self._safe_click(add_note_btn):
                                    human_delay(1.0, 2.0)
                                    note_box = self._first_visible(page, ["textarea[name='message']", "div[role='dialog'] textarea", "textarea"], timeout_ms=2000)
                                    if note_box is not None:
                                        note_box.fill(note_text)
                                        send_btn = self._first_visible(page, ["button:has-text('Send'):not(:has-text('without'))", "button[aria-label='Send invitation']"], timeout_ms=2000)
                                        if send_btn is not None and self._safe_click(send_btn):
                                            sent_with_note = True
                            except Exception as exc:
                                logger.warning("Failed sending connection note; falling back/dismissing: %s", exc)

                    if not sent_with_note:
                        blank_btn = self._first_visible(
                            page,
                            ["button:has-text('Send without a note')", "button[aria-label='Send without a note']", "button:text-is('Send')"],
                            timeout_ms=2500,
                        )
                        if blank_btn is not None:
                            if not self._safe_click(blank_btn):
                                self._dismiss_modal(page)
                                continue
                        else:
                            self._dismiss_modal(page)
                            continue

                    self.db.record_connection(pkey, name, headline, prof_url, "connected", used_note=sent_with_note, note_text=note_text if sent_with_note else "")
                    results.append({"name": name, "headline": headline, "used_note": sent_with_note, "status": "connected"})
                except (SecurityGateTriggered, CircuitBreakerTripped):
                    raise
                except Exception as exc:
                    logger.warning("Recruiter card iteration failed for %s: %s", name, exc)
                    self._dismiss_modal(page)
                    continue

        return results

    def _send_dm_from_button(self, page: Page, msg_btn: Any, dm_text: str) -> bool:
        try:
            href = (msg_btn.get_attribute("href") or "").lower()
            if "upsellslot=" in href or "premium" in href:
                logger.info("Skipping locked/InMail Message button (Free tier upsell link).")
                return False
            if not self._safe_click(msg_btn):
                return False
            human_delay(1.5, 3.0)

            msg_root = self._first_visible(
                page,
                [".msg-overlay-conversation-bubble", ".msg-convo-wrapper", "form.msg-form"],
                timeout_ms=3000,
            )
            if msg_root is None:
                return False

            root_txt = (msg_root.inner_text(timeout=1500) or "").lower()
            if any(w in root_txt for w in ("try premium", "reactivate premium", "unlock with", "upgrade to", "inmail credit")):
                logger.info("Messaging overlay gated by Premium/InMail; skipping DM.")
                self._dismiss_modal(page)
                return False

            box = self._first_visible(msg_root, ["div.msg-form__contenteditable[contenteditable='true']"], timeout_ms=2500)
            if box is None:
                return False
            self._safe_click(box)
            page.keyboard.type(dm_text, delay=20)
            human_delay(1.0, 2.0)

            send_btn = self._first_visible(
                msg_root,
                [
                    "button.msg-form__send-button:not([disabled])",
                    "form.msg-form button[type='submit']:not([disabled])",
                ],
                timeout_ms=2500,
            )
            if send_btn is None or send_btn.is_disabled():
                logger.info("LinkedIn Send button missing or disabled; DM not sent.")
                return False
            send_btn.click(timeout=3000)
            human_delay(2.0, 3.5)

            # Verify message actually sent (compose box cleared)
            remaining = (box.inner_text(timeout=1000) or "").strip()
            if len(remaining) >= 10:
                logger.warning("DM compose box did not clear after Send click; marking DM unsent.")
                return False
            return True
        except Exception as exc:
            logger.debug("DM send aborted: %s", exc)
            return False

    def _run_feed_and_outreach(self, page: Page, mode: str, max_items: int | None) -> list[dict[str, Any]]:
        assert self.brain is not None
        feed_keywords: list[str] = self.profile.get("search", {}).get("feed_keywords", [])
        urls = [build_content_search_url(k) for k in feed_keywords] + [LINKEDIN_FEED_URL]
        limit = max_items if max_items is not None else (self.dry_run_max_items if mode == "dry-run" else None)
        processed = 0
        results: list[dict[str, Any]] = []

        for url in urls:
            if limit is not None and processed >= limit:
                break
            logger.info("Scanning LinkedIn feed/posts URL: %s", url)
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            human_delay(self.min_click_delay, self.max_click_delay)
            self._check_security_gate(page)

            posts = None
            for sel in FEED_POST_SELECTORS:
                try:
                    page.wait_for_selector(sel, timeout=6000)
                    loc = page.locator(sel)
                    if loc.count() > 0:
                        posts = loc
                        break
                except PlaywrightTimeoutError:
                    continue
            if posts is None:
                continue

            for idx in range(min(posts.count(), 10)):
                if limit is not None and processed >= limit:
                    break
                post = posts.nth(idx)
                more_btn = self._first_visible(post, ["button:has-text('more')", "[role='button']:has-text('more')"], timeout_ms=600)
                if more_btn is not None:
                    try:
                        more_btn.click(timeout=1000)
                    except Exception:
                        pass

                author_name = ""
                for a_sel in ("a[href*='/in/'] span[aria-hidden='true']", ".update-components-actor__name span", "a[href*='/in/']"):
                    locs = post.locator(a_sel)
                    for ai in range(min(locs.count(), 4)):
                        cand = first_line(locs.nth(ai).inner_text(timeout=800))
                        if cand and cand.lower() not in ("feed post", "follow"):
                            author_name = cand
                            break
                    if author_name:
                        break
                if not author_name:
                    author_name = "LinkedIn Author"
                author_link_loc = self._first_visible(post, ["a[href*='/in/']"], timeout_ms=1000)
                text_loc = self._first_visible(post, [".feed-shared-update-v2__description", ".update-components-text", "span.break-words"], timeout_ms=1000)
                post_text = (text_loc.inner_text(timeout=1500) if text_loc is not None else post.inner_text(timeout=1500) or "").strip()
                if len(post_text) < 40:
                    continue
                author_url = (author_link_loc.get_attribute("href") or "").split("?")[0] if author_link_loc else ""
                if author_url.startswith("/"):
                    author_url = f"https://www.linkedin.com{author_url}"

                urn = post.get_attribute("data-urn")
                if not urn:
                    urn = "sha1_" + hashlib.sha1(f"{author_url}|{post_text[:200]}".encode("utf-8")).hexdigest()[:16]
                ignore = () if mode == "dry-run" else ("dry_run",)
                if self.db.is_post_seen(urn, ignore_statuses=ignore):
                    continue

                regex_emails = extract_emails_from_text(post_text)
                try:
                    ev = self.brain.evaluate_feed_post(author_name, post_text, regex_emails, self.profile)
                except Exception as exc:
                    logger.warning("Gemini feed evaluation failed for post by %s: %s", author_name, exc)
                    self.db.log_error("gemini_brain", "evaluate_feed_error", str(exc), context=urn)
                    continue
                processed += 1

                all_emails = sorted(set(regex_emails + [e.lower() for e in ev.extracted_emails if "@" in e]))
                if not ev.is_relevant_hiring_post or ev.match_score < self.min_match_score:
                    self.db.record_feed_post(urn, author_name, author_url, post_text, ev.match_score, False, all_emails, False, False, "skipped_score", ev.reason)
                    continue

                try:
                    draft = self.brain.draft_outreach(author_name, post_text, self.profile)
                except Exception as exc:
                    logger.warning("Gemini feed outreach draft failed for %s: %s", author_name, exc)
                    self.db.log_error("gemini_brain", "draft_outreach_error", str(exc), context=urn)
                    continue
                if mode == "dry-run":
                    for em in all_emails[:2]:
                        ok_em, msg_em = self.email_sender.send_email(em, draft.email_subject, draft.email_body, attach_resume=True, dry_run=True)
                        self.db.record_email(em, draft.email_subject, draft.email_body, "dry_run", urn, author_name, msg_em if not ok_em else "")
                    self.db.record_feed_post(urn, author_name, author_url, post_text, ev.match_score, True, all_emails, False, False, "dry_run", ev.reason)
                    results.append({"author": author_name, "score": ev.match_score, "emails": all_emails, "would_like": ev.should_like, "draft_subject": draft.email_subject, "reason": ev.reason})
                    continue

                liked = False
                can_like, _ = self.db.can_like_today(self.daily_like_cap)
                if ev.should_like and can_like:
                    like_btn = self._first_visible(
                        post,
                        [
                            "button[aria-label*='Reaction button state: no reaction']",
                            "button[aria-label*='Like'][aria-pressed='false']",
                            "button.react-button__trigger[aria-pressed='false']",
                        ],
                        timeout_ms=1500,
                    )
                    if like_btn is not None:
                        if self._safe_click(like_btn):
                            liked = True
                            human_delay(self.min_click_delay, self.max_click_delay)

                tailored_pdf = None
                if any(em for em in all_emails[:2]):
                    tailored_pdf = self._get_tailored_resume_path(draft.email_subject or "Python AI Engineer", author_name, post_text)
                for em in all_emails[:2]:
                    can_em, _ = self.db.can_email_today(self.daily_email_cap)
                    if not can_em or self.db.has_emailed_recipient(em):
                        continue
                    ok_em, err_em = self.email_sender.send_email(
                        em,
                        draft.email_subject,
                        draft.email_body,
                        attach_resume=True,
                        dry_run=False,
                        resume_pdf_path=tailored_pdf,
                    )
                    self.db.record_email(em, draft.email_subject, draft.email_body, "sent" if ok_em else "failed", urn, author_name, "" if ok_em else err_em)

                dm_sent = False
                can_dm, _ = self.db.can_dm_today(self.daily_dm_cap)
                if ev.should_dm_author and can_dm and author_url:
                    pkey = extract_profile_key(author_url)
                    if not self.db.has_messaged_profile(pkey):
                        dm_tab = page.context.new_page()
                        try:
                            dm_tab.goto(author_url, wait_until="domcontentloaded", timeout=30000)
                            human_delay(self.min_click_delay, self.max_click_delay)
                            msg_btn = self._first_visible(
                                dm_tab,
                                [
                                    "main button:has-text('Message')",
                                    "button.artdeco-button:has-text('Message')",
                                    "main a:has-text('Message')",
                                ],
                                timeout_ms=2500,
                            )
                            if msg_btn is not None and self._send_dm_from_button(dm_tab, msg_btn, draft.dm_text):
                                self.db.record_message(pkey, author_name, author_url, "feed_post", draft.dm_text, "sent")
                                dm_sent = True
                        except (SecurityGateTriggered, CircuitBreakerTripped):
                            raise
                        except Exception as exc:
                            logger.warning("Feed DM failed for %s: %s", author_name, exc)
                        finally:
                            dm_tab.close()

                self.db.record_feed_post(urn, author_name, author_url, post_text, ev.match_score, True, all_emails, liked, dm_sent, "processed", ev.reason)
                results.append({"author": author_name, "score": ev.match_score, "emails": all_emails, "liked": liked, "dm_sent": dm_sent})

        return results

    def run(self, mode: str, max_items: int | None = None) -> dict[str, Any]:
        assert mode in ("dry-run", "live")
        assert self.brain is not None

        paused, pause_reason = self.db.is_worker_paused()
        if paused:
            logger.error("LinkedIn worker is PAUSED: %s", pause_reason)
            return {"status": "paused", "reason": pause_reason}

        with sync_playwright() as p:
            context = self._launch_context(p, headless=self.headless)
            page = context.pages[0] if context.pages else context.new_page()
            try:
                job_results = self._run_jobs(page, mode, max_items)
                recruiter_results = self._run_recruiters(page, mode, max_items)
                feed_results = self._run_feed_and_outreach(page, mode, max_items)
                return {
                    "status": "completed",
                    "mode": mode,
                    "jobs": job_results,
                    "recruiters": recruiter_results,
                    "feed": feed_results,
                }
            except (SecurityGateTriggered, CircuitBreakerTripped) as exc:
                logger.error("Run halted cleanly by safety guard: %s", exc)
                return {"status": "paused", "reason": str(exc)}
            finally:
                try:
                    context.close()
                except Exception:
                    pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="LinkedIn Autonomous Job & Outreach Worker")
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument("--login-only", action="store_true", help="Open headed Chromium for manual LinkedIn login")
    mode_group.add_argument("--dry-run", action="store_true", help="Evaluate jobs, recruiters, feed, and email drafts without sending/submitting")
    mode_group.add_argument("--live", action="store_true", help="Run full autonomous LinkedIn workflow within safety caps")
    mode_group.add_argument("--refresh-profile", action="store_true", help="Force refresh LinkedIn headline/about timestamp")
    mode_group.add_argument("--resume", action="store_true", help="Clear worker pause state and exit")
    parser.add_argument("--max-items", type=int, default=None, help="Optional cap per category for this run")
    parser.add_argument("--headed", action="store_true", help="Force headed browser during dry-run or live mode")
    return parser.parse_args()


def main() -> None:
    load_dotenv()
    logging.basicConfig(
        level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = parse_args()
    profile = load_profile(os.getenv("PROFILE_PATH", "profile.json"))
    db = LinkedInDatabase(os.getenv("DB_PATH", "data/linkedin.db"))
    notifier = Notifier()
    chrome_dir = os.getenv("CHROME_PROFILE_DIR", "data/chrome_profile")
    headless = False if args.headed else (os.getenv("LINKEDIN_HEADLESS", "true").lower() != "false")

    if args.resume:
        db.resume_worker()
        print("LinkedIn worker pause cleared.")
        return
    if args.login_only:
        LinkedInWorker(profile, db, None, notifier, chrome_profile_dir=chrome_dir, headless=False).login_only()
        return
    if args.refresh_profile:
        res = LinkedInWorker(profile, db, None, notifier, chrome_profile_dir=chrome_dir, headless=headless).refresh_profile(force=True)
        print(json.dumps(res, indent=2))
        return

    brain = GeminiBrain()
    worker = LinkedInWorker(profile, db, brain, notifier, chrome_profile_dir=chrome_dir, headless=headless)
    mode = "dry-run" if args.dry_run else "live"
    print(json.dumps(worker.run(mode=mode, max_items=args.max_items), indent=2))


if __name__ == "__main__":
    main()
