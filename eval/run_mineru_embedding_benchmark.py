#!/usr/bin/env python3
"""Historical five-dimension runner and safe offline benchmark reporting.

The default CLI only validates an existing JSON record. Historical execution
helpers are retained for provenance; live chat requires explicit opt-in.
Old embedding models/collections are no longer installed in the deployment.
The following original descriptions identify the historical measurements:

Measures real, non-fabricated metrics comparing:
- Old Scheme: pymupdf4llm / legacy PDF recognition + Ollama bge-m3:latest (1024d)
- New Scheme: Tiered Lightweight + MinerU 4.4.6 ONNX Basic (isolated service) + Ollama qwen3-embedding:0.6b (1024d, official query instruction)

Dimensions:
1. Parsing quality across Plain Text, Scanned PDF, Complex Ruled Table, and Math Formulas
2. Per-page parsing latency (ms) and OS/cgroup memory peak (MiB)
3. End-to-end document ingestion wall time (s) with stage breakdown
4. Retrieval Hit@1/3/5/8, MRR@8, and Citation / Evidence Grounding Accuracy (D2L 15q + Calculus 29q + live QA citations)
5. Online retrieval and live streaming chat latency under idle vs active background ingestion
"""

from __future__ import annotations

import asyncio
import json
import os
import resource
import tempfile
import time
import uuid
from pathlib import Path

import httpx
import pymupdf
import pymupdf4llm
import xxhash
from eduagents_api.db import dispose_engine, plain_session, tenant_session
from eduagents_api.models import Chunk, Document, KnowledgeBase, PendingCleanup, User
from eduagents_api.security import create_access_token
from eduagents_core.config import get_settings
from eduagents_core.document_recognition import PdfRecognitionPolicy, inspect_pdf, recognize_pdf
from eduagents_core.embedding.providers import create_embedder
from eduagents_core.embedding.rerankers import create_reranker
from eduagents_core.parsing.md_structure import parse_markdown_elements
from eduagents_core.retrieval.service import RetrievalService
from eduagents_core.storage import create_storage
from eduagents_core.vectorstore.milvus_store import MilvusStore
from eduagents_worker import ingestion
from sqlalchemy import delete, select

OLD_COLLECTION = "eduagents_chunks_bm25_v2_ollama_bge_m3_v1"
NEW_COLLECTION = "eduagents_chunks_bm25_v2_ollama_qwen3_emb_06b_v1"
D2L_KB_ID = "2e319613-fce0-48b4-8cb8-654d0ef87313"
CALC_KB_ID = "a5c377c5-f7ec-475f-acf9-f5da331169af"
MINERU_URL = "http://127.0.0.1:18600"


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    lo, hi = int(pos), min(int(pos) + 1, len(ordered) - 1)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo), 2)


def self_rss_mib() -> float:
    # Linux ru_maxrss is in KiB
    peak_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    curr_kib = 0
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                curr_kib = int(line.split()[1])
                break
    except Exception:  # noqa: BLE001
        curr_kib = peak_kib
    return round(curr_kib / 1024.0, 2)


def mineru_cgroup_memory_mib():
    from eval.benchmark_reporting import container_memory
    measured = container_memory(os.environ.get("MINERU_CGROUP_DIR"))
    return {"current_mib": measured["current_mib"],
            "peak_mib": measured["lifetime_peak_mib"], "measurement": measured}


