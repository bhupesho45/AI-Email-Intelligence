import asyncio
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sqlalchemy import text
from backend.database.db import engine

async def run_migration():
    print("Connecting to database and running table alterations for AI processing pipeline...")
    async with engine.begin() as conn:
        print("Altering emails table...")
        
        # Add concise_summary column
        await conn.execute(text("""
            ALTER TABLE emails ADD COLUMN IF NOT EXISTS concise_summary TEXT;
        """))
        
        # Add context_summary column
        await conn.execute(text("""
            ALTER TABLE emails ADD COLUMN IF NOT EXISTS context_summary TEXT;
        """))
        
        # Add processing_status column
        await conn.execute(text("""
            ALTER TABLE emails ADD COLUMN IF NOT EXISTS processing_status VARCHAR(50) DEFAULT 'pending' NOT NULL;
        """))
        
        # Add processed_at column
        await conn.execute(text("""
            ALTER TABLE emails ADD COLUMN IF NOT EXISTS processed_at TIMESTAMP WITH TIME ZONE;
        """))

        # Drop old summary column if it exists
        print("Dropping old summary column if it exists...")
        await conn.execute(text("""
            ALTER TABLE emails DROP COLUMN IF EXISTS summary;
        """))

    print("Database alterations completed successfully!")

if __name__ == "__main__":
    asyncio.run(run_migration())
