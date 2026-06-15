"""Add total_trades + score_win_rate columns to biggest_winners.

These are the two inputs the FRONTEND needs to compute the Polyrating display bonus
(final rating = final_score * (1 + getPolyratingBonus(total_trades, score_win_rate))),
exactly like the profile page does. The enrichment already computes both — it just
didn't store them, so the leaderboard API returned 0 and the leaderboard UI couldn't
apply the bonus (which is why the leaderboard rating was ~10% below the profile).

final_score itself stays the BASE value; the bonus lives only at render time, in the
shared utils/scoring.ts used by BOTH the profile and the leaderboard.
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
            "ALTER TABLE biggest_winners ADD COLUMN IF NOT EXISTS total_trades INTEGER"
        ))
        await conn.execute(text(
            "ALTER TABLE biggest_winners ADD COLUMN IF NOT EXISTS score_win_rate DOUBLE PRECISION"
        ))
    print("biggest_winners.total_trades + score_win_rate columns ready")


if __name__ == "__main__":
    asyncio.run(run())