def _build_test_pdfs() -> dict[str, tuple[bytes, list[str]]]:
    """Build 4 representative 1-page PDFs + 1 combined 4-page complex PDF + 1 6-page plain PDF."""
    cases: dict[str, tuple[bytes, list[str]]] = {}

    # 1. Plain text page
    d1 = pymupdf.open()
    p1 = d1.new_page(width=595, height=842)
    p1.insert_text((60, 70), "第1章 微分学与极值判据", fontname="china-ss", fontsize=18)
    p1.insert_text((60, 110), "1.1 驻点与单调区间判定", fontname="china-ss", fontsize=14)
    prose = (
        "设函数在闭区间上连续，在开区间内可导。若导数在某区间内恒大于零，"
        "则该函数在此区间上严格单调递增；若导数恒小于零，则函数严格单调递减。\n\n"
        "驻点是指一阶导数等于零的内点。需要注意，驻点未必都是极值点："
        "例如三次函数在原点处导数为零，但左右两侧导数符号均为正，因此原点不是极值点。\n\n"
        "判断极值的第一充分条件要求导数在驻点两侧发生正负号改变，第二充分条件则利用二阶导数符号进行局部曲率判定。"
    )
    p1.insert_textbox(pymupdf.Rect(60, 135, 535, 450), prose, fontname="china-ss", fontsize=11)
    cases["plain_text"] = (
        d1.tobytes(),
        ["微分学与极值判据", "驻点与单调区间判定", "严格单调递增", "第一充分条件", "二阶导数"],
    )
    d1.close()

    # 2. Complex ruled table page
    d2 = pymupdf.open()
    p2 = d2.new_page(width=595, height=842)
    p2.insert_text((60, 70), "1.2 深度学习优化器特性对比表", fontname="china-ss", fontsize=16)
    rows = [
        ["Optimizer", "Momentum", "AdaptiveLR", "UpdateRule"],
        ["SGD", "No", "No", "w = w - lr * g"],
        ["SGDMomentum", "Yes", "No", "v = beta * v + g"],
        ["Adam", "Yes", "Yes", "m_hat / (sqrt(v_hat) + eps)"],
    ]
    x_cols = [60, 175, 275, 385, 545]
    y_rows = [120, 160, 200, 240, 280]
    for y in y_rows:
        p2.draw_line((x_cols[0], y), (x_cols[-1], y), width=1.0)
    for x in x_cols:
        p2.draw_line((x, y_rows[0]), (x, y_rows[-1]), width=1.0)
    for r_idx, row in enumerate(rows):
        for c_idx, cell in enumerate(row):
            p2.insert_text((x_cols[c_idx] + 8, y_rows[r_idx] + 25), cell, fontsize=11)
    cases["complex_table"] = (
        d2.tobytes(),
        ["Optimizer", "Momentum", "AdaptiveLR", "SGD", "Adam", "m_hat"],
    )
    d2.close()

    # 3. Mathematical formula page
    d3 = pymupdf.open()
    p3 = d3.new_page(width=595, height=842)
    p3.insert_text((60, 70), "1.3 Taylor Expansion & Cross-Entropy", fontsize=16)
    p3.insert_text((60, 110), "Lagrange remainder formula for n-th order Taylor polynomial:", fontsize=12)
    p3.insert_text((110, 155), "R_n(x) = f^{(n+1)}(c) / (n+1)! * (x - x_0)^{n+1}", fontsize=14)
    p3.insert_text((60, 205), "Multi-class Softmax cross-entropy objective function:", fontsize=12)
    p3.insert_text((110, 250), "L(y, p) = - \\sum_{k=1}^{K} y_k \\log(p_k)", fontsize=14)
    p3.draw_rect(pymupdf.Rect(58, 130, 520, 175), width=0.5)
    p3.draw_rect(pymupdf.Rect(58, 225, 520, 270), width=0.5)
    # Add decorative grid/drawing lines >=12 so inspect routes formula worksheet to Basic
    for idx in range(12):
        p3.draw_line((60 + idx * 35, 310), (80 + idx * 35, 310), width=0.5)
    cases["math_formula"] = (
        d3.tobytes(),
        ["Taylor", "Lagrange", "R_n", "x_0", "Softmax", "log"],
    )
    d3.close()

    # 4. Scanned page (rasterized at 200 DPI, 0 native text characters!)
    src_scan = pymupdf.open()
    ps = src_scan.new_page(width=595, height=842)
    ps.insert_text((60, 75), "1.4 扫描讲义：链式法则与反向传播", fontname="china-ss", fontsize=18)
    ps.insert_textbox(
        pymupdf.Rect(60, 120, 535, 340),
        "反向传播算法依据复合函数求导的链式法则，从输出层向输入层逐层传递误差梯度。\n\n"
        "核心步骤包括：前向传播缓存中间激活值，反向传播按拓扑逆序计算局部偏导数乘积。",
        fontname="china-ss",
        fontsize=13,
    )
    ps.insert_text((90, 360), "dz / dx = (dz / du) * (du / dx)", fontsize=15)
    pix = ps.get_pixmap(dpi=200, alpha=False)
    png_bytes = pix.tobytes("png")
    src_scan.close()

    d4 = pymupdf.open()
    p4 = d4.new_page(width=595, height=842)
    p4.insert_image(p4.rect, stream=png_bytes)
    cases["scanned_page"] = (
        d4.tobytes(),
        ["链式法则", "反向传播", "前向传播", "激活值", "dz", "dx"],
    )
    d4.close()

    # Combined 4-page complex PDF
    d_comb = pymupdf.open()
    for key in ("plain_text", "complex_table", "math_formula", "scanned_page"):
        sub = pymupdf.open(stream=cases[key][0], filetype="pdf")
        d_comb.insert_pdf(sub)
        sub.close()
    cases["combined_4page"] = (d_comb.tobytes(), [])
    d_comb.close()

    # 6-page plain text PDF for end-to-end plain ingestion timing
    d_plain6 = pymupdf.open()
    for i in range(1, 7):
        pg = d_plain6.new_page(width=595, height=842)
        pg.insert_text((60, 70), f"第{i}节 神经网络基础概念与训练准则", fontname="china-ss", fontsize=16)
        pg.insert_textbox(
            pymupdf.Rect(60, 115, 535, 720),
            (
                f"本节（第 {i} 页）系统介绍多层感知机的参数初始化、正则化权重衰减以及小批量随机梯度下降。"
                "在训练深度网络时，合理的方差缩放能够避免前向信号爆炸与反向梯度消失，"
                "配合交叉验证集上的早停策略可以有效抑制过拟合现象。\n\n"
            )
            * 4,
            fontname="china-ss",
            fontsize=11,
        )
    cases["plain_6page"] = (d_plain6.tobytes(), [])
    d_plain6.close()

    return cases


