"""
Casbin RBAC 中间件.

在 API 网关层统一完成：
1. 认证：X-API-Key 或 JWT；
2. 授权：调用 Casbin 判断 role/path/method；
3. 将生效角色写入 request.state.rbac_role，供 MCP 工具级鉴权复用。
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.future import select
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from app.core.config import get_settings
from app.core.database import async_session_factory
from app.core.rbac import api_allowed
from app.core.security import decode_access_token
from app.models.user import User
from app.rag.scope import DataScope, reset_data_scope, set_data_scope

_PUBLIC_EXACT_PATHS = {
    "/",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/api/v1/auth/login",
    "/api/v1/auth/register",
    "/api/v1/auth/captcha",
    "/api/v1/auth/password-reset",
}

_PUBLIC_PREFIXES = (
    "/api/v1/health",
)


def _is_public(path: str) -> bool:
    normalized = path.rstrip("/") or "/"
    if normalized in _PUBLIC_EXACT_PATHS:
        return True
    return any(normalized.startswith(prefix) for prefix in _PUBLIC_PREFIXES)


class CasbinRBACMiddleware(BaseHTTPMiddleware):
    """基于 Casbin 的全局接口权限校验中间件."""

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(self, request: Request, call_next):  # noqa: ANN001, ANN201
        settings = get_settings()

        # 未启用鉴权、非 API 请求、预检请求、公开路径直接放行。
        if (
            not settings.auth_enabled
            or request.method == "OPTIONS"
            or not request.url.path.startswith("/api/v1/")
            or _is_public(request.url.path)
        ):
            return await call_next(request)

        role: str
        # 数据级隔离范围: 默认只放行公开语料, 认证成功后收窄到当前用户机构。
        scope = DataScope.public_only()
        api_key = request.headers.get("X-API-Key")
        if api_key and api_key == settings.api_secret_key:
            # 程序调用方使用 API Key，按最高权限主体处理。
            role = "owner"
            scope = DataScope(include_private=True)
        else:
            authorization = request.headers.get("Authorization", "")
            token = authorization[7:] if authorization.startswith("Bearer ") else authorization
            if not token:
                return JSONResponse(status_code=401, content={"detail": "缺少认证信息"})

            try:
                payload = decode_access_token(token)
                user_id = payload.get("sub")
            except Exception as exc:  # noqa: BLE001
                return JSONResponse(status_code=401, content={"detail": f"无效的认证令牌: {exc}"})

            if not user_id:
                return JSONResponse(status_code=401, content={"detail": "无效的认证令牌"})

            try:
                async with async_session_factory() as session:
                    result = await session.execute(select(User).where(User.id == user_id))
                    user = result.scalar_one_or_none()
            except Exception as exc:  # noqa: BLE001
                return JSONResponse(status_code=503, content={"detail": f"权限校验数据库不可用: {exc}"})

            if not user:
                return JSONResponse(status_code=401, content={"detail": "用户不存在"})
            if not user.is_active:
                return JSONResponse(status_code=403, content={"detail": "账号已停用"})

            role = str(getattr(user.role, "value", user.role)).lower()
            scope = DataScope(
                org_id=str(getattr(user, "org_id", "") or ""),
                owner_id=str(user.id),
                include_private=role == "owner",
            )

        if not api_allowed(role, request.url.path, request.method):
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "没有权限访问该资源",
                    "role": role,
                    "path": request.url.path,
                    "method": request.method,
                },
            )

        request.state.rbac_role = role
        token = set_data_scope(scope)
        try:
            return await call_next(request)
        finally:
            reset_data_scope(token)
