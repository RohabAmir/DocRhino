"""Invitation emails, joining by invitation, password reset and sign-up confirmation."""

import re
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.core.config import settings
from app.services import mailer
from tests import mock_gotrue


@pytest.fixture
def outbox(monkeypatch):
    """Turn email on and capture what would be sent."""
    sent = []

    async def deliver(msg):
        sent.append(msg)

    monkeypatch.setattr(settings, "resend_api_key", "test-resend-key")
    monkeypatch.setattr(mailer, "deliver", deliver)
    return sent


def _link(msg, path):
    m = re.search(r"http://[^\s\"<]+" + re.escape(path) + r"[^\s\"<]*", msg.text)
    assert m, msg.text
    return m.group(0)


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


async def _invite(owner, email, role="member"):
    r = await owner.post(owner.ws("/invitations"), json={"email": email, "role": role})
    assert r.status_code == 201, r.text
    return r.json()


async def test_new_person_gets_email_and_joins_by_creating_a_password(make_session, outbox, app_ready):
    owner = await make_session(full_name="Rohab")
    inv = await _invite(owner, "Partner@Example.com")
    assert inv["emailed"] is True and inv["email_enabled"] is True

    [msg] = outbox
    assert msg.to == "partner@example.com"
    assert "Rohab invited you to Rohab's workspace" in msg.subject
    assert "create your password" in msg.text and "cid:docrhino-logo" in msg.html
    token = _link(msg, "/invite/").rsplit("/", 1)[1]

    guest = _client(app_ready)
    preview = (await guest.get(f"/api/v1/invitations/{token}")).json()
    assert preview["has_account"] is False and preview["email"] == "partner@example.com"

    r = await guest.post(f"/api/v1/invitations/{token}/register", json={"full_name": "Sara", "password": "short"})
    assert r.status_code == 422
    r = await guest.post(f"/api/v1/invitations/{token}/register",
                         json={"full_name": "Sara Khan", "password": "partner-pass-1"})
    assert r.status_code == 200, r.text
    assert r.json()["workspace_id"] == owner.workspace_id and r.json()["role"] == "member"

    # signed in straight away (cookies set), and a member of the workspace
    me = (await guest.get("/api/v1/me")).json()
    assert me["user"]["email"] == "partner@example.com"
    assert {w["id"]: w["role"] for w in me["workspaces"]}[owner.workspace_id] == "member"

    # the link is single use, and the password works for normal sign-in
    again = await _client(app_ready).post(f"/api/v1/invitations/{token}/register",
                                          json={"full_name": "X", "password": "another-pass-1"})
    assert again.status_code == 410
    r = await _client(app_ready).post("/auth/login", json={"email": "partner@example.com", "password": "partner-pass-1"})
    assert r.status_code == 200

    members = (await owner.get(owner.ws("/members"))).json()
    assert any(m["email"] == "partner@example.com" for m in members)


async def test_existing_user_is_told_to_sign_in(make_session, outbox, app_ready):
    owner = await make_session(full_name="Owner")
    existing = await make_session(full_name="Existing")
    outbox.clear()
    inv = await _invite(owner, existing.email)
    [msg] = outbox
    assert "sign in with this email address" in msg.html and "create your password" not in msg.text
    token = inv["link"].rsplit("/", 1)[1]
    assert (await existing.get(f"/api/v1/invitations/{token}")).json()["has_account"] is True
    r = await _client(app_ready).post(f"/api/v1/invitations/{token}/register",
                                      json={"full_name": "Imposter", "password": "whatever-123"})
    assert r.status_code == 409
    assert (await existing.post(f"/api/v1/invitations/{token}/accept")).status_code == 200


async def test_invite_without_email_configured_still_returns_link(make_session):
    owner = await make_session()
    inv = await _invite(owner, "someone@example.com")
    assert inv["emailed"] is False and inv["email_enabled"] is False and "/invite/" in inv["link"]


