"""Authentication, roles, invitations, API keys and the audit trail."""

from app.auth.permissions import Perm, can, can_assign
from tests import mock_gotrue

DOC = b"Quarterly report. Revenue grew 12 percent to 4.2 million dollars in Q3."


# ---------------------------------------------------------------- auth

async def test_requires_sign_in(anon):
    r = await anon.get("/api/v1/me")
    assert r.status_code == 401


async def test_login_refresh_logout_cookie_flow(anon, app_ready):
    mock_gotrue.create_user("dana@example.com", "s3cret-pass", "Dana")
    r = await anon.post("/auth/login", json={"email": "dana@example.com", "password": "wrong"})
    assert r.status_code == 400 and "incorrect" in r.json()["detail"]

    r = await anon.post("/auth/login", json={"email": "Dana@Example.com", "password": "s3cret-pass"})
    assert r.status_code == 200
    set_cookie = r.headers.get_list("set-cookie")
    assert any(c.startswith("dr_at=") and "HttpOnly" in c and "SameSite=lax" in c for c in set_cookie)
    assert any(c.startswith("dr_rt=") and "Path=/auth" in c for c in set_cookie)
    assert (await anon.get("/api/v1/me")).status_code == 200

    assert (await anon.post("/auth/refresh")).status_code == 200
    assert (await anon.post("/auth/logout")).status_code == 200
    anon.cookies.clear()
    assert (await anon.get("/api/v1/me")).status_code == 401


async def test_forged_token_is_rejected(anon):
    import jwt
    forged = jwt.encode({"sub": "x", "role": "authenticated", "aud": "authenticated", "exp": 9999999999},
                        "not-the-key", algorithm="HS256")
    r = await anon.get("/api/v1/me", headers={"Authorization": f"Bearer {forged}"})
    assert r.status_code == 401


