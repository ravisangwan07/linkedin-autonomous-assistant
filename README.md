# LinkedIn Autonomous Job Search, Outreach & Evening Assistant

An autonomous, safety-first LinkedIn assistant built with **Playwright**, **Google Gemini (`google-genai`)**, **SQLite**, **APScheduler**, **Gmail SMTP**, and **Telegram**.

---

## Key Features
- **Manual Persistent Login:** Reuses `./data/chrome_profile` via Playwright `launch_persistent_context` (no password automation).
- **Easy Apply Automation + Zero-Hallucination Q&A:** Scores jobs (`0–100`) with `gemini-3.5-flash-lite` and fills multi-step Easy Apply screening questions strictly from verified facts in `profile.json` (`default_years_for_listed_skills` supported for listed skills; unknown skills marked `low` and skipped).
- **LinkedIn Free Smart Recruiter Networking:** Tracks monthly personalized notes (`monthly_note_cap: 5`) in SQLite for priority recruiters/hiring managers, then automatically switches to **blank connection requests** up to daily (`12/day`) and weekly (`70/week`) safety limits.
- **Feed Hiring-Post Scanner + Likes + DMs + Gmail Outreach:** Scans recent hiring posts, likes relevant openings (`10/day` cap), DMs reachable posters (`8/day` cap), extracts recruiter email addresses, and sends personalized applications via Gmail SMTP with `Resume.pdf` attached (`15/day` cap).
- **Weekly Profile Refresh & Boot/Wake Catch-Up:** Gently refreshes your LinkedIn profile intro weekly (`7`-day interval), schedules office-hour runs (`10:15`, `12:30`, `14:30`, `16:30` IST + `18:15` briefing `mon-sat`), and catches up missed runs when your laptop boots or wakes late.
- **Security Gate & 3x Selector Circuit Breaker:** Immediately pauses and alerts Telegram on `/checkpoint/`, `/authwall`, CAPTCHA, weekly invite warnings, or 3 consecutive DOM selector failures.

---

## Step-by-Step Setup (Copy & Paste)

### 1. Install Dependencies
```bash
cd linkedin-autonomous-assistant
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium
```

### 2. Configure `.env` & `profile.json`
```bash
cp .env.example .env
cp profile.example.json profile.json
nano .env
nano profile.json
```
- Put your `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `GMAIL_ADDRESS`, and 16-char `GMAIL_APP_PASSWORD` in `.env`, and place your `Resume.pdf` in the project root.

### 3. Run Unit & Live Tests
```bash
.venv/bin/python -m unittest tests.test_suite -v
RUN_LIVE_TESTS=1 .venv/bin/python -m unittest tests.test_suite -v
```

### 4. One-Time Manual LinkedIn Login & Dry Run
```bash
.venv/bin/python -m src.linkedin_worker --login-only
.venv/bin/python -m src.linkedin_worker --dry-run
.venv/bin/python main.py --briefing-now
```

### 5. Run Continuously (`systemd --user` Auto-Start)
```bash
mkdir -p ~/.config/systemd/user data
sed "s|/home/ravi-sangwan/Desktop/AI-ML/linkedin-autonomous-assistant|$(pwd)|g" linkedin-assistant.service > ~/.config/systemd/user/linkedin-assistant.service
systemctl --user daemon-reload
systemctl --user enable --now linkedin-assistant.service
```

Check status & logs anytime:
```bash
systemctl --user status linkedin-assistant.service
tail -n 40 -f data/scheduler.log
```

### 6. Troubleshooting
- **Resume after a checkpoint or 3x selector pause:**
  ```bash
  .venv/bin/python -m src.linkedin_worker --resume
  ```
- **Re-login if session expires:**
  ```bash
  .venv/bin/python -m src.linkedin_worker --login-only
  ```
