"""Real PostgreSQL course metadata and explicit chat folder assignment."""

import uuid

from .conftest import requires_services
from .test_chat_session_courses import seed_sessions

pytestmark = requires_services


async def test_move_preserves_messages_sources_and_runtime_and_survives_reload(client):
    from eduagents_api.db import tenant_session
    from eduagents_api.models import HarnessSession

    owner, headers, foreign, normal, tutor, java, python, generic = await seed_sessions(client)
    path = f"/api/chat/sessions/{normal}/course"
    history = (await client.get(f"/api/chat/sessions/{normal}/messages", headers=headers)).json()
    # A native context is retained: organizing a folder grants no extra sources.
    async with tenant_session(owner) as session:
        row = HarnessSession(thread_id=f"qa:{owner}:{normal}", tenant_id=uuid.UUID(owner),
                             user_id=uuid.UUID(owner), kind="qa", state={"query": "original"},
                             native_session_id="opaque", native_archive={"opaque": "untouched"})
        session.add(row)
    moved = await client.patch(path, headers=headers, json={"kb_id": java})
    assert moved.status_code == 200, moved.text
    assert moved.json()["courses"] == [{"id": java, "name": "Java"}]
    assert moved.json()["current_kb_ids"] == [python] and moved.json()["course_assigned"]
    reloaded = {r["id"]: r for r in (await client.get("/api/chat/sessions", headers=headers)).json()}
    assert reloaded[normal]["courses"] == [{"id": java, "name": "Java"}]
    assert (await client.get(f"/api/chat/sessions/{normal}/messages", headers=headers)).json() == history
    async with tenant_session(owner) as session:
        row = await session.get(HarnessSession, f"qa:{owner}:{normal}")
        assert row.native_archive == {"opaque": "untouched"} and row.state == {"query": "original"}
    assert (await client.patch(path, headers=foreign, json={"kb_id": python})).status_code == 404
    missing = await client.patch(path, headers=headers, json={"kb_id": str(uuid.uuid4())})
    assert missing.status_code == 404
    removed = await client.patch(path, headers=headers, json={"kb_id": None})
    assert removed.status_code == 200 and removed.json()["courses"] == []
    assert removed.json()["current_kb_ids"] == [python]
    # Tutor can be grouped without modifying its learning receipts or content.
    assert (await client.patch(f"/api/chat/sessions/{tutor}/course", headers=headers, json={"kb_id": python})).status_code == 200
    assert (await client.patch(f"/api/chat/sessions/{generic}/course", headers=headers, json={"kb_id": java})).status_code == 200


async def test_course_edit_keeps_corpus_versions_and_refreshes_conversation_names(client):
    from eduagents_api.db import tenant_session
    from eduagents_api.models import KnowledgeBase

    owner, headers, foreign, normal, _, java, _, _ = await seed_sessions(client)
    async with tenant_session(owner) as session:
        course = await session.get(KnowledgeBase, uuid.UUID(java))
        version, config = course.kb_version, dict(course.config_json)
    await client.patch(f"/api/chat/sessions/{normal}/course", headers=headers, json={"kb_id": java})
    update = await client.patch(f"/api/kb/{java}", headers=headers, json={"name": " 高等数学 ", "subject": " math "})
    assert update.status_code == 200 and update.json()["name"] == "高等数学"
    assert update.json()["kb_version"] == version and update.json()["subject"] == "math"
    assert (await client.patch(f"/api/kb/{java}", headers=foreign, json={"name": "forbidden", "subject": "general"})).status_code == 404
    assert (await client.patch(f"/api/kb/{java}", headers=headers, json={"name": "   ", "subject": "general"})).status_code == 422
    rows = {r["id"]: r for r in (await client.get("/api/chat/sessions", headers=headers)).json()}
    assert rows[normal]["courses"] == [{"id": java, "name": "高等数学"}]
    async with tenant_session(owner) as session:
        course = await session.get(KnowledgeBase, uuid.UUID(java))
        assert course.config_json == config and course.kb_version == version
    # Deleting an explicitly selected course removes the folder, not chats.
    assert (await client.delete(f"/api/kb/{java}", headers=headers)).status_code == 204
    rows = {r["id"]: r for r in (await client.get("/api/chat/sessions", headers=headers)).json()}
    assert rows[normal]["courses"] == [] and rows[normal]["course_assigned"]
    assert len((await client.get(f"/api/chat/sessions/{normal}/messages", headers=headers)).json()) == 2


async def test_current_course_permission_filters_explicit_assignments(client):

    _, headers, foreign, normal, _, _, _, _ = await seed_sessions(client)
    response = await client.post("/api/kb", headers=foreign, json={"name": "private course", "subject": "general"})
    assert response.status_code == 201
    course_id = response.json()["id"]
    moved = await client.patch(f"/api/chat/sessions/{normal}/course", headers=headers, json={"kb_id": course_id})
    assert moved.status_code == 404 and "private course" not in moved.text


