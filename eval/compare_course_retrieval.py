"""Compare retrieval profiles and grounded answers on one imported Milvus course."""

import argparse
import asyncio
import hashlib
import json
import time
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from eduagents_core.config import Settings
from eduagents_core.education.context import EducationDeps
from eduagents_core.education.prompt_evolution import EvaluationGateway
from eduagents_core.embedding.providers import create_embedder
from eduagents_core.embedding.sparse import Bm25SparseEncoder
from eduagents_core.gateway import OpenAIGateway
from eduagents_core.gateway.base import GatewayError
from eduagents_core.gateway.ollama import verify_ollama_gpu
from eduagents_core.harness.task import AgentTask
from eduagents_core.retrieval.service import RetrievalService
from eduagents_core.vectorstore import create_vector_store

from .course_answer_checks import grade_course_answer
from .local_model import prepare_ollama
from .run_course_rag import GOLDEN

PROFILES = (("20", 20, False), ("64", 64, False), ("64+evidence", 64, True))


def _relevant(case, chapters, document_id, heading):
    return chapters.get(document_id) == case.get("chapter") and case.get("section", "") in heading


def _ranks(result, case, chapters, *, phrase=None):
    stages = result.stages or {}
    metadata = stages["chunk_meta"]

    def matches(doc_id, heading, text):
        return _relevant(case, chapters, doc_id, heading) and (phrase is None or phrase in text)

    ranks = {}
    for name in ("dense", "sparse", "fused"):
        ranks[name] = next(
            (rank for rank, entry in enumerate(stages[name], 1)
             if matches(metadata[entry["chunk_id"]]["doc_id"],
                        metadata[entry["chunk_id"]]["heading_path"], metadata[entry["chunk_id"]]["text"])),
            None,
        )
    ranks["final"] = next(
        (rank for rank, chunk in enumerate(result.chunks, 1)
         if matches(chunk.doc_id, chunk.heading_path, chunk.text)),
        None,
    )
    return ranks


class MeasuredRetrieval:
    def __init__(self, service):
        self.service = service
        self.calls = self.wall_ms = self.evidence_calls = self.evidence_ms = 0

    async def retrieve(self, *args, **kwargs):
        self.calls += 1
        started = time.monotonic()
        try:
            result = await self.service.retrieve(*args, **kwargs)
        finally:
            self.wall_ms += round((time.monotonic() - started) * 1000)
        self.evidence_calls += result.evidence_model_calls
        self.evidence_ms += result.evidence_wall_ms
        return result


async def _answer(case, settings, service, gateway, chapters, tenant, kb_id):
    retrieval = MeasuredRetrieval(service)
    deps = EducationDeps(settings, gateway, retrieval=retrieval)
    run_id = uuid4().hex
    question = case.get("chat_question", case["q"])
    started = time.monotonic()
    calls, cost = gateway.calls, gateway.cost_cny
    state, error = {}, None
    try:
        record = await AgentTask("qa", deps).run(run_id, {
            "tenant_id": tenant, "kb_id": kb_id, "user_id": "offline-course-evaluator",
            "request_id": run_id, "requested_route": "kb", "response_mode": "fast",
            "query": question, "messages": [{"role": "user", "content": question}],
        })
        state = record.state
        if record.status != "completed":
            error = state.get("failure_code") or record.status
    except (GatewayError, TimeoutError) as exc:
        error = exc.code if isinstance(exc, GatewayError) else "EVAL_TIMEOUT"
    evidence_ids = set(state.get("source_ids") or ())
    citations = [
        item for item in state.get("evidences") or () if item["chunk_id"] in evidence_ids
    ]
    section_match = any(
        _relevant(case, chapters, item["doc_id"], item["heading_path"]) for item in citations
    )
    answer = state.get("answer") or ""
    scores = grade_course_answer(
        case, answer, section_match=section_match, refused=bool(state.get("refused")),
        refusal_reason=state.get("refusal_reason"),
    )
    result = {
        **scores,
        "passed": scores["passed"] and error is None and ("chapter" in case or not citations),
        "answer": answer, "error": error,
        "citation_headings": [item["heading_path"] for item in citations],
        "refusal_reason": state.get("refusal_reason"),
        "retrieval_calls": retrieval.calls,
        "retrieval_wall_ms": retrieval.wall_ms,
        "generation_calls": gateway.calls - calls,
        "evidence_model_calls": retrieval.evidence_calls,
        "evidence_wall_ms": retrieval.evidence_ms,
        "model_wall_ms": sum(reply.latency_ms for reply in gateway.results),
        "prompt_tokens": sum(reply.prompt_tokens for reply in gateway.results),
        "completion_tokens": sum(reply.completion_tokens for reply in gateway.results),
        "reasoning_responses": sum(bool(reply.reasoning_content) for reply in gateway.results),
        "estimated_cost_cny": round(gateway.cost_cny - cost, 6),
        "wall_ms": round((time.monotonic() - started) * 1000),
    }
    gateway.clear_trace()
    return result


