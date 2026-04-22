import asyncio
import sys
import os
from sqlalchemy import text

sys.path.append(os.getcwd())

from app.db.session import AsyncSessionLocal

async def fix_numeric_overflow():
    """
    Update all Numeric(10, 4) columns to Numeric(20, 4) in the database.
    """
    tables_columns = [
        ("positions", ["percent_pnl", "percent_realized_pnl"]),
        ("leaderboard_entries", ["roi", "win_rate", "final_score"]),
        ("trader_leaderboard", ["roi", "win_rate"]),
        ("trader_positions", ["percent_pnl", "percent_realized_pnl"]),
        ("trader_calculated_scores", ["roi", "win_rate", "final_score"]),
        ("daily_volume_leaderboard", ["roi", "win_rate", "final_score"]),
        ("weekly_volume_leaderboard", ["roi", "win_rate", "final_score"]),
        ("monthly_volume_leaderboard", ["roi", "win_rate", "final_score"]),
        ("polymarket_trader_active_positions", ["percent_pnl"]),
    ]
    
    async with AsyncSessionLocal() as session:
        for table, columns in tables_columns:
            for column in columns:
                print(f"🔄 Altering {table}.{column} to Numeric(20, 4)...")
                try:
                    # Using text() for raw SQL
                    sql = f"ALTER TABLE {table} ALTER COLUMN {column} TYPE NUMERIC(20, 4);"
                    await session.execute(text(sql))
                    print(f"✅ Successfully altered {table}.{column}")
                except Exception as e:
                    print(f"❌ Error altering {table}.{column}: {e}")
        
        await session.commit()
        print("\n🎉 All migrations completed!")

if __name__ == "__main__":
    asyncio.run(fix_numeric_overflow())
