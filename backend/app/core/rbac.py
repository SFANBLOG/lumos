"""
Casbin RBAC 权限引擎.

项目不自己维护权限匹配逻辑，统一通过 Casbin 模型 + 策略文件判断：
- HTTP 接口：role, path, method
- MCP 工具：role, mcp::<tool_name>, call
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from casbin import Enforcer

_MODEL_PATH = Path(__file__).with_name("casbin_model.conf")
_POLICY_PATH = Path(__file__).with_name("casbin_policy.csv")


@lru_cache(maxsize=1)
def get_enforcer() -> Enforcer:
    """返回进程内单例 Casbin Enforcer."""
    return Enforcer(str(_MODEL_PATH), str(_POLICY_PATH))


def role_allows(role: str, obj: str, act: str) -> bool:
    """判断角色是否可以对资源执行动作."""
    return bool(get_enforcer().enforce(role, obj, act))


def api_allowed(role: str, path: str, method: str) -> bool:
    """判断角色是否可以访问指定 HTTP API."""
    return role_allows(role, path, method.upper())


def tool_allowed(role: str, tool_name: str) -> bool:
    """判断角色是否可以调用指定 MCP 工具."""
    return role_allows(role, f"mcp::{tool_name}", "call")