async def test_cross_site_cookie_post_is_blocked(make_session):
    ava = await make_session()
    r = await ava.post("/api/v1/workspaces", json={"name": "x"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = await ava.post("/api/v1/workspaces", json={"name": "Research"}, headers={"Origin": "http://testserver"})
    assert r.status_code == 201


# ---------------------------------------------------------------- roles

def test_permission_matrix():
    assert can("viewer", Perm.ASK) and not can("viewer", Perm.DOCS_WRITE)
    assert can("member", Perm.DOCS_WRITE) and not can("member", Perm.MEMBERS_MANAGE)
    assert can("admin", Perm.MEMBERS_MANAGE) and not can("admin", Perm.DELETE)
    assert can("owner", Perm.DELETE)
    assert can_assign("admin", "member", "viewer")
    assert not can_assign("admin", "member", "admin")
    assert not can_assign("admin", "owner", "member")
    assert can_assign("owner", "admin", "owner")


async def _invite_and_join(owner, guest, role="viewer"):
    r = await owner.post(owner.ws("/invitations"), json={"email": guest.email, "role": role})
    assert r.status_code == 201, r.text
    token = r.json()["link"].rsplit("/", 1)[1]
    r = await guest.post(f"/api/v1/invitations/{token}/accept")
    assert r.status_code == 200, r.text
    return token


async def test_invitation_flow_and_viewer_limits(make_session):
    ava = await make_session(full_name="Ava")
    ben = await make_session(full_name="Ben")
    doc = await ava.upload("q3.txt", DOC)

    r = await ava.post(ava.ws("/invitations"), json={"email": ben.email, "role": "viewer"})
    token = r.json()["link"].rsplit("/", 1)[1]
    preview = (await ben.get(f"/api/v1/invitations/{token}")).json()
    assert preview["role"] == "viewer" and preview["workspace"] == "Ava's workspace"
    assert (await ben.post(f"/api/v1/invitations/{token}/accept")).status_code == 200
    assert (await ben.post(f"/api/v1/invitations/{token}/accept")).status_code == 410  # single use

    me = (await ben.get("/api/v1/me")).json()
    assert {w["id"]: w["role"] for w in me["workspaces"]}[ava.workspace_id] == "viewer"

    # viewer: can read and ask, can't change anything
    assert (await ben.get(ava.ws("/documents"))).status_code == 200
    assert (await ben.post(ava.ws("/ask"), json={"question": "revenue growth?"})).status_code == 200
    assert (await ben.delete(ava.ws(f"/documents/{doc['id']}"))).status_code == 403
    r = await ben.post(ava.ws("/documents"), json={"filename": "x.txt", "size_bytes": 3})
    assert r.status_code == 403
    assert (await ben.get(ava.ws("/api-keys"))).status_code == 403
    assert (await ben.get(ava.ws("/audit-logs"))).status_code == 403
    assert (await ben.post(ava.ws("/invitations"), json={"email": "z@example.com"})).status_code == 403

    # promote to member: now uploads are allowed
    r = await ava.patch(ava.ws(f"/members/{ben.user_id}"), json={"role": "member"})
    assert r.status_code == 200
    assert (await ben.upload("notes.txt", b"Ben's meeting notes about hiring plans.", ava.workspace_id))["status"] == "ready"


async def test_invitation_is_bound_to_its_email(make_session):
    ava = await make_session()
    ben = await make_session()
    cara = await make_session()
    r = await ava.post(ava.ws("/invitations"), json={"email": ben.email, "role": "member"})
    token = r.json()["link"].rsplit("/", 1)[1]
    r = await cara.post(f"/api/v1/invitations/{token}/accept")
    assert r.status_code == 403 and ben.email in r.json()["detail"]


async def test_admins_cannot_escalate(make_session):
    ava = await make_session()
    ben = await make_session()
    cara = await make_session()
    await _invite_and_join(ava, ben, "member")
    await ava.patch(ava.ws(f"/members/{ben.user_id}"), json={"role": "admin"})
    await _invite_and_join(ava, cara, "viewer")
    # admin can manage viewers...
    assert (await ben.patch(ava.ws(f"/members/{cara.user_id}"), json={"role": "member"})).status_code == 200
    # ...but not create admins/owners or demote the owner
    assert (await ben.patch(ava.ws(f"/members/{cara.user_id}"), json={"role": "owner"})).status_code == 403
    assert (await ben.patch(ava.ws(f"/members/{ava.user_id}"), json={"role": "viewer"})).status_code == 403
    assert (await ben.post(ava.ws("/invitations"), json={"email": "x@example.com", "role": "admin"})).status_code == 403


async def test_last_owner_cannot_leave(make_session):
    ava = await make_session()
    r = await ava.delete(ava.ws(f"/members/{ava.user_id}"))
    assert r.status_code == 409
    r = await ava.patch(ava.ws(f"/members/{ava.user_id}"), json={"role": "admin"})
    assert r.status_code == 409


async def test_delete_workspace_requires_name(make_session):
    ava = await make_session()
    r = await ava.post("/api/v1/workspaces", json={"name": "Scratch"})
    wid = r.json()["id"]
    assert (await ava.delete(f"/api/v1/workspaces/{wid}", params={"confirm": "nope"})).status_code == 400
    assert (await ava.delete(f"/api/v1/workspaces/{wid}", params={"confirm": "Scratch"})).status_code == 200
    assert (await ava.get(f"/api/v1/workspaces/{wid}")).status_code == 404


# ---------------------------------------------------------------- API keys

async def test_api_key_is_scoped_to_its_workspace(make_session, anon):
    ava = await make_session()
    cara = await make_session()
    await ava.upload("q3.txt", DOC)
    r = await ava.post(ava.ws("/api-keys"), json={"name": "CI bot", "role": "viewer"})
    assert r.status_code == 201
    key = r.json()["key"]
    assert key.startswith("drk_")
    listed = (await ava.get(ava.ws("/api-keys"))).json()
    assert "key" not in listed[0] and listed[0]["prefix"] == key[:12]

    h = {"Authorization": f"Bearer {key}"}
    r = await anon.post(ava.ws("/ask"), json={"question": "How much did revenue grow?"}, headers=h)
    assert r.status_code == 200 and r.json()["citations"]
    assert (await anon.get(cara.ws("/documents"), headers=h)).status_code == 404
    assert (await anon.post(ava.ws("/documents"), json={"filename": "a.txt", "size_bytes": 1},
                            headers=h)).status_code == 403
    assert (await anon.post("/api/v1/workspaces", json={"name": "x"}, headers=h)).status_code == 403

    key_id = listed[0]["id"]
    assert (await ava.delete(ava.ws(f"/api-keys/{key_id}"))).status_code == 200
    assert (await anon.get(ava.ws("/documents"), headers=h)).status_code == 401


# ---------------------------------------------------------------- audit & usage

async def test_audit_log_records_who_did_what(make_session):
    ava = await make_session()
    doc = await ava.upload("q3.txt", DOC)
    await ava.post(ava.ws("/api-keys"), json={"name": "Zapier"})
    await ava.delete(ava.ws(f"/documents/{doc['id']}"))
    items = (await ava.get(ava.ws("/audit-logs"))).json()["items"]
    actions = [i["action"] for i in items]
    assert actions[:3] == ["document.deleted", "api_key.created", "document.uploaded"]
    assert "workspace.created" in actions
    assert items[0]["actor"] == "Test User" and items[0]["actor_label"] == ava.email
    assert items[0]["target"] == "q3.txt"


async def test_usage_counts_this_workspace_only(make_session):
    ava = await make_session()
    cara = await make_session()
    await ava.upload("q3.txt", DOC)
    await ava.post(ava.ws("/ask"), json={"question": "revenue?"})
    use = (await ava.get(ava.ws("/usage"))).json()
    assert use["usage"]["documents"] == 1 and use["usage"]["questions_this_month"] == 1
    assert use["plan"]["key"] == "free"
    other = (await cara.get(cara.ws("/usage"))).json()
    assert other["usage"]["documents"] == 0 and other["usage"]["questions_this_month"] == 0
