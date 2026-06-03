"""
Backfill biggest_winners table:
  1. Fix stake_yield where volume > 0 but stake_yield is NULL (pure SQL, instant)
  2. Fix stake_yield where volume = 0 by fetching all-time stats from Polymarket API
  3. Populate missing categories: geopolitics, elections, pop-culture, economy
  4. Re-enrich wallets missing win_rate / final_score

Usage:
    cd polymarket-api-backend
    python scripts/backfill_biggest_winners.py
    python scripts/backfill_biggest_winners.py --step 1   # only SQL fix
    python scripts/backfill_biggest_winners.py --step 2   # only vol=0 fix
    python scripts/backfill_biggest_winners.py --step 3   # only missing categories
    python scripts/backfill_biggest_winners.py --step 4   # only win_rate/final_score
"""
import asyncio
import sys
import os
import argparse
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PERIODS = ["all", "month", "week", "day"]

# Categories missing from DB entirely
# Note: geopolitics and elections are NOT supported by Polymarket leaderboard API
# pop-culture → correct slug is "culture", economy → correct slug is "economics"
MISSING_CATEGORIES = ["culture", "economics"]

# All categories that should exist
ALL_CATEGORIES = [
    "overall", "politics", "sports", "crypto",
    "finance", "pop-culture", "tech", "economy",
    "weather", "geopolitics", "elections",
]


# ─── Step 1: SQL fix — stake_yield where volume > 0 ──────────────────────────

async def step1_fix_stake_yield_sql():
    """
    Fix stake_yield = pnl / volume * 100 for rows where volume > 0 but stake_yield is NULL.
    Pure SQL — no API calls, runs in seconds.
    """
    from app.db.session import AsyncSessionLocal
    from sqlalchemy import text

    print("\n[Step 1] SQL fix: stake_yield = pnl/volume for rows with volume > 0 ...")

    async with AsyncSessionLocal() as session:
        result = await session.execute(text("""
            UPDATE biggest_winners
            SET stake_yield = (pnl / volume * 100)
            WHERE stake_yield IS NULL
              AND volume IS NOT NULL
              AND volume > 0
              AND pnl   IS NOT NULL
        """))
        await session.commit()
        print(f"  Updated {result.rowcount} rows.")


# ─── Step 2: API fix — stake_yield where volume = 0 ──────────────────────────

async def _fetch_alltime_stake_yield(wallet: str, client) -> float | None:
    """Fetch all-time stake yield for a wallet from Polymarket leaderboard API."""
    try:
        r = await asyncio.wait_for(
            client.get(
                "https://data-api.polymarket.com/v1/leaderboard",
                params={"timePeriod": "all", "user": wallet},
            ),
            timeout=10.0,
        )
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, list) and data:
                entry = data[0]
                pnl = float(entry.get("pnl") or 0)
                vol = float(entry.get("vol") or 0)
                if vol > 0:
                    return (pnl / vol) * 100
    except Exception:
        pass
    return None