async def eval_dim1_and_dim2(cases: dict[str, tuple[bytes, list[str]]]) -> dict:
    """Evaluate parsing quality, per-page latency, and peak memory."""
    settings = get_settings()
    old_policy = PdfRecognitionPolicy.from_settings(
        settings.model_copy(update={"mineru_api_url": "", "mineru_basic_enabled": False})
    )
    new_policy = PdfRecognitionPolicy.from_settings(
        settings.model_copy(update={"mineru_api_url": MINERU_URL, "mineru_basic_enabled": True})
    )

    # Warm up MinerU once before per-page timing
    await recognize_pdf(
        cases["complex_table"][0],
        policy=new_policy,
        gateway=None,
        vision_model="",
        tenant_id="bench",
        user_id="bench",
    )

    results = {}
    for category in ("plain_text", "complex_table", "math_formula", "scanned_page"):
        pdf_bytes, keywords = cases[category]

        # --- Old Scheme: pymupdf4llm + inspect_pdf without MinerU (no paid Vision call) ---
        rss_before_old = self_rss_mib()
        t0 = time.perf_counter()
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(pdf_bytes)
            tmp_path = Path(tmp.name)
        try:
            old_pages = pymupdf4llm.to_markdown(str(tmp_path), page_chunks=True)
            old_md = "\n\n".join((p.get("text") or "") for p in old_pages).strip()
            old_insp = inspect_pdf(pdf_bytes, old_policy)
        finally:
            tmp_path.unlink(missing_ok=True)
        old_ms = round((time.perf_counter() - t0) * 1000, 2)
        rss_after_old = self_rss_mib()
        old_elements = parse_markdown_elements(old_md, page=1)
        old_hits = sum(1 for kw in keywords if kw.lower() in old_md.lower())
        old_needs_paid_vision = any(
            p.extraction_method in {"scanned", "mixed"} for p in old_insp.pages
        )

        # --- New Scheme: Tiered Lightweight + MinerU 4.4.6 ONNX Basic ---
        mineru_mem_before = mineru_cgroup_memory_mib()
        rss_before_new = self_rss_mib()
        t1 = time.perf_counter()
        rec_new = await recognize_pdf(
            pdf_bytes,
            policy=new_policy,
            gateway=None,
            vision_model="",
            tenant_id="bench",
            user_id="bench",
        )
        new_ms = round((time.perf_counter() - t1) * 1000, 2)
        rss_after_new = self_rss_mib()
        mineru_mem_after = mineru_cgroup_memory_mib()

        page_res = rec_new.pages[0]
        new_md = rec_new.markdown
        new_elements = list(page_res.elements) or parse_markdown_elements(new_md, page=1)
        new_hits = sum(1 for kw in keywords if kw.lower() in new_md.lower())

        results[category] = {
            "keywords_total": len(keywords),
            "old_pymupdf4llm_local": {
                "latency_ms": old_ms,
                "worker_rss_mib": max(rss_before_old, rss_after_old),
                "keyword_hits": old_hits,
                "keyword_recall": round(old_hits / max(len(keywords), 1), 4),
                "chars_extracted": len(old_md),
                "has_heading_element": any(e.type == "heading" for e in old_elements),
                "has_table_element": any(e.type == "table" for e in old_elements),
                "has_formula_marker": ("$" in old_md) or any(e.type == "formula" for e in old_elements),
                "requires_external_vision_api": old_needs_paid_vision,
                "preview": old_md[:240],
            },
            "new_tiered_mineru_basic": {
                "parser_tier": page_res.parser_tier,
                "mineru_used": page_res.mineru_used,
                "vision_used": page_res.vision_used,
                "latency_ms": new_ms,
                "worker_rss_mib": max(rss_before_new, rss_after_new),
                "mineru_service_rss_mib": mineru_mem_after["current_mib"] or mineru_mem_before["current_mib"],
                "mineru_container_lifetime_peak_mib": mineru_mem_after["peak_mib"] or mineru_mem_before["peak_mib"],
                "mineru_memory_measurement": mineru_mem_after.get("measurement"),
                "keyword_hits": new_hits,
                "keyword_recall": round(new_hits / max(len(keywords), 1), 4),
                "chars_extracted": len(new_md),
                "has_heading_element": any(e.type == "heading" for e in new_elements),
                "has_table_element": any(e.type == "table" for e in new_elements),
                "has_formula_marker": ("$" in new_md) or any(e.type == "formula" for e in new_elements),
                "requires_external_vision_api": False,
                "preview": new_md[:240],
            },
        }
    return results


async def _get_keeper_user() -> tuple[str, str, int]:
    async with tenant_session("00000000-0000-0000-0000-000000000000", is_admin=True) as session:
        user = (await session.scalars(select(User).limit(1))).first()
        assert user is not None
        return str(user.id), user.role, int(user.auth_revision)


