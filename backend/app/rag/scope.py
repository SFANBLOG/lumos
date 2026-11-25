"""数据级隔离范围 (DataScope).

请求层从 JWT 用户 / API Key 解析出机构与归属, 写入 ``ContextVar``;
RAG 检索层读取当前范围, 在 Milvus expr 与 BM25 后置过滤中拼接条件,
避免越权 Chunk / 法条进入候选池。

默认 ``DataScope.public_only()`` 只放行公开语料, 确保任何未显式设置
范围的调用路径 (后台任务、脚本、测试) 都不会意外读到私有数据。
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

VISIBILITY_PUBLIC = "public"
VISIBILITY_TENANT = "tenant"
VISIBILITY_PRIVATE = "private"


@dataclass(frozen=True)
class DataScope:
    """当前请求可见的数据范围.

    - org_id: 用户所属机构; 空字符串表示无机构 (只能看公开数据)。
    - owner_id: 当前用户 ID; 用于匹配 visibility=private 的归属数据。
    - include_private: API Key / owner 角色可显式放开全部数据。
    """

    org_id: str = ""
    owner_id: str = ""
    include_private: bool = False

    @classmethod
    def public_only(cls) -> DataScope:
        return cls()

    def allows(self, org_id: str, owner_id: str, visibility: str) -> bool:
        """判断一条 Chunk 是否对当前范围可见."""
        if self.include_private:
            return True
        if visibility == VISIBILITY_PUBLIC:
            return True
        if visibility == VISIBILITY_TENANT:
            return bool(self.org_id) and org_id == self.org_id
        if visibility == VISIBILITY_PRIVATE:
            return bool(self.owner_id) and owner_id == self.owner_id
        # 未知 visibility 一律拒绝, 避免新增枚举值时默认放行。
        return False


_current_scope: ContextVar[DataScope] = ContextVar(
    "lumos_data_scope", default=DataScope.public_only()
)


def get_data_scope() -> DataScope:
    return _current_scope.get()


def set_data_scope(scope: DataScope):
    """设置当前上下文范围, 返回用于 ``reset`` 的 token."""
    return _current_scope.set(scope)


def reset_data_scope(token) -> None:
    _current_scope.reset(token)


def _escape(value: str) -> str:
    """Milvus 表达式字符串字面量转义, 防止过滤条件注入."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def milvus_visibility_expr(scope: DataScope) -> str:
    """生成 Milvus 可见性过滤表达式 (不含 category).

    public 放行; tenant 必须机构一致; private 必须归属用户一致;
    include_private (API Key / owner) 不加可见性限制。
    """
    if scope.include_private:
        return ""
    clauses = [f'visibility == "{VISIBILITY_PUBLIC}"']
    if scope.org_id:
        clauses.append(
            f'(visibility == "{VISIBILITY_TENANT}" and tenant_id == "{_escape(scope.org_id)}")'
        )
    if scope.owner_id:
        clauses.append(
            f'(visibility == "{VISIBILITY_PRIVATE}" and owner_id == "{_escape(scope.owner_id)}")'
        )
    return "(" + " or ".join(clauses) + ")"


def combine_milvus_filter(*exprs: str) -> str:
    """用 and 组合多个 Milvus 过滤子表达式, 自动跳过空串."""
    parts = [e.strip() for e in exprs if e and e.strip()]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return " and ".join(f"({p})" for p in parts)
