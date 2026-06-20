import backend.utils.windows_patch
from contextlib import asynccontextmanager
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import declarative_base
from sqlalchemy import text
from backend.utils.config import settings

# Create async engine. Recommend connection pooling configurations for production.
db_url = settings.DATABASE_URL
if db_url.startswith("postgresql://"):
    db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)
elif db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql+asyncpg://", 1)

engine = create_async_engine(
    db_url,
    echo=False,
    pool_pre_ping=True
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False
)

Base = declarative_base()

@asynccontextmanager
async def get_db_session(user_id: str = None):
    """
    Context manager to obtain an async database session.
    If user_id is provided, it sets the PostgreSQL local variable 'app.current_user_id'
    so that Row Level Security (RLS) policies are correctly evaluated for the active user.
    """
    async with AsyncSessionLocal() as session:
        if user_id:
            # Enforce Row Level Security by setting app.current_user_id in Postgres transaction local scope
            await session.execute(
                text("SELECT set_config('app.current_user_id', :user_id, true)"),
                {"user_id": str(user_id)}
            )
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
