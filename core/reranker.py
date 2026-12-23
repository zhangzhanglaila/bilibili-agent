"""Reranker module for improving retrieval precision.

Provides two implementations:
1. EmbeddingReranker - re-scores using the existing embedding model (lightweight)
2. CrossEncoderReranker - uses a cross-encoder model (higher quality, needs more memory)
"""
from __future__ import annotations

import math
from typing import Any, Dict, List


class Reranker:
    """Base reranker interface."""

    def rerank(
        self,
        query: str,
        documents: List[Dict[str, Any]],
        top_k: int = 4,
    ) -> List[Dict[str, Any]]:
        """Rerank documents by relevance to query. Returns top_k results."""
        raise NotImplementedError


class EmbeddingReranker(Reranker):
    """Re-scores documents using cosine similarity with the embedding model.

    Documents are re-embedded directly rather than reusing the distance returned by the
    vector store: distances produced by Chroma / RRF fusion are not comparable cosine
    similarities, so recomputing them gives a consistent relevance scale.
    """

    def __init__(
        self,
        embeddings: Any,
        mmr_lambda: float = 1.0,
        similarity_threshold: float = 1.0,
    ) -> None:
        """
        Args:
            embeddings: embedding backend.
            mmr_lambda: MMR 相关性/多样性权衡系数，1.0 表示纯相关性排序（关闭 MMR），
                越小越偏向多样性（避免同一文档/近似重复分块占据多个结果位）。
            similarity_threshold: 候选与已选结果余弦相似度超过该阈值时视为近似重复并跳过，
                1.0 表示不做近似去重。
        """
        self._embeddings = embeddings
        self._mmr_lambda = max(0.0, min(1.0, float(mmr_lambda)))
        self._similarity_threshold = max(0.0, min(1.0, float(similarity_threshold)))

    def rerank(
        self,
        query: str,
        documents: List[Dict[str, Any]],
        top_k: int = 4,
    ) -> List[Dict[str, Any]]:
        if not documents:
            return []
        if not query.strip():
            return documents[:top_k]

        try:
            query_vec = self._embeddings.embed_query(query)
        except Exception:
            return documents[:top_k]

        # Batch-encode all candidate texts in a single call: one tokenizer pass instead of N.
        texts = [str(doc.get("text", "") or "") for doc in documents]
        doc_vecs: List[List[float]] | None = None
        embed_documents = getattr(self._embeddings, "embed_documents", None)
        if callable(embed_documents):
            try:
                doc_vecs = list(embed_documents(texts))
            except Exception:
                doc_vecs = None
        if doc_vecs is None or len(doc_vecs) != len(documents):
            doc_vecs = []
            for text in texts:
                try:
                    doc_vecs.append(self._embeddings.embed_query(text))
                except Exception:
                    doc_vecs.append([])

        candidates = []
        for doc, text, doc_vec in zip(documents, texts, doc_vecs):
            if not text.strip() or not doc_vec:
                candidates.append((doc, 0.0, doc_vec))
                continue
            try:
                sim = self._cosine_similarity(query_vec, doc_vec)
            except Exception:
                sim = 0.0
            candidates.append((doc, sim, doc_vec))

        if self._mmr_lambda >= 0.999 or len(candidates) <= top_k:
            ordered = sorted(candidates, key=lambda x: -x[1])[:top_k]
        else:
            ordered = self._mmr_select(candidates, top_k)

        # 回写统一的“距离型”相关性分数：score = 1 - cosine（越小越相关），
        # 使前端展示的相关性与重排后的顺序保持一致。
        results: List[Dict[str, Any]] = []
        for doc, sim, _ in ordered:
            enriched = dict(doc)
            enriched["score"] = round(max(0.0, min(1.0, 1.0 - float(sim))), 6)
            results.append(enriched)
        return results

    def _mmr_select(self, candidates: list, top_k: int) -> list:
        """Maximal Marginal Relevance: 在相关性与多样性之间取平衡。

        迭代选择：每轮在剩余候选中最大化
            λ · sim(query, doc) − (1−λ) · max_{selected} sim(doc, selected)
        并跳过与已选结果余弦相似度超过阈值的近似重复项。
        """
        selected: list = []
        remaining = list(candidates)
        while remaining and len(selected) < top_k:
            best_index = -1
            best_value = float("-inf")
            for index, (doc, rel, vec) in enumerate(remaining):
                max_sim_to_selected = 0.0
                if selected and vec:
                    for _, _, selected_vec in selected:
                        if not selected_vec:
                            continue
                        sim = self._cosine_similarity(vec, selected_vec)
                        if sim > max_sim_to_selected:
                            max_sim_to_selected = sim
                if selected and max_sim_to_selected >= self._similarity_threshold:
                    continue
                value = self._mmr_lambda * rel - (1.0 - self._mmr_lambda) * max_sim_to_selected
                if value > best_value:
                    best_value = value
                    best_index = index
            if best_index < 0:
                break
            selected.append(remaining.pop(best_index))
        # 若阈值过滤导致不足 top_k，用剩余候选中相关性最高的补齐，保证返回条数稳定。
        if len(selected) < top_k:
            remaining.sort(key=lambda item: -item[1])
            selected.extend(remaining[: top_k - len(selected)])
        return selected

    @staticmethod
    def _cosine_similarity(a: list[float], b: list[float]) -> float:
        if not a or not b or len(a) != len(b):
            return 0.0
        dot = sum(x * y for x, y in zip(a, b))
        norm_a = math.sqrt(sum(x * x for x in a))
        norm_b = math.sqrt(sum(x * x for x in b))
        if norm_a == 0 or norm_b == 0:
            return 0.0
        return dot / (norm_a * norm_b)


