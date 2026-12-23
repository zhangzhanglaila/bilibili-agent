"""Tests for BM25 index and hybrid search."""
from __future__ import annotations

import pytest

from core.bm25 import BM25Index, _tokenize


class TestTokenize:
    def test_chinese_text(self):
        tokens = _tokenize("赶海蛤蜊捕捉技巧")
        assert len(tokens) > 0
        assert all(isinstance(t, str) for t in tokens)

    def test_english_text(self):
        tokens = _tokenize("hello world python")
        assert "hello" in tokens
        assert "world" in tokens

    def test_mixed_text(self):
        tokens = _tokenize("B站视频分析tool")
        assert len(tokens) > 0

    def test_empty_text(self):
        tokens = _tokenize("")
        assert tokens == []


class TestBM25Index:
    def test_add_and_search(self):
        idx = BM25Index()
        idx.add_documents(
            ["doc1", "doc2", "doc3"],
            ["赶海蛤蜊捕捉", "美食制作教程", "游戏攻略分享"],
        )
        results = idx.search("蛤蜊", limit=2)
        assert len(results) > 0
        assert results[0]["id"] == "doc1"

    def test_search_returns_sorted(self):
        idx = BM25Index()
        idx.add_documents(
            ["d1", "d2", "d3"],
            ["python programming tutorial", "cooking recipe guide", "python data science"],
        )
        results = idx.search("python", limit=3)
        assert len(results) >= 2
        # Both python docs should appear
        ids = [r["id"] for r in results]
        assert "d1" in ids
        assert "d3" in ids

    def test_search_limit(self):
        idx = BM25Index()
        idx.add_documents(
            [f"doc{i}" for i in range(20)],
            [f"document number {i} about testing" for i in range(20)],
        )
        results = idx.search("testing", limit=5)
        assert len(results) <= 5

    def test_empty_query(self):
        idx = BM25Index()
        idx.add_documents(["d1"], ["test text"])
        results = idx.search("", limit=5)
        assert results == []

    def test_empty_index(self):
        idx = BM25Index()
        results = idx.search("anything", limit=5)
        assert results == []

    def test_remove_by_doc_id(self):
        idx = BM25Index()
        idx.add_documents(
            ["d1", "d2", "d3"],
            ["alpha beta", "gamma delta", "alpha gamma"],
        )
        removed = idx.remove_by_doc_id("d1")
        assert removed == 1
        assert idx.N == 2
        results = idx.search("alpha", limit=5)
        ids = [r["id"] for r in results]
        assert "d1" not in ids

    def test_remove_nonexistent(self):
        idx = BM25Index()
        idx.add_documents(["d1"], ["text"])
        removed = idx.remove_by_doc_id("nonexistent")
        assert removed == 0
        assert idx.N == 1

    def test_clear(self):
        idx = BM25Index()
        idx.add_documents(["d1", "d2"], ["text1", "text2"])
        idx.clear()
        assert idx.N == 0
        assert idx.search("text", limit=5) == []

    def test_metadata_preserved(self):
        idx = BM25Index()
        idx.add_documents(
            ["d1"],
            ["test text"],
            [{"source": "test", "type": "article"}],
        )
        results = idx.search("test", limit=1)
        assert results[0]["metadata"]["source"] == "test"

    def test_score_positive(self):
        idx = BM25Index()
        idx.add_documents(["d1"], ["relevant document about testing"])
        results = idx.search("testing", limit=1)
        assert results[0]["score"] > 0


class TestRRFFusion:
    def test_rrf_basic(self):
        """Test RRF fusion merges results correctly."""
        from core.knowledge_base import KnowledgeBase
        kb = KnowledgeBase.__new__(KnowledgeBase)
        kb._bm25 = BM25Index()

        dense = [
            {"id": "d1", "text": "a", "metadata": {}, "score": 0.1},
            {"id": "d2", "text": "b", "metadata": {}, "score": 0.2},
        ]
        bm25 = [
            {"id": "d2", "text": "b", "metadata": {}, "score": 5.0},
            {"id": "d3", "text": "c", "metadata": {}, "score": 3.0},
        ]
        merged = kb._rrf_fusion(dense, bm25, limit=3, k=60)
        ids = [m["id"] for m in merged]
        # d2 appears in both, should rank highest
        assert ids[0] == "d2"
        assert len(merged) == 3

    def test_rrf_limit(self):
        from core.knowledge_base import KnowledgeBase
        kb = KnowledgeBase.__new__(KnowledgeBase)
        kb._bm25 = BM25Index()

        dense = [{"id": f"d{i}", "text": "", "metadata": {}, "score": float(i)} for i in range(10)]
        bm25 = [{"id": f"d{i}", "text": "", "metadata": {}, "score": float(10 - i)} for i in range(10)]
        merged = kb._rrf_fusion(dense, bm25, limit=5, k=60)
        assert len(merged) == 5
