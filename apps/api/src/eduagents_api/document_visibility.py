"""Batch, authoritative visibility checks for vector candidates."""

from __future__ import annotations

import uuid

from eduagents_core.vectorstore.base import SearchHit
from sqlalchemy import and_, or_, select

from .db import tenant_session
from .models import Chunk, Document, KnowledgeBase, OrgMember


def current_document_grant(viewer):
    user = uuid.UUID(str(viewer))
    membership = select(OrgMember.org_id).where(OrgMember.user_id == user,
        OrgMember.org_id == KnowledgeBase.tenant_id).exists()
    return or_(and_(KnowledgeBase.owner_type == "user", KnowledgeBase.tenant_id == user),
               and_(KnowledgeBase.owner_type == "org", membership))


async def cache_sources_current(user_id, kb_id, kb_version, citations, *, owner_ids=None):
    """Validate KB epoch, published sources and grants in one read snapshot."""
    if not citations:
        return False
    sources = {}
    for citation in citations:
        try:
            sources[uuid.UUID(citation["chunk_id"])] = str(citation["doc_id"])
        except (ValueError, TypeError, KeyError):
            return False
    if owner_ids is None:
        async with tenant_session(user_id) as session:
            organizations = tuple(str(value) for value in await session.scalars(
                select(OrgMember.org_id).where(OrgMember.user_id == uuid.UUID(str(user_id)))))
    else:
        organizations = tuple(str(value) for value in owner_ids if str(value) != str(user_id))
    async with tenant_session(user_id, org_ids=organizations) as session:
        rows = (await session.execute(select(Chunk.id, Chunk.doc_id).join(Document).join(
            KnowledgeBase, KnowledgeBase.id == Document.kb_id).where(
            Chunk.id.in_(sources), KnowledgeBase.id == uuid.UUID(str(kb_id)),
            KnowledgeBase.kb_version == kb_version, current_document_grant(user_id),
            Document.tenant_id == KnowledgeBase.tenant_id, Document.published_version > 0,
            Chunk.document_version == Document.published_version, Chunk.tenant_id == Document.tenant_id,
            Chunk.parent_id.isnot(None), Chunk.embedding_status == "done"))).all()
    return len(rows) == len(sources) and all(str(doc) == sources[identity] for identity, doc in rows)


async def validate_vector_candidates(tenant_id, kb_ids, hits, *, user_id=None):
    if not hits:
        return []
    owners = {str(value) for value in (tenant_id if isinstance(tenant_id, list) else [tenant_id])}
    courses = {str(value) for value in (kb_ids if isinstance(kb_ids, list) else [kb_ids])}
    candidates = {}
    for hit in hits:
        try:
            candidates[uuid.UUID(hit.id)] = hit
        except (ValueError, TypeError, AttributeError):
            continue
    if not owners or not courses or not candidates:
        return []
    viewer = str(user_id or sorted(owners)[0])
    organizations = owners - {viewer}
    # The supplied owner list only opens RLS read scope. The same SELECT also
    # checks current membership and KB ownership; it cannot grant authority.
    grant = current_document_grant(viewer) if user_id is not None else True
    async with tenant_session(viewer, org_ids=tuple(organizations)) as session:
        rows = (await session.execute(select(Chunk, Document.kb_id, Document.published_version).join(
            Document, Document.id == Chunk.doc_id,
        ).join(KnowledgeBase, KnowledgeBase.id == Document.kb_id).where(Chunk.id.in_(candidates), Chunk.parent_id.isnot(None),
                Chunk.tenant_id == Document.tenant_id,
                Document.tenant_id.in_([uuid.UUID(owner) for owner in owners]),
                Document.tenant_id == KnowledgeBase.tenant_id, grant,
                Document.kb_id.in_([uuid.UUID(course) for course in courses]),
                Document.published_version > 0,
                Chunk.document_version == Document.published_version,
                Chunk.embedding_status == "done"))).all()
    valid = {}
    for chunk, course, publication in rows:
        hit = candidates[chunk.id]
        payload = hit.payload or {}
        if (str(chunk.doc_id) != str(payload.get("doc_id"))
                or str(course) != str(payload.get("kb_id"))
                or str(chunk.tenant_id) != str(payload.get("tenant_id"))
                or chunk.text != payload.get("text")
                or chunk.heading_path != (payload.get("heading_path") or "")
                or payload.get("document_version", publication) != publication):
            continue
        valid[hit.id] = SearchHit(hit.id, hit.score, {**payload, "text": chunk.text,
            "heading_path": chunk.heading_path, "parent_id": str(chunk.parent_id),
            "page_start": chunk.page_start, "page_end": chunk.page_end,
            "document_version": publication})
    return [valid[hit.id] for hit in hits if hit.id in valid]
