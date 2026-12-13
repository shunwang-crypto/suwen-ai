"""Redis account-level provider admission; no text or credentials are persisted."""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlparse

from ..logging import get_logger
from ..runtime_resources import TaskAdmission, metrics
from .base import GatewayError

log = get_logger("provider_admission")
_SETTLEMENT_TIMEOUT_SECONDS = 5

_RESERVE = """
local clock=redis.call('TIME'); local now=clock[1]*1000+math.floor(clock[2]/1000)
local old=redis.call('ZRANGEBYSCORE',KEYS[1],'-inf',now-60000)
for _,id in ipairs(old) do
 local value=redis.call('HGET',KEYS[2],id)
 if value then redis.call('INCRBY',KEYS[5],-tonumber(value)) end
 redis.call('HDEL',KEYS[2],id)
end
redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now-60000)
redis.call('ZREMRANGEBYSCORE',KEYS[3],'-inf',now)
local cooldown=redis.call('PTTL',KEYS[4]); if cooldown>0 then return cooldown end
local used=tonumber(redis.call('GET',KEYS[5]) or '0')
if (tonumber(ARGV[2])>0 and redis.call('ZCARD',KEYS[1])>=tonumber(ARGV[2]))
or (tonumber(ARGV[3])>0 and used+tonumber(ARGV[5])>tonumber(ARGV[3])) then
 local first=redis.call('ZRANGE',KEYS[1],0,0,'WITHSCORES')
 return first[2] and math.max(1,tonumber(first[2])+60000-now) or 60000
end
if tonumber(ARGV[4])>0 and redis.call('ZCARD',KEYS[3])>=tonumber(ARGV[4]) then return 100 end
redis.call('ZADD',KEYS[1],now,ARGV[1]); redis.call('HSET',KEYS[2],ARGV[1],ARGV[5])
redis.call('INCRBY',KEYS[5],tonumber(ARGV[5])); redis.call('PEXPIRE',KEYS[5],120000)
redis.call('ZADD',KEYS[3],now+tonumber(ARGV[6]),ARGV[1])
redis.call('PEXPIRE',KEYS[1],120000); redis.call('PEXPIRE',KEYS[2],120000)
redis.call('PEXPIRE',KEYS[3],tonumber(ARGV[6])+60000)
return 0
"""
_SETTLE = """
if redis.call('ZSCORE',KEYS[1],ARGV[1]) and tonumber(ARGV[2])>=0 then
 local previous=tonumber(redis.call('HGET',KEYS[2],ARGV[1]) or '0')
 redis.call('HSET',KEYS[2],ARGV[1],ARGV[2])
 redis.call('INCRBY',KEYS[4],tonumber(ARGV[2])-previous)
end
redis.call('ZREM',KEYS[3],ARGV[1]); return 1
"""
_TOUCH = """
if not redis.call('ZSCORE',KEYS[1],ARGV[1]) then return 0 end
local clock=redis.call('TIME'); local now=clock[1]*1000+math.floor(clock[2]/1000)
redis.call('ZADD',KEYS[1],now+tonumber(ARGV[2]),ARGV[1])
redis.call('PEXPIRE',KEYS[1],tonumber(ARGV[2])+60000); return 1
"""
_COOLDOWN = """
local duration=tonumber(ARGV[1]); local previous=redis.call('PTTL',KEYS[1])
if duration>previous then redis.call('PSETEX',KEYS[1],duration,'1') end
return 1
"""


async def settle_provider_reservation(reservation, input_tokens=None, output_tokens=None):
    """Finish bounded quota cleanup before propagating the caller's first cancel.

    A second cancel may stop waiting immediately. The separate cleanup Task
    retains its own five-second deadline and records failures without a registry.
    """
    if reservation is None:
        return

    async def settle():
        try:
            async with asyncio.timeout(_SETTLEMENT_TIMEOUT_SECONDS):
                await reservation.settle(input_tokens, output_tokens)
        except Exception:
            metrics.increment("provider_quota_settlement_failed")
            log.exception("provider_quota_settlement_failed")

    task = asyncio.create_task(settle())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            pass
        raise


