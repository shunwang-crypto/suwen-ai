import uuid
from datetime import UTC, datetime, timedelta

from eduagents_api.db import tenant_session
from eduagents_api.models import ChatMessage, ChatSession, HarnessSession, KnowledgeBase

from .conftest import requires_services
from .test_tenant_isolation import _register_login

pytestmark = requires_services


async def seed_sessions(client):
    user, headers = await _register_login(client)
    other, foreign_headers = await _register_login(client)
    async with tenant_session(other) as session:
        foreign = KnowledgeBase(tenant_id=uuid.UUID(other), name="foreign-secret-course", subject="test")
        session.add(foreign)
        await session.flush()
        foreign_id = foreign.id
    async with tenant_session(user) as session:
        uid = uuid.UUID(user)
        java = KnowledgeBase(tenant_id=uid, name="Java", subject="test")
        python = KnowledgeBase(tenant_id=uid, name="Python", subject="test")
        normal = ChatSession(tenant_id=uid, user_id=uid, title="多课程对话")
        generic = ChatSession(tenant_id=uid, user_id=uid, title="Java 字样不是课程归属")
        tutor = ChatSession(tenant_id=uid, user_id=uid, title="辅导", kind="tutor")
        session.add_all([java, python, normal, generic, tutor])
        await session.flush()
        now = datetime.now(UTC)
        session.add_all([
            ChatMessage(tenant_id=uid, session_id=normal.id, role="user", content="第一轮",
                        meta_json={"kb_ids": [str(java.id)]}, created_at=now-timedelta(seconds=1)),
            ChatMessage(tenant_id=uid, session_id=normal.id, role="user", content="第二轮",
                        meta_json={"kb_ids": [str(python.id), str(foreign_id), "bad"]}, created_at=now),
            HarnessSession(thread_id=f"tutor:{user}:{tutor.id}", tenant_id=uid, user_id=uid, kind="tutor",
                           state={"kb_id": str(java.id)})
        ])
        return user, headers, foreign_headers, str(normal.id), str(tutor.id), str(java.id), str(python.id), str(generic.id)


async def test_sessions_use_authorized_scope_and_restore_latest_course(client):
    _, headers, foreign_headers, normal, tutor, java, python, generic = await seed_sessions(client)
    response = await client.get("/api/chat/sessions", headers=headers)
    assert response.status_code == 200
    rows = {row["id"]: row for row in response.json()}
    assert {course["id"] for course in rows[normal]["courses"]} == {java, python}
    assert rows[normal]["current_kb_ids"] == [python]
    assert rows[tutor]["courses"] == [{"id": java, "name": "Java"}]
    assert rows[generic]["courses"] == []
    assert "foreign-secret-course" not in response.text
    assert (await client.get("/api/chat/sessions", headers=foreign_headers)).json() == []


async def test_renaming_preserves_tutor_classification_and_course_acl(client):
    _, headers, foreign_headers, _, tutor, java, _, _ = await seed_sessions(client)
    path = f"/api/chat/sessions/{tutor}"
    denied = await client.patch(path, headers=foreign_headers, json={"title": "foreign"})
    assert denied.status_code == 404
    response = await client.patch(path, headers=headers, json={"title": "新的辅导标题"})
    assert response.status_code == 200
    assert response.json()["kind"] == "tutor"
    assert response.json()["courses"] == [{"id": java, "name": "Java"}]
