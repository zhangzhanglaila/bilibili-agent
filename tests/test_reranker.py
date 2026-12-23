"""Tests for reranker module."""
from __future__ import annotations

import math

import pytest

from core.reranker import EmbeddingReranker, CrossEncoderReranker, build_reranker


class MockEmbeddings:
    """Simple mock embeddings for testing."""
    def embed_query(self, text: str) -> list[float]:
        # Create deterministic vectors based on text content
        vec = [0.0] * 8
        for i, ch in enumerate(text.lower()[:8]):
            vec[i] = ord(ch) / 255.0
        return vec


@pytest.fixture
def embeddings():
    return MockEmbeddings()


@pytest.fixture
def sample_docs():
    return [
        {"id": "d1", "text": "赶海蛤蜊捕捉技巧", "metadata": {}, "score": 0.5},
        {"id": "d2", "text": "美食制作教程分享", "metadata": {}, "score": 0.3},
        {"id": "d3", "text": "游戏攻略详细讲解", "metadata": {}, "score": 0.7},
        {"id": "d4", "text": "赶海收获满满蛤蜊", "metadata": {}, "score": 0.4},
    ]


class TestEmbeddingReranker:
    def test_rerank_returns_top_k(self, embeddings, sample_docs):
        reranker = EmbeddingReranker(embeddings)
        results = reranker.rerank("赶海", sample_docs, top_k=2)
        assert len(results) == 2

    def test_rerank_empty_docs(self, embeddings):
        reranker = EmbeddingReranker(embeddings)
        results = reranker.rerank("query", [], top_k=4)
        assert results == []

    def test_rerank_empty_query(self, embeddings, sample_docs):
        reranker = EmbeddingReranker(embeddings)
        results = reranker.rerank("", sample_docs, top_k=2)
        assert len(results) == 2

    def test_rerank_preserves_all_docs(self, embeddings, sample_docs):
        reranker = EmbeddingReranker(embeddings)
        results = reranker.rerank("赶海", sample_docs, top_k=10)
        assert len(results) == len(sample_docs)

    def test_cosine_similarity_identical(self):
        vec = [1.0, 2.0, 3.0]
        sim = EmbeddingReranker._cosine_similarity(vec, vec)
        assert abs(sim - 1.0) < 1e-6

    def test_cosine_similarity_orthogonal(self):
        a = [1.0, 0.0]
        b = [0.0, 1.0]
        sim = EmbeddingReranker._cosine_similarity(a, b)
        assert abs(sim) < 1e-6

    def test_cosine_similarity_empty(self):
        assert EmbeddingReranker._cosine_similarity([], []) == 0.0


class TestCrossEncoderReranker:
    def test_fallback_when_model_unavailable(self, sample_docs):
        reranker = CrossEncoderReranker("nonexistent-model-xyz")
        results = reranker.rerank("query", sample_docs, top_k=2)
        # Falls back to returning first top_k
        assert len(results) == 2


class TestBuildReranker:
    def test_build_embedding_reranker(self, embeddings):
        reranker = build_reranker(embeddings, "embedding")
        assert isinstance(reranker, EmbeddingReranker)

    def test_build_cross_encoder_reranker(self, embeddings):
        reranker = build_reranker(embeddings, "BAAI/bge-reranker-base")
        assert isinstance(reranker, CrossEncoderReranker)
