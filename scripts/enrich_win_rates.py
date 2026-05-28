"""
Enrich win_rate + final_score using EXACT same formula as profile page.
Uses get_profile_stat_data() — 100% accurate values.

Usage:
    python scripts/enrich_win_rates.py          # enrich all missing
    python scripts/enrich_win_rates.py --all    # force re-enrich ALL wallets
"""
import asyncio
import sys
import os
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def main():
    from sqlalchemy import text
    from app.db.session import engine
    from app.services.dashboard_service import get_profile_stat_data

    force_all = "--all" in sys.argv
    start = time.time()

    async with engine.begin() as conn:
        if force_all:
            r = await conn.execute(text("SELECT DISTINCT wallet_address FROM biggest_winners"))
        else:
            r = await conn.execute(text(
                "SELECT DISTINCT wallet_address FROM biggest_winners "
                "WHERE win_rate IS NULL OR win_rate = 0 OR final_score IS NULL OR final_score = 0"
            ))
        wallets = [row[0] for row in r.fetchall()]

    print(f"{len(wallets)} wallets to enrich {'(FORCE ALL)' if force_all else ''}")
    print(f"Using get_profile_stat_data() — EXACT same formula as profile page")
    print(f"10 concurrent, 0.3s gap\n")

    if not wallets:
        print("Nothing to do!")
        return

    BATCH = 10
    enriched_wr = 0
    enriched_fs = 0

    async def enrich(wallet):
        try:
            data = await asyncio.wait_for(
                get_profile_stat_data(wallet, force_refresh=False, skip_trades=True),
                timeout=45.0,
            )
            metrics = data.get("scoring_metrics") or {}
            return wallet, metrics.get("win_rate"), metrics.get("final_score")
        except:
            return wallet, None, None

    for i in range(0, len(wallets), BATCH):
        batch = wallets[i:i + BATCH]
        results = await asyncio.gather(*[enrich(w) for w in batch])

        async with engine.begin() as conn:
            for wallet, wr, fs in results:
                if force_all:
                    # Force update even if existing
                    if wr is not None:
                        await conn.execute(text("UPDATE biggest_winners SET win_rate = :wr WHERE wallet_address = :w"), {"wr": wr, "w": wallet})
                        enriched_wr += 1
                    if fs is not None:
                        await conn.execute(text("UPDATE biggest_winners SET final_score = :fs WHERE wallet_address = :w"), {"fs": fs, "w": wallet})
                        enriched_fs += 1
                else:
                    if wr is not None and wr > 0:
                        await conn.execute(text("UPDATE biggest_winners SET win_rate = :wr WHERE wallet_address = :w AND (win_rate IS NULL OR win_rate = 0)"), {"wr": wr, "w": wallet})
                        enriched_wr += 1
                    if fs is not None and fs > 0:
                        await conn.execute(text("UPDATE biggest_winners SET final_score = :fs WHERE wallet_address = :w AND (final_score IS NULL OR final_score = 0)"), {"fs": fs, "w": wallet})
                        enriched_fs += 1

        done = min(i + BATCH, len(wallets))
        elapsed = time.time() - start
        rate = done / elapsed if elapsed > 0 else 0
        eta = (len(wallets) - done) / rate if rate > 0 else 0
        if done % 50 == 0 or done == len(wallets):
            print(f"  {done}/{len(wallets)}  |  wr={enriched_wr}  fs={enriched_fs}  |  {rate:.1f}/s  ETA: {eta:.0f}s")
        await asyncio.sleep(0.3)

    print(f"\nDone! win_rate={enriched_wr}, final_score={enriched_fs} in {time.time() - start:.0f}s")


if __name__ == "__main__":
    asyncio.run(main())
