"""
数据库引擎与会话管理.

使用 SQLModel + aiomysql 提供异步 MySQL 支持。
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy import make_url, text
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

from app.core.config import get_settings

settings = get_settings()


#: asyncpg 仅接受下列连接参数 (PocketBay 注入串常带 sslmode 等 libpq 风格参数)
_ASYNCPG_KEEP = {"ssl", "sslcert", "sslkey", "sslrootcert", "sslpassword"}


def _async_url(url):
    """托管平台注入的 postgresql:// 为同步驱动, 改写为 asyncpg 异步驱动.

    asyncpg 的 connect() 不接受 libpq 风格参数 (如 sslmode), 未知参数会直接
    TypeError, 因此对查询串做映射 (sslmode→ssl) 并丢弃其余未知键。
    """
    parsed = make_url(url)
    if parsed.get_backend_name() != "postgresql":
        return parsed
    query = dict(parsed.query)
    if "sslmode" in query:
        query.setdefault("ssl", query["sslmode"])
        del query["sslmode"]
    query = {k: v for k, v in query.items() if k in _ASYNCPG_KEEP}
    return parsed.set(drivername="postgresql+asyncpg", query=query)


# 异步引擎
engine = create_async_engine(
    _async_url(settings.database_url),
    echo=settings.database_echo,
    future=True,
    pool_pre_ping=True,
)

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
