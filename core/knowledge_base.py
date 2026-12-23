"""RAG knowledge base with Chroma-first storage and a local JSON fallback."""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List

from core.bm25 import BM25Index
from core.chunking import split_text
from core.config import CONFIG
from core.observability import end_trace, trace_block
from core.reranker import build_reranker

try:
    import tiktoken
except Exception:  # pragma: no cover
    tiktoken = None

try:
    from langchain_chroma import Chroma
except Exception:  # pragma: no cover
    Chroma = None

try:
    import chromadb
except Exception:  # pragma: no cover
    chromadb = None

try:
    from langchain_core.embeddings import Embeddings
except Exception:  # pragma: no cover
    class Embeddings:  # type: ignore[no-redef]
        pass

# sentence-transformers 体积大且首次导入耗时长，这里改为按需延迟导入；
# 保留模块级名字仅作为兼容占位，实际加载通过 _get_sentence_transformer_class() 完成。
SentenceTransformer = None


def _get_sentence_transformer_class():
    """延迟导入 SentenceTransformer，避免仅 import core.knowledge_base 就加载深度学习栈。"""
    try:
        # 兼容性修复：在 Windows + Python 3.10 + 新版 sentence-transformers 组合下，
        # sentence-transformers 会级联导入 datasets/pyarrow，若 pyarrow 尚未加载，
        # 某些环境下会触发原生访问冲突（0xC0000005 / segfault）。
        # 先预加载 pyarrow，可绕开该导入顺序冲突（纯惰性路径，不影响其他平台）。
        try:
            import pyarrow  # noqa: F401
        except Exception:
            pass
        from sentence_transformers import SentenceTransformer as _SentenceTransformer
        return _SentenceTransformer
    except Exception:  # pragma: no cover
        return None


# 知识库文档数据类，包含文档 ID、正文内容和可选的元数据。
@dataclass
class Document:
    id: str
    text: str
    metadata: Dict[str, Any] = field(default_factory=dict)


# 运行时动态生成的脏数据来源标记，这些来源的记录不适合持久化到知识库。
DIRTY_RUNTIME_SOURCES = {"creator_briefing", "video_briefing", "hot_board_snapshot"}
# 静态样本数据来源标识
STATIC_SAMPLE_SOURCE = "knowledge_base"
# 静态样本数据类型
STATIC_SAMPLE_DATA_TYPE = "static_hot_case"
# 原始来源标识，用于追踪数据同步历史
STATIC_SAMPLE_ORIGINAL_SOURCE = "bilibili_hot_sync"


# 将文本拆分为中文字符串（1-6字）和英文数字词组（2-24字符）的混合 token 列表。
def keyword_tokens(text: str) -> List[str]:
    clean = str(text or "").lower()
    tokens = re.findall(r"[\u4e00-\u9fff]{1,6}|[a-z0-9]{2,24}", clean)
    return [token for token in tokens if token.strip()]


