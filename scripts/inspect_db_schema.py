import asyncio
import os
import sys
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

# Add parent directory to path to find app.core.config
sys.path.append(os.getcwd())
from app.core.config import settings

async def check_column_types():
    print(f"🔍 Connecting to: {settings.DATABASE_URL.split('@')[-1] if '@' in settings.DATABASE_URL else 'N/A'}")
    engine = create_async_engine(settings.DATABASE_URL)
    
    tables_to_check = [
        "polymarket_trader_active_positions",
        "positions",
        "leaderboard_entries",
        "trader_leaderboard",
        "trader_positions"
    ]
    
    try:
        async with engine.connect() as conn:
            for table in tables_to_check:
                print(f"\n--- Table: {table} ---")
                # PostgreSQL specific query to get precision and scale
                sql = text("""
                    SELECT column_name, data_type, numeric_precision, numeric_scale
                    FROM information_schema.columns
                    WHERE table_name = :table AND table_schema = 'public'
                    AND data_type = 'numeric';
                """)
                result = await conn.execute(sql, {"table": table})
                rows = result.fetchall()
                if not rows:
                    print("   (No numeric columns found or table doesn't exist)")
                for row in rows:
                    col, dtype, prec, scale = row
                    status = "✅" if (prec and prec >= 20) else "❌ (Too Small!)"
                    print(f"   {col}: {dtype}({prec}, {scale}) {status}")
                    
    except Exception as e:
        print(f"❌ Error: {e}")
    finally:
        await engine.dispose()

if __name__ == "__main__":
    asyncio.run(check_column_types())