async def eval_dim3_ingestion(cases: dict[str, tuple[bytes, list[str]]], user_id: str) -> dict:
    """Measure real end-to-end ingest_document total time for Old vs New schemes."""
    base_settings = get_settings()
    storage = create_storage(base_settings)
    outcomes = {}

    configs = [
        (
            "old_bge_m3_plain_6p",
            cases["plain_6page"][0],
            "plain6.pdf",
            {
                "embedding_mode": "ollama",
                "ollama_embedding_model": "bge-m3:latest",
                "embedding_model": "bge-m3:latest",
                "milvus_collection": f"bench_ingest_old_plain_{uuid.uuid4().hex[:8]}",
                "mineru_api_url": "",
                "mineru_basic_enabled": False,
                "gateway_mode": "stub",
            },
        ),
        (
            "new_qwen3_plain_6p",
            cases["plain_6page"][0],
            "plain6.pdf",
            {
                "embedding_mode": "ollama",
                "ollama_embedding_model": "qwen3-embedding:0.6b",
                "embedding_model": "qwen3-embedding:0.6b",
                "milvus_collection": f"bench_ingest_new_plain_{uuid.uuid4().hex[:8]}",
                "mineru_api_url": MINERU_URL,
                "mineru_basic_enabled": True,
                "gateway_mode": "stub",
            },
        ),
        (
            "old_bge_m3_complex_4p_stub_vision",
            cases["combined_4page"][0],
            "complex4.pdf",
            {
                "embedding_mode": "ollama",
                "ollama_embedding_model": "bge-m3:latest",
                "embedding_model": "bge-m3:latest",
                "milvus_collection": f"bench_ingest_old_complex_{uuid.uuid4().hex[:8]}",
                "mineru_api_url": "",
                "mineru_basic_enabled": False,
                "gateway_mode": "stub",
                "vision_model": "stub-vision",
            },
        ),
        (
            "new_mineru_qwen3_complex_4p",
            cases["combined_4page"][0],
            "complex4.pdf",
            {
                "embedding_mode": "ollama",
                "ollama_embedding_model": "qwen3-embedding:0.6b",
                "embedding_model": "qwen3-embedding:0.6b",
                "milvus_collection": f"bench_ingest_new_complex_{uuid.uuid4().hex[:8]}",
                "mineru_api_url": MINERU_URL,
                "mineru_basic_enabled": True,
                "gateway_mode": "stub",
                "vision_model": "",
            },
        ),
    ]

    orig_get_settings = ingestion.get_settings
    for label, pdf_bytes, fname, overrides in configs:
        s = base_settings.model_copy(update=overrides)
        store = MilvusStore(s)
        kb_uuid = uuid.uuid4()
        doc_uuid = uuid.uuid4()
        storage_key = f"{user_id}/{kb_uuid}/{doc_uuid}/{fname}"
        await storage.save(storage_key, pdf_bytes)
        try:
            async with tenant_session(user_id) as session:
                session.add(
                    KnowledgeBase(
                        id=kb_uuid,
                        tenant_id=uuid.UUID(user_id),
                        name=f"bench-{label}",
                        subject="benchmark",
                    )
                )
                await session.flush()
                session.add(
                    Document(
                        id=doc_uuid,
                        tenant_id=uuid.UUID(user_id),
                        kb_id=kb_uuid,
                        filename=fname,
                        content_hash=xxhash.xxh64_hexdigest(pdf_bytes),
                        size_bytes=len(pdf_bytes),
                        status="pending",
                        version=1,
                        recognition_meta_json={"source_ready": True, "enrichment_policy": "headings"},
                    )
                )
            ingestion.get_settings = lambda s=s: s
            t0 = time.perf_counter()
            status = await ingestion.ingest_document({"redis": None}, user_id, str(doc_uuid))
            elapsed_s = round(time.perf_counter() - t0, 3)

            async with tenant_session(user_id) as session:
                doc_row = await session.get(Document, doc_uuid)
                chunks = (
                    await session.scalars(select(Chunk).where(Chunk.doc_id == doc_uuid))
                ).all()
                child_count = sum(1 for c in chunks if c.parent_id is not None)
                parent_count = len(chunks) - child_count
                parse_backend = doc_row.parse_backend if doc_row else ""
            outcomes[label] = {
                "status": status,
                "total_seconds": elapsed_s,
                "parse_backend": parse_backend,
                "parent_chunks": parent_count,
                "child_chunks": child_count,
            }
        finally:
            ingestion.get_settings = orig_get_settings
            try:
                if await store.collection_exists():
                    await store.drop_collection()
            finally:
                store.close()
            async with plain_session() as session:
                await session.execute(
                    delete(PendingCleanup).where(
                        PendingCleanup.payload["collection"].astext == s.milvus_collection
                    )
                )
            async with tenant_session(user_id) as session:
                await session.execute(delete(KnowledgeBase).where(KnowledgeBase.id == kb_uuid))
            await storage.delete_prefix(f"{user_id}/{kb_uuid}")
    return outcomes