async def test_password_reset_by_email(anon, outbox, app_ready):
    mock_gotrue.create_user("forgetful@example.com", "old-password-1", "Forgetful Fran")
    r = await anon.post("/auth/forgot", json={"email": "Forgetful@example.com"})
    assert r.status_code == 200
    [msg] = outbox
    assert msg.subject == "Reset your DocRhino password" and "Hi Forgetful Fran" in msg.text
    link = _link(msg, "/auth/confirm")
    assert link.startswith(settings.public_url)            # our domain, not Supabase's
    q = parse_qs(urlparse(link).query)
    assert q["type"] == ["recovery"]

    # unknown addresses get the same answer and no email
    assert (await anon.post("/auth/forgot", json={"email": "nobody@example.com"})).status_code == 200
    assert len(outbox) == 1

    browser = _client(app_ready)
    r = await browser.post("/auth/verify", json={"token_hash": q["token_hash"][0], "type": "recovery"})
    assert r.status_code == 200, r.text
    r = await browser.post("/auth/password", json={"password": "new-password-2"})
    assert r.status_code == 200 and r.json()["email"] == "forgetful@example.com"
    # signed out afterwards: cookies cleared and the refresh token revoked
    assert (await browser.get("/api/v1/me")).status_code == 401
    assert (await browser.post("/auth/refresh")).status_code == 401

    # link is single use; old password no longer works, new one does
    again = await _client(app_ready).post("/auth/verify", json={"token_hash": q["token_hash"][0], "type": "recovery"})
    assert again.status_code == 400
    login = _client(app_ready)
    assert (await login.post("/auth/login", json={"email": "forgetful@example.com",
                                                  "password": "old-password-1"})).status_code == 400
    assert (await login.post("/auth/login", json={"email": "forgetful@example.com",
                                                  "password": "new-password-2"})).status_code == 200


async def test_signup_sends_branded_confirmation(anon, outbox, app_ready):
    r = await anon.post("/auth/signup", json={"email": "newbie@example.com", "password": "newbie-pass-1",
                                              "full_name": "New Bie", "next": "/app"})
    assert r.status_code == 200 and r.json()["status"] == "confirm_email"
    [msg] = outbox
    assert msg.subject == "Confirm your email for DocRhino"
    q = parse_qs(urlparse(_link(msg, "/auth/confirm")).query)
    assert q["next"] == ["/app"]

    # can't sign in until confirmed
    r = await anon.post("/auth/login", json={"email": "newbie@example.com", "password": "newbie-pass-1"})
    assert r.status_code == 400 and "confirm" in r.json()["detail"]

    r = await anon.post("/auth/verify", json={"token_hash": q["token_hash"][0], "type": q["type"][0]})
    assert r.status_code == 200
    me = (await anon.get("/api/v1/me")).json()
    assert me["user"]["email"] == "newbie@example.com" and len(me["workspaces"]) == 1

    # signing up again with a confirmed address is refused
    r = await _client(app_ready).post("/auth/signup", json={"email": "newbie@example.com",
                                                            "password": "newbie-pass-1", "full_name": "Again"})
    assert r.status_code == 400 and "already exists" in r.json()["detail"]


def test_email_content_is_escaped():
    msg = mailer.invitation_email("a@example.com", "<script>x</script>", "Eve <evil>", "member",
                                  "https://docrhino.app/invite/abc", has_account=False)
    assert "<script>" not in msg.html and "&lt;script&gt;" in msg.html and "Eve &lt;evil&gt;" in msg.html


async def test_gmail_api_transport(monkeypatch):
    """Gmail over HTTPS: token is fetched once, and the message is valid MIME with the logo inline."""
    import base64
    import email

    calls = []

    def handler(request):
        calls.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "at-1", "expires_in": 3600})
        return httpx.Response(200, json={"id": "m1"})

    real = httpx.AsyncClient
    monkeypatch.setattr(mailer.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler)))
    monkeypatch.setitem(mailer._gmail_token, "expires_at", 0.0)
    for k in ("gmail_client_id", "gmail_client_secret", "gmail_refresh_token"):
        monkeypatch.setattr(settings, k, "x")
    monkeypatch.setattr(settings, "smtp_host", "smtp.invalid")     # Gmail API wins over SMTP

    assert mailer.enabled()
    msg = mailer.password_reset_email("a@example.com", "https://docrhino.app/auth/confirm?x=1", "Ana")
    await mailer.deliver(msg)
    await mailer.deliver(msg)
    assert [c.url.host for c in calls] == ["oauth2.googleapis.com"] + ["gmail.googleapis.com"] * 2
    assert calls[1].headers["authorization"] == "Bearer at-1"
    import json
    parsed = email.message_from_bytes(base64.urlsafe_b64decode(json.loads(calls[1].content)["raw"]))
    assert parsed["To"] == "a@example.com" and parsed["Subject"] == msg.subject
    assert any(p.get("Content-ID") == "<docrhino-logo>" for p in parsed.walk())
