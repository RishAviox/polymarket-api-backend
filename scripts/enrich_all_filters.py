"""
Enrich ALL filters — every period x every category.
Phase 1: Fetch traders from Polymarket API for each period+category combo
Phase 2: Enrich win_rate + final_score using profile-stat pipeline

Usage:
    python scripts/enrich_all_filters.py
"""
import asyncio
import sys
import os
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PERIODS = ["all", "month", "week", "day"]
CATEGORIES = [
    "overall", "politics", "sports", "crypto", "finance",
    "pop-culture", "tech", "economy", "weather", "geopolitics", "elections"
]


async def main():
    from sqlalchemy import text
    from app.db.session import engine
    from app.services.data_fetcher import fetch_biggest_winners_by_period
    from app.services.biggest_winners_db import save_winners_to_db
    from app.services.dashboard_service import get_profile_stat_data

    start = time.time()

    # ==========================================
    # Phase 1: Fetch + save for ALL period x category combos
    # ==========================================
    print("=" * 60)
    print("PHASE 1: Fetch traders for all filters (fast)")
    print("=" * 60)

    total_combos = len(PERIODS) * len(CATEGORIES)
    done_combos = 0

    for period in PERIODS:
        for category in CATEGORIES:
            try:
                winners = await fetch_biggest_winners_by_period(
                    time_period=period, limit=3000 if category == "overall" else 100, category=category
                )
                if winners:
                    quick = []
                    for w in winners:
                        pnl = float(w.get("pnl", 0.0))
                        vol = float(w.get("vol", 0.0))
                        quick.append({
                            "user": w.get("user", ""),
                            "userName": w.get("userName"),
                            "xUsername": w.get("xUsername"),
                            "profileImage": w.get("profileImage"),
                            "pnl": pnl,
                            "all_time_pnl": pnl,
                            "vol": vol,
                            "rank": w.get("rank", 0),
                            "win_rate": None,
                            "stake_yield": (pnl / vol * 100) if vol > 0 else None,
                            "final_score": None,
                        })
                    saved = await save_winners_to_db(period, quick, category=category)
                    done_combos += 1
                    print(f"  [{done_combos}/{total_combos}] {period:6} x {category:12} = {saved} traders")
                else:
                    done_combos += 1
                    print(f"  [{done_combos}/{total_combos}] {period:6} x {category:12} = 0 traders")
            except Exception as e:
                done_combos += 1
                print(f"  [{done_combos}/{total_combos}] {period:6} x {category:12} FAILED: {e}")

    phase1_time = time.time() - start
    print(f"\nPhase 1 done in {phase1_time:.0f}s\n")

    # ==========================================
    # Phase 2: Enrich win_rate + final_score for ALL unique wallets
    # ==========================================
    print("=" * 60)
    print("PHASE 2: Enrich win_rate + final_score (profile-stat pipeline)")
    print("=" * 60)

    async with engine.begin() as conn:
        r = await conn.execute(text(
            "SELECT DISTINCT wallet_address FROM biggest_winners "
            "WHERE win_rate IS NULL OR win_rate = 0 OR final_score IS NULL OR final_score = 0"
        ))
        wallets = [row[0] for row in r.fetchall()]

    print(f"{len(wallets)} wallets need enrichment (10 concurrent)\n")

    BATCH = 10
    enriched_wr = 0
    enriched_fs = 0
    phase2_start = time.time()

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
                if wr is not None and wr > 0:
                    await conn.execute(
                        text("UPDATE biggest_winners SET win_rate = :wr WHERE wallet_address = :w AND (win_rate IS NULL OR win_rate = 0)"),
                        {"wr": wr, "w": wallet}
                    )
                    enriched_wr += 1
                if fs is not None and fs > 0:
                    await conn.execute(
                        text("UPDATE biggest_winners SET final_score = :fs WHERE wallet_address = :w AND (final_score IS NULL OR final_score = 0)"),
                        {"fs": fs, "w": wallet}
                    )
                    enriched_fs += 1

        done = min(i + BATCH, len(wallets))
        elapsed = time.time() - phase2_start
        rate = done / elapsed if elapsed > 0 else 0
        eta = (len(wallets) - done) / rate if rate > 0 else 0
        if done % 50 == 0 or done == len(wallets):
            print(f"  {done}/{len(wallets)}  |  wr={enriched_wr}  fs={enriched_fs}  |  {rate:.1f}/s  ETA: {eta:.0f}s")
        await asyncio.sleep(0.3)

    total_time = time.time() - start
    print(f"\n{'=' * 60}")
    print(f"ALL DONE!")
    print(f"  Phase 1: {len(PERIODS)} periods x {len(CATEGORIES)} categories = {total_combos} combos")
    print(f"  Phase 2: win_rate={enriched_wr}, final_score={enriched_fs}")
    print(f"  Total time: {total_time:.0f}s")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    asyncio.run(main())