@dataclass
class ProviderReservation:
    limiter: object
    keys: tuple
    identity: str
    token_mode: str
    estimate: int
    lease_ms: int
    finished: bool = False

    async def settle(self, input_tokens=None, output_tokens=None):
        if self.finished:
            return
        actual = -1 if input_tokens is None else input_tokens + (output_tokens or 0) if self.token_mode != "input" else input_tokens
        await self.limiter.eval(_SETTLE, 4, *self.keys[:3], self.keys[4], self.identity, actual)
        self.finished = True

    async def touch(self):
        if not await self.limiter.eval(_TOUCH, 1, self.keys[2], self.identity, self.lease_ms):
            raise GatewayError("PROVIDER_LEASE_LOST", "模型请求的配额租约已失效")


class ProviderLimiter:
    def __init__(self, redis, settings):
        self.redis, self.settings = redis, settings

    async def eval(self, *args):
        async with asyncio.timeout(self.settings.provider_quota_io_timeout_seconds):
            return await self.redis.eval(*args)

    async def reserve(self, *, base_url, api_key, model, input_tokens, max_output_tokens=None):
        host = urlparse(str(base_url)).hostname or str(base_url)
        model_rule = self.settings.provider_rate_limits.get(model)
        rule = model_rule or self.settings.provider_rate_limits.get(host)
        if not rule and not self.settings.provider_retry_after_coordination:
            return None
        rule = rule or {}
        mandatory = any(int(rule.get(key, 0)) > 0 for key in ("rpm", "tpm", "concurrency"))
        # A configurable group allows models/endpoints sharing supplier quota
        # to use one account bucket. Different BYOK credentials remain separate.
        group = str(rule.get("group") or (host + ":" + model if model_rule else host))
        account = hashlib.sha256((group + "\0" + api_key).encode()).hexdigest()
        prefix = "eduagents:provider:{" + account + "}"
        keys = tuple(prefix + suffix for suffix in (":requests", ":tokens", ":active", ":cooldown", ":token_total"))
        mode = rule.get("token_mode", "input_output")
        tokens = input_tokens if mode == "input" else input_tokens + (max_output_tokens if max_output_tokens is not None else self.settings.provider_rate_limit_output_reservation)
        if int(rule.get("tpm", 0)) > 0 and tokens > int(rule["tpm"]):
            raise GatewayError("PROVIDER_REQUEST_TOO_LARGE", "本次请求的 Token 预留超过供应商配置额度")
        identity = uuid.uuid4().hex
        lease_ms = int(max(60, self.settings.gateway_timeout_seconds * 3 + 30) * 1000)
        started = time.perf_counter()
        deadline = started + self.settings.provider_rate_limit_wait_seconds
        try:
            while True:
                delay = await self.eval(_RESERVE, 5, *keys, identity, int(rule.get("rpm", 0)),
                    int(rule.get("tpm", 0)), int(rule.get("concurrency", 0)), tokens, lease_ms)
                if not delay:
                    metrics.observe("provider_queue_wait", (time.perf_counter() - started) * 1000)
                    return ProviderReservation(self, keys, identity, mode, tokens, lease_ms)
                if time.perf_counter() + delay / 1000 > deadline:
                    error = GatewayError("PROVIDER_RATE_LIMITED", "供应商共享配额暂时不足，请稍后重试")
                    error.retry_after_seconds = max(1, int(delay / 1000 + 0.999))
                    metrics.increment("provider_admission_rejected")
                    raise error
                await asyncio.sleep(delay / 1000)
        except GatewayError:
            raise
        except Exception as exc:
            metrics.increment("provider_quota_store_failed")
            if not mandatory:
                metrics.increment("provider_retry_coordination_degraded")
                return None
            raise GatewayError("PROVIDER_QUOTA_UNAVAILABLE", "模型配额协调服务暂时不可用") from exc

    async def cooldown(self, reservation, seconds):
        if reservation is not None and seconds > 0:
            await self.eval(_COOLDOWN, 1, reservation.keys[3], max(1, int(seconds * 1000)))


_limiter = None
_model_admission = None


def configure_provider_limiter(redis=None, settings=None):
    global _limiter, _model_admission
    _limiter = ProviderLimiter(redis, settings) if redis is not None and settings is not None else None
    _model_admission = TaskAdmission(settings.gateway_max_concurrency, settings.gateway_max_waiting_requests,
        settings.gateway_request_timeout_seconds, name="model") if settings is not None else None
    return _limiter


def get_provider_limiter():
    return _limiter


def get_model_admission(settings):
    global _model_admission
    if _model_admission is None:
        _model_admission = TaskAdmission(settings.gateway_max_concurrency, settings.gateway_max_waiting_requests,
            settings.gateway_request_timeout_seconds, name="model")
    return _model_admission
