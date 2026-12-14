"""Telegram Bot API notifier with local markdown fallback in data/reports/."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests


TELEGRAM_MAX_LEN = 3900


class Notifier:
    """Sends notifications via Telegram Bot API and saves fallback reports."""

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
        reports_dir: str | Path = "data/reports",
    ) -> None:
        self.bot_token = (bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
        self.chat_id = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")).strip()
        self.reports_dir = Path(reports_dir)
        self.reports_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _chunk_text(text: str, max_len: int = TELEGRAM_MAX_LEN) -> list[str]:
        if len(text) <= max_len:
            return [text]
        chunks: list[str] = []
        remaining = text
        while len(remaining) > max_len:
            split_idx = remaining.rfind("\n", 0, max_len)
            if split_idx <= 0:
                split_idx = max_len
            chunks.append(remaining[:split_idx].rstrip())
            remaining = remaining[split_idx:].lstrip("\n")
        if remaining:
            chunks.append(remaining)
        return chunks

    def send_message(self, text: str, parse_mode: str | None = None) -> bool:
        if not self.bot_token or not self.chat_id:
            return False
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        all_ok = True
        for chunk in self._chunk_text(text):
            payload: dict[str, object] = {
                "chat_id": self.chat_id,
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if parse_mode:
                payload["parse_mode"] = parse_mode
            try:
                resp = requests.post(url, json=payload, timeout=15)
                if resp.status_code == 400 and parse_mode:
                    payload.pop("parse_mode", None)
                    resp = requests.post(url, json=payload, timeout=15)
                if not resp.ok or not resp.json().get("ok", False):
                    all_ok = False
            except requests.RequestException:
                all_ok = False
        return all_ok

    def save_report(self, markdown_text: str, report_date: str | None = None) -> Path:
        date_str = report_date or datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
        report_path = self.reports_dir / f"report_{date_str}.md"
        report_path.write_text(markdown_text, encoding="utf-8")
        return report_path

    def send_evening_briefing(self, markdown_text: str, report_date: str | None = None) -> tuple[bool, Path]:
        report_path = self.save_report(markdown_text, report_date=report_date)
        telegram_ok = self.send_message(markdown_text, parse_mode=None)
        return telegram_ok, report_path

    def send_urgent_alert(self, title: str, details: str) -> bool:
        timestamp = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(timespec="seconds")
        alert_text = f"LINKEDIN URGENT ALERT: {title}\nTime (IST): {timestamp}\nDetails: {details}"
        alert_log = self.reports_dir / "alerts.log"
        with alert_log.open("a", encoding="utf-8") as fh:
            fh.write(f"[{timestamp}] {title}: {details}\n")
        return self.send_message(alert_text, parse_mode=None)
