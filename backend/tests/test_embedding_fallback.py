"""
Embedding 通道降级测试: local/api 不可用时自动降级哈希向量 (零依赖).

不加载真实模型 / 不联网: 仅验证 get_embedder 的通道选择与降级逻辑。
"""

from __future__ import annotations

import pytest

from app.rag import embeddings
from app.rag.embeddings import EmbeddingNotReadyError, get_embedder


@pytest.fixture(autouse=True)
def _clear_cache():
    get_embedder.cache_clear()
    yield
    get_embedder.cache_clear()


def test_api_falls_back_to_hash_when_key_missing(monkeypatch) -> None:
    settings = embeddings.get_settings()
    monkeypatch.setattr(settings, "embedding_provider", "api")
    monkeypatch.setattr(settings, "embedding_api_key", "")
    monkeypatch.setattr(settings, "embedding_fallback_to_hash", True)
    monkeypatch.setattr(settings, "embedding_dim", 8)
    emb = get_embedder()
    assert emb.provider == "hash"
    assert emb.dim == 8


def test_local_falls_back_to_hash_when_dep_missing(monkeypatch) -> None:
    settings = embeddings.get_settings()
    monkeypatch.setattr(settings, "embedding_provider", "local")
    monkeypatch.setattr(settings, "embedding_fallback_to_hash", True)
    monkeypatch.setattr(settings, "embedding_dim", 8)

    # get_embedder 用 import sentence_transformers 语句, 通过 builtins 拦截器模拟缺失
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "sentence_transformers":
            raise ImportError("mocked missing")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    emb = get_embedder()
    assert emb.provider == "hash"


def test_hash_embed_is_deterministic_and_normalized(monkeypatch) -> None:
    settings = embeddings.get_settings()
    monkeypatch.setattr(settings, "embedding_provider", "hash")
    monkeypatch.setattr(settings, "embedding_dim", 16)
    emb = get_embedder()
    v1 = emb.embed_texts(["劳动合同解除"])[0]
    v2 = emb.embed_texts(["劳动合同解除"])[0]
    assert v1 == v2
    assert len(v1) == 16
    norm = sum(x * x for x in v1) ** 0.5
    assert abs(norm - 1.0) < 1e-6 or norm == 0.0


def test_fallback_disabled_raises(monkeypatch) -> None:
    settings = embeddings.get_settings()
    monkeypatch.setattr(settings, "embedding_provider", "api")
    monkeypatch.setattr(settings, "embedding_api_key", "")
    monkeypatch.setattr(settings, "embedding_fallback_to_hash", False)
    with pytest.raises(EmbeddingNotReadyError):
        get_embedder()
