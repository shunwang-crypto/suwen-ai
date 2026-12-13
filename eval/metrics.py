"""检索评估指标 (纯函数, 无外部依赖)。

Hit/MRR 使用按名次的布尔标记；Recall/nDCG 使用独立 qrels 和结果 ID。
章节级 Hit 不等于完整 Chunk Recall。未检索到的相关文档仍属于 qrels 分母及 IDCG。
"""

from __future__ import annotations

import math


def hit_rate_at_k(results: list[list[bool]], k: int) -> float:
    """Hit Rate@k。

    公式::

        hit_rate@k = (1/N) * Σ_i 1[∃ j ≤ k, rel_{i,j} = 1]

    即前 k 个结果中至少命中一个相关 chunk 的问题占比。N = 0 时返回 0.0。
    """
    if not results:
        return 0.0
    hits = sum(1 for row in results if any(row[:k]))
    return hits / len(results)


def mrr(results: list[list[bool]]) -> float:
    """Mean Reciprocal Rank。

    公式::

        MRR = (1/N) * Σ_i 1 / rank_i

    rank_i 为第 i 个问题首个相关结果的名次 (1-based);
    整列无相关时该问题贡献 0。N = 0 时返回 0.0。
    """
    if not results:
        return 0.0
    total = 0.0
    for row in results:
        for rank, relevant in enumerate(row, start=1):
            if relevant:
                total += 1.0 / rank
                break
    return total / len(results)


def recall_at_k(rankings: dict[str, list[str]], qrels: dict[str, dict[str, float]], k: int) -> float:
    """Macro Recall over all qrels queries, including missing rankings (zero).

    Each relevant document (grade > 0) counts once, including documents absent
    from retrieval. Unanswerable qrels (no positives) contribute zero.
    """
    if k <= 0:
        raise ValueError("k must be positive")
    values = []
    for qid, labels in qrels.items():
        relevant = {cid for cid, grade in labels.items() if grade > 0}
        found = set(rankings.get(qid, [])[:k]) & relevant
        values.append(len(found) / len(relevant) if relevant else 0.0)
    return sum(values) / len(values) if values else 0.0


def ndcg_at_k(rankings: dict[str, list[str]], qrels: dict[str, dict[str, float]], k: int) -> float:
    """Standard graded nDCG: gain=2**grade-1, IDCG from all qrels positives.

    Duplicate result IDs occupy a rank but cannot earn a second gain.
    """
    if k <= 0:
        raise ValueError("k must be positive")
    values = []
    for qid, labels in qrels.items():
        ideal = sorted((grade for grade in labels.values() if grade > 0), reverse=True)[:k]
        idcg = sum((2**grade - 1) / math.log2(rank + 1) for rank, grade in enumerate(ideal, 1))
        dcg, seen = 0.0, set()
        for rank, cid in enumerate(rankings.get(qid, [])[:k], 1):
            if cid not in seen:
                dcg += (2**labels.get(cid, 0) - 1) / math.log2(rank + 1)
                seen.add(cid)
        values.append(dcg / idcg if idcg else 0.0)
    return sum(values) / len(values) if values else 0.0
