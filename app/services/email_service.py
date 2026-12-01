from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage
from urllib.parse import quote

from app.core.config import get_settings

logger = logging.getLogger("spotloc.services.email")


def is_smtp_configured() -> bool:
    s = get_settings()
    return bool(s.smtp_host and s.smtp_from and s.web_url)


def send_email(recipient: str, subject: str, body_text: str) -> None:
    s = get_settings()
    if not is_smtp_configured():
        raise RuntimeError("SMTP email is not configured on this SpotLoc server.")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = s.smtp_from
    msg["To"] = recipient
    msg.set_content(body_text)

    if s.smtp_use_ssl:
        with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=20) as server:
            if s.smtp_user:
                server.login(s.smtp_user, s.smtp_password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as server:
            server.starttls()
            if s.smtp_user:
                server.login(s.smtp_user, s.smtp_password)
            server.send_message(msg)


def send_password_reset_email(recipient: str, raw_token: str) -> None:
    s = get_settings()
    reset_url = s.web_url.rstrip("/") + "/?reset_token=" + quote(raw_token)
    send_email(
        recipient=recipient,
        subject="Reset your SpotLoc password",
        body_text=(
            "Use this one-time link within one hour to reset your SpotLoc password:\n\n"
            f"{reset_url}\n\n"
            "If you did not request this, you can safely ignore this email."
        ),
    )


def send_verification_email(recipient: str, raw_token: str) -> None:
    s = get_settings()
    verify_url = s.web_url.rstrip("/") + "/?verify_token=" + quote(raw_token)
    send_email(
        recipient=recipient,
        subject="Verify your SpotLoc email address",
        body_text=(
            "Welcome to SpotLoc! Confirm your email address using this link (valid for 24 hours):\n\n"
            f"{verify_url}\n\n"
            "If you did not create a SpotLoc account, ignore this email."
        ),
    )
