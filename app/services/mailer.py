"""
Invitation emails through Resend, when RESEND_API_KEY is set. Without it the
invite link is shown in the app for the admin to share; nothing breaks.
"""

import html
import logging

import httpx

from ..core.config import settings

logger = logging.getLogger(__name__)


def enabled() -> bool:
    return bool(settings.resend_api_key)


async def send_invitation(to: str, workspace: str, inviter: str, role: str, link: str) -> bool:
    if not enabled():
        return False
    w, i = html.escape(workspace), html.escape(inviter)
    body = f"""<div style="font-family:Inter,Arial,sans-serif;max-width:520px;margin:auto;padding:24px;color:#0f1b3d">
      <h2 style="margin:0 0 12px">Join {w} on DocRhino</h2>
      <p>{i} invited you to the <b>{w}</b> workspace as <b>{html.escape(role)}</b>.
      DocRhino answers questions from your team's documents, with citations to the exact page.</p>
      <p style="margin:28px 0"><a href="{html.escape(link)}" style="background:#B100CD;color:#fff;padding:12px 20px;
      border-radius:10px;text-decoration:none;font-weight:600">Accept invitation</a></p>
      <p style="color:#667;font-size:13px">This link expires in 7 days. If you weren't expecting it, ignore this email.</p></div>"""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post("https://api.resend.com/emails", json={
                "from": settings.email_from, "to": [to],
                "subject": f"{inviter} invited you to {workspace} on DocRhino", "html": body,
            }, headers={"Authorization": f"Bearer {settings.resend_api_key}"})
            resp.raise_for_status()
        return True
    except Exception as e:
        logger.warning("Invitation email failed: %s", e)
        return False
