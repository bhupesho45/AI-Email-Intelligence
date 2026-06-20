import asyncio
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sqlalchemy import text
from backend.database.db import engine


async def run_migration():
    print("Connecting to database and running table alterations...")
    async with engine.begin() as conn:
        print("Altering users table...")
        # Add sync_status column
        await conn.execute(text("""
            ALTER TABLE users ADD COLUMN IF NOT EXISTS sync_status VARCHAR(50) DEFAULT 'idle' NOT NULL;
        """))
        
        # Alter history_id to BIGINT safely
        await conn.execute(text("""
            ALTER TABLE users ALTER COLUMN history_id TYPE BIGINT USING (
                CASE 
                    WHEN history_id IS NOT NULL AND history_id::text ~ '^[0-9]+$' THEN history_id::text::bigint 
                    ELSE NULL 
                END
            );
        """))

        print("Altering emails table...")
        # Add message_id column
        await conn.execute(text("""
            ALTER TABLE emails ADD COLUMN IF NOT EXISTS message_id TEXT;
        """))
        # Add references column
        await conn.execute(text("""
            ALTER TABLE emails ADD COLUMN IF NOT EXISTS "references" TEXT;
        """))
        # Add label_ids column
        await conn.execute(text("""
            ALTER TABLE emails ADD COLUMN IF NOT EXISTS label_ids TEXT[];
        """))
        # Add attachment_count column
        await conn.execute(text("""
            ALTER TABLE emails ADD COLUMN IF NOT EXISTS attachment_count INTEGER DEFAULT 0 NOT NULL;
        """))

        # Add unique constraint to prevent duplicate emails
        try:
            print("Adding unique constraint on (user_id, gmail_message_id) to emails table...")
            await conn.execute(text("""
                ALTER TABLE emails ADD CONSTRAINT emails_user_id_gmail_message_id_key UNIQUE (user_id, gmail_message_id);
            """))
        except Exception as e:
            print(f"Unique constraint emails_user_id_gmail_message_id_key check: {e}")
            
    print("Database alterations completed successfully!")

if __name__ == "__main__":
    asyncio.run(run_migration())
