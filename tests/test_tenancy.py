"""Tenant isolation: one workspace can never see or touch another's data."""

import pytest
from psycopg import errors as pg_errors

from app.core.db import db, vector_literal
from tests.conftest import fake_vector

HANDBOOK = b"Acme travel policy. Employees may book economy class flights. Hotel limit is 180 dollars per night."
SECRET = b"Globex merger memo. The acquisition target is Initech at 42 dollars per share. Strictly confidential."


async def test_new_user_gets_a_workspace_as_owner(make_session):
    ava = await make_session(full_name="Ava Patel")
    me = (await ava.get("/api/v1/me")).json()
    assert me["user"]["email"] == ava.email
    assert len(me["workspaces"]) == 1
    ws = me["workspaces"][0]
    assert ws["role"] == "owner" and ws["name"] == "Ava's workspace"
    assert "workspace:delete" in ws["permissions"]


async def test_upload_index_and_ask_with_citations(make_session):
    ava = await make_session()
    doc = await ava.upload("travel-policy.txt", HANDBOOK)
    assert doc["status"] == "ready", doc
    assert doc["chunks"] >= 1 and doc["words"] > 10

    r = await ava.post(ava.ws("/ask"), json={"question": "What is the hotel limit per night?"})
    body = r.json()
    assert r.status_code == 200, body
    assert body["citations"], body
    assert body["sources"][0]["document_id"] == doc["id"]
    assert set(body["debug"]) >= {"embed_ms", "retrieve_ms", "generate_ms", "latency_ms"}


async def test_other_tenant_gets_404_everywhere(make_session):
    ava = await make_session()
    cara = await make_session()
    doc = await ava.upload("travel-policy.txt", HANDBOOK)

    # Cara can't open Ava's workspace or anything in it, by id or by path
    for path in ("", "/documents", f"/documents/{doc['id']}", "/stats", "/members", "/usage"):
        r = await cara.get(ava.ws(path))
        assert r.status_code == 404, (path, r.status_code, r.text)
    r = await cara.post(ava.ws("/ask"), json={"question": "hotel limit"})
    assert r.status_code == 404
    r = await cara.delete(ava.ws(f"/documents/{doc['id']}"))
    assert r.status_code == 404

    # Ava's document id inside Cara's own workspace path doesn't resolve either
    r = await cara.get(cara.ws(f"/documents/{doc['id']}"))
    assert r.status_code == 404
    r = await cara.delete(cara.ws(f"/documents/{doc['id']}"))
    assert r.status_code == 404


async def test_search_never_crosses_workspaces(make_session):
    ava = await make_session()
    cara = await make_session()
    await ava.upload("merger.txt", SECRET)
    await cara.upload("travel.txt", HANDBOOK)

    r = await cara.post(cara.ws("/ask"), json={"question": "What is the Initech acquisition price per share?"})
    body = r.json()
    assert all("merger" not in s["source"] for s in body["sources"]), body["sources"]
    assert all("Initech" not in s["text"] for s in body["sources"])


async def test_row_level_security_is_enforced_by_postgres(make_session):
    """Even raw SQL without a WHERE clause only sees the bound workspace."""
    ava = await make_session()
    cara = await make_session()
    await ava.upload("merger.txt", SECRET)

    async with db.tenant(cara.workspace_id) as cur:
        await cur.execute("SELECT count(*) AS n FROM docrhino.chunks")
        assert (await cur.fetchone())["n"] == 0
        await cur.execute("SELECT count(*) AS n FROM docrhino.documents")
        assert (await cur.fetchone())["n"] == 0
        await cur.execute("SELECT count(*) AS n FROM docrhino.workspaces")
        assert (await cur.fetchone())["n"] == 1

    async with db.tenant(ava.workspace_id) as cur:
        await cur.execute("SELECT count(*) AS n FROM docrhino.chunks")
        assert (await cur.fetchone())["n"] >= 1

    # Writing a row into another workspace is rejected by the policy
    with pytest.raises(pg_errors.InsufficientPrivilege):
        async with db.tenant(cara.workspace_id) as cur:
            await cur.execute(
                """INSERT INTO docrhino.queries (workspace_id, question, answered)
                   VALUES (%s, 'sneaky', false)""", (ava.workspace_id,))

    # And a chunk can't point at another workspace's document (composite FK)
    async with db.tenant(ava.workspace_id) as cur:
        await cur.execute("SELECT id FROM docrhino.documents LIMIT 1")
        ava_doc = (await cur.fetchone())["id"]
    with pytest.raises((pg_errors.ForeignKeyViolation, pg_errors.InsufficientPrivilege)):
        async with db.tenant(cara.workspace_id) as cur:
            await cur.execute(
                """INSERT INTO docrhino.chunks (workspace_id, document_id, ord, content, embedding)
                   VALUES (%s, %s, 999, 'x', %s::vector)""",
                (cara.workspace_id, ava_doc, vector_literal(fake_vector("x"))))


async def test_duplicate_upload_is_detected(make_session):
    ava = await make_session()
    first = await ava.upload("policy.txt", HANDBOOK)
    again = await ava.upload("policy-copy.txt", HANDBOOK)
    assert again["duplicate"] is True
    assert again["document"]["id"] == first["id"]
    # ...but another workspace may hold the same file
    cara = await make_session()
    assert (await cara.upload("policy.txt", HANDBOOK))["status"] == "ready"


async def test_delete_document_removes_chunks_and_file(make_session):
    ava = await make_session()
    doc = await ava.upload("policy.txt", HANDBOOK)
    r = await ava.delete(ava.ws(f"/documents/{doc['id']}"))
    assert r.status_code == 200
    async with db.tenant(ava.workspace_id) as cur:
        await cur.execute("SELECT count(*) AS n FROM docrhino.chunks")
        assert (await cur.fetchone())["n"] == 0
    assert (await ava.get(ava.ws(f"/documents/{doc['id']}"))).status_code == 404


async def test_garbage_ids_are_404_not_500(make_session):
    ava = await make_session()
    for path in ("/api/v1/workspaces/not-a-uuid", ava.ws("/documents/nope"), ava.ws("/members/nope")):
        r = await ava.get(path)
        assert r.status_code in (404, 405), (path, r.status_code)
