"""
Biggest Winners DB layer — store and retrieve from PostgreSQL for instant reads.
Background scheduler writes to DB. API reads from DB. No JSON files needed.
"""
from typing import Any, Dict, List
from sqlalchemy import text
from app.db.session import AsyncSessionLocal as async_session_factory


async def save_winners_to_db(period: str, winners: List[Dict[str, Any]]) -> int:
    """Upsert winners for a period into the DB. Returns count saved."""
    if not winners:
        return 0

    async with async_session_factory() as session:
        # Delete old entries for this period
        await session.execute(
            text("DELETE FROM biggest_winners WHERE period = :period"),
            {"period": period}
        )

        # Insert new entries
        for w in winners:
            await session.execute(
                text("""
                    INSERT INTO biggest_winners
                    (period, rank, wallet_address, name, pseudonym, profile_image,
                     pnl, all_time_pnl, volume, win_rate, stake_yield, final_score, updated_at)
                    VALUES (:period, :rank, :wallet, :name, :pseudonym, :profile_image,
                            :pnl, :all_time_pnl, :volume, :win_rate, :stake_yield, :final_score, NOW())
                """),
                {
                    "period": period,
                    "rank": w.get("rank") or 0,
                    "wallet": w.get("user") or w.get("wallet_address") or "",
                    "name": w.get("userName") or w.get("name"),
                    "pseudonym": w.get("xUsername") or w.get("pseudonym"),
                    "profile_image": w.get("profileImage") or w.get("profile_image"),
                    "pnl": w.get("pnl"),
                    "all_time_pnl": w.get("all_time_pnl"),
                    "volume": w.get("vol") or w.get("volume"),
                    "win_rate": w.get("win_rate"),
                    "stake_yield": w.get("stake_yield") or w.get("roi"),
                    "final_score": w.get("final_score") or w.get("finalScore"),
                }
            )

        await session.commit()
    return len(winners)


async def get_winners_from_db(period: str, limit: int = 100) -> List[Dict[str, Any]]:
    """Read winners for a period from DB. Instant query."""
    async with async_session_factory() as session:
        result = await session.execute(
            text("""
                SELECT rank, wallet_address, name, pseudonym, profile_image,
                       pnl, all_time_pnl, volume, win_rate, stake_yield, final_score
                FROM biggest_winners
                WHERE period = :period
                ORDER BY rank ASC
                LIMIT :limit
            """),
            {"period": period, "limit": limit}
        )
        rows = result.fetchall()

    return [
        {
            "rank": r[0],
            "user": r[1],
            "wallet_address": r[1],
            "userName": r[2],
            "name": r[2],
            "xUsername": r[3],
            "pseudonym": r[3],
            "profileImage": r[4],
            "profile_image": r[4],
            "pnl": float(r[5]) if r[5] is not None else 0.0,
            "all_time_pnl": float(r[6]) if r[6] is not None else None,
            "vol": float(r[7]) if r[7] is not None else 0.0,
            "total_volume": float(r[7]) if r[7] is not None else 0.0,
            "win_rate": float(r[8]) if r[8] is not None else None,
            "stake_yield": float(r[9]) if r[9] is not None else None,
            "roi": float(r[9]) if r[9] is not None else None,
            "final_score": float(r[10]) if r[10] is not None else None,
            "finalScore": float(r[10]) if r[10] is not None else None,
        }
        for r in rows
    ]


async def get_winners_count(period: str) -> int:
    """Check how many winners are cached for a period."""
    async with async_session_factory() as session:
        result = await session.execute(
            text("SELECT COUNT(*) FROM biggest_winners WHERE period = :period"),
            {"period": period}
        )
        return result.scalar() or 0
