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

# Phase 2 enrichment tuning. Keep aggregate concurrency low — each wallet's
# closed-positions fetch already fans out into ~12-20 parallel requests, so a high
# BATCH triggers Polymarket rate-limiting and the timeouts that left rows as "—".
BATCH = 5           # wallets enriched concurrently
MAX_PASSES = 4      # retry passes for wallets that failed earlier passes
GAP_SECONDS = 0.4   # pause between batches to stay under Polymarket rate limits


async def main():
    from sqlalchemy import text
    from app.db.session import engine
    from app.services.data_fetcher import fetch_biggest_winners_by_period
    from app.services.biggest_winners_db import save_winners_to_db
    from app.services.winner_enrichment import enrich_one_wallet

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
                        # Use the API-provided winRate when present (free, no extra
                        # call); Phase 2 fills the rest. save_winners_to_db COALESCEs,
                        # so passing None here never clobbers existing enriched data.
                        api_wr = w.get("winRate")
                        quick.append({
                            "user": w.get("user", ""),
                            "userName": w.get("userName"),
                            "xUsername": w.get("xUsername"),
                            "profileImage": w.get("profileImage"),
                            "pnl": pnl,
                            "all_time_pnl": pnl,
                            "vol": vol,
                            "rank": w.get("rank", 0),
                            "win_rate": float(api_wr) if api_wr is not None else None,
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
    print("PHASE 2: Enrich win_rate + final_score + stake_yield (robust)")
    print("=" * 60)

    # pnl_median only feeds the display-only `pnl_shrunk` field — no effect on
    # win_rate / final_score / stake_yield. Computing it hits the Polymarket API for
    # every wallet in wallet_address.txt (slow, rate-limit-prone), so we skip it.
    pnl_median = 0.0

    async def load_targets():
        async with engine.begin() as conn:
            # NULL = not computed. 0 is a valid value and is NOT re-fetched.
            r = await conn.execute(text(
                "SELECT DISTINCT wallet_address FROM biggest_winners "
                "WHERE win_rate IS NULL OR final_score IS NULL OR stake_yield IS NULL"
            ))
            return [row[0] for row in r.fetchall()]

    wallets = await load_targets()
    original_targets = list(wallets)  # everything we attempt live this run
    print(f"{len(wallets)} wallets need enrichment ({BATCH} concurrent, up to {MAX_PASSES} passes)\n")

    written = 0
    phase2_start = time.time()
    fallbacks = {}  # wallet -> latest best-effort (win_rate, final_score) from official data

    for pass_no in range(1, MAX_PASSES + 1):
        if not wallets:
            break
        failed = []

        for i in range(0, len(wallets), BATCH):
            batch = wallets[i:i + BATCH]
            results = await asyncio.gather(*[enrich_one_wallet(w, pnl_median) for w in batch])

            for wallet, res in zip(batch, results):
                fallbacks[wallet] = (res.get("fallback_win_rate"), res.get("fallback_final_score"))
            try:
                async with engine.begin() as conn:
                    for wallet, res in zip(batch, results):
                        # Fill ONLY columns currently NULL, and only with real values —
                        # never modify an existing value. Each field is independent so
                        # stake_yield is saved even if the closed-positions fetch failed.
                        if res.get("win_rate") is not None:
                            await conn.execute(
                                text("UPDATE biggest_winners SET win_rate = :v "
                                     "WHERE wallet_address = :w AND win_rate IS NULL"),
                                {"v": res["win_rate"], "w": wallet},
                            )
                        if res.get("final_score") is not None:
                            await conn.execute(
                                text("UPDATE biggest_winners SET final_score = :v "
                                     "WHERE wallet_address = :w AND final_score IS NULL"),
                                {"v": res["final_score"], "w": wallet},
                            )
                        if res.get("stake_yield") is not None:
                            await conn.execute(
                                text("UPDATE biggest_winners SET stake_yield = :v "
                                     "WHERE wallet_address = :w AND stake_yield IS NULL"),
                                {"v": res["stake_yield"], "w": wallet},
                            )
                # Commit succeeded — tally results.
                for wallet, res in zip(batch, results):
                    if res.get("scores_ok"):
                        written += 1
                    else:
                        failed.append(wallet)  # retry win_rate/final_score in a later pass
            except Exception as e:
                # DB hiccup (e.g. remote connection drop) — re-queue the whole batch.
                print(f"  ⚠ batch write failed ({type(e).__name__}); re-queueing {len(batch)} wallets")
                failed.extend(batch)

            done = min(i + BATCH, len(wallets))
            elapsed = time.time() - phase2_start
            rate = done / elapsed if elapsed > 0 else 0
            if done % 50 == 0 or done == len(wallets):
                eta = (len(wallets) - done) / rate if rate > 0 else 0
                print(f"  pass {pass_no}: {done}/{len(wallets)} | written={written} "
                      f"failed={len(failed)} | {rate:.1f}/s ETA {eta:.0f}s")
            await asyncio.sleep(GAP_SECONDS)

        wallets = failed
        if wallets:
            print(f"  pass {pass_no}: {len(wallets)} wallets failed, retrying after backoff...")
            await asyncio.sleep(3 * pass_no)

    # Step A — fill any still-NULL win_rate / final_score with the official-data
    # fallback (best-effort from live) for wallets the accurate compute couldn't reach.
    fb_filled = 0
    if wallets:
        async with engine.begin() as conn:
            for wallet in wallets:
                fb_wr, fb_fs = fallbacks.get(wallet, (None, None))
                if fb_wr is not None:
                    await conn.execute(
                        text("UPDATE biggest_winners SET win_rate = :v "
                             "WHERE wallet_address = :w AND win_rate IS NULL"),
                        {"v": fb_wr, "w": wallet},
                    )
                if fb_fs is not None:
                    await conn.execute(
                        text("UPDATE biggest_winners SET final_score = :v "
                             "WHERE wallet_address = :w AND final_score IS NULL"),
                        {"v": fb_fs, "w": wallet},
                    )
                if fb_wr is not None or fb_fs is not None:
                    fb_filled += 1

    # Step B — coerce to 0. We attempted live for every wallet this run; any cell still
    # NULL means live had no data, so set it to 0 (never leave "—").
    coerced = 0
    if original_targets:
        async with engine.begin() as conn:
            res = await conn.execute(
                text("""
                    UPDATE biggest_winners SET
                        win_rate    = COALESCE(win_rate, 0),
                        stake_yield = COALESCE(stake_yield, 0),
                        final_score = COALESCE(final_score, 0)
                    WHERE wallet_address = ANY(:wallets)
                      AND (win_rate IS NULL OR stake_yield IS NULL OR final_score IS NULL)
                """),
                {"wallets": original_targets},
            )
            coerced = res.rowcount

    total_time = time.time() - start
    print(f"\n{'=' * 60}")
    print(f"ALL DONE!")
    print(f"  Phase 1: {len(PERIODS)} periods x {len(CATEGORIES)} categories = {total_combos} combos")
    print(f"  Phase 2: wrote {written} wallets accurately"
          + (f", {fb_filled} via official-data fallback" if fb_filled else "")
          + (f", coerced {coerced} empty cells to 0" if coerced else ""))
    print(f"  Total time: {total_time:.0f}s")
    print(f"{'=' * 60}")


if __name__ == "__main__":
    asyncio.run(main())