# 确定性向量嵌入实现，不依赖外部 API，在离线环境下也能生成向量。
class DeterministicEmbeddings(Embeddings):
    """Offline-safe embeddings so the vector layer can work without external APIs."""

    def __init__(self, dimension: int = 192) -> None:
        self.dimension = dimension

    def _tokenize(self, text: str) -> List[str]:
        return keyword_tokens(text)

    def _embed(self, text: str) -> List[float]:
        vector = [0.0] * self.dimension
        for token in self._tokenize(text):
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            for index in range(0, min(len(digest), self.dimension // 8)):
                slot = (digest[index] + index * 17) % self.dimension
                vector[slot] += ((digest[index] % 13) + 1) / 13.0
        norm = math.sqrt(sum(value * value for value in vector)) or 1.0
        return [value / norm for value in vector]

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        return [self._embed(text) for text in texts]

    def embed_query(self, text: str) -> List[float]:
        return self._embed(text)


# 基于 sentence-transformers 的语义向量嵌入，支持本地模型加载，失败时自动降级到确定性嵌入。
class SemanticEmbeddings(Embeddings):
    """Sentence-transformers based embeddings with deterministic fallback."""

    def __init__(
        self,
        model_name: str | None = None,
        device: str | None = None,
        cache_dir: str | None = None,
        fallback: Embeddings | None = None,
    ) -> None:
        self.model_name = (model_name or CONFIG.embedding_model_name or "BAAI/bge-small-zh-v1.5").strip()
        self.device = (device or CONFIG.embedding_device or "").strip() or None
        self.cache_dir = str(cache_dir or CONFIG.embedding_cache_dir or "").strip() or None
        self.fallback = fallback or DeterministicEmbeddings()
        self.provider = "sentence_transformers"
        self.load_error = ""
        self.using_fallback = False
        self._model = None
        self._load_model()

    def _load_model(self) -> None:
        if _get_sentence_transformer_class() is None:
            self.using_fallback = True
            self.provider = "deterministic_fallback"
            self.load_error = "sentence-transformers 未安装"
            return
        try:
            self._model = _load_sentence_transformer_model(self.model_name, self.device, self.cache_dir)
            self.using_fallback = False
            self.provider = "sentence_transformers"
            self.load_error = ""
        except Exception as exc:
            self._model = None
            self.using_fallback = True
            self.provider = "deterministic_fallback"
            self.load_error = str(exc)

    def _encode(self, texts: List[str]) -> List[List[float]]:
        if self._model is not None:
            vectors = self._model.encode(
                texts,
                normalize_embeddings=True,
                show_progress_bar=False,
                convert_to_numpy=True,
            )
            return vectors.tolist()
        return self.fallback.embed_documents(texts)

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        clean_texts = [str(text or "") for text in texts]
        return self._encode(clean_texts)

    def embed_query(self, text: str) -> List[float]:
        return self._encode([str(text or "")])[0]


@lru_cache(maxsize=4)
def _load_sentence_transformer_model(model_name: str, device: str | None, cache_dir: str | None):
    sentence_transformer_cls = _get_sentence_transformer_class()
    if sentence_transformer_cls is None:  # pragma: no cover
        raise RuntimeError("sentence-transformers 未安装")
    target = _resolve_local_sentence_transformer_path(model_name, cache_dir) or model_name
    init_kwargs: Dict[str, Any] = {}
    if device:
        init_kwargs["device"] = device
    if cache_dir:
        cache_path = Path(cache_dir)
        cache_path.mkdir(parents=True, exist_ok=True)
        init_kwargs["cache_folder"] = str(cache_path)
    if target != model_name:
        init_kwargs["local_files_only"] = True
    return sentence_transformer_cls(model_name_or_path=target, **init_kwargs)


def _resolve_local_sentence_transformer_path(model_name: str, cache_dir: str | None) -> str:
    model_name = str(model_name or "").strip()
    if not model_name:
        return ""
    direct_path = Path(model_name)
    if direct_path.exists():
        return str(direct_path)

    model_dir_name = f"models--{model_name.replace('/', '--')}"
    candidate_roots = []
    if cache_dir:
        candidate_roots.append(Path(cache_dir))
    candidate_roots.append(Path.home() / ".cache" / "huggingface" / "hub")

    for root in candidate_roots:
        model_root = root / model_dir_name
        snapshots = model_root / "snapshots"
        if not snapshots.exists():
            continue
        snapshot_dirs = [item for item in snapshots.iterdir() if item.is_dir()]
        if snapshot_dirs:
            snapshot_dirs.sort(key=lambda item: item.stat().st_mtime, reverse=True)
            return str(snapshot_dirs[0])
    return ""


@lru_cache(maxsize=1)
def build_default_embeddings() -> Embeddings:
    return SemanticEmbeddings()


# 知识库主类，基于 Chroma 向量库存储，支持 LangChain Chroma 和原生 ChromaDB 两种后端，
# 在均不可用时自动降级到 JSON 文件存储。
class KnowledgeBase:
    def __init__(self, persist_directory: str | None = None, collection_name: str = "bilibili_knowledge") -> None:
        self.persist_directory = Path(persist_directory or CONFIG.vector_db_path)
        self.persist_directory.mkdir(parents=True, exist_ok=True)
        self.collection_name = collection_name
        self.fallback_store_path = self.persist_directory / f"{self.collection_name}__fallback_store.json"
        self._fallback_lock = threading.RLock()
        self.embeddings = build_default_embeddings()
        self.vectorstore = None
        self.collection = None
        self.backend = "disabled"
        self.init_error = ""
        self.backend_detail = ""
        self._bm25 = BM25Index()
        self._bm25_dirty = True
        reranker_model = getattr(CONFIG, "reranker_model", "embedding")
        self._reranker = build_reranker(
            self.embeddings,
            reranker_model,
            mmr_lambda=float(getattr(CONFIG, "rerank_mmr_lambda", 1.0)),
            similarity_threshold=float(getattr(CONFIG, "rerank_similarity_threshold", 1.0)),
        )
        if Chroma is not None:
            try:
                self.vectorstore = Chroma(
                    collection_name=self.collection_name,
                    persist_directory=str(self.persist_directory),
                    embedding_function=self.embeddings,
                )
                self.backend = "langchain_chroma"
            except Exception as exc:
                self.vectorstore = None
                self.init_error = str(exc)
        if self.vectorstore is None and chromadb is not None:
            try:
                client = chromadb.PersistentClient(path=str(self.persist_directory))
                self.collection = client.get_or_create_collection(name=self.collection_name)
                self.backend = "chromadb"
                self.init_error = ""
            except Exception as exc:
                self.collection = None
                self.init_error = str(exc)
        if self.vectorstore is None and self.collection is None:
            missing_packages = []
            if Chroma is None:
                missing_packages.append("langchain-chroma")
            if chromadb is None:
                missing_packages.append("chromadb")
            detail_parts = []
            if missing_packages:
                detail_parts.append(f"缺少依赖：{', '.join(missing_packages)}")
            if self.init_error:
                detail_parts.append(self.init_error)
            self.backend = "disabled"
            self.backend_detail = "；".join(part for part in detail_parts if part).strip()
        if self.available():
            try:
                self._ensure_embedding_dimension()
                if self.collection_name == "bilibili_knowledge":
                    self._sanitize_vector_records()
                    self._migrate_fallback_store_to_vector()
            except Exception as exc:
                self.init_error = str(exc)
                raise

    # 启用 JSON 文件作为知识库的降级存储后端，当 Chroma 不可用时使用。
    def _enable_json_fallback(self, detail: str = "") -> None:
        self.backend = "json_fallback"
        self.backend_detail = detail.strip()
        if not self.fallback_store_path.exists():
            self._write_fallback_payload([])

    # 向 JSON 降级存储文件写入记录列表，使用临时文件原子替换保证数据一致性。
    def _write_fallback_payload(self, records: List[Dict[str, Any]]) -> None:
        payload = {
            "collection_name": self.collection_name,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "items": records,
        }
        temp_path = self.fallback_store_path.with_suffix(f"{self.fallback_store_path.suffix}.tmp")
        with self._fallback_lock:
            temp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            temp_path.replace(self.fallback_store_path)

    # 从 JSON 降级存储文件读取所有记录，处理文件不存在或格式错误等异常情况。
    def _load_fallback_records(self) -> List[Dict[str, Any]]:
        if not self.fallback_store_path.exists():
            self._write_fallback_payload([])
            return []
        with self._fallback_lock:
            try:
                payload = json.loads(self.fallback_store_path.read_text(encoding="utf-8"))
            except Exception:
                return []
        items = payload.get("items") if isinstance(payload, dict) else payload
        return [dict(item or {}) for item in (items or []) if isinstance(item, dict)]

    # 归一化向量记录的元数据，过滤掉运行时脏数据，并将静态样本标记为统一格式。
    def _normalize_vector_metadata(self, metadata: Dict[str, Any] | None) -> Dict[str, Any] | None:
        normalized = dict(metadata or {})
        source = str(normalized.get("source") or "").strip()
        original_source = str(normalized.get("original_source") or "").strip()
        if source in DIRTY_RUNTIME_SOURCES or original_source in DIRTY_RUNTIME_SOURCES:
            return None

        is_static_sample = (
            source == STATIC_SAMPLE_ORIGINAL_SOURCE
            or original_source == STATIC_SAMPLE_ORIGINAL_SOURCE
            or (
                source == STATIC_SAMPLE_SOURCE
                and str(normalized.get("data_type") or "").strip() == STATIC_SAMPLE_DATA_TYPE
            )
            or (
                source == STATIC_SAMPLE_SOURCE
                and not original_source
                and (normalized.get("board_type") or normalized.get("bvid"))
            )
        )
        if is_static_sample:
            normalized["source"] = STATIC_SAMPLE_SOURCE
            normalized["data_type"] = STATIC_SAMPLE_DATA_TYPE
            normalized["original_source"] = STATIC_SAMPLE_ORIGINAL_SOURCE
        return normalized

    # 清理向量库中的无效记录：移除脏数据来源的记录、重复 ID 记录，并重建集合。
    def _sanitize_vector_records(self) -> None:
        collection = self._active_collection()
        payload = collection.get(include=["documents", "metadatas"])
        ids = [str(item) for item in payload.get("ids") or []]
        if not ids:
            return
        documents = [str(item or "") for item in payload.get("documents") or []]
        metadatas = [dict(item or {}) for item in payload.get("metadatas") or []]

        next_ids: List[str] = []
        next_documents: List[str] = []
        next_metadatas: List[Dict[str, Any]] = []
        seen_ids: set[str] = set()
        changed = False

        for item_id, document, metadata in zip(ids, documents, metadatas):
            normalized = self._normalize_vector_metadata(metadata)
            if normalized is None:
                changed = True
                continue
            if normalized != metadata:
                changed = True
            if item_id in seen_ids:
                changed = True
                continue
            seen_ids.add(item_id)
            next_ids.append(item_id)
            next_documents.append(document)
            next_metadatas.append(normalized)

        if changed:
            self._recreate_collection(next_ids, next_documents, next_metadatas)

    # 将 JSON 降级存储中的历史数据迁移到向量库中，按 document_id 分组合并切片。
    def _migrate_fallback_store_to_vector(self) -> None:
        if not self.fallback_store_path.exists():
            return
        records = self._load_fallback_records()
        if not records:
            return

        grouped: Dict[str, Dict[str, Any]] = {}
        for record in records:
            metadata = self._normalize_vector_metadata(dict(record.get("metadata") or {}))
            if metadata is None:
                continue
            document_id = str(record.get("document_id") or metadata.get("document_id") or "").strip()
            if not document_id:
                continue
            metadata["document_id"] = document_id
            entry = grouped.setdefault(document_id, {"metadata": metadata, "chunks": []})
            chunk_index = int(metadata.get("chunk_index") or len(entry["chunks"]))
            entry["chunks"].append((chunk_index, str(record.get("text") or "").strip()))

        for document_id, entry in grouped.items():
            if self.exists(document_id=document_id):
                continue
            ordered_chunks = [text for _, text in sorted(entry["chunks"], key=lambda item: item[0]) if text]
            if not ordered_chunks:
                continue
            metadata = dict(entry["metadata"])
            metadata.pop("chunk_index", None)
            self.add_document(
                Document(
                    id=document_id,
                    text="\n".join(ordered_chunks),
                    metadata=metadata,
                )
            )

    # 判断单条记录是否匹配给定的元数据过滤器，用于降级存储的条件查询。
    def _record_matches_metadata(self, record: Dict[str, Any], metadata_filter: Dict[str, Any] | None = None) -> bool:
        filters = dict(metadata_filter or {})
        if not filters:
            return True
        metadata = dict(record.get("metadata") or {})
        document_id = str(record.get("document_id") or metadata.get("document_id") or "")
        for key, value in filters.items():
            if key == "document_id":
                if document_id != str(value):
                    return False
                continue
            if str(metadata.get(key) or "") != str(value):
                return False
        return True

    # 计算两个向量的余弦相似度分数，用于降级存储的向量检索。
    def _vector_score(self, query_vector: List[float], item_vector: List[float]) -> float:
        if not query_vector or not item_vector:
            return 0.0
        size = min(len(query_vector), len(item_vector))
        if size <= 0:
            return 0.0
        return sum(float(query_vector[index]) * float(item_vector[index]) for index in range(size))

    # 将长文本按指定 token 数量和重叠长度切分为多个小块；优先按句子边界切分（见 core.chunking）。
    def _split_text(self, text: str, chunk_size: int = 320, overlap: int = 60) -> List[str]:
        return split_text(text, chunk_size=chunk_size, overlap=overlap)

    # 要求向量后端必须可用，否则抛出清晰的错误说明，便于排查配置问题。
    def _require_vector_backend(self) -> None:
        if self.vectorstore is not None or self.collection is not None:
            return
        detail = self.init_error or "Chroma backend not initialized"
        raise RuntimeError(f"知识库当前不可用：未检测到可用的 Chroma 向量库。{detail}")

    # 检查知识库当前是否可用（至少有一种后端在正常工作）。
    def available(self) -> bool:
        return self.vectorstore is not None or self.collection is not None

    # 返回知识库中当前存储的文档（chunk）总数。
    def count(self) -> int:
        self._require_vector_backend()
        if self.backend == "json_fallback":
            return len(self._load_fallback_records())
        if self.vectorstore is not None:
            collection = getattr(self.vectorstore, "_collection", None)
            if collection is None:
                client = getattr(self.vectorstore, "_client", None)
                if client is not None:
                    try:
                        collection = client.get_collection(name=self.collection_name)
                    except Exception:
                        collection = None
            if collection is None:
                return 0
            return int(collection.count())
        if self.collection is not None:
            return int(self.collection.count())
        self._require_vector_backend()
        return 0

    # 返回知识库后端状态的完整诊断信息，包括后端类型、向量维度、嵌入模型、错误详情等。
    def backend_status(self) -> Dict[str, Any]:
        last_updated_at = ""
        try:
            mtimes = [item.stat().st_mtime for item in self.persist_directory.rglob("*") if item.exists()]
            if mtimes:
                last_updated_at = datetime.fromtimestamp(max(mtimes)).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            last_updated_at = ""
        legacy_fallback_count = 0
        try:
            legacy_fallback_count = len(self._load_fallback_records()) if self.fallback_store_path.exists() else 0
        except Exception:
            legacy_fallback_count = 0
        return {
            "available": self.available(),
            "backend": self.backend,
            "backend_detail": self.backend_detail,
            "persist_directory": str(self.persist_directory),
            "collection_name": self.collection_name,
            "document_count": self.count() if self.available() else 0,
            "init_error": self.init_error,
            "embedding_provider": getattr(self.embeddings, "provider", "deterministic"),
            "embedding_model": getattr(self.embeddings, "model_name", "deterministic"),
            "embedding_fallback": bool(getattr(self.embeddings, "using_fallback", False)),
            "embedding_error": getattr(self.embeddings, "load_error", ""),
            "legacy_fallback_exists": self.fallback_store_path.exists(),
            "legacy_fallback_record_count": legacy_fallback_count,
            "last_updated_at": last_updated_at,
        }

    # 获取当前正在使用的 Chroma/LangChain collection 对象，统一访问入口。
    def _active_collection(self):
        self._require_vector_backend()
        if self.vectorstore is not None:
            collection = getattr(self.vectorstore, "_collection", None)
            if collection is None:
                client = getattr(self.vectorstore, "_client", None)
                if client is not None:
                    collection = client.get_collection(name=self.collection_name)
            return collection
        if self.collection is not None:
            return self.collection
        self._require_vector_backend()
        return None

    # 将元数据过滤器字典转换为 Chroma 查询用的 where 子句格式。
    def _where_clause(self, metadata_filter: Dict[str, Any] | None = None) -> Dict[str, Any] | None:
        filters = dict(metadata_filter or {})
        if not filters:
            return None
        if len(filters) == 1:
            key, value = next(iter(filters.items()))
            return {key: {"$eq": value}}
        return {"$and": [{key: {"$eq": value}} for key, value in filters.items()]}

    # 获取当前嵌入模型生成的向量维度。
    def _embedding_dimension(self) -> int:
        return len(self.embeddings.embed_query("B站内容向量维度检查"))

    # 从向量库现有记录中获取实际存储的向量维度，用于检测维度不匹配问题。
    def _collection_embedding_dimension(self) -> int:
        collection = self._active_collection()
        payload = collection.get(limit=1, include=["embeddings"])
        embeddings = payload.get("embeddings")
        if embeddings is None or len(embeddings) == 0:
            return 0
        first = embeddings[0]
        if first is None:
            return 0
        return len(first)

    # 重建 Chroma collection：先删除旧 collection，再按新维度重新创建并批量写入数据。
    def _recreate_collection(self, ids: List[str], documents: List[str], metadatas: List[Dict[str, Any]]) -> None:
        client = None
        if self.vectorstore is not None:
            client = getattr(self.vectorstore, "_client", None)
        if client is None and self.collection is not None and chromadb is not None:
            client = chromadb.PersistentClient(path=str(self.persist_directory))
        if client is None:
            raise RuntimeError("Chroma collection 迁移失败：未找到可用 client。")

        try:
            client.delete_collection(name=self.collection_name)
        except Exception:
            pass

        if Chroma is not None:
            self.vectorstore = Chroma(
                collection_name=self.collection_name,
                persist_directory=str(self.persist_directory),
                embedding_function=self.embeddings,
            )
            self.collection = None
            target = getattr(self.vectorstore, "_collection", None)
        else:
            self.vectorstore = None
            self.collection = client.get_or_create_collection(name=self.collection_name)
            target = self.collection

        if target is None:
            raise RuntimeError("Chroma collection 迁移失败：重建后 collection 为空。")

        if ids:
            batch_size = 64
            for start in range(0, len(ids), batch_size):
                end = start + batch_size
                docs_batch = documents[start:end]
                target.upsert(
                    ids=ids[start:end],
                    documents=docs_batch,
                    metadatas=metadatas[start:end],
                    embeddings=self.embeddings.embed_documents(docs_batch),
                )

    # 确保向量库中存储的向量维度与当前嵌入模型一致，不一致时触发 collection 重建。
    def _ensure_embedding_dimension(self) -> None:
        collection = self._active_collection()
        expected_dimension = self._embedding_dimension()
        existing_dimension = self._collection_embedding_dimension()
        if existing_dimension == 0 or existing_dimension == expected_dimension:
            return

        payload = collection.get(include=["documents", "metadatas"])
        ids = [str(item) for item in payload.get("ids") or []]
        documents = [str(item or "") for item in payload.get("documents") or []]
        metadatas = [dict(item or {}) for item in payload.get("metadatas") or []]
        self._recreate_collection(ids, documents, metadatas)

    # 分页获取知识库中的文档列表，支持按元数据过滤。
    def sample(self, limit: int = 10, offset: int = 0, metadata_filter: Dict[str, Any] | None = None) -> Dict[str, Any]:
        if self.backend == "json_fallback":
            start = max(0, int(offset or 0))
            size = max(1, min(int(limit or 10), 50))
            records = [item for item in self._load_fallback_records() if self._record_matches_metadata(item, metadata_filter)]
            page = records[start:start + size]
            items = [
                {
                    "id": str(item.get("document_id") or ""),
                    "text": str(item.get("text") or ""),
                    "metadata": dict(item.get("metadata") or {}),
                }
                for item in page
            ]
            return {"items": items, "limit": limit, "offset": offset}
        collection = self._active_collection()
        payload = collection.get(
            limit=max(1, min(int(limit or 10), 50)),
            offset=max(0, int(offset or 0)),
            where=self._where_clause(metadata_filter),
            include=["documents", "metadatas"],
        )
        ids = payload.get("ids") or []
        documents = payload.get("documents") or []
        metadatas = payload.get("metadatas") or []
        items: List[Dict[str, Any]] = []
        for item_id, text, metadata in zip(ids, documents, metadatas):
            items.append(
                {
                    "id": str((metadata or {}).get("document_id") or item_id or ""),
                    "text": str(text or ""),
                    "metadata": dict(metadata or {}),
                }
            )
        return {"items": items, "limit": limit, "offset": offset}

    # 检查指定 document_id 或满足元数据过滤条件的文档是否存在。
    def exists(self, document_id: str | None = None, metadata_filter: Dict[str, Any] | None = None) -> bool:
        if self.backend == "json_fallback":
            where = dict(metadata_filter or {})
            if document_id:
                where["document_id"] = document_id
            return any(self._record_matches_metadata(item, where) for item in self._load_fallback_records())
        collection = self._active_collection()
        where = dict(metadata_filter or {})
        if document_id:
            where["document_id"] = document_id
        payload = collection.get(limit=1, where=self._where_clause(where), include=["metadatas"])
        return bool(payload.get("ids"))

    # 删除指定 document_id 或满足元数据过滤条件的文档，返回实际删除数量。
    def delete(self, document_id: str | None = None, metadata_filter: Dict[str, Any] | None = None) -> Dict[str, Any]:
        if self.backend == "json_fallback":
            where = dict(metadata_filter or {})
            if document_id:
                where["document_id"] = document_id
            if not where:
                raise ValueError("删除知识库文档时必须提供 document_id 或 metadata_filter。")
            records = self._load_fallback_records()
            kept = [item for item in records if not self._record_matches_metadata(item, where)]
            deleted_count = len(records) - len(kept)
            if deleted_count:
                self._write_fallback_payload(kept)
            return {"deleted_count": deleted_count, "where": where}
        collection = self._active_collection()
        where = dict(metadata_filter or {})
        if document_id:
            where["document_id"] = document_id
        if not where:
            raise ValueError("删除知识库文档时必须提供 document_id 或 metadata_filter。")
        clause = self._where_clause(where)
        payload = collection.get(where=clause, include=["metadatas"])
        ids = payload.get("ids") or []
        if ids:
            collection.delete(where=clause)
        if document_id:
            self._bm25.remove_by_doc_id(document_id)
        elif metadata_filter:
            # 按元数据条件删除时同步清理稀疏索引，避免已删除文档仍被 BM25 召回。
            removed_doc_ids = {
                str((item or {}).get("document_id") or "")
                for item in payload.get("metadatas") or []
            }
            for removed_doc_id in removed_doc_ids:
                if removed_doc_id:
                    self._bm25.remove_by_doc_id(removed_doc_id)
        return {"deleted_count": len(ids), "where": where}

    # 将文档添加到知识库，自动按 chunk_size=320 overlap=60 切分文本并生成向量。
    def add_document(self, document: Document) -> Dict[str, Any]:
        self._require_vector_backend()
        chunks = self._split_text(document.text)
        if not chunks:
            return {"status": "skipped", "document_id": document.id, "chunk_count": 0}
        existed = self.exists(document_id=document.id)
        self.delete(document_id=document.id)

        metadatas = []
        ids = []
        for index, chunk in enumerate(chunks):
            metadata = dict(document.metadata)
            metadata["document_id"] = document.id
            metadata["chunk_index"] = index
            metadata["source"] = metadata.get("source", "knowledge_base")
            ids.append(f"{document.id}:{index}")
            metadatas.append(metadata)

        embeddings = self.embeddings.embed_documents(chunks)

        if self.backend == "json_fallback":
            records = self._load_fallback_records()
            for chunk_id, chunk, metadata, embedding in zip(ids, chunks, metadatas, embeddings):
                records.append(
                    {
                        "id": chunk_id,
                        "document_id": document.id,
                        "text": chunk,
                        "metadata": metadata,
                        "embedding": embedding,
                    }
                )
            self._write_fallback_payload(records)
            return {"status": "updated" if existed else "ok", "document_id": document.id, "chunk_count": len(chunks)}

        collection = self._active_collection()
        collection.upsert(
            ids=ids,
            documents=chunks,
            metadatas=metadatas,
            embeddings=embeddings,
        )

        self._bm25.add_documents(ids, chunks, metadatas)
        return {"status": "updated" if existed else "ok", "document_id": document.id, "chunk_count": len(chunks)}

    def _rebuild_bm25(self) -> None:
        """Rebuild BM25 index from all documents in the vector store."""
        self._bm25.clear()
        if self.backend == "json_fallback":
            records = self._load_fallback_records()
            ids, texts, metas = [], [], []
            for item in records:
                ids.append(str(item.get("id") or item.get("document_id") or ""))
                texts.append(str(item.get("text") or ""))
                metas.append(dict(item.get("metadata") or {}))
            if ids:
                self._bm25.add_documents(ids, texts, metas)
            return
        collection = self._active_collection()
        try:
            payload = collection.get(include=["documents", "metadatas"], limit=10000)
            ids = payload.get("ids") or []
            documents = payload.get("documents") or []
            metadatas = payload.get("metadatas") or []
            if ids:
                self._bm25.add_documents(
                    [str(i) for i in ids],
                    [str(d) for d in documents],
                    [dict(m or {}) for m in metadatas],
                )
        except Exception:
            pass

    def _ensure_bm25_synced(self) -> None:
        """Lazily rebuild BM25 index if dirty."""
        if self._bm25_dirty:
            self._rebuild_bm25()
            self._bm25_dirty = False

    @staticmethod
    def _result_key(item: dict[str, Any], index: int) -> str:
        """构造融合去重键。

        同一文档的多个分块共享同一个文档级 ``id``（document_id），若直接按 ``id`` 融合，
        不同分块会被误判为同一条结果而互相覆盖。这里优先使用分块级唯一键：
        元数据中的 document_id + chunk_index，其次 ``{id}:{chunk_index}``，最后退化为
        结果在原始列表中的位置，保证不同分块能各自参与 RRF。
        """
        metadata = item.get("metadata") or {}
        document_id = str(metadata.get("document_id") or item.get("id") or "").strip()
        chunk_index = metadata.get("chunk_index")
        if document_id and chunk_index is not None:
            return f"{document_id}#{chunk_index}"
        if document_id:
            # 无 chunk_index 时用文本摘要作为二级键，避免同文档不同分块被合并。
            text = str(item.get("text") or "")
            digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
            return f"{document_id}#{digest}"
        return f"__idx_{index}"

    def _rrf_fusion(
        self,
        dense_results: list[dict[str, Any]],
        bm25_results: list[dict[str, Any]],
        limit: int,
        k: int = 60,
    ) -> list[dict[str, Any]]:
        """Merge dense and BM25 results using Reciprocal Rank Fusion."""
        scores: dict[str, float] = {}
        key_to_result: dict[str, dict[str, Any]] = {}
        for rank, item in enumerate(dense_results):
            key = self._result_key(item, rank)
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank + 1)
            key_to_result[key] = item
        for rank, item in enumerate(bm25_results):
            key = self._result_key(item, rank)
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank + 1)
            if key not in key_to_result:
                key_to_result[key] = item
        sorted_keys = sorted(scores.keys(), key=lambda item_key: -scores[item_key])
        max_possible = 2.0 / (k + 1)  # 同时出现在两路第 1 名时的理论上限
        results: list[dict[str, Any]] = []
        for item_key in sorted_keys[:limit]:
            item = dict(key_to_result[item_key])
            fused = float(scores[item_key])
            item["rrf_score"] = round(fused, 6)
            # 统一分数量纲：下游（collapse / 参考视频排序 / 前端）约定 score 越小越相关，
            # 这里把命中两路、排名越靠前的 RRF 分数映射为 [0,1] 的“距离”。
            item["score"] = round(max(0.0, 1.0 - fused / max_possible), 6)
            results.append(item)
        return results

    # 降级存储使用的词项重叠评分，作为向量相似度的补充指标。
    def _fallback_score(self, query: str, text: str) -> float:
        query_tokens = set(keyword_tokens(query))
        text_tokens = set(keyword_tokens(text))
        if not query_tokens or not text_tokens:
            return 0.0
        overlap = len(query_tokens & text_tokens)
        return overlap / max(len(query_tokens), 1)

    # 通过 LangChain Chroma 接口执行带分数的相似度检索。
    def _vector_matches_from_langchain(
        self,
        query: str,
        limit: int,
        metadata_filter: Dict[str, Any] | None = None,
    ) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        docs = self.vectorstore.similarity_search_with_score(query, k=limit, filter=self._where_clause(metadata_filter))
        for doc, score in docs:
            metadata = dict(getattr(doc, "metadata", {}) or {})
            results.append(
                {
                    "id": metadata.get("document_id") or metadata.get("id") or "",
                    "text": getattr(doc, "page_content", ""),
                    "metadata": metadata,
                    "score": float(score),
                }
            )
        return results

    # 直接通过 ChromaDB Python 客户端执行带分数的相似度检索。
    def _vector_matches_from_chromadb(
        self,
        query: str,
        limit: int,
        metadata_filter: Dict[str, Any] | None = None,
    ) -> List[Dict[str, Any]]:
        if self.collection is None:
            return []
        payload = self.collection.query(
            query_embeddings=[self.embeddings.embed_query(query)],
            n_results=limit,
            where=self._where_clause(metadata_filter),
            include=["documents", "metadatas", "distances"],
        )
        ids = (payload.get("ids") or [[]])[0]
        documents = (payload.get("documents") or [[]])[0]
        metadatas = (payload.get("metadatas") or [[]])[0]
        distances = (payload.get("distances") or [[]])[0]
        results: List[Dict[str, Any]] = []
        for item_id, text, metadata, score in zip(ids, documents, metadatas, distances):
            results.append(
                {
                    "id": str((metadata or {}).get("document_id") or item_id or ""),
                    "text": str(text or ""),
                    "metadata": dict(metadata or {}),
                    "score": float(score or 0.0),
                }
            )
        return results

    # 检索与查询文本最相关的 limit 条文档，支持元数据过滤和追踪。
    def retrieve(self, query: str, limit: int = 4, metadata_filter: Dict[str, Any] | None = None) -> Dict[str, Any]:
        clean_query = (query or "").strip()
        if not clean_query:
            return {"query": clean_query, "matches": []}
        with trace_block(
            "knowledge_base.retrieve",
            run_type="retriever",
            inputs={
                "query": clean_query,
                "limit": limit,
                "metadata_filter": metadata_filter or {},
            },
            metadata={
                "backend": self.backend,
                "collection_name": self.collection_name,
            },
            tags=["knowledge_base", "retrieval", "rag"],
        ) as run:
            self._require_vector_backend()
            use_hybrid = bool(getattr(CONFIG, "hybrid_search_enabled", True))

            if self.backend == "json_fallback":
                query_vector = self.embeddings.embed_query(clean_query)
                candidates: List[Dict[str, Any]] = []
                for item in self._load_fallback_records():
                    if not self._record_matches_metadata(item, metadata_filter):
                        continue
                    text = str(item.get("text") or "")
                    similarity = self._vector_score(query_vector, list(item.get("embedding") or []))
                    lexical_bonus = self._fallback_score(clean_query, text) * 0.2
                    distance = max(0.0, 1.0 - similarity - lexical_bonus)
                    candidates.append(
                        {
                            "id": str(item.get("document_id") or ""),
                            "text": text,
                            "metadata": dict(item.get("metadata") or {}),
                            "score": float(distance),
                        }
                    )
                candidates.sort(key=lambda item: (float(item.get("score") or 0.0), str(item.get("id") or "")))
                result = {"query": clean_query, "matches": candidates[:limit]}
                end_trace(run, {"match_count": len(result["matches"]), "query": clean_query})
                return result

            dense_matches: List[Dict[str, Any]] = []
            if self.vectorstore is not None:
                try:
                    dense_matches = self._vector_matches_from_langchain(clean_query, limit * 3, metadata_filter)
                except Exception as exc:
                    raise RuntimeError(f"Chroma 向量检索失败（{self.backend}）：{exc}") from exc
            elif self.collection is not None:
                try:
                    dense_matches = self._vector_matches_from_chromadb(clean_query, limit * 3, metadata_filter)
                except Exception as exc:
                    raise RuntimeError(f"Chroma 向量检索失败（{self.backend}）：{exc}") from exc
            else:
                self._require_vector_backend()

            merged: List[Dict[str, Any]] = []
            if use_hybrid:
                # 修复：原实现先判断 `_bm25.N > 0` 再懒加载同步，而进程首次启动时索引为空，
                # 导致混合检索永远不会被激活。这里改为先同步（必要时从向量库重建），再判断是否有数据。
                self._ensure_bm25_synced()
                if self._bm25.N > 0:
                    # 条件检索（如只看静态热门样本）必须同样作用于 BM25，否则稀疏召回会带入
                    # 被过滤集合之外的文档，再经 RRF 混入最终结果。
                    bm25_matches = self._bm25.search(clean_query, limit * 3, metadata_filter=metadata_filter)
                    rrf_k = max(1, int(getattr(CONFIG, "rrf_k", 60) or 60))
                    merged = self._rrf_fusion(dense_matches, bm25_matches, limit * 2, k=rrf_k)
            if not merged:
                merged = dense_matches[:limit * 2]

            # 向量召回也补上语义相似度，方便下游区分相关程度与展示。
            try:
                reranked = self._reranker.rerank(clean_query, merged, top_k=limit)
            except Exception:
                reranked = merged[:limit]

            result = {"query": clean_query, "matches": reranked}
            end_trace(run, {"match_count": len(result["matches"]), "query": clean_query, "hybrid": use_hybrid})
            return result


