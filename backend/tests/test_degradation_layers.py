"""
五层降级新增层测试: 数据库 SQLite 降级 URL、对象存储本地磁盘降级.

不依赖外部服务: 仅验证 URL 构造与本地落盘行为。
"""

from __future__ import annotations

import pytest


def test_sqlite_fallback_url_creates_parent(tmp_path, monkeypatch):
    from app.core import database

    settings = database.settings
    target = tmp_path / "nested" / "fallback.db"
    monkeypatch.setattr(settings, "database_sqlite_path", str(target))
    url = database._sqlite_fallback_url()
    assert "sqlite+aiosqlite" in url
    assert target.parent.exists()


def test_async_url_sqlite_driver():
    from app.core.database import _async_url

    url = _async_url("sqlite:////tmp/test.db")
    assert url.drivername == "sqlite+aiosqlite"


def test_engine_kwargs_sqlite():
    from app.core.database import _engine_kwargs, _async_url

    kwargs = _engine_kwargs(_async_url("sqlite:////tmp/test.db"))
    assert kwargs.get("connect_args", {}).get("check_same_thread") is False
    assert "pool_pre_ping" not in kwargs


def test_storage_upload_falls_back_to_local(tmp_path, monkeypatch):
    from app.core import minio_client

    settings = minio_client.settings
    monkeypatch.setattr(settings, "minio_endpoint", "")
    monkeypatch.setattr(settings, "storage_local_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(minio_client, "get_minio_client", lambda: None)

    key = "ingest/test.txt"
    minio_client.upload_file(key, b"hello", 5)
    assert (tmp_path / "uploads" / key).read_bytes() == b"hello"
    assert minio_client.download_file(key) == b"hello"
    assert minio_client.storage_backend() == "local"
