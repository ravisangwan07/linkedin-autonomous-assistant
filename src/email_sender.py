"""Gmail SSL SMTP sender with Resume.pdf attachment support."""

from __future__ import annotations

import os
import re
import smtplib
from email.message import EmailMessage
from pathlib import Path


EMAIL_REGEX = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")


class GmailSender:
    """Sends application emails via Gmail SMTP using a Google App Password."""

    def __init__(
        self,
        gmail_address: str | None = None,
        app_password: str | None = None,
        resume_pdf_path: str | Path | None = None,
    ) -> None:
        self.gmail_address = (gmail_address if gmail_address is not None else os.getenv("GMAIL_ADDRESS", "")).strip()
        raw_pw = app_password if app_password is not None else os.getenv("GMAIL_APP_PASSWORD", "")
        self.app_password = raw_pw.replace(" ", "").strip()
        self.resume_pdf_path = Path(resume_pdf_path or os.getenv("RESUME_PDF_PATH", "Resume.pdf"))

    def is_configured(self) -> bool:
        return bool(self.gmail_address and self.app_password)

    def send_email(
        self,
        to_email: str,
        subject: str,
        body: str,
        attach_resume: bool = True,
        dry_run: bool = False,
        resume_pdf_path: str | Path | None = None,
    ) -> tuple[bool, str]:
        """Validate and send an email with optional Resume.pdf attachment."""
        recipient = to_email.strip()
        chosen_pdf = Path(resume_pdf_path) if resume_pdf_path else self.resume_pdf_path
        if not EMAIL_REGEX.match(recipient):
            return False, f"Invalid recipient email: {recipient}"
        if not self.is_configured():
            return False, "GMAIL_ADDRESS or GMAIL_APP_PASSWORD is missing in .env"
        if attach_resume and not chosen_pdf.exists():
            return False, f"Resume attachment not found at {chosen_pdf}"

        if dry_run:
            return True, f"dry_run validated (attachment={chosen_pdf.name if attach_resume else 'none'})"

        msg = EmailMessage()
        msg["Subject"] = subject.strip()
        msg["From"] = self.gmail_address
        msg["To"] = recipient
        msg.set_content(body.strip())

        if attach_resume:
            pdf_bytes = chosen_pdf.read_bytes()
            msg.add_attachment(
                pdf_bytes,
                maintype="application",
                subtype="pdf",
                filename=chosen_pdf.name,
            )

        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=25) as server:
                server.login(self.gmail_address, self.app_password)
                server.send_message(msg)
            return True, "sent"
        except Exception as exc:
            return False, str(exc)

    def send_self_test(self) -> tuple[bool, str]:
        """Send a test email with Resume.pdf attached to the configured Gmail address."""
        return self.send_email(
            to_email=self.gmail_address,
            subject="LinkedIn Assistant — Gmail SMTP & Resume Attachment Test",
            body=(
                "Hi Ravi,\n\n"
                "This is an automated verification email from your LinkedIn Autonomous Assistant "
                "confirming Gmail SMTP (App Password) and Resume.pdf attachment are working.\n"
            ),
            attach_resume=True,
            dry_run=False,
        )