def _summary(rows):
    ranked = [row["ranks"]["final"] for row in rows if row["answerable"]]
    chats = [row["chat"] for row in rows if "chat" in row]
    return {
        "ranked_cases": len(ranked),
        "hit1": ranked.count(1),
        "hit3": sum(rank is not None and rank <= 3 for rank in ranked),
        "retrieval_evidence_calls": sum(row["evidence_model_calls"] for row in rows),
        "median_retrieval_ms": median(row["retrieval_ms"] for row in rows),
        "chat_cases": len(chats),
        "chat_passed": sum(row["passed"] for row in chats),
        "chat_generation_calls": sum(row["generation_calls"] for row in chats),
        "chat_evidence_calls": sum(row["evidence_model_calls"] for row in chats),
        "median_chat_ms": median(row["wall_ms"] for row in chats) if chats else None,
    }


def _configure_deepseek(settings):
    standard = settings.tier("standard")
    key = settings.deepseek_api_key
    if not key and urlsplit(standard.base_url).hostname == "api.deepseek.com":
        key = standard.api_key
    if not key:
        raise ValueError("Set DEEPSEEK_API_KEY or configure the DeepSeek standard tier")
    options = {"gateway_mode": "live", "model_routing_enabled": False, "gateway_max_retries": 1}
    for tier in ("cheap", "standard"):
        options.update({
            f"{tier}_api_key": key, f"{tier}_model": "deepseek-flash",
            f"{tier}_base_url": "https://api.deepseek.com", f"{tier}_enable_thinking": False,
            f"{tier}_input_price_per_m": settings.plan_input_price_per_m,
            f"{tier}_output_price_per_m": settings.plan_output_price_per_m,
        })
    return settings.model_copy(update=options), {"model": "deepseek-flash", "enable_thinking": False}


