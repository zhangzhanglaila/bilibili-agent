"""BM25 sparse retrieval index with jieba tokenization for Chinese text."""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Dict, List

try:
    import jieba
except Exception:  # pragma: no cover
    jieba = None

# 仅保留中文、字母和数字，过滤标点/空白等无检索价值的 token。
_TOKEN_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]+")
# 高频停用词：不携带主题信息，参与 BM25 只会制造噪声。
_STOPWORDS = frozenset({
    "的", "了", "和", "是", "在", "我", "有", "就", "不", "人", "都", "一", "一个",
    "上", "也", "很", "到", "说", "要", "去", "你", "会", "着", "没有", "看", "好",
    "自己", "这", "那", "个", "吗", "呢", "吧", "啊", "与", "及", "或", "而", "但",
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "are", "be",
})


def _tokenize(text: str) -> list[str]:
    """Tokenize Chinese/English text using jieba, dropping punctuation and stopwords."""
    raw = str(text or "").lower()
    if not raw.strip():
        return []
    if jieba is not None:
        tokens = jieba.cut(raw)
    else:
        # Fallback: split on non-alphanumeric CJK character boundaries
        tokens = re.findall(r"[\u4e00-\u9fff]|[a-z0-9]+", raw)
    result: list[str] = []
    for token in tokens:
        token = token.strip()
        if len(token) < 2 or token in _STOPWORDS:
            continue
        if not _TOKEN_RE.match(token):
            continue
        result.append(token)
    return result


class BM25Index:
    """In-memory BM25 index for sparse keyword retrieval."""

    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self.doc_ids: list[str] = []
        self.doc_texts: list[str] = []
        self.doc_metadatas: list[dict[str, Any]] = []
        self.tokenized_docs: list[list[str]] = []
        self.doc_freqs: list[Counter] = []
        self.df: Counter = Counter()
        self.avgdl: float = 0.0
        self.N: int = 0

    def add_documents(
        self,
        ids: list[str],
        texts: list[str],
        metadatas: list[dict[str, Any]] | None = None,
    ) -> None:
        """Add documents to the index."""
        metadatas = metadatas or [{} for _ in ids]
        for doc_id, text, metadata in zip(ids, texts, metadatas):
            self.doc_ids.append(doc_id)
            self.doc_texts.append(text)
            self.doc_metadatas.append(metadata)
            tokens = _tokenize(text)
            self.tokenized_docs.append(tokens)
            freq = Counter(tokens)
            self.doc_freqs.append(freq)
            for term in set(tokens):
                self.df[term] += 1
        self.N = len(self.doc_ids)
        total_len = sum(len(tokens) for tokens in self.tokenized_docs)
        self.avgdl = total_len / max(self.N, 1)

    def search(
        self,
        query: str,
        limit: int = 10,
        metadata_filter: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Search for documents matching the query. Returns sorted by relevance (best first)."""
        if not self.N or not query.strip():
            return []
        query_tokens = _tokenize(query)
        if not query_tokens:
            return []

        scores: list[tuple[float, int]] = []
        for i in range(self.N):
            if metadata_filter and not self._matches_filter(self.doc_metadatas[i], metadata_filter):
                continue
            score = self._score(query_tokens, i)
            # 完全不含查询词的文档不进入候选集，避免零分结果污染 RRF 融合与重排。
            if score > 0:
                scores.append((score, i))

        scores.sort(key=lambda x: (-x[0], x[1]))
        results = []
        for score, idx in scores[:limit]:
            results.append({
                "id": self.doc_ids[idx],
                "text": self.doc_texts[idx],
                "metadata": self.doc_metadatas[idx],
                "score": float(score),
            })
        return results

    @staticmethod
    def _matches_filter(metadata: dict[str, Any], metadata_filter: dict[str, Any]) -> bool:
        metadata = metadata or {}
        for key, value in metadata_filter.items():
            if str(metadata.get(key) or "") != str(value):
                return False
        return True

    def _score(self, query_tokens: list[str], doc_idx: int) -> float:
        """Compute BM25 score for a document given query tokens."""
        freq = self.doc_freqs[doc_idx]
        doc_len = len(self.tokenized_docs[doc_idx])
        score = 0.0
        for qt in query_tokens:
            if qt not in freq:
                continue
            tf = freq[qt]
            df = self.df.get(qt, 0)
            idf = math.log((self.N - df + 0.5) / (df + 0.5) + 1.0)
            tf_norm = (tf * (self.k1 + 1)) / (tf + self.k1 * (1 - self.b + self.b * doc_len / max(self.avgdl, 1)))
            score += idf * tf_norm
        return score

    def remove_by_doc_id(self, document_id: str) -> int:
        """Remove all chunks belonging to a document. Returns count removed.

        支持三种匹配方式：chunk id 精确匹配、chunk id 前缀 ``{document_id}:``、以及元数据
        ``document_id`` 字段匹配，保证删除文档后稀疏索引不会残留旧分块。
        """
        if not document_id:
            return 0
        keep_indices = []
        for i, did in enumerate(self.doc_ids):
            metadata = self.doc_metadatas[i] or {}
            is_same = (
                did == document_id
                or str(did).startswith(f"{document_id}:")
                or str(metadata.get("document_id") or "") == document_id
            )
            if not is_same:
                keep_indices.append(i)
        if len(keep_indices) == len(self.doc_ids):
            return 0
        removed = len(self.doc_ids) - len(keep_indices)
        self._rebuild_from_indices(keep_indices)
        return removed

    def clear(self) -> None:
        """Remove all documents."""
        self.doc_ids.clear()
        self.doc_texts.clear()
        self.doc_metadatas.clear()
        self.tokenized_docs.clear()
        self.doc_freqs.clear()
        self.df.clear()
        self.avgdl = 0.0
        self.N = 0

    def _rebuild_from_indices(self, indices: list[int]) -> None:
        """Rebuild internal state from a subset of document indices."""
        self.doc_ids = [self.doc_ids[i] for i in indices]
        self.doc_texts = [self.doc_texts[i] for i in indices]
        self.doc_metadatas = [self.doc_metadatas[i] for i in indices]
        self.tokenized_docs = [self.tokenized_docs[i] for i in indices]
        self.doc_freqs = [self.doc_freqs[i] for i in indices]
        self.df = Counter()
        for freq in self.doc_freqs:
            for term in freq:
                self.df[term] += 1
        self.N = len(self.doc_ids)
        total_len = sum(len(tokens) for tokens in self.tokenized_docs)
        self.avgdl = total_len / max(self.N, 1)
