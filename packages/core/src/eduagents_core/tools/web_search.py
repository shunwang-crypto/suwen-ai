from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any

import httpx

from ..config import Settings
from ..logging import get_logger

log = get_logger("web_search")

_CACHE_TTL_SECONDS = 900  # §9: 短 TTL 缓存, Tavily 不可达时返回缓存并标注


class WebSearchUnavailable(RuntimeError):
    """显式联网请求无法访问搜索服务，且没有可用缓存。"""


class WebSearchInvalidQuery(ValueError):
    """搜索服务拒绝过短或无有效语义的查询。"""


class TavilySearch:
    """联网搜索 (Tavily) + 内存 TTL 缓存兜底。

    返回 (results, from_cache): 不可达且有缓存 -> (缓存, True);
    不可达且无缓存 -> ([], False) 由上层降级为纯知识库模式。
    """

    def __init__(self, settings: Settings):
        self._api_key = settings.tavily_api_key
        self._capacity = settings.web_search_cache_entries
        self._cache: OrderedDict[tuple[str, str, int], tuple[float, list[dict[str, Any]]]] = OrderedDict()

    @property
    def available(self) -> bool:
        return bool(self._api_key)

    async def search(
        self,
        query: str,
        max_results: int = 5,
        *,
        raise_on_failure: bool = False,
        search_depth: str = "basic",
    ) -> tuple[list[dict[str, Any]], bool]:
        if not self._api_key:
            return [], False
        query = query.strip()
        if not query or len(query) > 4000:
            raise WebSearchInvalidQuery("Search query must contain 1–4000 characters")
        max_results = max(1, min(int(max_results), 20))
        now = time.monotonic()
        for key, (at, _) in list(self._cache.items()):
            if now - at >= _CACHE_TTL_SECONDS:
                del self._cache[key]
        depth = search_depth if search_depth in {"basic", "advanced"} else "basic"
        cache_key = (query, depth, max_results)
        cached = self._cache.get(cache_key)
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.post(
                    "https://api.tavily.com/search",
                    json={
                        "api_key": self._api_key,
                        "query": query,
                        "max_results": max_results,
                        "search_depth": depth,
                    },
                )
                resp.raise_for_status()
                results = [
                    {
                        "title": r.get("title", "")[:512],
                        "url": r.get("url", "")[:2048],
                        "content": r.get("content", "")[:1000],
                    }
                    for r in resp.json().get("results", [])[:max_results]
                ]
            self._cache[cache_key] = (time.monotonic(), results)
            self._cache.move_to_end(cache_key)
            while len(self._cache) > self._capacity:
                self._cache.popitem(last=False)
            return results, False
        except Exception as exc:  # noqa: BLE001 — 网络失败走缓存兜底
            log.warning("tavily_failed", error_type=type(exc).__name__,
                        status_code=getattr(getattr(exc, "response", None), "status_code", None))
            if cached and time.monotonic() - cached[0] < _CACHE_TTL_SECONDS:
                self._cache.move_to_end(cache_key)
                return cached[1], True
            if (
                raise_on_failure
                and isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code == 400
            ):
                raise WebSearchInvalidQuery("Tavily rejected the query") from exc
            if raise_on_failure:
                raise WebSearchUnavailable("Tavily search failed") from exc
            return [], False
