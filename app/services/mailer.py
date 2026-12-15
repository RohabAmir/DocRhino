"""
Transactional email: workspace invitations, password resets and sign-up
confirmations, in one branded layout.

Three transports, picked from the environment in this order:
  GMAIL_* (OAuth)       Gmail's HTTPS API; works where SMTP ports are blocked
  RESEND_API_KEY        Resend's HTTP API (https://resend.com)
  SMTP_HOST (+ user)    any SMTP server: Resend, Postmark, SES, Gmail, ...
With none set, email is off: invite links are shown in the app for the
admin to share, and Supabase Auth sends its own reset/confirmation emails.
"""

import asyncio
import base64
import html
import logging
import pathlib
import smtplib
import ssl
import time
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
from typing import Optional

import httpx

from ..core.config import settings

logger = logging.getLogger(__name__)

LOGO_PATH = pathlib.Path(__file__).resolve().parents[2] / "static" / "brand" / "email-logo.png"
LOGO_CID = "docrhino-logo"
BRAND = "#B100CD"
INK = "#0f1b3d"


def _gmail_api_enabled() -> bool:
    return bool(settings.gmail_client_id and settings.gmail_client_secret and settings.gmail_refresh_token)


def enabled() -> bool:
    return bool(_gmail_api_enabled() or settings.resend_api_key or settings.smtp_host)


@dataclass
class Email:
    to: str
    subject: str
    html: str
    text: str


# --------------------------------------------------------------------------- layout

def _e(value: str) -> str:
    return html.escape(value or "", quote=True)


def _layout(*, preheader: str, heading: str, body_html: str, button: str, link: str,
            footnote: str) -> str:
    """Table-based HTML that renders in Gmail, Outlook and Apple Mail."""
    year_line = "DocRhino · Answers from your team's documents"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><meta name="supported-color-schemes" content="light">
