"""Local model requests fit their configured window and preserve original quotes."""

import json
from types import SimpleNamespace

import httpx
from eduagents_core.gateway.capacity import estimate_messages_tokens
from eduagents_core.retrieval.evidence import _pick, select_evidence


def settings(**extra):
    return SimpleNamespace(ollama_chat_model="local", ollama_base_url="http://local",
        retrieval_local_context_tokens=8192, retrieval_local_quote_output_tokens=2048,
        provider_rate_limits={}, gateway_model_capabilities={}, **extra)


def client_transport(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr("eduagents_core.retrieval.evidence.httpx.AsyncClient",
                        lambda **options: original(transport=httpx.MockTransport(handler), **options))


async def test_long_chinese_candidates_are_packed_without_truncating_the_supporting_tail(monkeypatch):
    requests = []
    quote = "只在第6段末尾出现的直接依据。"
    chunks = [SimpleNamespace(heading_path="技术教材", text="教材汉字" * 350 + f"第{number}段结束。") for number in range(8)]
    chunks[6].text += quote

    def response(request):
        payload = json.loads(request.content)
        requests.append(payload)
        passages = json.loads(payload["messages"][1]["content"])["passages"]
        selected = next((item["n"] for item in passages if quote in item["source"]), 1)
        answer = quote if any(quote in item["source"] for item in passages) else ""
        return httpx.Response(200, json={"done_reason": "stop", "message": {"content": json.dumps({
            "index": selected, "quote": answer, "support": "direct" if answer else "none"})}})

    client_transport(monkeypatch, response)
    result = await select_evidence(settings(), "直接依据是什么？", chunks)
    assert result.matches == [(6, quote)] and result.model_calls == len(requests) > 1
    assert all(payload["options"]["num_ctx"] == 8192 and payload["options"]["num_predict"] > 300 for payload in requests)
    assert all(estimate_messages_tokens(payload["messages"]) + len(json.dumps(payload["format"])) // 2
               + payload["options"]["num_predict"] <= 8192 for payload in requests)


async def test_oversized_local_candidate_is_skipped_without_shifting_global_indices(monkeypatch):
    quote = "可核验的直接依据。"
    client_transport(monkeypatch, lambda _request: httpx.Response(200, json={"message": {"content": json.dumps({
        "index": 1, "quote": quote, "support": "direct"})}}))
    chunks = [SimpleNamespace(heading_path="", text="汉" * 20_000), SimpleNamespace(heading_path="", text=quote)]
    result = await select_evidence(settings(), "依据？", chunks)
    assert result.matches == [(1, quote)] and result.skipped_chunks == 1
    assert result.errors == ["local_evidence_context_limit"]


async def test_local_truncated_json_output_degrades_with_a_visible_reason(monkeypatch):
    client_transport(monkeypatch, lambda _request: httpx.Response(200, json={"done_reason": "length",
        "message": {"content": '{"quote":"unfinished'}}))
    result = await select_evidence(settings(), "依据？", [SimpleNamespace(heading_path="", text="可核验的直接依据。")])
    assert result.matches == [] and result.model_calls == 1 and result.errors == ["local_quote_output_truncated"]


async def test_short_technical_identifier_can_be_a_verified_quote():
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={"message": {"content": json.dumps({
        "index": 1, "quote": "IP", "support": "direct"})}}))
    async with httpx.AsyncClient(base_url="http://local", transport=transport) as client:
        assert await _pick(client, "local", "度量名称？", ["这个度量名称为 IP。"], settings=settings()) == (0, "IP", "direct")
