# GEMINI.md — LinkedIn Assistant Engineering & Anti-Ban Rules

This file documents mandatory architecture, anti-ban, and safety rules for all future agent sessions working in this repository.

## 1. Google GenAI SDK Rules
- **Always** use the official `google-genai` SDK: `from google import genai` and `from google.genai import types`.
- **Never** use deprecated `google-generativeai`.
- **Always** use structured Pydantic outputs (`response_mime_type="application/json"`, `response_schema=...`) for JD evaluation, feed-post evaluation, screening Q&A, and outreach drafting.
- Read `GEMINI_MODEL` from `.env` (default: `gemini-3.5-flash-lite`).

## 2. Authentication & Anti-Ban Guardrails (LinkedIn Strictness)
- **Never** automate LinkedIn username/password login or bypass CAPTCHAs, checkpoints, or identity verification gates.
- Always use Playwright `launch_persistent_context` pointing to `./data/chrome_profile`.
- **Immediate Checkpoint Circuit Breaker:** If LinkedIn displays `/checkpoint/`, CAPTCHA, "Verify your identity", "weekly invitation limit", or "restricted", pause the worker immediately in `data/linkedin.db` and send an urgent Telegram alert.
- Enforce conservative daily & weekly caps from `profile.json` via SQLite before every action:
  - Daily Easy Apply cap (`daily_apply_cap`, default `12`)
  - Daily connection cap (`daily_connect_cap`, default `12`) + Weekly connection cap (`weekly_connect_cap`, default `70`)
  - Free-tier monthly personalized note cap (`monthly_note_cap`, default `5`, automatically switching to blank connections afterward)
  - Daily DM cap (`daily_dm_cap`, default `8`)
  - Daily feed-like cap (`daily_like_cap`, default `10`)
  - Daily Gmail outreach cap (`daily_email_cap`, default `15`)
- Maintain slow human-like delays (`10–25s` between profile/job actions, `3–8s` between clicks).

## 3. Zero-Hallucination Screening & Outreach Rule
- Answer Easy Apply screening questions **strictly** from verified facts in `profile.json` (listed skills without explicit duration fall back to `default_years_for_listed_skills`).
- Unknown/unlisted skills or facts must return `confidence="low"`, skip submission, and be logged for the evening Telegram digest.
- Outreach DMs and cold emails must never fabricate projects, employers, or skills not in `profile.json`.

## 4. Git & Secrets Security
- Never commit `.env`, `profile.json`, `*.pdf`, `.venv/`, `data/chrome_profile/`, `data/*.db`, or `data/reports/`.