async def test_course_pagination_finds_older_chats_outside_the_recent_global_list(client):
    from datetime import UTC, datetime, timedelta

    from eduagents_api.db import tenant_session
    from eduagents_api.models import ChatSession

    owner, headers, foreign, normal, tutor, java, _, _ = await seed_sessions(client)
    ids = set()
    async with tenant_session(owner) as session:
        for index in range(55):
            row = ChatSession(tenant_id=uuid.UUID(owner), user_id=uuid.UUID(owner),
                title=f"课程历史 {index}", course_id=uuid.UUID(java), course_assigned=True,
                updated_at=datetime(2020, 1, 1, tzinfo=UTC)+timedelta(seconds=index))
            session.add(row)
            await session.flush()
            ids.add(str(row.id))
        session.add_all([ChatSession(tenant_id=uuid.UUID(owner), user_id=uuid.UUID(owner), title=f"近期通用 {index}") for index in range(110)])
    recent = (await client.get("/api/chat/sessions", headers=headers)).json()
    assert not ids.intersection(row["id"] for row in recent)
    first = await client.get("/api/chat/sessions", params={"course_id": java, "limit": 51}, headers=headers)
    assert first.status_code == 200, first.text
    first = first.json()
    second = (await client.get("/api/chat/sessions", params={"course_id": java, "limit": 51,
        "before": first[49]["updated_at"], "before_id": first[49]["id"]}, headers=headers)).json()
    fetched = [row["id"] for row in first[:50]+second]
    assert len(fetched) == len(set(fetched)) and ids <= set(fetched)
    assert normal in fetched and tutor in fetched
    detail = await client.get(f"/api/chat/sessions/{next(iter(ids))}", headers=headers)
    assert detail.status_code == 200 and detail.json()["courses"] == [{"id": java, "name": "Java"}]
    assert (await client.get(f"/api/chat/sessions/{next(iter(ids))}", headers=foreign)).status_code == 404
    assert (await client.get("/api/chat/sessions", params={"course_id": java}, headers=foreign)).status_code == 404


async def test_shared_course_reader_can_group_own_chats_but_only_admin_edits_course(client):
    from eduagents_api.db import tenant_session
    from eduagents_api.models import ChatSession

    from .test_org_kb import _register_login

    admin, admin_headers, _ = await _register_login(client, "workspace-admin")
    member, member_headers, _ = await _register_login(client, "workspace-member")
    _, outsider_headers, _ = await _register_login(client, "workspace-outsider")
    org = (await client.post("/api/orgs", headers=admin_headers, json={"name": "共享课程"})).json()
    assert (await client.post("/api/orgs/join", headers=member_headers, json={"invite_code": org["invite_code"]})).status_code == 200
    created = await client.post(f"/api/orgs/{org['id']}/kb", headers=admin_headers, json={"name": "原课程", "subject": "general"})
    assert created.status_code == 201
    kb = created.json()["id"]
    async with tenant_session(member) as session:
        chat = ChatSession(tenant_id=uuid.UUID(member), user_id=uuid.UUID(member), title="成员自有对话")
        session.add(chat)
        await session.flush()
        sid = str(chat.id)
    assert (await client.patch(f"/api/chat/sessions/{sid}/course", headers=member_headers, json={"kb_id": kb})).status_code == 200
    assert (await client.patch(f"/api/kb/{kb}", headers=member_headers, json={"name": "无权修改", "subject": "general"})).status_code == 403
    assert (await client.patch(f"/api/kb/{kb}", headers=outsider_headers, json={"name": "无权修改", "subject": "general"})).status_code == 404
    assert (await client.patch(f"/api/kb/{kb}", headers=admin_headers, json={"name": "新课程", "subject": "general"})).status_code == 200
    read = await client.get(f"/api/chat/sessions/{sid}", headers=member_headers)
    assert read.json()["courses"] == [{"id": kb, "name": "新课程"}]
    assert (await client.delete(f"/api/orgs/{org['id']}/members/{member}", headers=admin_headers)).status_code == 204
    read = await client.get(f"/api/chat/sessions/{sid}", headers=member_headers)
    assert read.status_code == 200 and read.json()["courses"] == []
    assert "新课程" not in read.text


async def test_existing_schema_upgrade_preserves_chat_content_and_old_writer_defaults(client):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from eduagents_core.config import get_settings
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    _, headers, _, normal, _, _, _, _ = await seed_sessions(client)
    engine = create_async_engine(get_settings().migration_database_url, poolclass=NullPool)
    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            original = await connection.scalar(text("SELECT (to_jsonb(s)-'course_id'-'course_assigned')::text FROM chat_sessions s WHERE id=:id"), {"id": uuid.UUID(normal)})
            await connection.execute(text("ALTER TABLE chat_sessions DROP CONSTRAINT fk_chat_sessions_course_id"))
            await connection.execute(text("ALTER TABLE chat_sessions DROP COLUMN course_id, DROP COLUMN course_assigned"))

            def migrate(sync_connection):
                path = Path(__file__).parents[2] / "alembic/versions/0053_chat_course_assignment.py"
                spec = importlib.util.spec_from_file_location("course_upgrade", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                with Operations.context(MigrationContext.configure(sync_connection)):
                    module.upgrade()

            await connection.run_sync(migrate)
            current = await connection.scalar(text("SELECT (to_jsonb(s)-'course_id'-'course_assigned')::text FROM chat_sessions s WHERE id=:id"), {"id": uuid.UUID(normal)})
            assert current == original
            assert (await connection.execute(text("SELECT course_id,course_assigned FROM chat_sessions WHERE id=:id"), {"id": uuid.UUID(normal)})).one() == (None, False)
            # The previous application can keep writing its original columns.
            inserted = await connection.execute(text("""INSERT INTO chat_sessions (id,tenant_id,user_id,title)
                SELECT :new_id,tenant_id,user_id,'old writer' FROM chat_sessions WHERE id=:id
                RETURNING course_id,course_assigned"""), {"id": uuid.UUID(normal), "new_id": uuid.uuid4()})
            assert inserted.one() == (None, False)
        finally:
            await transaction.rollback()
    await engine.dispose()
    assert (await client.get(f"/api/chat/sessions/{normal}", headers=headers)).status_code == 200
