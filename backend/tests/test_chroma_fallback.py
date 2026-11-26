"""
向量通道降级测试: Milvus 故障时自动降级进程内内存检索 (仍为向量通道).

不依赖外部 Milvus: 通过 mock embedding 与内存库, 强制 Milvus 检索抛异常触发降级。
"""

from __future__ import annotations

import pytest

from app.core.config import get_settings
from app.rag import memory_store, vector_store
from app.rag.vector_store import _vector_search


@pytest.fixture(autouse=True)
def _mock_memory(monkeypatch):
    """用确定性命中替换内存检索, 并强制向量后端为 milvus (测试降级路径)."""
    settings = get_settings()
    monkeypatch.setattr(settings, "vector_db_type", "milvus")

    def fake_memory_search(query, n_results=5, category=None):
        return [{
            "law_name": "劳动合同法", "article": "第39条",
            "content": "劳动者严重违反规章制度的, 用人单位可以解除劳动合同",
            "keywords": "解除,规章制度", "category": "劳动合同", "similarity": 0.8,
        }][:n_results]

    monkeypatch.setattr(memory_store, "memory_search_laws", fake_memory_search)
    yield


def test_vector_search_falls_back_to_memory(monkeypatch) -> None:
    def _boom(*_a, **_k):
        raise RuntimeError("Milvus down")

    monkeypatch.setattr("app.rag.milvus_store.search_milvus", _boom)
    hits = _vector_search("竞业限制", 3, None)
    assert len(hits) > 0
    assert all(h.get("_channel") == "vector" for h in hits)


def test_vector_db_type_memory_uses_memory_directly(monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "vector_db_type", "memory")

    def _boom(*_a, **_k):
        raise AssertionError("不应调用 Milvus")

    monkeypatch.setattr("app.rag.milvus_store.search_milvus", _boom)
    hits = _vector_search("试用期", 3, None)
    assert len(hits) > 0
    assert all(h.get("_channel") == "vector" for h in hits)