class CrossEncoderReranker(Reranker):
    """Uses a cross-encoder model for higher quality reranking.

    Requires sentence-transformers with a cross-encoder model.
    """

    def __init__(self, model_name: str = "BAAI/bge-reranker-base") -> None:
        self._model_name = model_name
        self._model = None
        self._load_failed = False

    def _load_model(self) -> Any:
        if self._model is None and not self._load_failed:
            try:
                # 先预加载 pyarrow，规避 Windows 下 sentence-transformers 级联导入 datasets/pyarrow
                # 时的原生访问冲突（与 core.knowledge_base 中的处理一致）。
                try:
                    import pyarrow  # noqa: F401
                except Exception:
                    pass
                from sentence_transformers import CrossEncoder
                self._model = CrossEncoder(self._model_name)
            except Exception:
                # 模型不可用时只尝试加载一次，避免每次检索都重复触发网络/磁盘加载。
                self._load_failed = True
                return None
        return self._model

    def rerank(
        self,
        query: str,
        documents: List[Dict[str, Any]],
        top_k: int = 4,
    ) -> List[Dict[str, Any]]:
        if not documents:
            return []
        if not query.strip():
            return documents[:top_k]

        model = self._load_model()
        if model is None:
            return documents[:top_k]

        pairs = [(query, str(doc.get("text", "") or "")) for doc in documents]
        try:
            scores = model.predict(pairs)
        except Exception:
            return documents[:top_k]

        scored = list(zip(documents, scores))
        scored.sort(key=lambda x: -float(x[1]))
        return [item[0] for item in scored[:top_k]]


def build_reranker(
    embeddings: Any = None,
    model_name: str = "embedding",
    *,
    mmr_lambda: float = 1.0,
    similarity_threshold: float = 1.0,
) -> Reranker:
    """Factory function to build a reranker based on config.

    ``mmr_lambda`` < 1.0 时为 embedding reranker 启用 MMR 多样性重排；
    默认 1.0 保持纯相关性排序的既有行为。
    """
    if model_name == "embedding" or embeddings is None:
        return EmbeddingReranker(
            embeddings,
            mmr_lambda=mmr_lambda,
            similarity_threshold=similarity_threshold,
        )
    return CrossEncoderReranker(model_name)
