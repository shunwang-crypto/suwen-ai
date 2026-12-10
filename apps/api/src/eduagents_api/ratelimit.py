from __future__ import annotations

from redis.asyncio import Redis

# Token bucket in a single atomic Lua script (per-key capacity + refill rate).
_TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_per_sec = tonumber(ARGV[2])
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil then
  tokens = capacity
  ts = now
end
tokens = math.min(capacity, tokens + math.max(0, now - ts) * refill_per_sec)
local retry_after = 0
if tokens >= 1 then
  tokens = tokens - 1
else
  retry_after = math.ceil((1 - tokens) / refill_per_sec)
end
redis.call('HMSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, 600)
return retry_after
"""


class RateLimiter:
    def __init__(self, redis: Redis):
        self._script = redis.register_script(_TOKEN_BUCKET_LUA)

    async def allow(self, key: str, per_minute: int) -> bool:
        return await self.retry_after(key, per_minute) == 0

    async def retry_after(self, key: str, per_minute: int) -> int:
        """Consume a token or return the seconds until the next one is available."""
        if per_minute <= 0:
            return 0
        wait = await self._script(
            keys=[f"rl:{key}"],
            args=[per_minute, per_minute / 60.0],
        )
        return int(wait)