<title>{_e(heading)}</title></head>
<body style="margin:0;padding:0;background:#f4f1ea;">
<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;">{_e(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f1ea;">
<tr><td align="center" style="padding:36px 16px;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;">
    <tr><td align="center" style="padding:0 0 22px;">
      <table role="presentation" cellpadding="0" cellspacing="0"><tr>
        <td style="vertical-align:middle;"><img src="cid:{LOGO_CID}" width="52" height="52" alt="DocRhino"
          style="display:block;border:0;border-radius:13px;"></td>
        <td style="vertical-align:middle;padding-left:12px;font-family:Inter,'Segoe UI',Arial,sans-serif;
          font-size:22px;font-weight:800;letter-spacing:-0.4px;color:{INK};">Doc<span style="color:{BRAND};">Rhino</span></td>
      </tr></table>
    </td></tr>
    <tr><td style="background:#ffffff;border-radius:18px;border:1px solid #e6e1d6;overflow:hidden;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
        <tr><td style="height:5px;line-height:5px;font-size:0;background:{BRAND};
          background-image:linear-gradient(90deg,#6d28d9,{BRAND});">&nbsp;</td></tr>
        <tr><td style="padding:36px 40px 34px;font-family:Inter,'Segoe UI',Arial,sans-serif;color:{INK};">
          <h1 style="margin:0 0 16px;font-size:23px;line-height:1.35;font-weight:700;letter-spacing:-0.3px;">{heading}</h1>
          {body_html}
          <table role="presentation" cellpadding="0" cellspacing="0" style="margin:30px 0 26px;"><tr>
            <td style="border-radius:11px;background:{BRAND};">
              <a href="{_e(link)}" target="_blank" style="display:inline-block;padding:14px 28px;font-size:15px;
                font-weight:600;color:#ffffff;text-decoration:none;border-radius:11px;">{_e(button)}</a></td>
          </tr></table>
          <p style="margin:0 0 6px;font-size:13px;line-height:1.6;color:#6b7280;">
            If the button doesn't work, paste this link into your browser:</p>
          <p style="margin:0;font-size:12.5px;line-height:1.5;word-break:break-all;">
            <a href="{_e(link)}" style="color:{BRAND};text-decoration:underline;">{_e(link)}</a></p>
        </td></tr>
        <tr><td style="padding:18px 40px 22px;border-top:1px solid #eee9df;background:#faf8f4;
          font-family:Inter,'Segoe UI',Arial,sans-serif;font-size:12.5px;line-height:1.6;color:#6b7280;">{footnote}</td></tr>
      </table>
    </td></tr>
    <tr><td align="center" style="padding:20px 0 0;font-family:Inter,'Segoe UI',Arial,sans-serif;
      font-size:12px;color:#9a948a;">{_e(year_line)}</td></tr>
  </table>
</td></tr></table>
</body></html>"""


def _p(text: str) -> str:
    return f'<p style="margin:0 0 14px;font-size:15px;line-height:1.65;color:#374151;">{text}</p>'


def _facts(rows) -> str:
    cells = "".join(
        f'<tr><td style="padding:10px 16px;font-size:13.5px;color:#6b7280;border-top:1px solid #eee9df;">{_e(k)}</td>'
        f'<td align="right" style="padding:10px 16px;font-size:13.5px;font-weight:600;color:{INK};'
        f'border-top:1px solid #eee9df;">{_e(v)}</td></tr>' for k, v in rows)
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:22px 0 0;'
            f'border:1px solid #eee9df;border-radius:12px;border-collapse:separate;background:#faf8f4;">'
            f'{cells.replace("border-top:1px solid #eee9df;", "", 2)}</table>')


ROLE_TEXT = {"admin": "Admin: manage members, keys and settings",
             "member": "Member: upload documents and ask questions",
             "viewer": "Viewer: read documents and ask questions"}


# --------------------------------------------------------------------------- templates

def invitation_email(to: str, workspace: str, inviter: str, role: str, link: str,
                     has_account: bool, expires_days: int = 7) -> Email:
    w, i = _e(workspace), _e(inviter)
    if has_account:
        steps = _p("Click the button below and <b>sign in with this email address</b> "
                   f"(<b>{_e(to)}</b>). You'll join <b>{w}</b> straight away.")
        button = "Sign in & join workspace"
        steps_text = f"Open the link and sign in with {to}. You'll join {workspace} straight away."
    else:
        steps = _p("Click the button below, then <b>create your password</b>. Your account uses this "
                   f"email address (<b>{_e(to)}</b>), and you'll land in <b>{w}</b> as soon as it's set up. "
                   "It takes less than a minute.")
        button = "Accept invitation & create password"
        steps_text = (f"Open the link and create your password. Your account uses {to}, and you'll "
                      f"land in {workspace} right after.")
    body = (_p(f"<b>{i}</b> invited you to join the <b>{w}</b> workspace on DocRhino.")
            + _p("DocRhino answers questions from your team's documents, with a citation to the exact "
                 "page for every answer.")
            + steps
            + _facts([("Workspace", workspace), ("Invited by", inviter), ("Your role", ROLE_TEXT.get(role, role)),
                      ("Sign-in email", to)]))
    foot = (f"This invitation is for {_e(to)} only, works once and expires in {expires_days} days. "
            "If you weren't expecting it, you can safely ignore this email.")
    text = (f"{inviter} invited you to join the {workspace} workspace on DocRhino.\n\n{steps_text}\n\n"
            f"Accept the invitation: {link}\n\nRole: {ROLE_TEXT.get(role, role)}\n\n"
            f"This invitation is for {to} only, works once and expires in {expires_days} days. "
            "If you weren't expecting it, ignore this email.")
    return Email(to, f"{inviter} invited you to {workspace} on DocRhino",
                 _layout(preheader=f"Join {workspace} on DocRhino. {('Sign in' if has_account else 'Create your password')} to get started.",
                         heading=f"You're invited to join {w}", body_html=body, button=button, link=link,
                         footnote=foot), text)


def password_reset_email(to: str, link: str, name: Optional[str] = None) -> Email:
    hello = f"Hi {_e(name)}," if name else "Hi,"
    body = (_p(hello)
            + _p(f"We received a request to reset the password for your DocRhino account (<b>{_e(to)}</b>). "
                 "Click the button below to choose a new one.")
            + _p("For your security, this link works once and expires in <b>1 hour</b>."))
    foot = ("Didn't ask for this? You can ignore this email; your password won't change. "
            "If you keep getting these, someone may be entering your address by mistake.")
    text = (f"{'Hi ' + name + ',' if name else 'Hi,'}\n\nReset the password for your DocRhino account ({to}):\n"
            f"{link}\n\nThis link works once and expires in 1 hour. If you didn't ask for this, ignore this email.")
    return Email(to, "Reset your DocRhino password",
                 _layout(preheader="Choose a new password for your DocRhino account.",
                         heading="Reset your password", body_html=body, button="Choose a new password",
                         link=link, footnote=foot), text)


def confirm_signup_email(to: str, link: str, name: Optional[str] = None) -> Email:
    hello = f"Welcome, {_e(name)}!" if name else "Welcome!"
    body = (_p(hello)
            + _p(f"Confirm your email address (<b>{_e(to)}</b>) to finish creating your DocRhino account. "
                 "You'll be signed in and can create your first workspace right away.")
            + _p("This link works once and expires in <b>24 hours</b>."))
    foot = "Didn't create a DocRhino account? You can ignore this email; no account is activated without it."
    text = (f"{'Welcome, ' + name + '!' if name else 'Welcome!'}\n\nConfirm your email address ({to}) to finish "
            f"creating your DocRhino account:\n{link}\n\nThis link works once and expires in 24 hours.")
    return Email(to, "Confirm your email for DocRhino",
                 _layout(preheader="One click to finish setting up your DocRhino account.",
                         heading="Confirm your email", body_html=body, button="Confirm email & sign in",
                         link=link, footnote=foot), text)


# --------------------------------------------------------------------------- transports

def _logo() -> bytes:
    return LOGO_PATH.read_bytes()


async def _send_resend(msg: Email) -> None:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post("https://api.resend.com/emails", json={
            "from": settings.email_from, "to": [msg.to], "subject": msg.subject,
            "html": msg.html, "text": msg.text,
            "attachments": [{"filename": "docrhino.png", "content": base64.b64encode(_logo()).decode(),
                             "content_type": "image/png", "content_id": LOGO_CID}],
        }, headers={"Authorization": f"Bearer {settings.resend_api_key}"})
        if resp.status_code >= 400:
            raise RuntimeError(f"Resend {resp.status_code}: {resp.text[:300]}")


def _mime(msg: Email) -> EmailMessage:
    m = EmailMessage()
    name, addr = parseaddr(settings.email_from)
    m["From"] = formataddr((name, addr)) if addr else settings.email_from
    m["To"] = msg.to
    m["Subject"] = msg.subject
    m["Message-ID"] = make_msgid(domain=(addr.split("@")[-1] if "@" in addr else None))
    m.set_content(msg.text)
    m.add_alternative(msg.html, subtype="html")
    m.get_payload()[1].add_related(_logo(), maintype="image", subtype="png", cid=f"<{LOGO_CID}>",
                                   filename="docrhino.png")
    return m


_gmail_token = {"value": "", "expires_at": 0.0}


async def _send_gmail_api(msg: Email) -> None:
    async with httpx.AsyncClient(timeout=20) as client:
        if time.monotonic() > _gmail_token["expires_at"]:
            resp = await client.post("https://oauth2.googleapis.com/token", data={
                "client_id": settings.gmail_client_id, "client_secret": settings.gmail_client_secret,
                "refresh_token": settings.gmail_refresh_token, "grant_type": "refresh_token"})
            if resp.status_code >= 400:
                raise RuntimeError(f"Gmail sign-in failed ({resp.status_code}): {resp.text[:200]}")
            body = resp.json()
            _gmail_token.update(value=body["access_token"],
                                expires_at=time.monotonic() + int(body.get("expires_in", 3600)) - 60)
        raw = base64.urlsafe_b64encode(_mime(msg).as_bytes()).decode()
        resp = await client.post("https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                                 json={"raw": raw}, headers={"Authorization": f"Bearer {_gmail_token['value']}"})
        if resp.status_code == 401:
            _gmail_token["expires_at"] = 0.0      # revoked early: sign in again next time
        if resp.status_code >= 400:
            raise RuntimeError(f"Gmail API {resp.status_code}: {resp.text[:300]}")


def _send_smtp_sync(msg: Email) -> None:
    m = _mime(msg)
    ctx = ssl.create_default_context()
    port = settings.smtp_port
    if port in (465, 2465):
        with smtplib.SMTP_SSL(settings.smtp_host, port, context=ctx, timeout=20) as s:
            if settings.smtp_user:
                s.login(settings.smtp_user, settings.smtp_password)
            s.send_message(m)
    else:
        with smtplib.SMTP(settings.smtp_host, port, timeout=20) as s:
            s.starttls(context=ctx)
            if settings.smtp_user:
                s.login(settings.smtp_user, settings.smtp_password)
            s.send_message(m)


async def deliver(msg: Email) -> None:
    """Send one email; raises on failure. Tests replace this."""
    if _gmail_api_enabled():
        await _send_gmail_api(msg)
    elif settings.resend_api_key:
        await _send_resend(msg)
    elif settings.smtp_host:
        await asyncio.to_thread(_send_smtp_sync, msg)
    else:
        raise RuntimeError("Email is not configured.")


async def send(msg: Email) -> bool:
    """Send and report success; failures are logged, never raised."""
    if not enabled():
        return False
    try:
        await deliver(msg)
        logger.info("Email sent: %r", msg.subject)
        return True
    except Exception as e:
        logger.warning("Email to %s failed (%r): %s", msg.to.split("@")[-1], msg.subject, e)
        return False


async def send_invitation(to: str, workspace: str, inviter: str, role: str, link: str,
                          has_account: bool = False) -> bool:
    return await send(invitation_email(to, workspace, inviter, role, link, has_account))