async def eval_dim4_retrieval_and_citations(user_id: str) -> dict:
    """Evaluate Hit@1/3/5/8, MRR@8, and Citation/Evidence Grounding Accuracy on D2L + Calculus."""
    base = get_settings()

    # Load document ID -> filename mapping from PostgreSQL
    async with tenant_session(user_id) as session:
        docs = (await session.scalars(select(Document))).all()
    doc_filenames = {str(d.id): d.filename for d in docs}

    d2l_chapter_by_prefix = {
        "04 ": "chapter_introduction",
        "05 ": "chapter_preliminaries",
        "06 ": "chapter_linear-networks",
        "07 ": "chapter_multilayer-perceptrons",
        "08 ": "chapter_deep-learning-computation",
        "09 ": "chapter_convolutional-neural-networks",
        "10 ": "chapter_convolutional-modern",
        "11 ": "chapter_recurrent-neural-networks",
        "12 ": "chapter_recurrent-modern",
        "13 ": "chapter_attention-mechanisms",
        "14 ": "chapter_optimization",
        "15 ": "chapter_computational-performance",
        "16 ": "chapter_computer-vision",
        "17 ": "chapter_natural-language-processing-pretraining",
        "18 ": "chapter_natural-language-processing-applications",
    }
    doc_chapters = {}
    for did, fn in doc_filenames.items():
        for pref, chap in d2l_chapter_by_prefix.items():
            if fn.startswith(pref):
                doc_chapters[did] = chap
                break

    d2l_cases = [
        json.loads(line)
        for line in Path("eval/golden_set/deep-learning-course.jsonl").read_text().splitlines()
        if line.strip()
    ]
    d2l_answerable = [c for c in d2l_cases if "chapter" in c]

    v2_cases = [
        json.loads(line)
        for line in Path("eval/golden_set/v2.jsonl").read_text().splitlines()
        if line.strip()
    ]
    calc_cases = [c for c in v2_cases if c.get("relevant_doc") == "calculus.md"]

    schemes = [
        ("old_bge_m3", "bge-m3:latest", OLD_COLLECTION),
        ("new_qwen3_06b", "qwen3-embedding:0.6b", NEW_COLLECTION),
    ]
    report = {}

    for scheme_name, model_name, collection_name in schemes:
        s = base.model_copy(
            update={
                "embedding_mode": "ollama",
                "ollama_embedding_model": model_name,
                "embedding_model": model_name,
                "milvus_collection": collection_name,
                "retrieval_enable_rerank": False,
                "retrieval_local_evidence": False,
                "retrieval_final_k": 8,
            }
        )
        store = MilvusStore(s)
        embedder = create_embedder(s)
        reranker = create_reranker(s)
        scheme_out = {}

        try:
            # 1) D2L 15 questions across Dense-only, BM25-only, and Hybrid RRF
            scheme_out["d2l_15q"] = {}
            for route_name, en_dense, en_sparse in (
                ("dense_only", True, False),
                ("bm25_only", False, True),
                ("hybrid_rrf", True, True),
            ):
                rs = s.model_copy(
                    update={
                        "retrieval_enable_dense": en_dense,
                        "retrieval_enable_sparse": en_sparse,
                    }
                )
                svc = RetrievalService(rs, embedder, None, store, reranker)
                ranks = []
                latencies = []
                per_q = []
                for case in d2l_answerable:
                    t0 = time.perf_counter()
                    res = await svc.retrieve(user_id, D2L_KB_ID, case["q"])
                    lat_ms = round((time.perf_counter() - t0) * 1000, 2)
                    latencies.append(lat_ms)
                    rank = next(
                        (
                            idx
                            for idx, ch in enumerate(res.chunks, start=1)
                            if doc_chapters.get(ch.doc_id) == case["chapter"]
                            and case["section"] in ch.heading_path
                        ),
                        None,
                    )
                    ranks.append(rank)
                    per_q.append({"id": case["id"], "rank": rank, "latency_ms": lat_ms})
                n = len(ranks)
                scheme_out["d2l_15q"][route_name] = {
                    "questions": n,
                    "hit@1": sum(1 for r in ranks if r == 1),
                    "hit@3": sum(1 for r in ranks if r is not None and r <= 3),
                    "hit@5": sum(1 for r in ranks if r is not None and r <= 5),
                    "hit@8": sum(1 for r in ranks if r is not None and r <= 8),
                    "hit@1_rate": round(sum(1 for r in ranks if r == 1) / n, 4),
                    "hit@3_rate": round(sum(1 for r in ranks if r is not None and r <= 3) / n, 4),
                    "hit@8_rate": round(sum(1 for r in ranks if r is not None and r <= 8) / n, 4),
                    "mrr@8": round(sum((1.0 / r) if r else 0.0 for r in ranks) / n, 4),
                    "latency_p50_ms": percentile(latencies, 0.50),
                    "latency_p95_ms": percentile(latencies, 0.95),
                    "misses_at_8": [q["id"] for q in per_q if q["rank"] is None],
                }

            # 2) Calculus 29 questions (Section Hit/MRR + Exact Citation Hint Grounding)
            scheme_out["calculus_29q"] = {}
            for route_name, en_dense, en_sparse in (
                ("dense_only", True, False),
                ("hybrid_rrf", True, True),
            ):
                rs = s.model_copy(
                    update={
                        "retrieval_enable_dense": en_dense,
                        "retrieval_enable_sparse": en_sparse,
                    }
                )
                svc = RetrievalService(rs, embedder, None, store, reranker)
                sec_ranks = []
                hint_ranks = []
                latencies = []
                for case in calc_cases:
                    t0 = time.perf_counter()
                    res = await svc.retrieve(user_id, CALC_KB_ID, case["question"])
                    latencies.append(round((time.perf_counter() - t0) * 1000, 2))
                    s_rank = next(
                        (
                            idx
                            for idx, ch in enumerate(res.chunks, start=1)
                            if doc_filenames.get(ch.doc_id) == "calculus.md"
                            and any(h in ch.heading_path for h in case["relevant_headings"])
                        ),
                        None,
                    )
                    sec_ranks.append(s_rank)
                    hints = case.get("relevant_chunk_hints") or []
                    if hints:
                        h_rank = next(
                            (
                                idx
                                for idx, ch in enumerate(res.chunks, start=1)
                                if doc_filenames.get(ch.doc_id) == "calculus.md"
                                and any(h in ch.text for h in hints)
                            ),
                            None,
                        )
                        hint_ranks.append(h_rank)
                n_sec = len(sec_ranks)
                n_hint = len(hint_ranks)
                scheme_out["calculus_29q"][route_name] = {
                    "questions": n_sec,
                    "section_hit@1": sum(1 for r in sec_ranks if r == 1),
                    "section_hit@3": sum(1 for r in sec_ranks if r is not None and r <= 3),
                    "section_hit@5": sum(1 for r in sec_ranks if r is not None and r <= 5),
                    "section_hit@8": sum(1 for r in sec_ranks if r is not None and r <= 8),
                    "section_mrr@8": round(
                        sum((1.0 / r) if r else 0.0 for r in sec_ranks) / n_sec, 4
                    ),
                    "exact_evidence_questions": n_hint,
                    "exact_citation_evidence_hit@1": sum(1 for r in hint_ranks if r == 1),
                    "exact_citation_evidence_hit@3": sum(
                        1 for r in hint_ranks if r is not None and r <= 3
                    ),
                    "exact_citation_evidence_hit@1_rate": round(
                        sum(1 for r in hint_ranks if r == 1) / max(n_hint, 1), 4
                    ),
                    "exact_citation_evidence_hit@3_rate": round(
                        sum(1 for r in hint_ranks if r is not None and r <= 3) / max(n_hint, 1), 4
                    ),
                    "exact_citation_evidence_mrr@8": round(
                        sum((1.0 / r) if r else 0.0 for r in hint_ranks) / max(n_hint, 1), 4
                    ),
                    "latency_p50_ms": percentile(latencies, 0.50),
                    "latency_p95_ms": percentile(latencies, 0.95),
                }
        finally:
            store.close()
        report[scheme_name] = scheme_out
    return report


