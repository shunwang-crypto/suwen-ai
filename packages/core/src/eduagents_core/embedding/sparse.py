"""Legacy Qdrant TF/length approximation, retained for old indexes and rollback.

This encoder has no corpus IDF or measured average document length. It is not
native BM25 and is never used by the Milvus ingestion or retrieval path.
"""

from __future__ import annotations

import jieba
import xxhash

# 内置常见中文停用词 (50 个): 高频虚词/代词/语气词, 对检索几乎无区分度。
_STOPWORDS = frozenset(
    {
        "的", "了", "是", "在", "和", "有", "就", "不", "都", "而",
        "及", "与", "或", "也", "很", "到", "要", "会", "着", "之",
        "于", "其", "被", "把", "对", "从", "但", "并", "等", "这",
        "那", "你", "我", "他", "她", "它", "们", "吗", "呢", "吧",
        "啊", "一个", "我们", "你们", "他们", "以及", "因为", "所以", "如果", "没有",
    }
)


class Bm25SparseEncoder:
    """Historical name for the Qdrant approximation (no native BM25 or IDF).

    Qdrant IP and RRF do not automatically supply missing IDF. Keep the exact
    weights here so existing indexes and the old baseline remain reproducible.
    """

    K1 = 1.5
    B = 0.75
    AVG_DOC_LEN = 512.0

    def encode_document(self, text: str) -> dict[int, float]:
        """文档端: w = tf*(k1+1) / (tf + k1*(1 - b + b*doc_len/AVG_DOC_LEN))。"""
        tokens = self._tokenize(text)
        if not tokens:
            return {}
        tf: dict[int, int] = {}
        for token in tokens:
            idx = xxhash.xxh32_intdigest(token.encode())
            tf[idx] = tf.get(idx, 0) + 1
        length_norm = self.K1 * (1.0 - self.B + self.B * len(tokens) / self.AVG_DOC_LEN)
        return {
            idx: freq * (self.K1 + 1.0) / (freq + length_norm) for idx, freq in tf.items()
        }

    def encode_query(self, text: str) -> dict[int, float]:
        """查询端: 每个去重 token 权重 1.0。"""
        return {xxhash.xxh32_intdigest(token.encode()): 1.0 for token in self._tokenize(text)}

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        """jieba.lcut 分词, 过滤纯空白/单字符标点/停用词; 英文统一小写保证哈希稳定。"""
        tokens: list[str] = []
        for token in jieba.lcut(text):
            token = token.strip().lower()
            if not token:
                continue
            if len(token) == 1 and not token.isalnum():
                continue  # 单字符标点
            if token in _STOPWORDS:
                continue
            tokens.append(token)
        return tokens
