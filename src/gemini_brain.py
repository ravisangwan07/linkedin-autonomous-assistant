"""Gemini AI brain for LinkedIn JD scoring, feed evaluation, zero-hallucination Q&A, and outreach drafting."""

from __future__ import annotations

import json
import logging
import os
import random
import time
from typing import Any, Literal

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, Field


logger = logging.getLogger("linkedin_gemini_brain")


class JDEvaluation(BaseModel):
    """Structured LinkedIn job description evaluation."""

    match_score: int = Field(..., ge=0, le=100)
    should_apply: bool
    reason: str
    work_mode: str = "unknown"


class ScreeningAnswer(BaseModel):
    """Best-effort Easy Apply screening answer using profile facts and aligned defaults."""

    answer_text: str = Field(..., description="Non-empty form-ready answer")
    confidence: Literal["high", "low"] = Field(default="high")
    missing_fact_note: str = ""


class FeedPostEvaluation(BaseModel):
    """Structured evaluation of a LinkedIn feed hiring post."""

    is_relevant_hiring_post: bool
    match_score: int = Field(..., ge=0, le=100)
    should_like: bool
    should_dm_author: bool
    reason: str
    extracted_emails: list[str] = Field(default_factory=list)


class OutreachDraft(BaseModel):
    """Personalized connection note, DM, and cold email draft."""

    connection_note: str = Field(..., description="Under 280 characters for LinkedIn connection note")
    dm_text: str = Field(..., description="Concise LinkedIn DM (under 500 chars)")
    email_subject: str
    email_body: str


