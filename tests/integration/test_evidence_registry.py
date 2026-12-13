"""Actual PG checks for current child content, tenant/KB scope and version."""

import uuid

from eduagents_api.db import tenant_session
from eduagents_api.harness_runtime import validate_evidence
from eduagents_api.models import Chunk, Document
from eduagents_worker.ingestion import ingest_document
from sqlalchemy import update

from .conftest import requires_services
from .test_rag_e2e import _CALCULUS_MD, _register_login

pytestmark = requires_services


async def test_registry_source_validation_rejects_foreign_scope_version_and_deleted_documents(
    client,
):
    tenant, headers = await _register_login(client)
    other, _ = await _register_login(client)
    response = await client.post(
        "/api/kb", json={"name": "证据测试", "subject": "math"}, headers=headers
    )
    kb = response.json()["id"]
    response = await client.post(
        f"/api/kb/{kb}/documents",
        files={"file": ("source.md", _CALCULUS_MD.encode(), "text/markdown")},
        headers=headers,
    )
    doc = response.json()["id"]
    assert await ingest_document({}, tenant, doc) == "ready"
    chunks = (await client.get(f"/api/kb/{kb}/documents/{doc}/chunks", headers=headers)).json()
    child = next(row for row in chunks if row["parent_id"])
    item = {
        "chunk_id": child["id"],
        "doc_id": doc,
        "kb_id": kb,
        "tenant_id": tenant,
        "text": child["text"],
        "heading_path": child["heading_path"],
        "document_version": 1,
    }
    state = {"tenant_id": tenant, "user_id": tenant, "kb_id": kb}
    assert (await validate_evidence(state, [item]))[0]["chunk_id"] == child["id"]
    assert await validate_evidence({**state, "tenant_id": other, "user_id": other}, [item]) == []
    assert await validate_evidence({**state, "kb_id": str(uuid.uuid4())}, [item]) == []
    assert await validate_evidence(state, [{**item, "text": "伪造原文"}]) == []
    async with tenant_session(tenant) as session:
        await session.execute(
            update(Document).where(Document.id == uuid.UUID(doc)).values(version=2)
        )
    # Starting a rebuild does not withdraw the last complete publication.
    assert await validate_evidence(state, [item])
    assert await validate_evidence(state, [{**item, "document_version": 2}]) == []
    async with tenant_session(tenant) as session:
        await session.execute(update(Document).where(Document.id == uuid.UUID(doc)).values(published_version=2))
        await session.execute(update(Chunk).where(Chunk.doc_id == uuid.UUID(doc)).values(document_version=2))
    assert await validate_evidence(state, [item]) == []
    current = {**item, "document_version": 2}
    assert await validate_evidence(state, [current])
    assert (
        await client.delete(f"/api/kb/{kb}/documents/{doc}", headers=headers)
    ).status_code == 204
    assert await validate_evidence(state, [current]) == []


async def test_registry_history_does_not_keep_a_revoked_organization_grant(client):
    from .test_org_kb import _register_login as register
    from .test_org_kb import _upload_and_ingest

    admin, admin_headers, _ = await register(client, "evidence-admin")
    member, member_headers, _ = await register(client, "evidence-member")
    response = await client.post("/api/orgs", json={"name": "证据授权测试"}, headers=admin_headers)
    org, code = response.json()["id"], response.json()["invite_code"]
    assert (await client.post("/api/orgs/join", json={"invite_code": code}, headers=member_headers)).status_code == 200
    response = await client.post(f"/api/orgs/{org}/kb", json={"name": "教材", "subject": "math"}, headers=admin_headers)
    kb = response.json()["id"]
    doc = await _upload_and_ingest(client, admin_headers, kb, org, "source.md", _CALCULUS_MD)
    rows = (await client.get(f"/api/kb/{kb}/documents/{doc}/chunks", headers=member_headers)).json()
    child = next(row for row in rows if row["parent_id"])
    item = {"chunk_id": child["id"], "doc_id": doc, "kb_id": kb, "tenant_id": org,
            "text": child["text"], "heading_path": child["heading_path"]}
    state = {"tenant_id": member, "user_id": member, "owner_ids": [org], "kb_ids": [kb]}
    assert (await validate_evidence(state, [item]))[0]["chunk_id"] == child["id"]
    response = await client.delete(f"/api/orgs/{org}/members/{member}", headers=admin_headers)
    assert response.status_code == 204
    assert await validate_evidence(state, [item]) == []
