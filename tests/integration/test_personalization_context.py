"""Profile data in native SDK context obeys the host personalization fence."""

import json
import uuid

import pytest
from eduagents_api.db import tenant_session
from eduagents_api.models import HarnessSession, LearnerInsight
from eduagents_api.profile_summary import ProfileContext
from eduagents_api.routers.chat_support import _direct_context_messages
from eduagents_core.gateway.base import ChatMessage, ChatRequest, ChatResult

from .conftest import requires_services
from .test_insights_flow import _register_login
from .test_memory_context import ExactMemory, answer_model, payload, runtime_for

pytestmark = requires_services
PROFILE = "此前画像个性化 PROFILE_SENTINEL"


@pytest.mark.parametrize("with_memory_service", [True, False])
async def test_disable_rebuilds_profile_only_sdk_context_and_spares_empty_context(client, with_memory_service):
    user, headers = await _register_login(client, "profile-native-context")
    model = answer_model()
    runtime = await runtime_for(client, ExactMemory({}) if with_memory_service else None, model)
    profile_thread, empty_thread = [runtime.thread_id("qa", user, str(uuid.uuid4())) for _ in range(2)]
    try:
        first = await runtime.run_task("qa", profile_thread, payload(
            user, profile_summary=PROFILE, profile_weak_points=["历史卡点"]))
        runtime.deps.gateway = answer_model()
        empty = await runtime.run_task("qa", empty_thread, payload(user))
        assert first.native_archive and empty.native_archive
        assert PROFILE in json.dumps([message.content for request in model.requests for message in request.messages], ensure_ascii=False)
        assert not first.state["_memory_dependencies"]
        legacy_thread = runtime.thread_id("qa", user, str(uuid.uuid4()))
        legacy_state = {key: value for key, value in empty.state.items() if key != "_profile_context_used"}
        async with tenant_session(user) as session:
            uid = uuid.UUID(user)
            unrelated_memory = LearnerInsight(tenant_id=uid, user_id=uid,
                                              source="chat_reflection", kind="confused", text="无关的长期观察")
            session.add(unrelated_memory)
            session.add(HarnessSession(thread_id=legacy_thread, user_id=uid, tenant_id=uid, kind="qa",
                                      state=legacy_state, dependency_tracking=True,
                                      native_session_id=empty.native_session_id, native_archive=empty.native_archive))
            await session.flush()
            memory_id = str(unrelated_memory.id)
        runtime.deps.gateway = answer_model()
        legacy_restored = await runtime.run_task("qa", legacy_thread, payload(user, "legacy", profile_summary=""))
        assert "_profile_context_used" not in legacy_restored.state
        assert (await client.delete(f"/api/profile/insights/{memory_id}", headers=headers)).status_code == 204
        async with tenant_session(user) as session:
            for thread in (profile_thread, empty_thread, legacy_thread):
                assert (await session.get(HarnessSession, thread)).context_generation == 1
        response = await client.post("/api/preferences/personalization", headers=headers, json={"enabled": False})
        assert response.status_code == 200, response.text
        async with tenant_session(user) as session:
            affected = await session.get(HarnessSession, profile_thread)
            untouched = await session.get(HarnessSession, empty_thread)
            persisted_generation = affected.context_generation
            legacy = await session.get(HarnessSession, legacy_thread)
            assert legacy.context_generation == 2 and not legacy.native_archive
            assert untouched.context_generation == 1
            assert untouched.native_archive == empty.native_archive
        runtime.deps.gateway = answer_model()
        empty_restored = await runtime.run_task("qa", empty_thread, payload(user, "second"))
        assert empty_restored.native_session_id == empty.native_session_id
        assert empty_restored.state["_context_generation"] == 1
        restored_model = answer_model()
        runtime.deps.gateway = restored_model
        restored = await runtime.run_task("qa", profile_thread, payload(
            user, "second", profile_summary="", profile_weak_points=[]))
        restored_messages = json.dumps([message.content for request in restored_model.requests for message in request.messages], ensure_ascii=False)
        assert PROFILE not in restored_messages, f"generation={persisted_generation}; native SDK restored revoked profile"
        assert restored.native_session_id != first.native_session_id
        assert restored.state["_context_generation"] == 2
        assert (await client.post("/api/preferences/personalization", headers=headers, json={"enabled": False})).status_code == 200
        async with tenant_session(user) as session:
            assert (await session.get(HarnessSession, legacy_thread)).context_generation == 2
            assert (await session.get(HarnessSession, profile_thread)).context_generation == 2
            assert (await session.get(HarnessSession, empty_thread)).context_generation == 1
    finally:
        await runtime.stop()


async def test_disable_rebuilds_direct_profile_sdk_context_without_memory_service(client):
    user, headers = await _register_login(client, "profile-direct-context")

    class DirectModel:
        def __init__(self, answer):
            self.answer, self.requests = answer, []

        async def chat(self, request):
            self.requests.append(request)
            return ChatResult(self.answer, "fake", request.tier.value, 1, 1, 0, 0, "stub")

    first_model = DirectModel(PROFILE)
    runtime = await runtime_for(client, None, first_model)
    thread = runtime.thread_id("chat", user, str(uuid.uuid4()))
    context = _direct_context_messages(ProfileContext(summary=PROFILE), [])
    try:
        first_request = ChatRequest(messages=(*context, ChatMessage("user", "hello")),
                                    user_id=user, tenant_id=user, request_id="first")
        _ = [item async for item in runtime.stream_chat(first_request, thread_id=thread,
                                                       current_context=context, profile_context_used=True)]
        first = await runtime.load_task(thread)
        assert first.native_archive and not first.state["_memory_dependencies"]
        assert (await client.post("/api/preferences/personalization", headers=headers, json={"enabled": False})).status_code == 200
        restored_model = DirectModel("second answer")
        runtime.deps.gateway = restored_model
        request = ChatRequest(messages=(ChatMessage("user", "next"),), user_id=user,
                              tenant_id=user, request_id="second")
        _ = [item async for item in runtime.stream_chat(request, thread_id=thread)]
        assert PROFILE not in json.dumps([message.content for request in restored_model.requests for message in request.messages], ensure_ascii=False)
        restored = await runtime.load_task(thread)
        assert restored.native_session_id != first.native_session_id
        material = [{"idx": 1, "text": "CURRENT_MATERIAL_SENTINEL"}]
        candidate = _direct_context_messages(ProfileContext(summary=PROFILE), material)
        without_profile = _direct_context_messages(ProfileContext(), material)
        request = ChatRequest(messages=(*candidate, ChatMessage("user", "last")), user_id=user,
                              tenant_id=user, request_id="third")
        _ = [item async for item in runtime.stream_chat(request, thread_id=thread, current_context=candidate,
                                                       profile_context_used=True, unpersonalized_context=without_profile)]
        candidate_messages = json.dumps([message.content for message in restored_model.requests[-1].messages], ensure_ascii=False)
        assert PROFILE not in candidate_messages and "CURRENT_MATERIAL_SENTINEL" in candidate_messages
    finally:
        await runtime.stop()
