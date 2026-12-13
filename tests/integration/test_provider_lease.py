import asyncio
import uuid

from eduagents_core.config import Settings
from eduagents_core.gateway.provider_quota import ProviderLimiter

from .conftest import requires_services

pytestmark = requires_services


async def test_stream_touch_renews_active_bucket_expiration(client):
    redis = client._transport.app.state.redis
    settings = Settings(_env_file=None, provider_rate_limits={"lease-model": {"concurrency": 1}},
                        provider_rate_limit_wait_seconds=0)
    limiter = ProviderLimiter(redis, settings)
    reservation = await limiter.reserve(base_url="https://lease.example/v1", api_key=uuid.uuid4().hex,
                                        model="lease-model", input_tokens=1, max_output_tokens=1)
    try:
        await redis.pexpire(reservation.keys[2], 50)
        await reservation.touch()
        assert await redis.pttl(reservation.keys[2]) > reservation.lease_ms
        await asyncio.sleep(0.06)
        assert await redis.zscore(reservation.keys[2], reservation.identity) is not None
    finally:
        await reservation.settle(1, 0)
