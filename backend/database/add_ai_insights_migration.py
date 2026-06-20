import asyncio
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sqlalchemy import text
from backend.database.db import engine

async def run_migration():
    print("Connecting to database and running emails table alteration...")
    async with engine.begin() as conn:
        print("Adding is_priority column...")
        await conn.execute(text("""
            ALTER TABLE emails ADD COLUMN IF NOT EXISTS is_priority BOOLEAN DEFAULT FALSE NOT NULL;
        """))
        print("Adding priority_reason column...")
        await conn.execute(text("""
            ALTER TABLE emails ADD COLUMN IF NOT EXISTS priority_reason TEXT;
        """))
        print("Adding ai_insights column...")
        await conn.execute(text("""
            ALTER TABLE emails ADD COLUMN IF NOT EXISTS ai_insights JSONB;
        """))
    print("Database alteration completed successfully!")

if __name__ == "__main__":
    asyncio.run(run_migration())
