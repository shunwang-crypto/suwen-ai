"""Multi-query authorization, bounded context, retry state and restored tasks."""

import asyncio
import json

import pytest
from eduagents_core.education.qa import QuestionAnswerTools
from eduagents_core.gateway.base import GatewayError
from eduagents_core.harness.task import AgentTask, MemoryTaskStore, TaskRecord

from tests.unit.test_qa_tools import FakeGateway, FakeRetrieval, chunk, init_state, make_deps, rr


def tools_for(results, *, limit=2, validator=None):
    deps = make_deps(
        FakeGateway({"qa_verify_support": [json.dumps({"supported": True})] * 8}),
        FakeRetrieval(results),
    )
    deps.settings.retrieval_max_evidence_chunks = limit
    deps.validate_evidence = validator
    record = TaskRecord(init_state("原始问题", "kb"), "running")
    tools = QuestionAnswerTools(deps, record, lambda _: None)
    tools.prepare_turn()
    return tools, record, deps


async def test_new_correct_evidence_can_enter_a_full_active_set_without_score_mixing():
    tools, record, _ = tools_for(
        [
            rr([chunk("old-a", score=1000), chunk("old-b", score=999)]),
            rr([chunk("correct", "真正的依据", score=0.00001)]),
        ]
    )
    await tools.search_kb({"queries": ["first"]})
    await tools.search_kb({"queries": ["second"]})
    assert "correct" in {e["chunk_id"] for e in record.state["evidences"]}
    assert len(record.state["evidences"]) == 2 and len(record.state["_evidence_registry"]) == 3


async def test_duplicate_chunks_only_have_one_registry_and_active_entry():
    tools, record, _ = tools_for([rr([chunk("a"), chunk("a"), chunk("b")]), rr([chunk("a")])])
    await tools.search_kb({"queries": ["one", "two"]})
    assert set(record.state["_evidence_registry"]) == {"a", "b"}
    assert len({e["chunk_id"] for e in record.state["evidences"]}) == len(record.state["evidences"])


async def test_evicted_history_remains_readable_citable_and_in_the_final_citation_snapshot():
    tools, record, _ = tools_for(
        [rr([chunk("old", "旧证据支持结论。")]), rr([chunk("new")])], limit=1
    )
    await tools.search_kb({"queries": ["one"]})
    await tools.search_kb({"queries": ["two"]})
    assert [e["chunk_id"] for e in record.state["evidences"]] == ["new"]
    assert (await tools.read_material({"ids": ["old", "old"]}))["sources"][0]["chunk_id"] == "old"
    assert (await tools.submit({"answer": "旧证据支持结论。 [来源 1]", "source_ids": ["old"]}))[
        "accepted"
    ]
    assert record.state["source_ids"] == ["old"]
    assert [e["chunk_id"] for e in record.state["cited_evidences"]] == ["old"]


async def test_foreign_tenant_wrong_course_unknown_and_invalidated_ids_are_not_citable():
    foreign, wrong = chunk("foreign"), chunk("wrong-course")
    foreign.payload = {"tenant_id": "other", "kb_id": "kb"}
    wrong.payload = {"tenant_id": "t1", "kb_id": "other-kb"}
    valid = True

    async def check(_state, items):
        return items if valid else []

    tools, record, _ = tools_for([rr([foreign, wrong, chunk("allowed")])], validator=check)
    await tools.search_kb({"queries": ["query"]})
    assert set(record.state["_evidence_registry"]) == {"allowed"}
    for cid in ("foreign", "wrong-course", "invented"):
        assert not (await tools.submit({"answer": "回答", "source_ids": [cid]}))["accepted"]
    valid = False
    assert (await tools.read_material({"ids": ["allowed"]}))["sources"] == []
    assert not (await tools.submit({"answer": "回答", "source_ids": ["allowed"]}))["accepted"]
    assert not record.state["kb_searched"] and not record.state["confident"]


async def test_pending_failure_empty_and_success_are_distinct_and_retry_budget_is_bounded():
    started, finish = asyncio.Event(), asyncio.Event()

    class Retrieval:
        calls = 0

        async def retrieve(self, *_args):
            self.calls += 1
            started.set()
            await finish.wait()
            raise TimeoutError("offline")

    tools, record, deps = tools_for([])
    deps.retrieval = Retrieval()
    pending = asyncio.create_task(tools.search_kb({"queries": ["same"]}))
    await started.wait()
    assert record.state["kb_search_status"] == "running" and not record.state["kb_searched"]
    finish.set()
    assert (await pending)["search_status"] == "failed"
    await tools.search_kb({"queries": [" SAME "]})
    assert "error" in await tools.search_kb({"queries": ["same"]})
    assert deps.retrieval.calls == 2 and not record.state["kb_searched"]
    result = await tools.submit({"answer": "无法检索", "insufficient_evidence": True})
    assert result["accepted"] and record.state["refusal_reason"] == "retrieval_unavailable"
    assert not record.state["kb_searched"]

    empty, state, _ = tools_for([rr([])])
    await empty.search_kb({"queries": ["q"]})
    assert state.state["kb_search_status"] == "empty" and state.state["kb_searched"]


