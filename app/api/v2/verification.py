"""Optional email verification for accounts using the configured SMTP relay."""

import logging
import smtplib
import ssl
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from hashlib import sha256
from secrets import token_urlsafe
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Form, HTTPException, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select

from app.api.deps import DbSession
from app.core.config import get_settings
from app.models.user import User

router = APIRouter()
pages = APIRouter(include_in_schema=False)
logger = logging.getLogger(__name__)
TOKEN_AGE = timedelta(hours=1)
RESEND_INTERVAL = timedelta(minutes=2)


def _digest(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def _send(address: str, token: str) -> None:
    settings = get_settings()
    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = address
    message["Subject"] = "Verify your account"
    page = settings.website_url.rstrip("/") + "/verify-email"
    message.set_content(f"Open {page} and enter this code within one hour:\n\n{token}\n")
    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as relay:
            relay.starttls(context=ssl.create_default_context())
            if settings.smtp_username:
                relay.login(settings.smtp_username, settings.smtp_password)
            relay.send_message(message)
    except (OSError, smtplib.SMTPException):
        logger.warning("Verification email could not be delivered")


async def offer_verification(db: DbSession, user: User, tasks: BackgroundTasks) -> None:
    settings = get_settings()
    if not settings.email_verification_required or user.email_verified_at is not None:
        return
    token = token_urlsafe(32)
    user.email_verification_digest = _digest(token)
    user.email_verification_expires_at = datetime.now(UTC) + TOKEN_AGE
    await db.commit()
    tasks.add_task(_send, user.email, token)


@router.post("/email/resend", status_code=204)
async def resend(db: DbSession, tasks: BackgroundTasks, email: Annotated[str, Form(max_length=255)]) -> Response:
    if get_settings().email_verification_required:
        row = await db.scalar(select(User).where(func.lower(User.email) == email.strip().lower())
                              .order_by(User.id).limit(1).with_for_update())
        if row is not None and not row.is_restricted:
            expiry = row.email_verification_expires_at
            previous = expiry.replace(tzinfo=expiry.tzinfo or UTC) - TOKEN_AGE if expiry else None
            if previous is None or datetime.now(UTC) - previous >= RESEND_INTERVAL:
                await offer_verification(db, row, tasks)
    return Response(status_code=204)


@pages.get("/verify-email", response_class=HTMLResponse)
async def verification_form() -> HTMLResponse:
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>Verify email</title>'
        '<main><h1>Verify your email</h1><form method="post">'
        '<label for="code">Verification code</label> '
        '<input id="code" name="code" required maxlength="100" autocomplete="one-time-code"> '
        '<button type="submit">Verify</button></form></main></html>',
        headers={"Cache-Control": "no-store"},
    )


@pages.post("/verify-email", response_class=HTMLResponse)
async def verify_email(db: DbSession, code: Annotated[str, Form(min_length=20, max_length=100)]) -> HTMLResponse:
    user = await db.scalar(select(User).where(
        User.email_verification_digest == _digest(code.strip()),
        User.email_verification_expires_at > datetime.now(UTC),
    ).with_for_update())
    if user is None:
        raise HTTPException(422, "Verification code is invalid or expired")
    user.email_verified_at = datetime.now(UTC)
    user.email_verification_digest = None
    user.email_verification_expires_at = None
    return HTMLResponse("<!doctype html><title>Email verified</title><p>Email verified. You can sign in now.</p>",
                        headers={"Cache-Control": "no-store"})
