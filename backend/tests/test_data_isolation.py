"""数据级隔离回归测试: 公开/机构/私有可见性与 Milvus 表达式拼接."""

from __future__ import annotations

from app.rag.scope import (
    DataScope,
    combine_milvus_filter,
    milvus_visibility_expr,
)


def test_public_scope_only_allows_public() -> None:
    scope = DataScope.public_only()
    assert scope.allows("default", "", "public")
    assert not scope.allows("org-a", "", "tenant")
    assert not scope.allows("default", "u-1", "private")
    assert not scope.allows("org-a", "", "unknown")


def test_tenant_scope_allows_same_org_and_public() -> None:
    scope = DataScope(org_id="org-a", owner_id="u-1")
    assert scope.allows("org-a", "u-2", "tenant")
    assert not scope.allows("org-b", "u-1", "tenant")
    assert scope.allows("org-b", "u-1", "private")
    assert not scope.allows("org-a", "u-2", "private")


def test_owner_scope_bypasses_visibility() -> None:
    scope = DataScope(include_private=True)
    assert scope.allows("org-b", "u-9", "private")
    assert milvus_visibility_expr(scope) == ""


def test_milvus_expr_escapes_quotes() -> None:
    expr = milvus_visibility_expr(DataScope(org_id='org"a', owner_id="u\\1"))
    assert 'org\\"a' in expr
    assert "u\\\\1" in expr


def test_combine_filter_skips_empty_and_groups() -> None:
    assert combine_milvus_filter("", 'category == "non_compete"') == 'category == "non_compete"'
    assert combine_milvus_filter("a == 1", "b == 2") == "(a == 1) and (b == 2)"


def test_bm25_candidate_visibility_predicate() -> None:
    """BM25 候选循环使用 scope.allows 做隔离判断 (与 Milvus expr 等价)."""
    laws = [
        {"tenant_id": "default", "owner_id": "", "visibility": "public"},
        {"tenant_id": "org-a", "owner_id": "u-2", "visibility": "tenant"},
        {"tenant_id": "org-a", "owner_id": "u-2", "visibility": "private"},
    ]

    def visible(scope: DataScope) -> list[str]:
        return [
            f"{law['visibility']}:{law['tenant_id']}"
            for law in laws
            if scope.allows(law["tenant_id"], law["owner_id"], law["visibility"])
        ]

    assert visible(DataScope.public_only()) == ["public:default"]
    assert visible(DataScope(org_id="org-a", owner_id="u-1")) == [
        "public:default", "tenant:org-a",
    ]
    assert visible(DataScope(org_id="org-b", owner_id="u-1")) == ["public:default"]
    assert len(visible(DataScope(org_id="org-a", owner_id="u-2"))) == 3