async def test_confidence_is_derived_from_valid_active_sources_not_the_last_query():
    tools, record, _ = tools_for([rr([chunk("confident")], True), rr([chunk("weak")], False)])
    await tools.search_kb({"queries": ["one", "two"]})
    assert record.state["confident"]
    tools.deps.settings.retrieval_max_evidence_chunks = 1
    tools.evidence.select()
    assert not record.state["confident"]


async def test_registry_text_context_and_restore_budget_have_explicit_bounds():
    tools, record, deps = tools_for([rr([chunk("a", "依据" * 100), chunk("b", "原文" * 100)])])
    deps.settings.retrieval_registry_text_chars = 250
    deps.settings.retrieval_active_text_chars = 64
    deps.settings.retrieval_read_text_chars = 64
    await tools.search_kb({"queries": ["one"]})
    assert sum(len(e["text"]) for e in record.state["_evidence_registry"].values()) <= 250
    assert sum(len(e["text"]) for e in record.state["evidences"]) <= 64
    assert (
        sum(len(e["text"]) for e in (await tools.read_material({"ids": ["a", "b"]}))["sources"])
        <= 64
    )
    store = MemoryTaskStore()
    await store.save("task", record)
    restored = await store.load("task")
    restored.state = json.loads(json.dumps(restored.state))
    resumed = QuestionAnswerTools(deps, restored, lambda _: None)
    assert "error" in await resumed.search_kb({"queries": ["one"]})
    assert restored.state["_retrieval_budget"]["kb"] == 1
    assert (await resumed.read_material({"ids": ["a"]}))["sources"]


async def test_section_expansion_registers_new_passages_and_preserves_history():
    anchor = chunk("old", "章节证据")
    anchor.heading_path = "教材 > 异步计算 > 小结"
    tools, record, deps = tools_for([rr([anchor])], limit=1)
    record.state["query"] = "请解释「异步计算」"

    async def section(_state, _anchor, _heading):
        return [
            {
                "chunk_id": "section",
                "doc_id": "doc-1",
                "kb_id": "kb",
                "text": "新章节的直接依据",
                "heading_path": "教材 > 异步计算 > 原理",
            },
            {
                "chunk_id": "intruder",
                "doc_id": "different",
                "kb_id": "kb",
                "text": "非法",
                "heading_path": "教材 > 异步计算",
            },
        ]

    deps.section_sources = section
    result = await tools.search_kb({"queries": ["async"]})
    assert set(record.state["_evidence_registry"]) == {"old", "section"}
    assert record.state["qa_section_loaded"]
    assert result["search_status"] == "success" and result["queries"][0]["status"] == "success"
    assert (await tools.read_material({"ids": ["old"]}))["sources"]


async def test_scope_change_invalidates_old_sources_without_refunding_spent_budget():
    tools, record, deps = tools_for([rr([chunk("old")])])
    await tools.search_kb({"queries": ["query"]})
    record.state["kb_id"] = "different"
    resumed = QuestionAnswerTools(deps, record, lambda _: None)
    assert resumed.state["_retrieval_budget"]["kb"] == 1
    assert (await resumed.read_material({"ids": ["old"]}))["sources"] == []


async def test_untrusted_registry_payload_and_changed_replay_scope_are_rejected():
    tools, record, deps = tools_for([rr([chunk("old")])])
    await tools.search_kb({"queries": ["query"]})
    record.state["_active_request"] = "same"
    store = MemoryTaskStore()
    await store.save("task", record)
    task = AgentTask("qa", deps, store)
    with pytest.raises(GatewayError, match="HARNESS_STATE_OVERRIDE_DENIED"):
        await task.run("task", {"_evidence_registry": {"forged": {}}})
    with pytest.raises(GatewayError, match="HARNESS_SCOPE_MISMATCH"):
        await task.run("task", {"request_id": "same", "kb_id": "different"})


async def test_cancellation_and_checkpoint_recovery_do_not_refund_retrieval_budget():
    started = asyncio.Event()

    class Retrieval:
        async def retrieve(self, *_args):
            started.set()
            await asyncio.Event().wait()

    tools, record, deps = tools_for([])
    deps.retrieval = Retrieval()
    pending = asyncio.create_task(tools.search_kb({"queries": ["one", "two"]}))
    await started.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert not record.state["kb_searched"]
    assert record.state["_retrieval_budget"]["kb"] == 2
    restored = TaskRecord(json.loads(json.dumps(record.state)), "failed")
    recovered = QuestionAnswerTools(deps, restored, lambda _: None)
    assert all(q["status"] == "failed" for q in recovered.state["_retrieval_queries"]["kb"].values())
    assert recovered.state["_retrieval_budget"]["kb"] == 2


async def test_native_retry_without_new_request_preserves_history_and_spent_budget():
    from tests.unit.test_native_agent_tasks import ScriptedModel

    tools, record, deps = tools_for([rr([chunk("old", "旧证据支持结论。")])])
    await tools.search_kb({"queries": ["query"]})
    record.state["_active_request"] = record.state["request_id"]
    record.status = "failed"
    deps.gateway = ScriptedModel([
        ("submit_answer", {"answer": "旧证据支持结论。 [1]", "source_ids": ["old"]}), "finished",
    ])
    store = MemoryTaskStore()
    await store.save("task", record)
    resumed = await AgentTask("qa", deps, store).run("task", retry=True)
    assert resumed.status == "completed" and resumed.state["source_ids"] == ["old"]
    assert resumed.state["_retrieval_budget"]["kb"] == 1