class LazyKnowledgeBase:
    """知识库懒加载代理。

    说明：``KnowledgeBase.__init__`` 会加载 embedding 模型并连接 Chroma，耗时可达数秒至十余秒。
    Web 启动或单元测试只导入模块时并不需要立即初始化；本代理把方法调用延迟到真正使用时才构造
    真实实例，并保持与 ``KnowledgeBase`` 相同的方法调用方式，同时兼容 ``unittest.mock.patch.object``
    （对类上定义的方法返回转发函数而非提前初始化）。

    注意：非方法属性（如 ``backend``）的访问会触发真实初始化；本项目只通过方法访问该代理。
    """

    def __init__(self, factory):
        object.__setattr__(self, "_factory", factory)
        object.__setattr__(self, "_instance", None)
        object.__setattr__(self, "_lock", threading.Lock())

    def _get(self) -> KnowledgeBase:
        instance = object.__getattribute__(self, "_instance")
        if instance is None:
            lock = object.__getattribute__(self, "_lock")
            with lock:
                instance = object.__getattribute__(self, "_instance")
                if instance is None:
                    factory = object.__getattribute__(self, "_factory")
                    instance = factory()
                    object.__setattr__(self, "_instance", instance)
        return instance

    def __getattr__(self, name: str):
        # 仅当实例属性中找不到 name 时才会进入这里。
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        if hasattr(KnowledgeBase, name):
            def _forward(*args, **kwargs):
                return getattr(self._get(), name)(*args, **kwargs)
            _forward.__name__ = name
            return _forward
        return getattr(self._get(), name)

    def __repr__(self) -> str:  # pragma: no cover - 诊断辅助
        return f"<LazyKnowledgeBase initialized={object.__getattribute__(self, '_instance') is not None}>"


