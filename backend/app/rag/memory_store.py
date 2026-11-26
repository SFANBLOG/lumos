"""
进程内内存向量检索 (Milvus 故障时的降级通道).

与 BM25 索引同构: 对法条语料向量化后驻留内存, 检索时算余弦相似度降序排序。
零外部依赖 (纯 Python), Milvus 不可用时自动接管向量通道。

容量控制: 通过 LRU 上限限制驻留文档数, 超出时淘汰最早写入的冷数据,
避免无限制占用内存; 语料本身固定 (约 660 条), 正常不会触发淘汰。
"""

from __future__ import annotations

import math
from collections import OrderedDict
from functools import lru_cache

from loguru import logger

from app.core.config import get_settings
from app.rag.embeddings import embed_query, embed_texts, embedding_signature
from app.rag.law_corpus import ALL_LAWS

__all__ = ["MemoryVectorStore", "get_memory_store", "memory_search_laws"]


def _law_doc_text(law: dict) -> str:
    """与 Milvus/BM25 同构的向量化文本."""
    keywords = ", ".join(law.get("keywords", []))
    return f"{law['law_name']} {law['article']} {law['content']} {keywords}"


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    """纯 Python 余弦相似度 (向量已归一化, 即点积)."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class MemoryVectorStore:
    """进程内向量检索 (LRU 容量控制)."""

    def __init__(self, max_docs: int | None = None) -> None:
        settings = get_settings()
        self.max_docs = max_docs or settings.memory_retrieval_max_docs
        self._docs: OrderedDict[int, dict] = OrderedDict()
        self._signature = embedding_signature()
        self._loaded = False

    def ensure_loaded(self) -> None:
        """惰性加载法条语料向量 (首次检索时执行)."""
        if self._loaded:
            return
        texts = [_law_doc_text(law) for law in ALL_LAWS]
        vectors = embed_texts(texts)
        for idx, (law, vec) in enumerate(zip(ALL_LAWS, vectors)):
            self._put(idx, {
                "law_name": law["law_name"],
                "article": law["article"],
                "content": law["content"],
                "keywords": ", ".join(law.get("keywords", [])),
                "category": law.get("category", ""),
                "embedding": vec,
            })
        self._loaded = True
        logger.info(f"🧠 内存向量索引就绪 | 条文: {len(self._docs)} 条 | dim={len(vectors[0]) if vectors else 0} | sig={self._signature}")

    def _put(self, key: int, doc: dict) -> None:
        self._docs[key] = doc
        self._docs.move_to_end(key)
        while len(self._docs) > self.max_docs:
            self._docs.popitem(last=False)

    def search(
        self,
        query: str,
        n_results: int = 5,
        category: str | None = None,
    ) -> list[dict]:
        """向量通道同构检索, 返回与 Milvus 一致的命中字段 + similarity."""
        self.ensure_loaded()
        query_vec = embed_query(query)
        scored: list[tuple[float, dict]] = []
        for doc in self._docs.values():
            if category and doc.get("category") != category:
                continue
            sim = _cosine_similarity(query_vec, doc["embedding"])
            if sim <= 0:
                continue
            scored.append((sim, doc))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [
            {
                "law_name": doc["law_name"],
                "article": doc["article"],
                "content": doc["content"],
                "keywords": doc["keywords"],
                "category": doc["category"],
                "similarity": round(sim, 4),
            }
            for sim, doc in scored[:n_results]
        ]


@lru_cache
def get_memory_store() -> MemoryVectorStore:
    """全局内存向量库单例."""
    return MemoryVectorStore()


def memory_search_laws(
    query: str,
    n_results: int = 5,
    category: str | None = None,
) -> list[dict]:
    """内存向量检索入口."""
    return get_memory_store().search(query, n_results, category)
