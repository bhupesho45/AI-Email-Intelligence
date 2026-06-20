import asyncio
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sqlalchemy import text
from backend.database.db import engine

async def run_migration():
    print("Connecting to database and running table alterations for Chat & Citation RAG pipeline...")
    async with engine.begin() as conn:
        # Add retry_count to emails
        print("Altering emails table...")
        await conn.execute(text("""
            ALTER TABLE emails ADD COLUMN IF NOT EXISTS retry_count INTEGER DEFAULT 0 NOT NULL;
        """))
        
        # Add updated_at to chat_sessions
        print("Altering chat_sessions table...")
        await conn.execute(text("""
            ALTER TABLE chat_sessions ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP NOT NULL;
        """))
        
        # Add citations to chat_history
        print("Altering chat_history table...")
        await conn.execute(text("""
            ALTER TABLE chat_history ADD COLUMN IF NOT EXISTS citations JSONB;
        """))

    print("Database alterations completed successfully!")

if __name__ == "__main__":
    asyncio.run(run_migration())