async def step2_fix_zero_volume_stake_yield():
    """
    For rows where volume = 0 and stake_yield is NULL,
    fetch all-time stake yield from Polymarket API and update.
    """
    from app.db.session import AsyncSessionLocal
    from app.services.data_fetcher import async_client
    from sqlalchemy import text

    print("\n[Step 2] API fix: stake_yield for volume=0 rows ...")

    async with AsyncSessionLocal() as session:
        result = await session.execute(text("""
            SELECT DISTINCT wallet_address
            FROM biggest_winners
            WHERE stake_yield IS NULL
              AND (volume IS NULL OR volume = 0)
        """))
        wallets = [row[0] for row in result.fetchall()]

    print(f"  Found {len(wallets)} unique wallets with volume=0 and no stake_yield.")

    if not wallets:
        print("  Nothing to fix.")
        return

    BATCH = 20
    updated = 0
    skipped = 0

    async def save_batch_with_retry(batch_wallets, batch_results, retries=3):
        """Write one batch to DB, reconnecting on dropped connections."""
        for attempt in range(retries):
            try:
                async with AsyncSessionLocal() as session:
                    for wallet, stake_yield in zip(batch_wallets, batch_results):
                        if isinstance(stake_yield, float) and stake_yield is not None:
                            await session.execute(text("""
                                UPDATE biggest_winners
                                SET stake_yield = :sy
                                WHERE wallet_address = :w
                                  AND stake_yield IS NULL
                            """), {"sy": stake_yield, "w": wallet})
                    await session.commit()
                return
            except Exception as e:
                print(f"  DB error (attempt {attempt+1}/{retries}): {e}")
                if attempt < retries - 1:
                    await asyncio.sleep(3 * (attempt + 1))
                else:
                    print(f"  Giving up on this batch after {retries} attempts.")

    for i in range(0, len(wallets), BATCH):
        batch = wallets[i:i + BATCH]
        tasks = [_fetch_alltime_stake_yield(w, async_client) for w in batch]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        batch_updated = sum(
            1 for sy in results
            if isinstance(sy, float) and sy is not None
        )
        batch_skipped = len(results) - batch_updated
        updated += batch_updated
        skipped += batch_skipped

        await save_batch_with_retry(batch, results)

        done = min(i + BATCH, len(wallets))
        if done % 100 == 0 or done == len(wallets):
            print(f"  Progress: {done}/{len(wallets)} | updated={updated} skipped={skipped}")
        await asyncio.sleep(0.5)

    print(f"  Done. Updated {updated}, skipped {skipped} (no all-time vol either).")


# ─── Step 3: Populate missing categories ─────────────────────────────────────

async def step3_populate_missing_categories():
    """
    Fetch top 100 traders for each missing category × each period from Polymarket API.
    Merge their scores from the existing overall DB rows, then insert.
    """
    from app.services.data_fetcher import fetch_biggest_winners_by_period
    from app.services.biggest_winners_db import save_winners_to_db, get_winners_from_db

    print("\n[Step 3] Populate missing categories ...")

    # Build score lookup from overall DB (all periods)
    print("  Building score lookup from overall DB ...")
    score_lookup: dict = {}
    for p in PERIODS:
        rows = await get_winners_from_db(p, limit=50000, category="overall")
        for row in rows:
            w = row.get("user", "")
            if w and w not in score_lookup:
                if row.get("win_rate") or row.get("final_score"):
                    score_lookup[w] = row
    print(f"  Score lookup built: {len(score_lookup)} wallets with scores.")

    total_saved = 0

    for category in MISSING_CATEGORIES:
        for period in PERIODS:
            print(f"\n  Fetching {period}/{category} ...")
            try:
                winners = await fetch_biggest_winners_by_period(
                    time_period=period, limit=100, category=category
                )
            except Exception as e:
                print(f"    ERROR fetching: {e}")
                continue

            if not winners:
                print(f"    No data from Polymarket API for {period}/{category}.")
                continue

            to_save = []
            for i, w in enumerate(winners):
                pnl = float(w.get("pnl", 0.0))
                vol = float(w.get("vol", 0.0))
                wallet = w.get("user", "")
                sc = score_lookup.get(wallet, {})

                to_save.append({
                    "user": wallet,
                    "userName": w.get("userName"),
                    "xUsername": w.get("xUsername"),
                    "profileImage": sc.get("profileImage") or w.get("profileImage"),
                    "pnl": pnl,
                    "all_time_pnl": sc.get("all_time_pnl") or (pnl if period == "all" else None),
                    "vol": vol,
                    "rank": w.get("rank") or (i + 1),
                    "win_rate": sc.get("win_rate"),
                    "stake_yield": (pnl / vol * 100) if vol > 0 else sc.get("stake_yield"),
                    "final_score": sc.get("final_score"),
                })

            saved = await save_winners_to_db(period, to_save, category=category)
            total_saved += saved
            print(f"    Saved {saved} rows for {period}/{category}.")

            await asyncio.sleep(0.5)

    print(f"\n  Step 3 done. Total rows saved: {total_saved}")


