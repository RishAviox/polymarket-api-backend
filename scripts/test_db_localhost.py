import asyncio
import os
import sys
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

# Try localhost
DATABASE_URL = "postgresql+asyncpg://digamber:user_123@localhost:5432/polymarket"

async def test_conn():
    print(f"Connecting to {DATABASE_URL}")
    engine = create_async_engine(DATABASE_URL)
    try:
        async with engine.connect() as conn:
            res = await conn.execute(text("SELECT 1"))
            print(f"Result: {res.scalar()}")
            return True
    except Exception as e:
        print(f"Error: {e}")
        return False
    finally:
        await engine.dispose()

if __name__ == "__main__":
    asyncio.run(test_conn())
