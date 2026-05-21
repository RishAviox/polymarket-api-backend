"""Create biggest_winners table for fast cached leaderboard data."""
import asyncio
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sqlalchemy import text
from app.db.session import engine as async_engine


async def run():
    async with async_engine.begin() as conn:
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS biggest_winners (
                id SERIAL PRIMARY KEY,
                period VARCHAR(10) NOT NULL,
                rank INTEGER NOT NULL,
                wallet_address VARCHAR(42) NOT NULL,
                name VARCHAR(255),
                pseudonym VARCHAR(255),
                profile_image TEXT,
                pnl NUMERIC(20,8),
                all_time_pnl NUMERIC(20,8),
                volume NUMERIC(20,8),
                win_rate NUMERIC(10,4),
                stake_yield NUMERIC(10,4),
                final_score NUMERIC(10,4),
                updated_at TIMESTAMP DEFAULT NOW(),
                UNIQUE(period, wallet_address)
            )
        """))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_biggest_winners_period ON biggest_winners(period)"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_biggest_winners_wallet ON biggest_winners(wallet_address)"))
    print("biggest_winners table created")


if __name__ == "__main__":
    asyncio.run(run())
