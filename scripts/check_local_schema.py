import asyncio
import os
import sys
from sqlalchemy import text, inspect
from sqlalchemy.ext.asyncio import create_async_engine

# Try localhost
DATABASE_URL = "postgresql+asyncpg://digamber:user_123@localhost:5432/polymarket"

async def check_schema():
    print(f"Checking schema on {DATABASE_URL}")
    engine = create_async_engine(DATABASE_URL)
    try:
        def get_cols(connection):
            inspector = inspect(connection)
            return [c['name'] for c in inspector.get_columns("polymarket_trader_active_positions")]

        async with engine.connect() as conn:
            cols = await conn.run_sync(get_cols)
            print(f"Columns: {cols}")
    except Exception as e:
        print(f"Error: {e}")
    finally:
        await engine.dispose()

if __name__ == "__main__":
    asyncio.run(check_schema())
