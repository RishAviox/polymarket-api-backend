from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from app.core.config import settings
from app.db.base import Base

# Configure engine arguments based on database type
engine_kwargs = {
    "echo": False,
    # Test each pooled connection with a lightweight ping before use and transparently
    # replace dead ones. Prevents "connection was closed in the middle of operation"
    # against the remote DB during long-running jobs (e.g. enrichment scripts).
    "pool_pre_ping": True,
}

# PostgreSQL-specific optimizations
if "sqlite" not in settings.DATABASE_URL:
    engine_kwargs.update({
        "pool_size": 150,          # Increased for maximum sync speed
        "max_overflow": 50,       # Increased for peak loads
        "pool_timeout": 60,       # Increased timeout for high contention
        "pool_recycle": 1800,     # Recycle connections older than 30 min (avoid server idle-close)
    })

engine = create_async_engine(
    settings.DATABASE_URL, 
    **engine_kwargs,
    connect_args={
        "timeout": 60,
        "command_timeout": 600,
        "ssl": "require",
    }
)

AsyncSessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
    class_=AsyncSession
)

async def get_db():
    async with AsyncSessionLocal() as session:
        yield session

async def get_async_session():
    """Async generator for database sessions (for scripts)."""
    async with AsyncSessionLocal() as session:
        yield session

async def init_db():
    """Initialize database by creating all tables + auto-add missing columns."""
    from sqlalchemy import text, inspect as sa_inspect

    async with engine.begin() as conn:
        # 1. Create any new tables
        await conn.run_sync(Base.metadata.create_all)

        # 2. Auto-add missing columns to existing tables
        def _add_missing_columns(sync_conn):
            inspector = sa_inspect(sync_conn)
            for table in Base.metadata.sorted_tables:
                if not inspector.has_table(table.name):
                    continue
                existing_cols = {c["name"] for c in inspector.get_columns(table.name)}
                for col in table.columns:
                    if col.name not in existing_cols:
                        col_type = col.type.compile(sync_conn.dialect)
                        default = ""
                        if col.default is not None:
                            default = f" DEFAULT {col.default.arg!r}" if hasattr(col.default, 'arg') else ""
                        nullable = "" if col.nullable else " NOT NULL"
                        sql = f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col_type}{nullable}{default}'
                        try:
                            sync_conn.execute(text(sql))
                            print(f"[AUTO-MIGRATE] Added column {table.name}.{col.name} ({col_type})")
                        except Exception as e:
                            pass  # Column might already exist in a different form

        await conn.run_sync(_add_missing_columns)