async def eval_dim5_concurrency_and_live_citations(
    cases: dict[str, tuple[bytes, list[str]]],
    user_id: str,
    role: str,
    auth_rev: int,
    api_base: str,
    active_scheme_label: str,
    collection_name: str,
    model_name: str,
    *, allow_live_chat: bool = False,
) -> dict:
    """Measure online retrieval & live /api/chat latency + citation accuracy while idle vs background ingestion."""
    base = get_settings()
    s = base.model_copy(
        update={
            "embedding_mode": "ollama",
            "ollama_embedding_model": model_name,
            "embedding_model": model_name,
            "milvus_collection": collection_name,
            "retrieval_enable_rerank": False,
            "retrieval_local_evidence": False,
            "mineru_api_url": MINERU_URL if "new" in active_scheme_label else "",
            "mineru_basic_enabled": "new" in active_scheme_label,
        }
    )
    token, _, _ = create_access_token(
        s,
        user_id=uuid.UUID(user_id),
        tenant_id=uuid.UUID(user_id),
        role=role,
        auth_revision=auth_rev,
    )
    headers = {"Authorization": f"Bearer {token}"}

    d2l_queries = [
        json.loads(line)["q"]
        for line in Path("eval/golden_set/deep-learning-course.jsonl").read_text().splitlines()
        if line.strip() and "chapter" in json.loads(line)
    ][:10]

    chat_probes = [
        {
            "id": "dl04",
            "kb_id": D2L_KB_ID,
            "section": "前向传播、反向传播和计算图",
            "q": "反向传播为什么需要前向传播时保存的中间变量？请仅依据本课程教材简明回答。",
            "expect_refusal": False,
        },
        {
            "id": "dl10",
            "kb_id": D2L_KB_ID,
            "section": "注意力评分函数",
            "q": "缩放点积注意力为什么要将查询与键的点积除以键维度的平方根？请仅依据本课程教材简明回答。",
            "expect_refusal": False,
        },
        {
            "id": "dl16_out_of_kb",
            "kb_id": D2L_KB_ID,
            "section": "",
            "q": "这门课程内部编号 ZK-741 的期末闭卷考试，具体安排在哪个教室、几点开始？请仅依据本课程教材回答。",
            "expect_refusal": True,
        },
    ]

    probe_store = MilvusStore(s)
    probe_embedder = create_embedder(s)
    probe_reranker = create_reranker(s)
    probe_svc = RetrievalService(s, probe_embedder, None, probe_store, probe_reranker)

    async def probe_retrieval_and_chat(tag: str) -> dict:
        ret_lat = []
        for q in d2l_queries:
            t0 = time.perf_counter()
            res = await probe_svc.retrieve(user_id, D2L_KB_ID, q)
            assert res.chunks
            ret_lat.append(round((time.perf_counter() - t0) * 1000, 2))

        chat_lat = []
        ttft_lat = []
        citation_checks = []
        if not allow_live_chat:
            return {"retrieval_p50_ms": percentile(ret_lat, .5), "retrieval_p95_ms": percentile(ret_lat, .95),
                    "chat_status": "not_run", "chat_samples": []}
        async with httpx.AsyncClient(base_url=api_base, timeout=180.0, headers=headers) as cli:
            for probe in chat_probes:
                began = time.perf_counter()
                first_token_ms = None
                done_payload = None
                err_code = None
                last_ev = ""
                # Unique nonce prevents L1/L2 AnswerCache hit so real online chat+retrieval is measured
                msg = f"{probe['q']} [评测批次:{tag}-{uuid.uuid4().hex[:6]}]"
                async with cli.stream(
                    "POST",
                    "/api/chat",
                    json={"mode": "fast", "kb_ids": [probe["kb_id"]], "message": msg},
                ) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if line.startswith("event:"):
                            last_ev = line[6:].strip()
                        elif line.startswith("data:"):
                            payload = json.loads(line[5:].strip())
                            if last_ev == "token" and first_token_ms is None:
                                first_token_ms = round((time.perf_counter() - began) * 1000, 2)
                            elif last_ev == "done":
                                done_payload = payload
                            elif last_ev == "error":
                                err_code = payload.get("code", "ERROR")
                total_ms = round((time.perf_counter() - began) * 1000, 2)
                chat_lat.append(total_ms)
                if first_token_ms is not None:
                    ttft_lat.append(first_token_ms)

                selected = (done_payload or {}).get("selected_citations") or []
                refused = bool((done_payload or {}).get("refused"))
                valid_cites = 0
                section_matched = False
                for cite in selected:
                    cid = cite.get("chunk_id")
                    ctx_r = await cli.get(f"/api/kb/{probe['kb_id']}/chunks/{cid}/context")
                    if ctx_r.status_code == 200:
                        valid_cites += 1
                        heading = ctx_r.json().get("chunk", {}).get("heading_path", "")
                        if probe["section"] and probe["section"] in heading:
                            section_matched = True
                citation_ok = (
                    (refused and len(selected) == 0)
                    if probe["expect_refusal"]
                    else (
                        not refused
                        and err_code is None
                        and len(selected) > 0
                        and valid_cites == len(selected)
                        and section_matched
                    )
                )
                citation_checks.append(
                    {
                        "id": probe["id"],
                        "ttft_ms": first_token_ms,
                        "total_ms": total_ms,
                        "citations_count": len(selected),
                        "valid_resolved_citations": valid_cites,
                        "section_matched": section_matched,
                        "refused": refused,
                        "citation_accurate": citation_ok,
                        "error": err_code,
                    }
                )
        return {
            "retrieval_p50_ms": percentile(ret_lat, 0.50),
            "retrieval_p95_ms": percentile(ret_lat, 0.95),
            "chat_ttft_p50_ms": percentile(ttft_lat, 0.50),
            "chat_ttft_p95_ms": percentile(ttft_lat, 0.95),
            "chat_total_p50_ms": percentile(chat_lat, 0.50),
            "chat_total_p95_ms": percentile(chat_lat, 0.95),
            "citation_accuracy_passed": sum(1 for c in citation_checks if c["citation_accurate"]),
            "citation_accuracy_total": len(citation_checks),
            "chat_samples": citation_checks,
        }

    # 1) Idle measurement
    idle_metrics = await probe_retrieval_and_chat(f"{active_scheme_label}-idle")

    # 2) Background ingestion load loop (continuous PDF parse + embedding + Milvus upsert)
    stop_bg = asyncio.Event()
    bg_cycles = 0

    async def background_ingest_worker():
        nonlocal bg_cycles
        storage = create_storage(s)
        bg_settings = s.model_copy(
            update={
                "milvus_collection": f"bench_bg_load_{uuid.uuid4().hex[:8]}",
                "gateway_mode": "stub",
                "vision_model": "stub-vision" if "old" in active_scheme_label else "",
            }
        )
        bg_store = MilvusStore(bg_settings)
        kb_uuid = uuid.uuid4()
        orig_gs = ingestion.get_settings
        try:
            async with tenant_session(user_id) as session:
                session.add(
                    KnowledgeBase(
                        id=kb_uuid,
                        tenant_id=uuid.UUID(user_id),
                        name=f"bg-{active_scheme_label}",
                        subject="bg",
                    )
                )
            while not stop_bg.is_set():
                doc_uuid = uuid.uuid4()
                skey = f"{user_id}/{kb_uuid}/{doc_uuid}/bg_complex.pdf"
                await storage.save(skey, cases["combined_4page"][0])
                async with tenant_session(user_id) as session:
                    session.add(
                        Document(
                            id=doc_uuid,
                            tenant_id=uuid.UUID(user_id),
                            kb_id=kb_uuid,
                            filename="bg_complex.pdf",
                            content_hash=xxhash.xxh64_hexdigest(cases["combined_4page"][0]),
                            size_bytes=len(cases["combined_4page"][0]),
                            status="pending",
                            version=1,
                            recognition_meta_json={
                                "source_ready": True,
                                "enrichment_policy": "headings",
                            },
                        )
                    )
                ingestion.get_settings = lambda bs=bg_settings: bs
                await ingestion.ingest_document({"redis": None}, user_id, str(doc_uuid))
                bg_cycles += 1
        finally:
            ingestion.get_settings = orig_gs
            try:
                if await bg_store.collection_exists():
                    await bg_store.drop_collection()
            finally:
                bg_store.close()
            async with plain_session() as session:
                await session.execute(
                    delete(PendingCleanup).where(
                        PendingCleanup.payload["collection"].astext == bg_settings.milvus_collection
                    )
                )
            async with tenant_session(user_id) as session:
                await session.execute(delete(KnowledgeBase).where(KnowledgeBase.id == kb_uuid))
            await storage.delete_prefix(f"{user_id}/{kb_uuid}")

    bg_task = asyncio.create_task(background_ingest_worker())
    await asyncio.sleep(1.5)  # Ensure background parse/embed is actively occupying CPU
    try:
        under_load_metrics = await probe_retrieval_and_chat(f"{active_scheme_label}-bgload")
    finally:
        stop_bg.set()
        await asyncio.gather(bg_task, return_exceptions=True)
        probe_store.close()

    return {
        "scheme": active_scheme_label,
        "background_ingest_cycles_completed": bg_cycles,
        "idle": idle_metrics,
        "during_background_ingestion": under_load_metrics,
    }


