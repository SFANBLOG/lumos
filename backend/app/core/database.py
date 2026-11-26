"""
数据库引擎与会话管理.

使用 SQLModel 提供异步数据库支持:
- 主库: MySQL (aiomysql) / PostgreSQL (asyncpg)
- 降级: MySQL 不可用时自动切 SQLite (aiosqlite), 保证核心流程可用
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy import make_url, text
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

from app.core.config import BASE_DIR, get_settings

settings = get_settings()


#: asyncpg 仅接受下列连接参数 (PocketBay 注入串常带 sslmode 等 libpq 风格参数)
_ASYNCPG_KEEP = {"ssl", "sslcert", "sslkey", "sslrootcert", "sslpassword"}


def _async_url(url):
    """同步驱动改写为异步驱动.

    - postgresql:// → postgresql+asyncpg (并清洗 libpq 参数)
    - sqlite:// → sqlite+aiosqlite
    """
    parsed = make_url(url)
    if parsed.get_backend_name() == "postgresql":
        query = dict(parsed.query)
        if "sslmode" in query:
            query.setdefault("ssl", query["sslmode"])
            del query["sslmode"]
        query = {k: v for k, v in query.items() if k in _ASYNCPG_KEEP}
        return parsed.set(drivername="postgresql+asyncpg", query=query)
    if parsed.get_backend_name() == "sqlite" and "+" not in parsed.drivername:
        return parsed.set(drivername="sqlite+aiosqlite")
    return parsed


def _sqlite_fallback_url() -> str:
    """构造 SQLite 降级库 URL (自动建父目录)."""
    raw = (settings.database_sqlite_path or "").strip()
    path = Path(raw) if raw else BASE_DIR / "data" / "lumos_fallback.db"
    if not path.is_absolute():
        path = BASE_DIR / path
    path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite+aiosqlite:///{path}"


def _effective_database_url() -> str:
    """解析实际生效的数据库 URL: MySQL 探活失败则降级 SQLite."""
    configured = settings.database_url
    if settings.is_sqlite:
        return configured
    if not settings.database_fallback_to_sqlite:
        return configured
    parsed = make_url(configured)
    if parsed.get_backend_name() not in {"mysql", "postgresql"}:
        return configured
    try:
        import pymysql
        conn = pymysql.connect(
            host=parsed.host or "localhost", port=int(parsed.port or 3306),
            user=parsed.username or "", password=parsed.password or "",
            database=parsed.database or "", connect_timeout=2,
        )
        conn.close()
        return configured
    except Exception as e:  # noqa: BLE001
        logger.warning(f"⚠️ 主库探活失败, 降级 SQLite: {type(e).__name__}: {e}")
        return _sqlite_fallback_url()


def _engine_kwargs(url):
    """按后端类型产出引擎参数 (SQLite 不使用连接池)."""
    kwargs = {"echo": settings.database_echo, "future": True}
    if url.get_backend_name() == "sqlite":
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs["pool_pre_ping"] = True
    return kwargs


# 异步引擎 (启动期探测, 失败自动降级 SQLite)
_effective_url = _async_url(_effective_database_url())
engine = create_async_engine(_effective_url, **_engine_kwargs(_effective_url))

# 异步会话工厂
async_session_factory = sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def init_db() -> None:
    """应用启动时创建表，并为旧版 MySQL 做可重复执行的小型迁移。"""
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
        # SQLModel 的 create_all 不会对已有表新增字段。role 是认证读取的
        # 必需字段，缺失时注册/登录会直接 500；仅在 MySQL 中按需补列。
        if engine.url.get_backend_name() == "mysql":
            result = await conn.execute(
                text(
                    "SELECT COUNT(*) FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users' "
                    "AND COLUMN_NAME = 'role'"
                )
            )
            if result.scalar_one() == 0:
                # 多 worker 会同时执行 lifespan；MySQL 8 的 IF NOT EXISTS
                # 让并发启动时只有一个 worker 真正变更 schema。
                await conn.execute(
                    text("ALTER TABLE users ADD COLUMN IF NOT EXISTS role VARCHAR(20) NOT NULL DEFAULT 'member'")
                )
            # 早期迁移使用了小写默认值，而 SQLAlchemy Enum 默认存储成员名
            # （MEMBER/ADMIN/...）。统一历史值，避免读取已有用户时抛 LookupError。
            await conn.execute(
                text(
                    "UPDATE users SET role = UPPER(role) "
                    "WHERE role IN ('owner', 'admin', 'auditor', 'member')"
                )
            )
            # contracts 新增「内容体检」列: 旧库缺列时写入合同记录会直接 500。
            # 逐列按 information_schema 判断后 ADD, 不依赖 MySQL 的 IF NOT EXISTS
            # (该语法在 MySQL 上并不存在, 只有 MariaDB 支持)。
            for column, ddl in (
                ("doc_type", "VARCHAR(32) NULL"),
                ("doc_confidence", "FLOAT NULL"),
                ("doc_check_method", "VARCHAR(16) NULL"),
                ("doc_check_note", "VARCHAR(255) NULL"),
            ):
                exists = await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'contracts' "
                        "AND COLUMN_NAME = :col"
                    ),
                    {"col": column},
                )
                if exists.scalar_one() == 0:
                    await conn.execute(
                        text(f"ALTER TABLE contracts ADD COLUMN {column} {ddl}")
                    )
            # 审查增强层: risk_items 的逐条改写列 (允许 NULL, 读取侧兜底),
            # 以及要素表的语义级检测列 (带默认值, 历史行直接回填)。
            column_additions = {
                "users": {
                    # 数据级隔离维度: 旧库补列后历史用户归入 default 机构。
                    "org_id": "VARCHAR(64) NOT NULL DEFAULT 'default'",
                },
                "risk_items": {
                    "suggested_revision": "MEDIUMTEXT NULL",
                    "revision_reason": "MEDIUMTEXT NULL",
                    "revision_diff": "MEDIUMTEXT NULL",
                    "revision_method": "VARCHAR(16) NULL",
                    "revision_confidence": "FLOAT NOT NULL DEFAULT 0",
                },
                "contract_fact_items": {
                    "matched_by": "VARCHAR(16) NOT NULL DEFAULT ''",
                    "contradiction": "VARCHAR(255) NOT NULL DEFAULT ''",
                    "rule_set": "VARCHAR(32) NOT NULL DEFAULT 'labor_contract'",
                },
            }
            for table, columns in column_additions.items():
                for column, ddl in columns.items():
                    exists = await conn.execute(
                        text(
                            "SELECT COUNT(*) FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :table "
                            "AND COLUMN_NAME = :col"
                        ),
                        {"table": table, "col": column},
                    )
                    if exists.scalar_one() == 0:
                        await conn.execute(
                            text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                        )


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖注入: 获取数据库会话."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
