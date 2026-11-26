"""
对象存储客户端 (MinIO → 本地磁盘 降级).

封装统一门面: MinIO 可用时走对象存储, 不可用时自动落本地磁盘,
调用方通过同一个 key 读写, 不感知底层切换。

降级触发: endpoint 未配置 / MinIO SDK 缺失 / bucket 初始化失败 / 上传下载异常。
"""

from __future__ import annotations

import io
from functools import lru_cache
from pathlib import Path

from loguru import logger
from minio import Minio
from urllib3 import PoolManager
from urllib3.util import Timeout

from app.core.config import BASE_DIR, get_settings

settings = get_settings()


class StorageUnavailableError(RuntimeError):
    """对象存储与本地磁盘均不可用 (保留以兼容旧调用方)."""


def _local_root() -> Path:
    """本地降级目录 (自动创建)."""
    raw = (settings.storage_local_dir or "").strip()
    path = Path(raw) if raw else BASE_DIR / "data" / "uploads"
    if not path.is_absolute():
        path = BASE_DIR / path
    path.mkdir(parents=True, exist_ok=True)
    return path


@lru_cache
def get_minio_client() -> Minio | None:
    """获取 MinIO 客户端单例; 不可用返回 None (触发本地磁盘降级)."""
    if not settings.minio_endpoint.strip():
        logger.warning("⚠️ MinIO endpoint 未配置, 对象存储降级为本地磁盘")
        return None
    try:
        client = Minio(
            settings.minio_endpoint,
            access_key=settings.minio_access_key,
            secret_key=settings.minio_secret_key,
            secure=settings.minio_secure,
            http_client=PoolManager(
                timeout=Timeout(
                    connect=settings.dependency_connect_timeout_seconds,
                    read=settings.dependency_read_timeout_seconds,
                ),
                retries=False,
            ),
        )
        return client
    except Exception as e:  # noqa: BLE001
        logger.warning(f"⚠️ MinIO 客户端初始化失败, 降级本地磁盘: {e}")
        return None


def storage_backend() -> str:
    """当前生效的存储后端 (供 /health 观测)."""
    return "minio" if get_minio_client() is not None else "local"


def ensure_bucket(bucket_name: str | None = None) -> None:
    """确保 bucket 存在 (本地磁盘模式下为 no-op)."""
    client = get_minio_client()
    if client is None:
        return
    bucket = bucket_name or settings.minio_bucket
    found = client.bucket_exists(bucket)
    if not found:
        client.make_bucket(bucket)
        logger.info(f"🪣 MinIO bucket 创建: {bucket}")


def upload_file(
    object_name: str,
    data: bytes,
    length: int,
    bucket: str | None = None,
    content_type: str = "application/octet-stream",
) -> str:
    """
    上传文件: MinIO 优先, 故障降级本地磁盘.

    Returns:
        存储的对象名 (object_name), 两种后端一致.
    """
    client = get_minio_client()
    if client is not None and settings.minio_fallback_to_local:
        try:
            bucket = bucket or settings.minio_bucket
            ensure_bucket(bucket)
            stream = io.BytesIO(data) if isinstance(data, bytes) else data
            client.put_object(bucket, object_name, stream, length, content_type=content_type)
            logger.info(f"☁️ 文件上传成功 | bucket={bucket} | object={object_name}")
            return object_name
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"⚠️ MinIO 上传失败, 降级本地磁盘: {type(exc).__name__}: {exc}")

    # 本地磁盘降级
    try:
        local_path = _local_root() / object_name
        local_path.parent.mkdir(parents=True, exist_ok=True)
        payload = data.getvalue() if isinstance(data, io.BytesIO) else data
        local_path.write_bytes(payload)
        logger.info(f"💾 文件本地存档成功 | path={local_path} | object={object_name}")
        return object_name
    except Exception as exc:  # noqa: BLE001
        logger.error(f"❌ 本地磁盘存档失败: {exc}")
        raise StorageUnavailableError("对象存储与本地磁盘均不可用") from exc


def download_file(object_name: str, bucket: str | None = None) -> bytes:
    """读取文件: MinIO 优先, 故障降级本地磁盘."""
    client = get_minio_client()
    if client is not None and settings.minio_fallback_to_local:
        try:
            bucket = bucket or settings.minio_bucket
            resp = client.get_object(bucket, object_name)
            try:
                return resp.read()
            finally:
                resp.close()
                resp.release_conn()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"⚠️ MinIO 下载失败, 降级本地磁盘: {type(exc).__name__}: {exc}")
    path = _local_root() / object_name
    if not path.exists():
        raise StorageUnavailableError(f"文件不存在: {object_name}")
    return path.read_bytes()


def get_presigned_url(
    object_name: str,
    bucket: str | None = None,
    expires: int = 3600,
) -> str:
    """获取预签名下载 URL; 本地降级时返回本地文件路径 (供内部调用)."""
    client = get_minio_client()
    if client is not None:
        try:
            bucket = bucket or settings.minio_bucket
            return client.presigned_get_object(bucket, object_name, expires)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"⚠️ MinIO 预签名失败, 返回本地路径: {exc}")
    return str(_local_root() / object_name)


def init_minio() -> None:
    """声明存储后端状态 (日志可观测)."""
    backend = storage_backend()
    if backend == "minio":
        logger.info(f"☁️ 对象存储后端: MinIO | bucket: {settings.minio_bucket}")
    else:
        logger.info(f"💾 对象存储后端: 本地磁盘 | dir: {_local_root()}")
