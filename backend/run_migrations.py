import asyncio
import os
import sys
import re

# Add root folder to sys.path so we can import config
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import backend.utils.windows_patch
from backend.utils.config import settings

async def run_migrations():
    # Load database URL and adjust protocol
    db_url = settings.DATABASE_URL
    if db_url.startswith("postgresql://"):
        db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    elif db_url.startswith("postgres://"):
        db_url = db_url.replace("postgres://", "postgresql+asyncpg://", 1)

    schema_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "database",
        "schema.sql"
    )

    if not os.path.exists(schema_path):
        print(f"Error: schema.sql not found at {schema_path}")
        return

    print(f"Reading schema definitions from {schema_path}...")
    with open(schema_path, "r", encoding="utf-8") as f:
        schema_sql = f.read()

    # Create sqlalchemy async engine
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy import text

    print("Connecting to database (polling up to 4 minutes if database is restarting)...")
    engine = create_async_engine(db_url)
    
    conn_established = False
    retries = 24
    delay = 10
    
    for attempt in range(1, retries + 1):
        try:
            # Try to connect with a short timeout per attempt
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            print(f"Connection established successfully on attempt {attempt}!")
            conn_established = True
            break
        except Exception as e:
            error_str = str(e)
            if "authentication failed" in error_str.lower() or "sasl" in error_str.lower():
                print(f"Authentication failed: {error_str}")
                print("Aborting. Please check your database password in backend/.env.")
                await engine.dispose()
                return
            
            print(f"Database not ready yet (attempt {attempt}/{retries}): {error_str.splitlines()[0] if error_str else 'Connection timeout'}. Retrying in {delay} seconds...")
            await asyncio.sleep(delay)

    if not conn_established:
        print("\nCould not connect to database after 4 minutes. Please verify your internet connection, database host, and port.")
        await engine.dispose()
        return

    try:
        async with engine.connect() as conn:
            # We split the SQL script into individual commands by semicolons
            # being careful with triggers or functions which might contain semicolons
            # A simple regex split works for standard commands.
            # However, since schema.sql contains a PL/pgSQL function with semicolons inside,
            # we should separate the PL/pgSQL function block and execute the rest.
            
            # Let's extract the PL/pgSQL helper function first
            func_pattern = re.compile(
                r"(CREATE OR REPLACE FUNCTION current_app_user_id\(\).*?END;\s*\$\$\s*LANGUAGE plpgsql STABLE;)",
                re.DOTALL | re.IGNORECASE
            )
            func_match = func_pattern.search(schema_sql)
            
            if func_match:
                func_sql = func_match.group(1)
                print("Executing function block 'current_app_user_id'...")
                async with conn.begin():
                    await conn.execute(text(func_sql))
                # Remove function block from the rest of SQL execution
                schema_sql = func_pattern.sub("", schema_sql)

            # Split remaining DDL statements by semicolon
            statements = schema_sql.split(";")
            for stmt in statements:
                cleaned_stmt = stmt.strip()
                if not cleaned_stmt:
                    continue
                # Skip inline comments or empty statements
                if cleaned_stmt.startswith("--") and len(cleaned_stmt.splitlines()) == 1:
                    continue
                
                print(f"Executing statement: {cleaned_stmt[:60].replace(os.linesep, ' ')}...")
                try:
                    async with conn.begin():
                        await conn.execute(text(cleaned_stmt))
                except Exception as e:
                    error_msg = str(e).lower()
                    if "already exists" in error_msg:
                        print(f"  [Ignored] Object already exists: {cleaned_stmt[:40]}...")
                    else:
                        raise

        print("\nSuccess! Database schemas and Row Level Security policies initialized.")
    except Exception as e:
        print(f"\nError running migrations: {e}")
        print("\nPlease make sure that the database credentials in backend/.env are correct.")
    finally:
        await engine.dispose()

if __name__ == "__main__":
    asyncio.run(run_migrations())
