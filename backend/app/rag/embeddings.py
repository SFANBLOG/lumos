"""
Embedding 提供者.

支持三种通道, 通过 ``EMBEDDING_PROVIDER`` 切换:
- ``local`` (默认): sentence-transformers 本地模型, 默认
  ``BAAI/bge-base-zh-v1.5`` (768 维, 中文检索友好, 离线可用);
- ``api``: OpenAI 兼容 ``/embeddings`` 接口 (如硅基流动 BAAI/bge-m3 等);
- ``hash`` (兜底): 字符 n-gram + md5 哈希投影, 零外部依赖, 模型不可用时自动降级。

降级策略: local/api 依赖缺失或模型加载失败时, 若 EMBEDDING_FALLBACK_TO_HASH=True
则自动切 hash 通道, 保证核心检索链路可用 (保可用非保效果)。

向量库按 ``embedding_signature()`` 隔离: 切换模型/通道后索引自动重建,
避免不同模型向量混在同一集合中导致检索失真。

BGE 系列检索约定: 仅对 query 追加指令前缀 (文档不做处理),
可显著提升召回精度, 见 ``LocalSentenceTransformerEmbedder.embed_query``。
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import threading
from abc import ABC, abstractmethod
from functools import lru_cache
from pathlib import Path

from loguru import logger

# 必须在 import sentence_transformers / huggingface_hub 之前设置,
# 否则这些常量已在 import 时读取 huggingface.co,后续请求不会切换到镜像
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

from app.core.config import get_settings  # noqa: E402  (env 注入后再读配置)

_EMBED_BATCH = 32

#: BGE 中文检索 query 指令 (官方推荐; 仅对查询侧生效)
_BGE_QUERY_INSTRUCTION_ZH = "为这个句子生成表示以用于检索相关文章："


def _resolve_local_model(name: str) -> tuple[str, bool]:
    """将 embedding 模型名解析为可直接传给 SentenceTransformer 的路径。

    返回 (resolved_path, local_files_only)。当本地命中时强制
    ``local_files_only=True``，跳过 sentence-transformers v3 对
    ``modules.json`` / ``adapter_config.json`` 的 HF HEAD 探测（国内
    huggingface.co 超时）。否则保留 ``local_files_only=False``，由库走
    ``HF_ENDPOINT`` 镜像或正常 HF 仓库下载。

    解析优先级：
    1. 绝对路径 / 已存在的相对路径 → 直接返回
    2. ``backend/models/<basename(name)>`` 命中 → 解析到绝对路径
       （兼容 ``models/bge-base-zh-v1.5`` / ``BAAI/bge-base-zh-v1.5`` /
       ``bge-base-zh-v1.5`` 等写法，与运行 CWD 无关）
    3. 否则视为 HF repo id 走 ``HF_ENDPOINT`` 镜像
    """
    p = Path(name)
    if p.is_absolute() and p.is_dir():
        return str(p), True
    if p.is_dir():
        return str(p.resolve()), True

    backend_root = Path(__file__).resolve().parents[2]  # backend/app/rag -> backend/app -> backend
    basename = Path(name).name  # 取最后一段作为模型目录名, 与前缀无关
    candidate = backend_root / "models" / basename
    if candidate.is_dir():
        return str(candidate), True

    # 视为 HF repo id (走 HF_ENDPOINT 镜像)
    return name, False


class EmbeddingNotReadyError(RuntimeError):
    """embedding 通道不可用 (未安装本地模型依赖或 API Key 未配置)."""


class EmbeddingProvider(ABC):
    """真实 embedding 提供者抽象."""

    #: 通道标识 (如 local / api), 参与索引签名
    provider: str = ""
    #: 模型标识 (本地为 HF 模型名, api 为接口模型名), 参与索引签名
    model_name: str = ""

    def __init__(self) -> None:
        self._dim: int | None = None

    @property
    def signature(self) -> str:
        """索引签名: 不同通道/模型产生不同向量空间, 用于集合隔离."""
        return f"{self.provider}:{self.model_name}"

    @property
    def dim(self) -> int:
        """向量维度 (首次调用时由模型探测)."""
        if self._dim is None:
            self._dim = len(self.embed_texts(["维度探测"])[0])
        return self._dim

    @abstractmethod
    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """批量文本向量化 (结果已归一化)."""

    def embed_query(self, text: str) -> list[float]:
        """单条查询向量化."""
        return self.embed_texts([text])[0]


class LocalSentenceTransformerEmbedder(EmbeddingProvider):
    """基于 sentence-transformers 的本地模型通道."""

    provider = "local"

    def __init__(self, model_name: str) -> None:
        super().__init__()
        self.model_name = model_name
        self._model = None
        self._lock = threading.Lock()

    def _get_model(self):
        """懒加载模型 (首次调用下载/加载, 线程安全)."""
        if self._model is None:
            with self._lock:
                if self._model is None:
                    from sentence_transformers import SentenceTransformer

                    # 解析模型路径: 相对路径时尝试在 backend/models/ 下查找;
                    # 命中本地目录则强制 local_files_only=True,跳过 sentence-transformers v3
                    # 对 modules.json / adapter_config.json 的 HF HEAD 探测 (国内 huggingface.co 超时)。
                    resolved, local_only = _resolve_local_model(self.model_name)
                    logger.info(
                        f"🆕 加载 embedding 模型: {resolved} "
                        f"(local_files_only={local_only})"
                    )
                    self._model = SentenceTransformer(resolved, local_files_only=local_only)
                    logger.info(f"✅ embedding 模型就绪 | {resolved} | dim={self.dim}")
        return self._model

    def embed_query(self, text: str) -> list[float]:
        """单条查询向量化.

        BGE 系列模型建议仅对 query 追加指令前缀 (文档不做处理),
        可显著提升语义召回精度; 非 BGE 模型默认不追加。
        """
        instruction = get_settings().embedding_query_instruction
        if not instruction and "bge" in self.model_name.lower():
            instruction = _BGE_QUERY_INSTRUCTION_ZH
        if instruction:
            text = f"{instruction}{text}"
        return self.embed_texts([text])[0]

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        model = self._get_model()
        vectors = model.encode(
            texts,
            normalize_embeddings=True,
            batch_size=_EMBED_BATCH,
            show_progress_bar=False,
        )
        return vectors.tolist()


class ApiEmbedder(EmbeddingProvider):
    """OpenAI 兼容 embedding API 通道."""

    provider = "api"

    def __init__(self, model_name: str, api_key: str, base_url: str) -> None:
        super().__init__()
        self.model_name = model_name
        self._api_key = api_key
        self._base_url = base_url

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        from langchain_openai import OpenAIEmbeddings

        client = OpenAIEmbeddings(
            api_key=self._api_key,
            base_url=self._base_url,
            model=self.model_name,
            check_embedding_ctx_length=False,
        )
        return client.embed_documents(texts)


#: 哈希向量分词: ASCII 词/数字 + 单个汉字
_HASH_TOKEN_RE = re.compile(r"[a-zA-Z0-9]+|[\u4e00-\u9fff]")


def _hash_embed(text: str, dim: int) -> list[float]:
    """基于字符 n-gram 哈希的本地兜底向量化 (对中文语料稳定, 仅依赖标准库).

    做法: 切出 ASCII 词和单汉字 → 补汉字的 2/3-gram 与英文词 bigram →
    每个 gram 取 md5 摘要, 把摘要两段映射为下标和正负号累加 → L2 归一化。
    """
    vec = [0.0] * dim
    text = text or ""
    base = _HASH_TOKEN_RE.findall(text)
    grams: list[str] = list(base)
    cjk = [t for t in base if len(t) == 1 and "\u4e00" <= t <= "\u9fff"]
    for n in (2, 3):
        for i in range(len(cjk) - n + 1):
            grams.append("".join(cjk[i : i + n]))
    words = [t.lower() for t in base if len(t) > 1]
    for i in range(len(words) - 1):
        grams.append(words[i] + "_" + words[i + 1])
    if not grams:
        return vec
    for g in grams:
        h = hashlib.md5(g.encode("utf-8")).digest()
        for k in (0, 4):
            idx = int.from_bytes(h[k : k + 4], "little") % dim
            sign = 1.0 if h[k + 4] % 2 == 0 else -1.0
            vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


class HashEmbedder(EmbeddingProvider):
    """零依赖哈希向量兜底通道 (BGE/API 不可用时降级)."""

    provider = "hash"

    def __init__(self, dim: int) -> None:
        super().__init__()
        self.model_name = f"char-ngram-md5-{dim}"
        self._dim = dim

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [_hash_embed(t, self.dim) for t in texts]


@lru_cache
def get_embedder() -> EmbeddingProvider:
    """获取 embedding 提供者单例 (按配置的 provider/模型).

    local/api 不可用时按 EMBEDDING_FALLBACK_TO_HASH 自动降级 hash 通道;
    降级会改变 embedding_signature, 向量库集合自动隔离重建, 避免混库。
    """
    settings = get_settings()
    provider = (settings.embedding_provider or "local").strip().lower()
    model_name = settings.embedding_model_name.strip()

    def _fallback(reason: str) -> HashEmbedder:
        if not settings.embedding_fallback_to_hash:
            raise EmbeddingNotReadyError(reason)
        dim = int(settings.embedding_dim or 512)
        logger.warning(f"⚠️ embedding 降级为哈希向量: {reason} | dim={dim}")
        return HashEmbedder(dim)

    if provider == "local":
        try:
            import sentence_transformers  # noqa: F401  # 仅探测可用性
        except ImportError as e:
            return _fallback(f"本地 embedding 依赖未安装: {e}")
        logger.info(f"🧠 embedding 通道: local | 模型: {model_name}")
        return LocalSentenceTransformerEmbedder(model_name)

    if provider == "api":
        if not settings.embedding_api_key:
            return _fallback("API embedding 通道未配置 EMBEDDING_API_KEY")
        logger.info(f"🧠 embedding 通道: api | 模型: {model_name} @ {settings.embedding_base_url}")
        return ApiEmbedder(
            model_name=model_name,
            api_key=settings.embedding_api_key,
            base_url=settings.embedding_base_url,
        )

    if provider == "hash":
        dim = int(settings.embedding_dim or 512)
        logger.info(f"🧠 embedding 通道: hash (显式配置) | dim={dim}")
        return HashEmbedder(dim)

    raise EmbeddingNotReadyError(f"未知 EMBEDDING_PROVIDER: {provider!r} (可选: local | api | hash)")


def embedding_signature() -> str:
    """当前 embedding 索引签名 (provider + 模型名)."""
    return get_embedder().signature


def embed_texts(texts: list[str]) -> list[list[float]]:
    """批量文本向量化 (便捷入口)."""
    return get_embedder().embed_texts(texts)


def embed_query(text: str) -> list[float]:
    """单条查询向量化 (便捷入口)."""
    return get_embedder().embed_query(text)


def embedding_dim() -> int:
    """当前 embedding 维度 (支持配置覆盖)."""
    settings = get_settings()
    if settings.embedding_dim:
        return settings.embedding_dim
    return get_embedder().dim
