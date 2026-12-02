from __future__ import annotations

import hashlib
import hmac
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, HTTPException, Request, Response, status
from sqlalchemy.exc import IntegrityError

from app import mailer
from app.config import SESSION_COOKIE, env_int, public_frontend_url
from app.database import Row, connect_database, utc_now
from app.schemas import (
    LoginCreate,
    PasswordChange,
    PasswordResetConfirm,
    PasswordResetRequest,
    RegistrationCreate,
    SessionResponse,
)
from app.security import (
    DUMMY_PASSWORD_HASH,
    PASSWORD_HASHER,
    check_rate_limit,
    client_ip,
    create_session,
    get_current_user,
    load_session_user,
    record_rate_limit_event,
    session_response,
    token_digest,
)
from app.workspaces import accept_invitation, create_workspace

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post("/api/auth/register", response_model=SessionResponse, status_code=status.HTTP_201_CREATED)
def register(payload: RegistrationCreate, request: Request, response: Response) -> SessionResponse:
    check_rate_limit(
        "register_ip",
        client_ip(request),
        env_int("CONTENT_FLOW_REGISTER_PER_HOUR_LIMIT", 5),
        timedelta(hours=1),
        detail="Too many accounts were created from this network. Please try again later.",
    )
    user_id = str(uuid4())
    created_at = utc_now()
    email = str(payload.email).strip().lower()
    try:
        with connect_database() as connection:
            connection.execute(
                """
                INSERT INTO users (id, email, full_name, password_hash, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    email,
                    payload.full_name,
                    PASSWORD_HASHER.hash(payload.password),
                    created_at,
                ),
            )
            if payload.invitation_token:
                # Joining a client's or agency's workspace: no workspace of one's own.
                workspace_id = accept_invitation(connection, payload.invitation_token, user_id, email)
            else:
                workspace_id = create_workspace(connection, user_id, payload.workspace_name or "")
    except IntegrityError as error:
        # Works on SQLite and PostgreSQL: decide by looking, not by parsing driver messages.
        with connect_database() as connection:
            exists = connection.execute("SELECT 1 FROM users WHERE lower(email) = ?", (email,)).fetchone()
        if exists is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this email already exists.",
            ) from error
        raise
    session_id = create_session(user_id, response, workspace_id)
    return session_response(load_session_user(session_id))


@router.post("/api/auth/login", response_model=SessionResponse)
def login(payload: LoginCreate, request: Request, response: Response) -> SessionResponse:
    email = str(payload.email).strip().lower()
    login_window = timedelta(minutes=15)
    too_many = "Too many sign-in attempts. Please wait a few minutes and try again."
    check_rate_limit(
        "login_ip", client_ip(request), env_int("CONTENT_FLOW_LOGIN_PER_IP_LIMIT", 20), login_window,
        detail=too_many,
    )
    failed_limit = env_int("CONTENT_FLOW_LOGIN_FAILURES_PER_EMAIL_LIMIT", 5)
    check_rate_limit("login_failed_email", email, failed_limit, login_window, record=False, detail=too_many)
    with connect_database() as connection:
        # Any user can sign in, whether they own a workspace, were invited to one,
        # or currently belong to none.
        user = connection.execute(
            "SELECT id, password_hash FROM users WHERE email = ?",
            (email,),
        ).fetchone()

    # Hash even for unknown emails so response timing does not reveal which accounts exist.
    password_hash = user["password_hash"] if user is not None else DUMMY_PASSWORD_HASH
    password_ok = PASSWORD_HASHER.verify(payload.password, password_hash)
    if user is None or not password_ok:
        record_rate_limit_event("login_failed_email", email)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Email or password is incorrect.",
        )
    session_id = create_session(user["id"], response)
    return session_response(load_session_user(session_id))


@router.get("/api/auth/me", response_model=SessionResponse)
def current_session(
    user: Annotated[Row, Depends(get_current_user)],
) -> SessionResponse:
    return session_response(user)


@router.post("/api/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    session_token: Annotated[Optional[str], Cookie(alias=SESSION_COOKIE)] = None,
) -> Response:
    if session_token:
        with connect_database() as connection:
            connection.execute(
                "DELETE FROM sessions WHERE token_hash = ?",
                (token_digest(session_token),),
            )
    logout_response = Response(status_code=status.HTTP_204_NO_CONTENT)
    logout_response.delete_cookie(key=SESSION_COOKIE, path="/", httponly=True, samesite="lax")
    return logout_response


@router.post("/api/auth/change-password", status_code=status.HTTP_204_NO_CONTENT)
def change_password(
    payload: PasswordChange,
    user: Annotated[Row, Depends(get_current_user)],
    session_token: Annotated[Optional[str], Cookie(alias=SESSION_COOKIE)] = None,
) -> Response:
    if not session_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sign in to change your password.",
        )

    with connect_database() as connection:
        row = connection.execute(
            "SELECT password_hash FROM users WHERE id = ?",
            (user["id"],),
        ).fetchone()
        if row is None:
            raise RuntimeError("The signed-in account could not be loaded.")
        if not PASSWORD_HASHER.verify(payload.current_password, row["password_hash"]):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Your current Content-Flow password is incorrect.",
            )
        if PASSWORD_HASHER.verify(payload.new_password, row["password_hash"]):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Choose a different password from your current one.",
            )

        connection.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (PASSWORD_HASHER.hash(payload.new_password), user["id"]),
        )
        connection.execute(
            "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
            (user["id"], token_digest(session_token)),
        )

    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Forgot password ------------------------------------------------------------------------------
# A reset link carries a signed token instead of a stored row: user id, expiry and an HMAC
# over both plus the user's current password hash. Changing the password changes the hash,
# so a link works once, and every older link dies with it. The signing key is derived
# from CONTENT_FLOW_TOKEN_ENCRYPTION_KEY, so no new secret is needed.
RESET_LINK_MINUTES = 30
_RESET_GENERIC = "If an account exists for that email, a password reset link is on its way. Check your inbox and spam folder."
_RESET_INVALID = "This reset link is invalid or has expired. Request a new one."


def _reset_signature(user_id: str, expires: int, password_hash: str) -> str:
    key = os.environ.get("CONTENT_FLOW_TOKEN_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError("Configure CONTENT_FLOW_TOKEN_ENCRYPTION_KEY on the backend.")
    signing_key = hashlib.sha256(b"contentflow-password-reset:" + key.encode("utf-8")).digest()
    message = f"{user_id}|{expires}|{password_hash}".encode("utf-8")
    return hmac.new(signing_key, message, hashlib.sha256).hexdigest()


def password_reset_token(user_id: str, password_hash: str, now: Optional[datetime] = None) -> str:
    expires = int((now or datetime.now(timezone.utc)).timestamp()) + RESET_LINK_MINUTES * 60
    return f"{user_id}.{expires}.{_reset_signature(user_id, expires, password_hash)}"


@router.post("/api/auth/forgot-password", status_code=status.HTTP_202_ACCEPTED)
def forgot_password(payload: PasswordResetRequest, request: Request, background: BackgroundTasks) -> dict[str, str]:
    if not mailer.mail_is_configured():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Password reset email is not set up on this server yet. Contact your workspace administrator.")
    email = str(payload.email).strip().lower()
    too_many = "Too many reset requests. Please wait a while and try again."
    check_rate_limit("reset_ip", client_ip(request), env_int("CONTENT_FLOW_RESET_PER_IP_LIMIT", 10),
                     timedelta(hours=1), detail=too_many)
    # Per address too, so nobody can flood someone's inbox. Same answer either way.
    check_rate_limit("reset_email", email, env_int("CONTENT_FLOW_RESET_PER_EMAIL_LIMIT", 3),
                     timedelta(hours=1), detail=too_many)
    with connect_database() as connection:
        user = connection.execute(
            "SELECT id, full_name, password_hash FROM users WHERE email = ?", (email,),
        ).fetchone()
    if user is not None:
        link = f"{public_frontend_url()}/reset-password?token={password_reset_token(user['id'], user['password_hash'])}"
        # Sent after the response, so the reply time does not reveal whether the account exists.
        background.add_task(mailer.send_password_reset, email, user["full_name"], link, RESET_LINK_MINUTES)
        logger.info("Password reset requested for an existing account; sending the email.")
    else:
        # Server log only (never in the response): explains "no email arrived" to an admin.
        logger.info("Password reset requested for an email with no account; nothing sent.")
    return {"detail": _RESET_GENERIC}


@router.post("/api/auth/reset-password", status_code=status.HTTP_204_NO_CONTENT)
def reset_password(payload: PasswordResetConfirm, request: Request) -> Response:
    check_rate_limit("reset_confirm_ip", client_ip(request), env_int("CONTENT_FLOW_RESET_PER_IP_LIMIT", 10),
                     timedelta(minutes=15), detail="Too many attempts. Please wait a few minutes and try again.")
    try:
        user_id, expires_raw, signature = payload.token.split(".")
        expires = int(expires_raw)
    except ValueError as error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_RESET_INVALID) from error
    if expires < int(datetime.now(timezone.utc).timestamp()):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_RESET_INVALID)
    with connect_database() as connection:
        connection.lock_for_write()
        user = connection.execute("SELECT id, password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
        expected = _reset_signature(user_id, expires, user["password_hash"]) if user is not None else ""
        if user is None or not hmac.compare_digest(expected, signature):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_RESET_INVALID)
        connection.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                           (PASSWORD_HASHER.hash(payload.new_password), user_id))
        # Whoever knew the old password is signed out everywhere.
        connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
