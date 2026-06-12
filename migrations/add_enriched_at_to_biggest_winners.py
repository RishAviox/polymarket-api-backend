"""Add enriched_at column to biggest_winners.

Tracks when win_rate / stake_yield / final_score were last *freshly recomputed*
(distinct from updated_at, which the Phase-1 upsert bumps on every cycle). The
enrichment uses it to refresh stale rows on a rotation so the leaderboard tracks the
live profile instead of freezing at first write.
"""
import asyncio
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sqlalchemy import text
from app.db.session import engine as async_engine


async def run():
    async with async_engine.begin() as conn:
        await conn.execute(text(
            "ALTER TABLE biggest_winners ADD COLUMN IF NOT EXISTS enriched_at TIMESTAMP"
        ))
        # Index to make the "oldest-first / stale" selection fast.
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_biggest_winners_enriched_at ON biggest_winners(enriched_at)"
        ))
    print("biggest_winners.enriched_at column ready")


if __name__ == "__main__":
    asyncio.run(run())
