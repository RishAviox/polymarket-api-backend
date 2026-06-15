"""
Biggest Winners DB layer — store and retrieve from PostgreSQL for instant reads.
Background scheduler writes to DB. API reads from DB. No JSON files needed.
"""
from typing import Any, Dict, List
from sqlalchemy import text
from app.db.session import AsyncSessionLocal as async_session_factory


POLYMARKET_CATEGORIES = [
    {"slug": "overall", "label": "All Categories"},
    {"slug": "politics", "label": "Politics"},
    {"slug": "sports", "label": "Sports"},
    {"slug": "crypto", "label": "Crypto"},
    {"slug": "finance", "label": "Finance"},
    {"slug": "pop-culture", "label": "Culture"},
    {"slug": "mention-markets", "label": "Mentions"},
    {"slug": "weather", "label": "Weather"},
    {"slug": "economy", "label": "Economy"},
    {"slug": "tech", "label": "Tech"},
    {"slug": "geopolitics", "label": "Geopolitics"},
    {"slug": "elections", "label": "Elections"},
]


async def save_winners_to_db(period: str, winners: List[Dict[str, Any]], category: str = "overall") -> int:
    """Upsert winners for a period+category into the DB. Returns count saved."""
    if not winners:
        return 0

    async with async_session_factory() as session:
        # Upsert — never delete existing enriched data
        # ON CONFLICT DO UPDATE with COALESCE preserves win_rate/final_score
        seen_wallets = set()
        for w in winners:
            wallet = w.get("user") or w.get("wallet_address") or ""
            if wallet in seen_wallets:
                continue
            seen_wallets.add(wallet)
            await session.execute(
                text("""
                    INSERT INTO biggest_winners
                    (period, category, rank, wallet_address, name, pseudonym, profile_image,
                     pnl, all_time_pnl, volume, win_rate, stake_yield, final_score,
                     total_trades, score_win_rate, updated_at)
                    VALUES (:period, :category, :rank, :wallet, :name, :pseudonym, :profile_image,
                            :pnl, :all_time_pnl, :volume, :win_rate, :stake_yield, :final_score,
                            :total_trades, :score_win_rate, NOW())
                    ON CONFLICT (period, category, wallet_address) DO UPDATE SET
                        -- Period-specific data: always refresh from the incoming row.
                        rank = EXCLUDED.rank,
                        name = COALESCE(EXCLUDED.name, biggest_winners.name),
                        pseudonym = COALESCE(EXCLUDED.pseudonym, biggest_winners.pseudonym),
                        profile_image = COALESCE(EXCLUDED.profile_image, biggest_winners.profile_image),
                        pnl = EXCLUDED.pnl,
                        volume = EXCLUDED.volume,
                        -- Enriched all-time metrics: KEEP the existing value, only fill if NULL.
                        -- Callers of this upsert (Phase-1 fetch, live endpoint, scripts) may pass
                        -- PER-PERIOD stake_yield / API win_rate; we must NOT let them overwrite the
                        -- authoritative all-time values written by the enrichment (which uses a
                        -- direct UPDATE, not this upsert). Existing-wins prevents re-corruption.
                        all_time_pnl = COALESCE(biggest_winners.all_time_pnl, EXCLUDED.all_time_pnl),
                        win_rate = COALESCE(biggest_winners.win_rate, EXCLUDED.win_rate),
                        stake_yield = COALESCE(biggest_winners.stake_yield, EXCLUDED.stake_yield),
                        final_score = COALESCE(biggest_winners.final_score, EXCLUDED.final_score),
                        total_trades = COALESCE(biggest_winners.total_trades, EXCLUDED.total_trades),
                        score_win_rate = COALESCE(biggest_winners.score_win_rate, EXCLUDED.score_win_rate),
                        updated_at = NOW()
                """),
                {
                    "period": period,
                    "category": category,
                    "rank": int(w.get("rank") or 0),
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
                    "total_trades": w.get("total_trades") if w.get("total_trades") is not None else w.get("predictions"),
                    "score_win_rate": w.get("score_win_rate"),
                }
            )

        await session.commit()
    return len(winners)


async def get_winners_from_db(period: str, limit: int = 100, category: str = "overall") -> List[Dict[str, Any]]:
    """Read winners for a period+category from DB. Instant query."""
    async with async_session_factory() as session:
        result = await session.execute(
            text("""
                SELECT rank, wallet_address, name, pseudonym, profile_image,
                       pnl, all_time_pnl, volume, win_rate, stake_yield, final_score,
                       total_trades, score_win_rate
                FROM biggest_winners
                WHERE period = :period AND category = :category
                ORDER BY rank ASC
                LIMIT :limit
            """),
            {"period": period, "category": category, "limit": limit}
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
            # For "all" period, pnl IS all-time pnl; fallback when all_time_pnl is null
            "all_time_pnl": float(r[6]) if r[6] is not None else (float(r[5]) if r[5] is not None and period == "all" else None),
            "vol": float(r[7]) if r[7] is not None else 0.0,
            "total_volume": float(r[7]) if r[7] is not None else 0.0,
            "win_rate": float(r[8]) if r[8] is not None else None,
            "stake_yield": float(r[9]) if r[9] is not None else None,
            "roi": float(r[9]) if r[9] is not None else None,
            "final_score": float(r[10]) if r[10] is not None else None,
            "finalScore": float(r[10]) if r[10] is not None else None,
            "total_trades": int(r[11]) if r[11] is not None else None,
            "predictions": int(r[11]) if r[11] is not None else None,
            "score_win_rate": float(r[12]) if r[12] is not None else None,
        }
        for r in rows
    ]


async def get_available_categories() -> List[Dict[str, str]]:
    """Return list of available categories."""
    return POLYMARKET_CATEGORIES


async def sync_categories_from_api() -> List[Dict[str, Any]]:
    """Fetch categories from Polymarket API and store in DB."""
    from app.services.data_fetcher import async_client

    try:
        response = await async_client.get("https://gamma-api.polymarket.com/categories")
        if response.status_code != 200:
            return POLYMARKET_CATEGORIES
        data = response.json()
        if not isinstance(data, list):
            return POLYMARKET_CATEGORIES

        categories = [{"slug": "overall", "label": "All Categories"}]
        async with async_session_factory() as session:
            for cat in data:
                slug = cat.get("slug", "")
                label = cat.get("label", "")
                cat_id = cat.get("id")
                active = cat.get("activeEventsCount", 0)
                if not slug or not label:
                    continue
                categories.append({"slug": slug, "label": label, "active_events_count": active})
                try:
                    await session.execute(
                        text("""
                            INSERT INTO polymarket_categories (id, label, slug, active_events_count, updated_at)
                            VALUES (:id, :label, :slug, :active, NOW())
                            ON CONFLICT (slug) DO UPDATE SET label = :label, active_events_count = :active, updated_at = NOW()
                        """),
                        {"id": int(cat_id) if cat_id else 0, "label": label, "slug": slug, "active": active}
                    )
                except Exception:
                    pass
            await session.commit()
        return categories
    except Exception:
        return POLYMARKET_CATEGORIES
