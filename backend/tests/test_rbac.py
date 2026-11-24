"""
Casbin RBAC 策略单测.
"""

from __future__ import annotations

from app.core.rbac import api_allowed, tool_allowed


def test_owner_has_full_access() -> None:
    assert api_allowed("owner", "/api/v1/audit/events", "GET")
    assert api_allowed("owner", "/api/v1/contracts", "DELETE")
    assert tool_allowed("owner", "negotiation")


def test_admin_inherits_member_and_manages_api() -> None:
    assert api_allowed("admin", "/api/v1/contracts", "POST")
    assert api_allowed("admin", "/api/v1/audit/events", "GET")
    assert tool_allowed("admin", "negotiation")


def test_member_can_use_business_api_and_tools() -> None:
    assert api_allowed("member", "/api/v1/contracts/abc", "GET")
    assert api_allowed("member", "/api/v1/contracts", "POST")
    assert api_allowed("member", "/api/v1/mcp/tools", "GET")
    assert api_allowed("member", "/api/v1/mcp/tools/call", "POST")
    assert tool_allowed("member", "law_search")
    assert tool_allowed("member", "negotiation")


def test_auditor_is_read_only() -> None:
    assert api_allowed("auditor", "/api/v1/audit/events", "GET")
    assert api_allowed("auditor", "/api/v1/approvals", "GET")
    assert api_allowed("auditor", "/api/v1/contracts/abc", "GET")
    assert not api_allowed("auditor", "/api/v1/contracts/abc", "DELETE")
    assert not tool_allowed("auditor", "negotiation")
