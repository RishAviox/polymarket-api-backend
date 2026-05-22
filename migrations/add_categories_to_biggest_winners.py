"""Add category column to biggest_winners + create polymarket_categories table."""
import asyncio
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sqlalchemy import text
from app.db.session import engine


async def run():
    async with engine.begin() as conn:
        # 1. Create categories table
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS polymarket_categories (
                id INTEGER PRIMARY KEY,
                label VARCHAR(100) NOT NULL,
                slug VARCHAR(100) NOT NULL UNIQUE,
                active_events_count INTEGER DEFAULT 0,
                updated_at TIMESTAMP DEFAULT NOW()
            )
        """))
        print("1/4 polymarket_categories table created")

        # 2. Add category column to biggest_winners (if not exists)
        try:
            await conn.execute(text(
                "ALTER TABLE biggest_winners ADD COLUMN category VARCHAR(50) NOT NULL DEFAULT 'overall'"
            ))
            print("2/4 category column added")
        except Exception:
            print("2/4 category column already exists")

        # 3. Drop old unique constraint and add new one
        try:
            await conn.execute(text(
                "ALTER TABLE biggest_winners DROP CONSTRAINT IF EXISTS uq_biggest_winner_period_wallet"
            ))
            print("3/4 old constraint dropped")
        except Exception:
            print("3/4 old constraint already gone")

        try:
            await conn.execute(text(
                "ALTER TABLE biggest_winners ADD CONSTRAINT uq_biggest_winner_period_cat_wallet UNIQUE (period, category, wallet_address)"
            ))
            print("4/4 new constraint added")
        except Exception:
            print("4/4 new constraint already exists")

    print("Migration complete!")


if __name__ == "__main__":
    asyncio.run(run())