# ─── Step 4: Re-enrich wallets missing win_rate / final_score ─────────────────

async def step4_enrich_missing_scores(limit_per_run: int = 500):
    """
    For wallets still missing win_rate or final_score, call get_profile_stat_data
    and update the DB. Processes up to limit_per_run wallets to avoid timeouts.
    """
    from app.db.session import AsyncSessionLocal
    from app.services.dashboard_service import get_profile_stat_data
    from sqlalchemy import text

    print(f"\n[Step 4] Re-enrich wallets missing win_rate/final_score (limit={limit_per_run}) ...")

    async with AsyncSessionLocal() as session:
        result = await session.execute(text("""
            SELECT DISTINCT wallet_address
            FROM biggest_winners
            WHERE (win_rate IS NULL OR final_score IS NULL)
            LIMIT :lim
        """), {"lim": limit_per_run})
        wallets = [row[0] for row in result.fetchall()]

    print(f"  Found {len(wallets)} wallets to enrich.")

    if not wallets:
        print("  Nothing to enrich.")
        return

    BATCH = 5
    updated = 0
    failed = 0

    for i in range(0, len(wallets), BATCH):
        batch = wallets[i:i + BATCH]

        async def safe_enrich(wallet: str):
            try:
                data = await asyncio.wait_for(
                    get_profile_stat_data(wallet, force_refresh=False, skip_trades=True),
                    timeout=45.0,
                )
                metrics = data.get("scoring_metrics") or {}
                return {
                    "win_rate": metrics.get("win_rate"),
                    "final_score": metrics.get("final_score"),
                    "stake_yield": metrics.get("roi"),
                    "all_time_pnl": metrics.get("total_pnl"),
                }
            except Exception:
                return {}

        results = await asyncio.gather(*[safe_enrich(w) for w in batch], return_exceptions=True)

        async with AsyncSessionLocal() as session:
            for wallet, sc in zip(batch, results):
                if isinstance(sc, BaseException) or not sc:
                    failed += 1
                    continue
                wr = sc.get("win_rate")
                fs = sc.get("final_score")
                sy = sc.get("stake_yield")
                if wr is None and fs is None:
                    failed += 1
                    continue
                params: dict = {"w": wallet}
                parts = []
                if wr is not None:
                    parts.append("win_rate = :wr")
                    params["wr"] = wr
                if fs is not None:
                    parts.append("final_score = :fs")
                    params["fs"] = fs
                if sy is not None:
                    parts.append("stake_yield = COALESCE(stake_yield, :sy)")
                    params["sy"] = sy
                if parts:
                    await session.execute(
                        text(f"UPDATE biggest_winners SET {', '.join(parts)} WHERE wallet_address = :w"),
                        params
                    )
                    updated += 1
            await session.commit()

        done = min(i + BATCH, len(wallets))
        if done % 50 == 0 or done == len(wallets):
            print(f"  Progress: {done}/{len(wallets)} | updated={updated} failed={failed}")
        await asyncio.sleep(0.5)

    print(f"  Done. Updated {updated}, failed {failed}.")
    remaining_wallets = len(wallets) - updated - failed
    if remaining_wallets > 0:
        print(f"  Re-run to process remaining wallets.")


# ─── Main ─────────────────────────────────────────────────────────────────────

async def main(step: int | None):
    start = time.time()

    if step is None or step == 1:
        await step1_fix_stake_yield_sql()
    if step is None or step == 2:
        await step2_fix_zero_volume_stake_yield()
    if step is None or step == 3:
        await step3_populate_missing_categories()
    if step is None or step == 4:
        await step4_enrich_missing_scores()

    print(f"\n✅ Backfill complete in {time.time() - start:.0f}s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--step", type=int, choices=[1, 2, 3, 4], default=None,
                        help="Run only a specific step (1-4). Omit to run all.")
    args = parser.parse_args()
    asyncio.run(main(args.step))