# 全局默认知识库实例：改为懒加载，首次真正访问时才连接向量库并加载 embedding 模型，
# 避免 import 模块（例如只调用 Document / KnowledgeBase 类）时产生长时间初始化。
DEFAULT_KNOWLEDGE_BASE: KnowledgeBase | None = None
_DEFAULT_KB_LOCK = threading.Lock()


def get_default_knowledge_base() -> KnowledgeBase:
    """返回进程级默认知识库实例（线程安全懒加载）。"""
    global DEFAULT_KNOWLEDGE_BASE
    if DEFAULT_KNOWLEDGE_BASE is None:
        with _DEFAULT_KB_LOCK:
            if DEFAULT_KNOWLEDGE_BASE is None:
                DEFAULT_KNOWLEDGE_BASE = KnowledgeBase()
    return DEFAULT_KNOWLEDGE_BASE


# 将文档添加到默认知识库。
def add_document(document: Document) -> Dict[str, Any]:
    return get_default_knowledge_base().add_document(document)


# 在默认知识库中检索相关文档。
def retrieve(query: str, limit: int = 4, metadata_filter: Dict[str, Any] | None = None) -> Dict[str, Any]:
    return get_default_knowledge_base().retrieve(query, limit=limit, metadata_filter=metadata_filter)


# 分页获取默认知识库中的文档。
def sample(limit: int = 10, offset: int = 0, metadata_filter: Dict[str, Any] | None = None) -> Dict[str, Any]:
    return get_default_knowledge_base().sample(limit=limit, offset=offset, metadata_filter=metadata_filter)


# 检查文档是否存在于默认知识库中。
def document_exists(document_id: str | None = None, metadata_filter: Dict[str, Any] | None = None) -> bool:
    return get_default_knowledge_base().exists(document_id=document_id, metadata_filter=metadata_filter)


# 从默认知识库中删除文档。
def delete_documents(document_id: str | None = None, metadata_filter: Dict[str, Any] | None = None) -> Dict[str, Any]:
    return get_default_knowledge_base().delete(document_id=document_id, metadata_filter=metadata_filter)
