"""Text chunking utilities for the RAG knowledge base.

The original implementation cut text purely by token count, which regularly split a
sentence in half and hurt both embedding quality and BM25 term statistics. This module
keeps chunks aligned with sentence / paragraph boundaries while preserving the
``chunk_size`` / ``overlap`` budget expressed in tokens.
"""
from __future__ import annotations

import re
from typing import Callable, List, Optional

try:
    import tiktoken
except Exception:  # pragma: no cover
    tiktoken = None

# 句子级切分：中英文句末标点、分号、换行都视为边界，并保留标点。
_SENTENCE_BOUNDARY_RE = re.compile(r"(?<=[。！？!?；;\.])\s*|\n+")


def _split_sentences(text: str) -> List[str]:
    parts = [part.strip() for part in _SENTENCE_BOUNDARY_RE.split(text) if part and part.strip()]
    return parts or ([text.strip()] if text.strip() else [])


def _default_token_counter() -> Optional[Callable[[str], int]]:
    if tiktoken is None:
        return None
    try:
        encoding = tiktoken.get_encoding("cl100k_base")
    except Exception:  # pragma: no cover
        return None

    def count(text: str) -> int:
        return len(encoding.encode(text))

    return count


def _default_encode_decode() -> Optional[tuple[Callable[[str], List[int]], Callable[[List[int]], str]]]:
    if tiktoken is None:
        return None
    try:
        encoding = tiktoken.get_encoding("cl100k_base")
    except Exception:  # pragma: no cover
        return None
    return encoding.encode, encoding.decode


def split_text(text: str, chunk_size: int = 320, overlap: int = 60) -> List[str]:
    """Split *text* into sentence-aware overlapping chunks.

    Args:
        text: raw text to split.
        chunk_size: soft upper bound of tokens per chunk.
        overlap: tokens of context carried from the previous chunk.

    Returns:
        A list of non-empty chunk strings, in original order.
    """
    clean = (text or "").strip()
    if not clean:
        return []
    chunk_size = max(32, int(chunk_size or 320))
    overlap = max(0, min(int(overlap or 0), chunk_size // 2))

    counter = _default_token_counter()
    if counter is None:
        return _split_by_words(clean, chunk_size, overlap)

    sentences = _split_sentences(clean)
    if not sentences:
        return []

    # 先按句子累积；单个句子本身超预算时退化为 token 硬切分。
    pieces: List[str] = []
    for sentence in sentences:
        if counter(sentence) <= chunk_size:
            pieces.append(sentence)
            continue
        encode_decode = _default_encode_decode()
        if encode_decode is None:
            pieces.append(sentence)
            continue
        encode, decode = encode_decode
        token_ids = encode(sentence)
        start = 0
        while start < len(token_ids):
            end = min(len(token_ids), start + chunk_size)
            pieces.append(decode(token_ids[start:end]).strip())
            if end >= len(token_ids):
                break
            start = max(end - overlap, start + 1)

    chunks: List[str] = []
    current: List[str] = []
    current_tokens = 0
    for piece in pieces:
        piece_tokens = counter(piece)
        if current and current_tokens + piece_tokens > chunk_size:
            chunks.append("\n".join(current).strip())
            # 计算携带的 overlap 上下文：从末尾往前保留不超过 overlap 的整句。
            kept: List[str] = []
            kept_tokens = 0
            for previous in reversed(current):
                previous_tokens = counter(previous)
                if kept_tokens + previous_tokens > overlap and kept:
                    break
                if previous_tokens > overlap and not kept:
                    break
                kept.insert(0, previous)
                kept_tokens += previous_tokens
            current = kept
            current_tokens = kept_tokens
            # 若携带的上下文仍与当前句冲突，则清空上下文避免死循环。
            if current and current_tokens + piece_tokens > chunk_size:
                current = []
                current_tokens = 0
        current.append(piece)
        current_tokens += piece_tokens

    if current:
        chunks.append("\n".join(current).strip())
    return [chunk for chunk in chunks if chunk]


def _split_by_words(text: str, chunk_size: int, overlap: int) -> List[str]:
    words = text.split()
    if len(words) <= chunk_size:
        return [text]
    chunks: List[str] = []
    start = 0
    while start < len(words):
        end = min(len(words), start + chunk_size)
        chunks.append(" ".join(words[start:end]).strip())
        if end >= len(words):
            break
        start = max(end - overlap, start + 1)
    return [chunk for chunk in chunks if chunk]