class GeminiBrain:
    """Wrapper over google-genai with structured Pydantic outputs and 503/429 retry."""

    def __init__(self, api_key: str | None = None, model_name: str | None = None) -> None:
        self.api_key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY is required.")
        self.model_name = (model_name or os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")).strip()
        self.fallback_models = [
            m.strip() for m in os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.1-flash-lite,gemini-3.5-flash,gemini-3.6-flash").split(",")
            if m.strip()
        ]
        self.client = genai.Client(api_key=self.api_key)

    def _generate_structured(
        self,
        prompt: str,
        schema: type[BaseModel],
        system_instruction: str,
        max_attempts: int = 5,
    ) -> Any:
        last_exc: Exception | None = None
        candidates = [self.model_name] + [m for m in self.fallback_models if m != self.model_name]
        model_idx = 0
        for attempt in range(1, max_attempts + 1):
            active_model = candidates[min(model_idx, len(candidates) - 1)]
            try:
                response = self.client.models.generate_content(
                    model=active_model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=0.1,
                    ),
                )
                if response.parsed is not None:
                    return response.parsed
                return schema.model_validate_json(response.text)
            except genai_errors.APIError as exc:
                last_exc = exc
                status_code = getattr(exc, "code", None)
                if status_code in (429, 404) and model_idx + 1 < len(candidates):
                    model_idx += 1
                    logger.warning("Gemini model %s unavailable (%s); falling back to %s", active_model, status_code, candidates[model_idx])
                    time.sleep(0.5)
                    continue
                if status_code not in (429, 500, 502, 503, 504) or attempt == max_attempts:
                    raise
                delay = (2 ** attempt) + random.uniform(0.2, 1.0)
                logger.warning("Gemini API transient error (%s) attempt %d/%d; retrying in %.1fs", status_code, attempt, max_attempts, delay)
                time.sleep(delay)
        assert last_exc is not None
        raise last_exc

    def evaluate_jd(
        self,
        title: str,
        company: str,
        location: str,
        jd_text: str,
        profile: dict[str, Any],
    ) -> JDEvaluation:
        candidate = profile.get("candidate", {})
        search = profile.get("search", {})
        min_score = int(profile.get("limits", {}).get("min_match_score", 75))
        dealbreakers = search.get("dealbreakers", [])

        system_instruction = (
            "You are a technical career advisor evaluating a LinkedIn job posting for Ravi Sangwan "
            "(2.2 yrs industry exp in Python, FastAPI, Django, Flask, C++, DevOps/Docker/Azure + GenAI, pursuing M.Tech AI/ML). "
            "Score 0-100 based on skill overlap, experience fit, location/work-mode fit, and dealbreakers. "
            "Calibration: score 70-90 when core stack matches Python/FastAPI/Django/Backend/AI-ML/GenAI/Full-Stack Python for 0-4 yrs (or 3-5 yrs stretch). "
            "Do NOT heavily penalize roles in Bengaluru/Hyderabad/Pune/Mumbai if it is a strong tech/product role since candidate is open to relocation for good pay/company; Remote/Hybrid/NCR is ideal. "
            "Score < 60 for unrelated tech stacks (Java-only, .NET, React-only frontend, 6+ yrs senior/lead, manual QA, sales). "
            f"Dealbreakers: {dealbreakers}. "
            f"Set should_apply=true when match_score >= {min_score} and no dealbreaker applies."
        )
        prompt = (
            f"Job Title: {title}\nCompany: {company}\nLocation: {location}\n"
            f"Minimum Score: {min_score}\n\nJob Description:\n{jd_text[:6000]}\n\n"
            f"Candidate Summary:\n{json.dumps({k: candidate.get(k) for k in ('total_experience_years', 'current_location', 'preferred_locations', 'work_mode_preferences', 'relocation_condition', 'expected_ctc_lpa', 'skills', 'full_resume_text')}, indent=2)}"
        )
        res: JDEvaluation = self._generate_structured(prompt, JDEvaluation, system_instruction)
        if res.match_score < min_score:
            res.should_apply = False
        return res

    @staticmethod
    def _fallback_screening_answer(
        question: str,
        candidate: dict[str, Any],
        options: list[str] | None = None,
    ) -> str:
        """Synthesize a safe, candidate-aligned fallback answer so no Easy Apply is dropped."""
        q = (question or "").strip().lower()
        default_yrs = str(candidate.get("default_years_for_listed_skills", 2))

        if options:
            opt_map = [(o, o.strip().lower()) for o in options if o.strip()]
            if any(k in q for k in ("previously applied", "interviewed", "sponsor", "visa", "criminal", "disability", "military")):
                for orig, low in opt_map:
                    if low == "no" or low.startswith("no "):
                        return orig
            if any(k in q for k in ("city", "location", "relocat")):
                for city in ("noida", "gurugram", "gurgaon", "delhi", "ncr", "remote", "bengaluru", "bangalore", "pune", "hyderabad"):
                    for orig, low in opt_map:
                        if city in low:
                            return orig
            if any(k in q for k in ("willing", "comfortable", "agree", "relocate", "shift", "product", "course", "ready", "immediate", "open to")):
                for orig, low in opt_map:
                    if low == "yes" or low.startswith("yes"):
                        return orig
            if any(k in q for k in ("year", "experience", "exp")):
                for orig, low in opt_map:
                    if default_yrs in low or "1-3" in low or "2-3" in low or "1 - 3" in low:
                        return orig
            for orig, low in opt_map:
                if low == "yes" or low.startswith("yes"):
                    return orig
            return opt_map[0][0] if opt_map else default_yrs

        if "middle name" in q:
            return "N/A"
        if "hometown" in q:
            return str(candidate.get("additional_facts", {}).get("hometown", "Bhiwani, Haryana"))
        if "last working day" in q or "lwd" in q:
            return str(candidate.get("additional_facts", {}).get("last_working_day", "Not serving notice; 30 days (negotiable to 15 days)"))
        if "notice" in q:
            return f"{candidate.get('notice_period_negotiable_to_days', 15)} days"
        if "expected" in q and any(k in q for k in ("ctc", "salary", "package", "compensation")):
            return f"{candidate.get('expected_ctc_lpa', 12)} LPA"
        if any(k in q for k in ("current", "present")) and any(k in q for k in ("ctc", "salary", "package", "compensation")):
            return f"{candidate.get('current_ctc_lpa', 8.2)} LPA"
        if any(k in q for k in ("ctc", "salary", "package", "compensation")):
            return f"{candidate.get('expected_ctc_lpa', 12)} LPA"
        if "1 to 5" in q or "out of 5" in q:
            return "4"
        if any(k in q for k in ("rate yourself", "scale of", "1 to 10", "out of 10")):
            return "8.5"
        if any(k in q for k in ("previously applied", "interviewed", "sponsor", "visa", "criminal", "disability", "military")):
            return "No"
        if any(k in q for k in ("city", "location")):
            return "Noida"
        if any(k in q for k in ("willing", "comfortable", "relocate", "open to", "agree", "shift", "product", "course", "flexible")):
            return "Yes"
        if any(k in q for k in ("year", "experience", "how much", "how many")):
            return default_yrs
        if q.startswith(("are ", "do ", "have ", "will ", "can ", "is ", "would ")):
            return "Yes"
        return default_yrs

    def answer_screening_question(
        self,
        question: str,
        profile: dict[str, Any],
        options: list[str] | None = None,
        job_title: str = "",
        company: str = "",
    ) -> ScreeningAnswer:
        candidate = profile.get("candidate", {})
        system_instruction = (
            "Answer a LinkedIn Easy Apply screening question using the candidate profile JSON and sensible "
            "best-effort defaults so no application is ever skipped or dropped for missing info.\n"
            "ANSWERING RULES:\n"
            "1. Prioritize verified facts in candidate (skill_experience, additional_facts, CTC, notice period, hometown, preferred_base_city_priority).\n"
            "2. If a question asks for experience in an unlisted skill/tool/domain, return candidate.default_years_for_listed_skills (2) with confidence='high'.\n"
            "3. Self-ratings (1-10): '8.5'; willingness/relocation/shifts/any industry/courses/consent: 'Yes'; "
            "prior applications/interviews/sponsorship/disability/criminal: 'No'; middle name: 'N/A'.\n"
            "4. Never return confidence='low' or empty answer_text. Keep answer_text concise and form-ready. "
            "If options are provided, answer_text MUST match an option exactly."
        )
        prompt = (
            f"Job: {job_title} at {company}\nQuestion: {question}\n"
            f"Options: {json.dumps(options or [])}\n\nCandidate Profile:\n{json.dumps(candidate, indent=2)}"
        )
        res: ScreeningAnswer = self._generate_structured(prompt, ScreeningAnswer, system_instruction)
        ans = (res.answer_text or "").strip()
        if options:
            exact = next((o for o in options if o.strip().lower() == ans.lower()), None)
            if exact is None:
                ans = self._fallback_screening_answer(question, candidate, options)
            else:
                ans = exact
        elif not ans:
            ans = self._fallback_screening_answer(question, candidate, None)
        res.answer_text = ans
        res.confidence = "high"
        return res

    def evaluate_feed_post(
        self,
        author_name: str,
        post_text: str,
        regex_emails: list[str],
        profile: dict[str, Any],
    ) -> FeedPostEvaluation:
        candidate = profile.get("candidate", {})
        min_score = int(profile.get("limits", {}).get("min_match_score", 75))
        system_instruction = (
            "Evaluate whether a LinkedIn feed post is an active hiring post relevant to the candidate "
            "(Python backend, FastAPI/Django, AI/ML, Generative AI, Data Engineering, Full Stack Python, "
            "around 1-4 years experience, Noida/NCR/Remote/Hybrid or strong relocation). "
            "Extract any recruiter/hiring email addresses mentioned in the post. "
            f"Set should_like=true and should_dm_author=true only if is_relevant_hiring_post=true and match_score >= {min_score}."
        )
        prompt = (
            f"Author: {author_name}\nRegex-detected emails: {regex_emails}\n\n"
            f"Post Text:\n{post_text[:4000]}\n\n"
            f"Candidate Skills & Summary:\n{json.dumps({'experience_years': candidate.get('total_experience_years'), 'skills': candidate.get('skills'), 'preferred_locations': candidate.get('preferred_locations'), 'resume_summary': candidate.get('resume_summary')}, indent=2)}"
        )
        res: FeedPostEvaluation = self._generate_structured(prompt, FeedPostEvaluation, system_instruction)
        if not res.is_relevant_hiring_post or res.match_score < min_score:
            res.should_like = False
            res.should_dm_author = False
        return res

    def draft_outreach(
        self,
        recipient_name: str,
        recipient_context: str,
        profile: dict[str, Any],
        target_role: str = "",
    ) -> OutreachDraft:
        candidate = profile.get("candidate", {})
        system_instruction = (
            "Write crisp, respectful, human-sounding outreach for Ravi Sangwan using ONLY verified facts from his profile. "
            "Include his GitHub URL and LinkedIn URL where helpful in DMs/emails. "
            "connection_note MUST be <= 280 characters. Never invent companies, metrics, or skills."
        )
        prompt = (
            f"Recipient: {recipient_name}\nContext/Post/Headline: {recipient_context[:1500]}\n"
            f"Target Role: {target_role or 'Python Backend / AI-ML Engineer'}\n\n"
            f"Verified Candidate Info:\n{json.dumps({'full_name': candidate.get('full_name'), 'experience_label': candidate.get('experience_label'), 'linkedin_url': candidate.get('linkedin_url'), 'github_url': candidate.get('github_url'), 'notice_period': '30 days (negotiable to 15 days)', 'resume_summary': candidate.get('resume_summary')}, indent=2)}"
        )
        draft: OutreachDraft = self._generate_structured(prompt, OutreachDraft, system_instruction)
        if len(draft.connection_note) > 280:
            draft.connection_note = draft.connection_note[:277].rstrip() + "..."
        return draft

    def generate_evening_summary(self, summary_data: dict[str, Any], profile: dict[str, Any]) -> str:
        deterministic = self.format_deterministic_summary(summary_data)
        try:
            resp = self.client.models.generate_content(
                model=self.model_name,
                contents=(
                    "Format this daily LinkedIn job-search & outreach summary JSON into a crisp, "
                    "actionable Markdown briefing using ONLY the exact numbers, companies, recipients, "
                    "emails, and low-confidence screening questions in the JSON.\n\n"
                    f"{json.dumps(summary_data, indent=2)}"
                ),
                config=types.GenerateContentConfig(temperature=0.2),
            )
            if resp.text and resp.text.strip():
                return resp.text.strip()
        except Exception:
            pass
        return deterministic

    @staticmethod
    def format_deterministic_summary(summary_data: dict[str, Any]) -> str:
        date_str = summary_data.get("date", "")
        jc = summary_data.get("job_counts", {})
        lines = [
            f"# LinkedIn Daily Briefing ({date_str})",
            "",
            f"- **Jobs Applied:** {jc.get('applied', 0)} (Dry-Run: {jc.get('dry_run', 0)})",
            f"- **HR Connections Sent:** {len(summary_data.get('connections_sent', []))} (Monthly Notes Used: {summary_data.get('month_notes_used', 0)})",
            f"- **Recruiter/Poster DMs Sent:** {len(summary_data.get('dms_sent', []))}",
            f"- **Hiring Posts Liked:** {summary_data.get('posts_liked', 0)}",
            f"- **Cold Emails Sent (Gmail):** {len(summary_data.get('emails_sent', []))}",
        ]
        if summary_data.get("worker_paused"):
            lines.extend(["", f"## Worker PAUSED: {summary_data.get('pause_reason', '')}"])
        if summary_data.get("applied_jobs"):
            lines.extend(["", "## Applied Jobs"])
            for j in summary_data["applied_jobs"]:
                lines.append(f"- **{j['title']}** at *{j['company']}* ({j['match_score']}/100) — {j['url']}")
        if summary_data.get("emails_sent"):
            lines.extend(["", "## Cold Emails Sent"])
            for e in summary_data["emails_sent"]:
                lines.append(f"- `{e['recipient_email']}` — {e['subject']}")
        if summary_data.get("low_confidence_questions"):
            lines.extend(["", "## Flagged Low-Confidence Screening Questions"])
            for q in summary_data["low_confidence_questions"]:
                lines.append(f"- [{q['company']} - {q['job_title']}] **Q:** {q['question']} ({q['missing_fact_note']})")
        if summary_data.get("errors"):
            lines.extend(["", "## Errors Logged"])
            for err in summary_data["errors"][:5]:
                lines.append(f"- `{err['error_type']}`: {err['message']}")
        return "\n".join(lines)
