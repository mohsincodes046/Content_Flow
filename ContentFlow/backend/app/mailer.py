"""Transactional email through Brevo's HTTP API (no SMTP: free hosts often block SMTP ports).

Configured by BREVO_API_KEY (secret) and CONTENT_FLOW_MAIL_FROM (a sender address verified
in Brevo). Optional CONTENT_FLOW_MAIL_FROM_NAME (default "Content Flow")."""
from __future__ import annotations

import html
import logging
import os

import httpx

logger = logging.getLogger(__name__)
BREVO_SEND_URL = "https://api.brevo.com/v3/smtp/email"


def _setting(name: str) -> str:
    """Env value without surrounding spaces or quotes (dashboards make both easy to paste)."""
    return os.environ.get(name, "").strip().strip("'\"").strip()


def mail_is_configured() -> bool:
    return bool(_setting("BREVO_API_KEY") and _setting("CONTENT_FLOW_MAIL_FROM"))


def send_email(to: str, subject: str, text: str, html_body: str) -> bool:
    """Send one email; returns False (and logs, without the address or key) on failure."""
    if not mail_is_configured():
        logger.warning("Email is not configured; message not sent.")
        return False
    sender = {"email": _setting("CONTENT_FLOW_MAIL_FROM"),
              "name": _setting("CONTENT_FLOW_MAIL_FROM_NAME") or "Content Flow"}
    try:
        response = httpx.post(
            BREVO_SEND_URL,
            headers={"api-key": _setting("BREVO_API_KEY"), "accept": "application/json"},
            json={"sender": sender, "to": [{"email": to}], "subject": subject,
                  "textContent": text, "htmlContent": html_body},
            timeout=20,
        )
    except httpx.HTTPError as error:
        logger.warning("Email could not be sent: %s", error.__class__.__name__)
        return False
    if response.status_code >= 300:
        # Brevo's message says why (bad key, unknown IP, unverified sender); it holds no secret.
        try:
            reason = str(response.json().get("message") or "")[:200]
        except ValueError:
            reason = ""
        logger.warning("Email provider rejected the message: HTTP %s %s", response.status_code, reason)
        return False
    logger.info("Email accepted by the provider.")
    return True


def send_password_reset(to: str, name: str, link: str, minutes: int) -> bool:
    greeting = f"Hi {name}," if name else "Hi,"
    text = (f"{greeting}\n\nSomeone asked to reset the password for your Content Flow account. "
            f"Open this link within {minutes} minutes to choose a new password:\n\n{link}\n\n"
            "If you did not ask for this, you can ignore this email; your password stays the same.\n\n"
            "Content Flow")
    safe_link = html.escape(link, quote=True)
    html_body = (
        f"<p>{html.escape(greeting)}</p>"
        "<p>Someone asked to reset the password for your Content Flow account. "
        f"Open this link within {minutes} minutes to choose a new password:</p>"
        f'<p><a href="{safe_link}" style="display:inline-block;padding:10px 16px;background:#8B5CF6;'
        'color:#ffffff;border-radius:6px;text-decoration:none;font-weight:600">Choose a new password</a></p>'
        f'<p style="font-size:12px;color:#555">Or paste this link into your browser:<br>{safe_link}</p>'
        "<p>If you did not ask for this, you can ignore this email; your password stays the same.</p>"
        "<p>Content Flow</p>"
    )
    return send_email(to, "Reset your Content Flow password", text, html_body)