async def run(args):
    receipt = json.loads(args.receipt.expanduser().read_text())
    kb_id = str(UUID(receipt["course_id"]))
    chapters = {item["id"]: item["pages"][0].split("/")[0] for item in receipt["documents"]}
    source = GOLDEN.read_bytes()
    cases = [json.loads(line) for line in source.splitlines() if line.strip()]
    known = {case["id"] for case in cases}
    selected, chat_ids = set(args.case_id or known), set(args.chat_case_id or ())
    if not selected <= known or not chat_ids <= selected:
        raise ValueError("unknown case id or chat case outside selected cases")
    cases = [case for case in cases if case["id"] in selected]
    selected_profiles = set(args.profile or (name for name, _, evidence in PROFILES if not (args.deepseek and evidence)))
    if args.deepseek and "64+evidence" in selected_profiles:
        raise ValueError("The 64+evidence profile requires an Ollama chat model")
    profiles = tuple(profile for profile in PROFILES if profile[0] in selected_profiles)
    limits = {
        field: value for field, value in (
            ("harness_context_window_tokens", args.context_window_tokens),
            ("retrieval_final_k", args.final_k),
        ) if value is not None
    }
    settings = Settings(
        _env_file=None, vector_store_backend="milvus", milvus_uri=args.milvus_uri,
        milvus_collection=args.collection, embedding_mode="ollama",
        ollama_base_url=args.ollama_base, ollama_require_gpu=args.require_gpu, ollama_chat_model="",
        ollama_embedding_base_url=args.embedding_base or args.ollama_base,
        education_prompt_version="edu-v2", retrieval_enable_rerank=False,
        retrieval_enable_sparse=True, **limits,
    )
    embedder = create_embedder(settings)
    embedder_runtime = await verify_ollama_gpu(settings)
    if not embedder_runtime:
        await embedder.embed(["课程检索预热"])
    if args.deepseek:
        configured, runtime = _configure_deepseek(settings)
    else:
        configured, runtime = await prepare_ollama(settings, args.model)
    gateway = EvaluationGateway(OpenAIGateway(configured), max_calls=args.max_calls, max_cost_cny=args.max_cost_cny)
    store = create_vector_store(configured)
    sparse = Bm25SparseEncoder()
    report = {
        "status": "running", "source_revision": receipt["revision"],
        "golden_sha256": hashlib.sha256(source).hexdigest(),
        "case_ids": [case["id"] for case in cases], "vector_backend": "milvus",
        "embedding_model": settings.embedding_model, "embedding_runtime": embedder_runtime, "model": runtime,
        "harness_context_window_tokens": configured.harness_context_window_tokens,
        "harness_max_model_calls": configured.harness_max_model_calls,
        "retrieval_final_k": configured.retrieval_final_k,
        "profiles": {name: [] for name, _, _ in profiles},
        "scope": "Read-only Milvus index and isolated in-memory QA sessions. Model latency covers successful gateway replies.",
    }

    def save():
        report["summary"] = {
            name: _summary(rows) for name, rows in report["profiles"].items() if rows
        }
        temp = args.output.with_suffix(".tmp")
        temp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        temp.replace(args.output)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    try:
        services = {}
        for name, limit, evidence in profiles:
            profile = configured.model_copy(update={
                "retrieval_candidate_k": limit, "retrieval_local_evidence": evidence,
            })
            services[name] = (profile, RetrievalService(profile, embedder, sparse, store, None))
        for index, case in enumerate(cases):
            turn = index % len(profiles)
            for name, _, _ in profiles[turn:] + profiles[:turn]:
                profile, service = services[name]
                started = time.monotonic()
                result = await service.retrieve(args.tenant_id, kb_id, case["q"], debug=True)
                ranks = _ranks(result, case, chapters) if "chapter" in case else {}
                row = {
                    "id": case["id"], "answerable": "chapter" in case,
                    "ranks": ranks, "retrieval_ms": round((time.monotonic() - started) * 1000),
                    "evidence_model_calls": result.evidence_model_calls,
                    "evidence_wall_ms": result.evidence_wall_ms,
                }
                if case.get("evidence_phrases"):
                    row["evidence_ranks"] = {
                        phrase: _ranks(result, case, chapters, phrase=phrase)
                        for phrase in case["evidence_phrases"]
                    }
                if case["id"] in chat_ids or (not chat_ids and case.get("live")):
                    row["chat"] = await _answer(
                        case, profile, service, gateway, chapters, args.tenant_id, kb_id,
                    )
                report["profiles"][name].append(row)
                save()
                print(name, case["id"], ranks, row.get("chat", {}).get("passed"), flush=True)
        report["status"] = "complete"
    except BaseException:
        report["status"] = "interrupted"
        raise
    finally:
        save()
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--tenant-id", type=lambda value: str(UUID(value)), required=True)
    parser.add_argument("--milvus-uri", default="http://127.0.0.1:19530")
    parser.add_argument("--collection", default="eduagents_chunks_ollama_bge_m3_v1")
    parser.add_argument("--ollama-base", default="http://127.0.0.1:11434")
    parser.add_argument("--embedding-base")
    parser.add_argument("--model", default="qwen3:4b-instruct-2507-q4_K_M")
    parser.add_argument("--require-gpu", action="store_true")
    parser.add_argument("--deepseek", action="store_true", help="Use DeepSeek Flash without thinking for QA")
    parser.add_argument("--profile", choices=[name for name, _, _ in PROFILES], action="append")
    parser.add_argument("--context-window-tokens", type=int, help="Override the Harness context window")
    parser.add_argument("--final-k", type=int, help="Override the number of passages returned per retrieval")
    parser.add_argument("--max-calls", type=int, default=300)
    parser.add_argument("--max-cost-cny", type=float, default=10.0)
    parser.add_argument("--case-id", action="append")
    parser.add_argument("--chat-case-id", action="append")
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(run(parser.parse_args()))