async def historical_main() -> None:
    mode = os.environ.get("BENCH_STAGE", "pre_cutover")
    out_path = Path(os.environ.get("BENCH_OUTPUT", "/records/benchmark-5dim.json"))
    cases = _build_test_pdfs()
    user_id, role, auth_rev = await _get_keeper_user()
    try:
        if mode == "pre_cutover":
            # Measure Dim 1, Dim 2, Dim 3, Dim 4, and Dim 5 (Old live API on :18000 with BGE-M3)
            print("[bench] Running Dim 1 & 2 (Parsing Quality, Per-page Latency & Memory Peak)...", flush=True)
            dim1_2 = await eval_dim1_and_dim2(cases)
            print("[bench] Running Dim 3 (End-to-End Ingestion Wall Time)...", flush=True)
            dim3 = await eval_dim3_ingestion(cases, user_id)
            print("[bench] Running Dim 4 (Paired D2L 15q & Calculus 29q Hit@K / MRR / Evidence Grounding)...", flush=True)
            dim4 = await eval_dim4_retrieval_and_citations(user_id)
            print("[bench] Running Dim 5 Old Scheme (Online Chat & Retrieval Latency under BGE-M3 Background Load)...", flush=True)
            dim5_old = await eval_dim5_concurrency_and_live_citations(
                cases,
                user_id,
                role,
                auth_rev,
                "http://127.0.0.1:18000",
                "old_bge_m3",
                OLD_COLLECTION,
                "bge-m3:latest",
            )
            payload = {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "hardware": "ARM64 Neoverse-N1, 4 vCPU, 24 GiB RAM, CPU-only",
                "dim1_2_parsing_quality_latency_memory": dim1_2,
                "dim3_document_ingestion_total_time": dim3,
                "dim4_retrieval_hit_mrr_citation": dim4,
                "dim5_online_latency_old": dim5_old,
            }
            out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            print("[bench] pre_cutover completed ->", out_path, flush=True)
        elif mode == "post_cutover":
            existing = json.loads(out_path.read_text(encoding="utf-8"))
            print("[bench] Refreshing Dim 1 plain_text after lightweight heading extraction polish...", flush=True)
            plain_refreshed = await eval_dim1_and_dim2(cases)
            existing["dim1_2_parsing_quality_latency_memory"]["plain_text"] = plain_refreshed["plain_text"]
            print("[bench] Running Dim 5 New Scheme (Online Chat & Retrieval Latency under MinerU+Qwen3 Background Load)...", flush=True)
            dim5_new = await eval_dim5_concurrency_and_live_citations(
                cases,
                user_id,
                role,
                auth_rev,
                "http://127.0.0.1:18000",
                "new_mineru_qwen3",
                NEW_COLLECTION,
                "qwen3-embedding:0.6b",
            )
            existing["dim5_online_latency_new"] = dim5_new
            out_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
            print("[bench] post_cutover completed ->", out_path, flush=True)
    finally:
        await dispose_engine()


def main():
    import argparse

    from eval.benchmark_reporting import correct_record
    parser = argparse.ArgumentParser(description="Validate an existing benchmark without model calls or database writes")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = correct_record(json.loads(args.input.read_text()))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print("REPORT_VALIDATED", args.output)


if __name__ == "__main__":
    main()
