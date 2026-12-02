"""Forgot password: reset link by email (Brevo is mocked), one-time signed tokens,
no account enumeration, rate limits and sign-out everywhere after a reset."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from test_api import client  # noqa: F401  (fixture re-export)

from app import mailer, main
from app.routers import auth

EMAIL, OLD = "test@example.com", "correct-horse-battery"


@pytest.fixture()
def outbox(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    monkeypatch.setenv("BREVO_API_KEY", "test-brevo-key")
    monkeypatch.setenv("CONTENT_FLOW_MAIL_FROM", "sender@example.com")
    monkeypatch.setenv("CONTENT_FLOW_FRONTEND_URL", "https://app.example.com")
    sent: list[dict] = []
    monkeypatch.setattr(mailer, "send_email", lambda to, subject, text, html_body: sent.append(
        {"to": to, "subject": subject, "text": text, "html": html_body}) or True)
    return sent


def token_from(mail: dict) -> str:
    link = next(word for word in mail["text"].split() if word.startswith("https://"))
    assert link.startswith("https://app.example.com/reset-password?token=")
    return parse_qs(urlparse(link).query)["token"][0]


def test_reset_flow_end_to_end(client: TestClient, outbox: list) -> None:
    response = client.post("/api/auth/forgot-password", json={"email": "TEST@example.com"})
    assert response.status_code == 202
    assert len(outbox) == 1 and outbox[0]["to"] == EMAIL and "Test User" in outbox[0]["text"]
    token = token_from(outbox[0])

    other = TestClient(main.app)  # a second signed-in device
    assert other.post("/api/auth/login", json={"email": EMAIL, "password": OLD}).status_code == 200

    assert client.post("/api/auth/reset-password", json={"token": token, "new_password": "short"}).status_code == 422
    assert client.post("/api/auth/reset-password", json={"token": token, "new_password": "brand-new-pass-1"}).status_code == 204
    # Signed out everywhere; old password gone, new one works.
    assert client.get("/api/auth/me").status_code == 401 and other.get("/api/auth/me").status_code == 401
    assert client.post("/api/auth/login", json={"email": EMAIL, "password": OLD}).status_code == 401
    assert client.post("/api/auth/login", json={"email": EMAIL, "password": "brand-new-pass-1"}).status_code == 200
    # The link works only once.
    again = client.post("/api/auth/reset-password", json={"token": token, "new_password": "another-pass-22"})
    assert again.status_code == 400 and "invalid or has expired" in again.json()["detail"]


def test_unknown_email_gets_the_same_answer_and_no_mail(client: TestClient, outbox: list) -> None:
    known = client.post("/api/auth/forgot-password", json={"email": EMAIL})
    unknown = client.post("/api/auth/forgot-password", json={"email": "nobody@example.com"})
    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())
    assert [m["to"] for m in outbox] == [EMAIL]


def test_tampered_expired_and_malformed_tokens_fail(client: TestClient, outbox: list) -> None:
    client.post("/api/auth/forgot-password", json={"email": EMAIL})
    token = token_from(outbox[0])
    user_id, expires, signature = token.split(".")
    bad = [f"{user_id}.{int(expires) + 3600}.{signature}",  # extended expiry
           f"{user_id}.{expires}.{'0' * 64}",                # forged signature
           "not-a-token-at-all-really-long-enough"]
    for candidate in bad:
        response = client.post("/api/auth/reset-password", json={"token": candidate, "new_password": "brand-new-pass-1"})
        assert response.status_code == 400, candidate

    with __import__("app.database", fromlist=["connect_database"]).connect_database() as connection:
        row = connection.execute("SELECT id, password_hash FROM users WHERE email = ?", (EMAIL,)).fetchone()
    old = auth.password_reset_token(row["id"], row["password_hash"], now=datetime.now(timezone.utc) - timedelta(hours=1))
    assert client.post("/api/auth/reset-password", json={"token": old, "new_password": "brand-new-pass-1"}).status_code == 400
    # The untouched, fresh token still works.
    assert client.post("/api/auth/reset-password", json={"token": token, "new_password": "brand-new-pass-1"}).status_code == 204


def test_requests_are_rate_limited_per_email(client: TestClient, outbox: list, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONTENT_FLOW_RESET_PER_EMAIL_LIMIT", "2")
    for _ in range(2):
        assert client.post("/api/auth/forgot-password", json={"email": EMAIL}).status_code == 202
    assert client.post("/api/auth/forgot-password", json={"email": EMAIL}).status_code == 429
    assert len(outbox) == 2


def test_not_configured_is_explained(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BREVO_API_KEY", raising=False)
    response = client.post("/api/auth/forgot-password", json={"email": EMAIL})
    assert response.status_code == 503 and "not set up" in response.json()["detail"]


def test_brevo_request_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    monkeypatch.setenv("BREVO_API_KEY", "k-123")
    monkeypatch.setenv("CONTENT_FLOW_MAIL_FROM", "sender@example.com")
    seen: dict = {}

    def fake_post(url: str, headers: dict, json: dict, timeout: float) -> httpx.Response:
        seen.update(url=url, headers=headers, json=json)
        return httpx.Response(201, json={"messageId": "x"})

    monkeypatch.setattr(mailer.httpx, "post", fake_post)
    assert mailer.send_password_reset("a@b.com", "Mo", "https://app.example.com/reset-password?token=t", 30)
    assert seen["url"] == "https://api.brevo.com/v3/smtp/email" and seen["headers"]["api-key"] == "k-123"
    assert seen["json"]["to"] == [{"email": "a@b.com"}] and seen["json"]["sender"]["email"] == "sender@example.com"
    assert "token=t" in seen["json"]["htmlContent"] and "30 minutes" in seen["json"]["textContent"]

    monkeypatch.setattr(mailer.httpx, "post", lambda *a, **k: httpx.Response(401, json={}))
    assert mailer.send_password_reset("a@b.com", "", "https://x", 30) is False


def test_quoted_settings_and_provider_reason_are_handled(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    monkeypatch.setenv("BREVO_API_KEY", ' "k-123" ')
    monkeypatch.setenv("CONTENT_FLOW_MAIL_FROM", "'sender@example.com'")
    seen: dict = {}

    def rejected(url: str, headers: dict, json: dict, timeout: float) -> httpx.Response:
        seen.update(key=headers["api-key"], sender=json["sender"]["email"])
        return httpx.Response(401, json={"message": "Key not found", "code": "unauthorized"})

    monkeypatch.setattr(mailer.httpx, "post", rejected)
    logged: list[str] = []
    monkeypatch.setattr(mailer.logger, "warning", lambda message, *args: logged.append(message % args))
    assert mailer.send_email("a@b.com", "s", "t", "h") is False
    assert seen == {"key": "k-123", "sender": "sender@example.com"}
    assert logged == ["Email provider rejected the message: HTTP 401 Key not found"]
