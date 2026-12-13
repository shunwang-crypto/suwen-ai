"""Bounded task evidence registry and an independently selected context view."""

from __future__ import annotations

import math

from ..retrieval.sanitize import sanitize_retrieved_text


class TaskEvidence:
    def __init__(self, state, settings):
        self.state, self.settings = state, settings
        scope = {
            "tenant_id": state.get("tenant_id", ""),
            "owners": sorted(state.get("owner_ids") or [state.get("tenant_id", "")]),
            "kbs": sorted(state.get("kb_ids") or ([state["kb_id"]] if state.get("kb_id") else [])),
        }
        if state.get("_evidence_scope", scope) != scope:
            self.reset(preserve_budget=True)
        state["_evidence_scope"] = scope
        state.setdefault("_evidence_registry", {})
        state.setdefault("_evidence_rankings", [])
        # Upgrade trusted host checkpoints from the previous evidence format.
        if not state["_evidence_registry"] and state.get("evidences"):
            self.merge(state["evidences"], key="checkpoint")

    def reset(self, *, preserve_budget=False):
        budget = dict(self.state.get("_retrieval_budget", {})) if preserve_budget else {}
        self.state.update(
            _evidence_registry={},
            _evidence_rankings=[],
            _retrieval_queries={},
            _retrieval_budget=budget,
            evidences=[],
            kb_searched=False,
            kb_search_status="not_started",
            confident=False,
        )

    def normalize(self, item):
        if not isinstance(item, dict):
            return None
        scope = self.state["_evidence_scope"]
        cid, doc = item.get("chunk_id"), item.get("doc_id")
        kb = item.get("kb_id") or (scope["kbs"][0] if len(scope["kbs"]) == 1 else "")
        tenant = item.get("tenant_id") or scope["tenant_id"]
        if not all(isinstance(v, str) and 0 < len(v) <= 128 for v in (cid, doc, kb, tenant)):
            return None
        if kb not in scope["kbs"] or tenant not in scope["owners"]:
            return None
        text, hits = sanitize_retrieved_text(str(item.get("text") or ""))
        heading, _ = sanitize_retrieved_text(str(item.get("heading_path") or ""))
        if not text.strip():
            return None
        result = {
            "chunk_id": cid,
            "doc_id": doc,
            "kb_id": kb,
            "tenant_id": tenant,
            "text": text[: self.settings.retrieval_evidence_text_chars],
            "heading_path": heading[:512],
            "page_start": item.get("page_start"),
            "sanitized": bool(hits) or bool(item.get("sanitized")),
        }
        page = result["page_start"]
        if page is not None and (type(page) is not int or not 0 <= page < 10_000_000):
            result["page_start"] = None
        for key in ("document_version", "parent_id", "page_end", "score"):
            if key in item:
                value = item[key]
                if key == "document_version":
                    if type(value) is not int or not 0 <= value < 2**63:
                        return None
                elif key == "parent_id":
                    if value is not None and (not isinstance(value, str) or len(value) > 128):
                        continue
                elif key == "score":
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                    ):
                        continue
                elif value is not None and (type(value) is not int or not 0 <= value < 10_000_000):
                    continue
                result[key] = value
        if not item.get("tenant_id") or item.get("_tenant_inferred"):
            result["_tenant_inferred"] = True
        quote = item.get("matched_quote")
        if isinstance(quote, str) and quote and quote in " ".join(result["text"].split()):
            result["matched_quote"] = quote[: self.settings.retrieval_evidence_text_chars]
        return result

    def registered(self):
        registry = self.state["_evidence_registry"]
        return [item for item in registry.values() if self.normalize(item) is not None]

    def merge(self, items, *, key, sequence=None):
        registry = self.state["_evidence_registry"]
        ids, dropped = [], 0
        for value in items:
            item = self.normalize(value)
            if item is None:
                dropped += 1
                continue
            cid = item["chunk_id"]
            previous = registry.get(cid)
            if previous and any(previous[k] != item[k] for k in ("doc_id", "tenant_id", "kb_id")):
                dropped += 1
                continue
            if previous and any(
                previous.get(k) != item.get(k) for k in ("text", "document_version")
            ):
                for query in self.state.get("_retrieval_queries", {}).get("kb", {}).values():
                    if cid in query.get("ids", []):
                        query["confident"] = False
                for ranking in self.state["_evidence_rankings"]:
                    ranking["ids"] = [value for value in ranking["ids"] if value != cid]
            if not previous and len(registry) >= self.settings.retrieval_max_registered_chunks:
                dropped += 1
                continue
            used = sum(len(e["text"]) for e in registry.values()) - len(
                (previous or {}).get("text", "")
            )
            remaining = self.settings.retrieval_registry_text_chars - used
            if remaining <= 0:
                dropped += 1
                continue
            item["text"] = item["text"][:remaining]
            if item.get("matched_quote") and item["matched_quote"] not in " ".join(
                item["text"].split()
            ):
                item.pop("matched_quote")
            registry[cid] = item
            if cid not in ids:
                ids.append(cid)
        rankings = self.state["_evidence_rankings"]
        sequence = (
            sequence
            if sequence is not None
            else max((r["sequence"] for r in rankings), default=0) + 1
        )
        rankings[:] = [r for r in rankings if r["key"] != key]
        if ids:
            rankings.append({"key": key, "sequence": sequence, "ids": ids})
        rankings.sort(key=lambda r: r["sequence"])
        del rankings[: -self.settings.retrieval_max_queries_per_turn - 1]
        self.select()
        return ids, dropped

    def select(self):
        registry = self.state["_evidence_registry"]
        scores = {}
        rankings = self.state["_evidence_rankings"]
        for ranking in rankings:
            for rank, cid in enumerate(ranking["ids"], 1):
                if cid in registry:
                    scores[cid] = scores.get(cid, 0) + 1 / (self.settings.rrf_k + rank)
        ordered = sorted(scores, key=lambda cid: scores[cid], reverse=True)
        limit = self.settings.retrieval_max_evidence_chunks
        recent = [cid for cid in (rankings[-1]["ids"] if rankings else []) if cid in registry]
        # Reserve context for the latest completed query; never compare raw
        # relevance scores from different queries or permanently pin the first N.
        reserved = recent[: max(1, math.ceil(limit / 3))]
        chosen = [*reserved, *(cid for cid in ordered if cid not in reserved)][:limit]
        budget = min(
            self.settings.retrieval_active_text_chars,
            self.settings.harness_context_window_tokens // 4,
        )
        active = []
        for cid in chosen:
            if budget <= 0:
                break
            item = {
                **registry[cid],
                "text": registry[cid]["text"][:budget],
                "selection_score": scores[cid],
            }
            budget -= len(item["text"])
            active.append(item)
        self.state["evidences"] = active
        active_ids = {e["chunk_id"] for e in active}
        complete_ids = {
            e["chunk_id"] for e in active if e["text"] == registry[e["chunk_id"]]["text"]
        }
        self.state["confident"] = any(
            q.get("status") == "success"
            and q.get("confident")
            and q.get("ids")
            and set(q["ids"]) <= active_ids & complete_ids
            for q in self.state.get("_retrieval_queries", {}).get("kb", {}).values()
        )

    def retain(self, items):
        valid = {item["chunk_id"]: item for item in items}
        registry = self.state["_evidence_registry"]
        registry.clear()
        registry.update(valid)
        self.select()

    def context_sources(self, items, *, chars=None):
        budget = min(
            chars or self.settings.retrieval_read_text_chars,
            self.settings.harness_context_window_tokens // 4,
        )
        results = []
        allowance = budget // max(1, len(items))
        for item in items:
            if budget <= 0:
                break
            item = dict(item)
            field = "text" if "text" in item else "content"
            quote = item.get("matched_quote") or ""
            text_limit = allowance // 2 if quote else allowance
            item[field] = item.get(field, "")[:text_limit]
            if quote:
                item["matched_quote"] = quote[: allowance - len(item[field])]
            budget -= len(item[field]) + len(item.get("matched_quote") or "")
            results.append(item)
        return results
