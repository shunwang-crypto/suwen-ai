import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from eval.metrics import ndcg_at_k, recall_at_k
from eval.qrels import load_qrels

ROOT = Path(__file__).resolve().parents[2]


def test_exhaustive_qrels_fixture_keeps_all_positive_documents_in_the_denominator():
    labels, metadata = load_qrels(ROOT / "eval/golden_set/evidence-regression-qrels.jsonl")
    positives = [cid for cid, grade in labels["gpu-timing"].items() if grade > 0]
    assert len(positives) == 2 and metadata["gpu-timing"]["complete"]
    rankings = {"gpu-timing": positives[:1]}
    assert recall_at_k(rankings, labels, 2) == 0.5
    assert ndcg_at_k(rankings, labels, 2) == pytest.approx(1 / (1 + 1 / math.log2(3)))


def test_qrels_loader_rejects_duplicate_queries(tmp_path):
    path = tmp_path / "labels.jsonl"
    path.write_text('{"qid":"q","relevance":{"a":1}}\n' * 2)
    with pytest.raises(ValueError, match="unique"):
        load_qrels(path)


@pytest.mark.parametrize("status,reason,error,eligible", [
    ("completed", "unsupported_answer", None, True),
    ("completed", "retrieval_unavailable", None, False),
    ("completed", "verification_unavailable", None, False),
    ("failed", None, None, False),
    (None, None, "MODEL_ROUTE_UNAVAILABLE", False),
])
async def test_actual_qa_sidecar_distinguishes_refusals_from_service_failures(
    tmp_path, monkeypatch, status, reason, error, eligible,
):
    from eduagents_core.config import Settings
    from eduagents_core.gateway.base import GatewayError
    from eduagents_core.harness.task import AgentTask, TaskRecord

    from eval import run_retrieval_eval as runner

    async def prepare(settings, _model):
        return settings, {"model": "fixture"}

    async def run(_task, *_args):
        if error:
            raise GatewayError(error, "fixture failure")
        return TaskRecord({"refused": True, "refusal_reason": reason, "answer": "拒答"}, status)

    monkeypatch.setattr(runner, "prepare_ollama", prepare)
    monkeypatch.setattr(AgentTask, "run", run)
    path = tmp_path / "result.json"
    path.write_text(json.dumps({"actual_qa": []}))
    args = SimpleNamespace(qa_ollama_model="fixture", tenant_id="t", kb_id="kb", json_output=path)
    item = runner.GoldenItem("q", "问题", "", [], "", expect_refusal=True)
    await runner.run_grounded_qa(args, Settings(_env_file=None), None, {}, [item])
    data = json.loads(path.read_text())
    assert data["qa_status"] == "complete"
    assert data["actual_qa"][0]["actual_refusal_eligible"] is eligible
    assert data["actual_qa"][0]["error"] == error
    assert data["actual_qa_summary"]["unanswerable_eligible"] == int(eligible)
    assert data["actual_qa_summary"]["unanswerable_actual_refusals"] == int(eligible)
    assert data["actual_qa_summary"]["service_or_task_failures"] == int(not eligible)


async def test_retrieval_sidecar_records_failure_separately_from_a_valid_empty_result(tmp_path, monkeypatch):
    from eduagents_core.config import Settings
    from eduagents_core.retrieval.base import RetrievalResult

    from eval import run_retrieval_eval as runner

    class Service:
        def __init__(self, *_args):
            pass

        async def retrieve(self, _tenant, _kb, query, **_kwargs):
            if query == "offline":
                raise runner.RetrievalError({"sparse": "TimeoutError"})
            return RetrievalResult([])

    class Store:
        async def ensure_ready(self):
            pass

    async def index(*_args):
        return {}

    monkeypatch.setattr(runner, "RetrievalService", Service)
    monkeypatch.setattr(runner, "create_embedder", lambda _settings: None)
    monkeypatch.setattr(runner, "create_reranker", lambda _settings: None)
    monkeypatch.setattr(runner, "index_corpus", index)
    monkeypatch.setattr(runner, "load_golden", lambda _path: [
        runner.GoldenItem("offline", "offline", "", [], "", expect_refusal=True),
        runner.GoldenItem("empty", "empty", "", [], "", expect_refusal=True),
    ])
    args = SimpleNamespace(corpus_dir=tmp_path, tenant_id="t", kb_id="kb", golden="fixture",
                           qrels=None, json_output=tmp_path / "result.json", qa_ollama_model=None)
    report = await runner.measure(args, Settings(_env_file=None), Store())
    rows = json.loads(args.json_output.read_text())["retrieval"]
    assert rows[0]["status"] == "failed" and rows[0]["refusal_proxy"] is None
    assert rows[0]["errors"] == {"sparse": "TimeoutError"}
    assert rows[1]["status"] == "empty" and rows[1]["refusal_proxy"] is True
    assert "检索失败 1 题" in report
