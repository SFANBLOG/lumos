"""
健康检查路由.

提供系统运行状态检测接口, 供监控和部署探针使用。
"""

from __future__ import annotations

from fastapi import APIRouter, status
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.core.config import get_settings
from app.core.database import engine

router = APIRouter(tags=["🏥 系统健康"])


@router.get("/health")
async def health_check() -> dict:
    """
    健康检查.

    返回服务运行状态和基本信息。
    """
    settings = get_settings()
    try:
        from app.core.minio_client import storage_backend
        from app.rag.embeddings import get_embedder
        from app.rag.vector_store import vector_store_signature

        storage = storage_backend()
        embedding_backend = get_embedder().provider
        vector_sig = vector_store_signature()
    except Exception:  # noqa: BLE001
        storage = "unknown"
        embedding_backend = "unknown"
        vector_sig = "unknown"

    return {
        "status": "healthy",
        "service": settings.app_name,
        "version": settings.app_version,
        "environment": settings.app_env.value,
        # 五层降级可观测性: 各层当前实际生效后端
        "degradation": {
            "database": "sqlite" if settings.is_sqlite else "mysql",
            "vector_db": settings.vector_backend,
            "embedding": embedding_backend,
            "object_storage": storage,
            "llm": "rule-fallback" if not settings.llm_api_key else "llm",
            "vector_signature": vector_sig,
        },
    }


@router.get("/health/ready")
async def readiness_check() -> dict:
    """
    就绪检查.

    验证所有外部依赖 (数据库, AI 服务) 是否可用。
    用于 Kubernetes 的 readinessProbe。
    """
    settings = get_settings()
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        database_ok = True
    except Exception:
        database_ok = False
    checks = {"database": database_ok, "llm_configured": bool(settings.llm_api_key)}
    all_ready = all(checks.values())

    payload = {
        "status": "ready" if all_ready else "not_ready",
        "checks": checks,
    }
    return JSONResponse(status_code=status.HTTP_200_OK if all_ready else status.HTTP_503_SERVICE_UNAVAILABLE, content=payload)
