"""SMTP email delivery for verification and password-reset flows."""

from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage
from typing import Any

logger = logging.getLogger("aegisgate.email")


def send_email_sync(settings: Any, *, to_email: str, subject: str, body_text: str) -> None:
    """Send a plain-text email using configured SMTP settings."""
    host = str(getattr(settings, "smtp_host", "") or "").strip()
    if not host:
        raise RuntimeError("SMTP_HOST is not configured")
    port = int(getattr(settings, "smtp_port", 587) or 587)
    user = str(getattr(settings, "smtp_user", "") or "").strip()
    password = str(getattr(settings, "smtp_password", "") or "")
    sender = str(getattr(settings, "smtp_from", "") or "noreply@aegisgate.local").strip()
    mode = str(getattr(settings, "smtp_use_tls", "starttls") or "starttls").strip().lower()
    is_prod = getattr(settings, "is_production", lambda: False)()
    if is_prod and mode not in ("starttls", "ssl"):
        raise RuntimeError("Plaintext SMTP is forbidden in production; set SMTP_USE_TLS=starttls or ssl")

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body_text)

    if mode == "ssl":
        with smtplib.SMTP_SSL(host, port, timeout=10) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=10) as smtp:
            if mode == "starttls":
                smtp.starttls()
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
    logger.info("Sent email subject=%r to=%s via smtp=%s:%d", subject, to_email, host, port)
