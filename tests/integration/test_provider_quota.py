
import httpx
import pytest
from eduagents_core.config import Settings
from eduagents_core.gateway.base import GatewayError
from eduagents_core.gateway.provider_quota import ProviderLimiter

from .conftest import requires_services

pytestmark = requires_services


async def test_two_instances_share_account_quota_and_user_credentials_are_isolated(client):
    redis = client._transport.app.state.redis
    settings = Settings(_env_file=None, provider_rate_limits={"model-a": {"rpm": 2, "tpm": 200, "concurrency": 1}},
                        provider_rate_limit_wait_seconds=0)
    first, second = ProviderLimiter(redis, settings), ProviderLimiter(redis, settings)
    request = dict(base_url="https://quota.example/v1", api_key="account-a", model="model-a", input_tokens=20, max_output_tokens=0)
    reservation = await first.reserve(**request)
    with pytest.raises(GatewayError, match="PROVIDER_RATE_LIMITED"):
        await second.reserve(**request)
    await reservation.settle(20, 0)
    next_request = await second.reserve(**request)
    await next_request.settle(10, 0)
    with pytest.raises(GatewayError, match="PROVIDER_RATE_LIMITED"):
        await first.reserve(**request)
    separate = await second.reserve(**{**request, "api_key": "account-b"})
    await separate.settle(20, 0)
    assert await redis.zcard(reservation.keys[2]) == 0
    assert sorted(await redis.hvals(reservation.keys[1])) == ["10", "20"]
    assert "account-a" not in reservation.keys[0]


async def test_embeddings_and_chat_can_use_one_supplier_pool(client):
    redis = client._transport.app.state.redis
    settings = Settings(_env_file=None, provider_rate_limits={"quota.example": {"rpm": 1, "tpm": 1000, "group": "one-supplier"}},
                        provider_rate_limit_wait_seconds=0)
    limiter = ProviderLimiter(redis, settings)
    embedding = await limiter.reserve(base_url="https://quota.example/embeddings", api_key="same-account",
                                      model="BGE-M3", input_tokens=40, max_output_tokens=0)
    await embedding.settle(40, 0)
    with pytest.raises(GatewayError, match="PROVIDER_RATE_LIMITED"):
        await limiter.reserve(base_url="https://quota.example/chat", api_key="same-account",
                              model="chat", input_tokens=10, max_output_tokens=20)


async def test_configured_quota_fails_closed_when_redis_is_unavailable():
    class Unavailable:
        async def eval(self, *_args):
            raise ConnectionError("controlled outage")

    settings = Settings(_env_file=None, provider_rate_limits={"model": {"rpm": 1}}, provider_rate_limit_wait_seconds=0)
    with pytest.raises(GatewayError, match="PROVIDER_QUOTA_UNAVAILABLE"):
        await ProviderLimiter(Unavailable(), settings).reserve(base_url="https://quota.example", api_key="key",
                                                             model="model", input_tokens=1, max_output_tokens=1)


@pytest.mark.parametrize("failure", ["invalid_json", "cooldown_outage"])
async def test_embedding_failure_releases_shared_active_lease(client, monkeypatch, failure):
    from eduagents_core.embedding import providers

    settings = Settings(_env_file=None, provider_rate_limits={"model": {"concurrency": 1}},
                        provider_rate_limit_wait_seconds=0)
    limiter = ProviderLimiter(client._transport.app.state.redis, settings)
    captured = []
    reserve = limiter.reserve

    async def capture(**kwargs):
        reservation = await reserve(**kwargs)
        captured.append(reservation)
        return reservation

    async def cooldown_outage(*_args):
        raise ConnectionError("controlled cooldown Redis outage")

    monkeypatch.setattr(limiter, "reserve", capture)
    monkeypatch.setattr(limiter, "cooldown", cooldown_outage)
    monkeypatch.setattr(providers, "get_provider_limiter", lambda: limiter)
    monkeypatch.setattr(providers, "_MAX_RETRIES", 0)

    async def handler(_request):
        return (httpx.Response(200, content=b"invalid json") if failure == "invalid_json"
                else httpx.Response(429, json={"error": "busy"}, headers={"Retry-After": "1"}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(ValueError if failure == "invalid_json" else httpx.HTTPStatusError):
            await providers._post_json_with_retry(http, "https://quota.example/embeddings",
                {"Authorization": "Bearer cleanup-account"}, {"model": "model", "input": ["教材"]})
    assert len(captured) == 1
    assert await limiter.redis.zcard(captured[0].keys[2]) == 0
    following = await reserve(base_url="https://quota.example/embeddings", api_key="cleanup-account",
                              model="model", input_tokens=1, max_output_tokens=0)
    await following.settle(1, 0)


async def test_ollama_embedding_uses_shared_model_quota(client, monkeypatch):
    import json

    from eduagents_core.embedding import providers

    settings = Settings(_env_file=None, embedding_mode="ollama",
                        provider_rate_limits={"bge-m3:latest": {"rpm": 1}},
                        provider_rate_limit_wait_seconds=0)
    limiter = ProviderLimiter(client._transport.app.state.redis, settings)
    monkeypatch.setattr(providers, "get_provider_limiter", lambda: limiter)
    calls = []

    def handler(request):
        calls.append(request)
        batch = json.loads(request.content)["input"]
        return httpx.Response(200, json={"embeddings": [[0.5] * settings.embedding_dim for _ in batch]})

    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: factory(
        transport=httpx.MockTransport(handler), **kwargs))
    embedder = providers.OllamaEmbedder(settings)
    assert await embedder.embed(["教材"]) == [[0.5] * settings.embedding_dim]
    with pytest.raises(GatewayError, match="PROVIDER_RATE_LIMITED"):
        await embedder.embed(["新教材"])
    assert len(calls) == 1
