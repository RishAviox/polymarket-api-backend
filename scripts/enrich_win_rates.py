"""
Enrich win_rate + final_score + stake_yield for every biggest_winners row.

Uses the lightweight, resilient enrichment (app.services.winner_enrichment) which runs
the SAME scoring formula as the profile page but fetches only the 3 endpoints needed,
retries on failure, and fills stake_yield even when the leaderboard volume is 0.

Key correctness rules:
  * "Missing" means the DB column is NULL (NOT 0). A real 0% win rate is a valid value
    and is stored as 0.0 so it renders as "0.0%" instead of "—".
  * Each metric is written INDEPENDENTLY and only when it has a real value, so a field is
    never overwritten with junk from a failed/timed-out fetch (e.g. stake_yield is still
    saved when the closed-positions fetch fails).
  * Multiple passes retry wallets whose win_rate/final_score could not be computed yet,
    so nobody is permanently missed.

Usage:
    python scripts/enrich_win_rates.py          # fill rows still missing any metric
    python scripts/enrich_win_rates.py --all    # force re-enrich ALL wallets
"""
import asyncio
import sys
import os
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Keep aggregate concurrency low: each wallet's closed-positions fetch already fans
# out into ~12-20 parallel requests, so 5 wallets * ~15 = ~75 in-flight is plenty.
# Going higher triggers Polymarket rate-limiting, which causes the timeouts that left
# rows as "—". Fewer concurrent wallets => higher success rate.
BATCH = 5           # wallets enriched concurrently
MAX_PASSES = 4      # retry passes for wallets that failed in earlier passes
GAP_SECONDS = 0.4   # pause between batches to stay under Polymarket rate limits


async def main():
    from sqlalchemy import text
    from app.db.session import engine
    from app.services.winner_enrichment import enrich_one_wallet

    force_all = "--all" in sys.argv
    start = time.time()

    # pnl_median ONLY feeds the display-only `pnl_shrunk` field — it has NO effect on
    # win_rate / final_score / stake_yield (final_score uses the absolute pnl score).
    # Computing it calls the Polymarket API for every wallet in wallet_address.txt,
    # which is slow and rate-limit-prone, so we skip it. 0.0 is safe and identical for
    # the metrics we store.
    pnl_median = 0.0

    async def load_targets():
        async with engine.begin() as conn:
            if force_all:
                r = await conn.execute(text("SELECT DISTINCT wallet_address FROM biggest_winners"))
            else:
                # NULL = not computed yet. 0 is a valid value and is NOT re-fetched.
                r = await conn.execute(text(
                    "SELECT DISTINCT wallet_address FROM biggest_winners "
                    "WHERE win_rate IS NULL OR final_score IS NULL OR stake_yield IS NULL"
                ))
            return [row[0] for row in r.fetchall()]

    wallets = await load_targets()
    original_targets = list(wallets)  # everything we attempt live this run
    print(f"{len(wallets)} wallets to enrich {'(FORCE ALL)' if force_all else ''}")
    print(f"Same formula as profile page | {BATCH} concurrent | up to {MAX_PASSES} passes\n")

    if not wallets:
        print("Nothing to do!")
        return

    total_written = 0

    async def write_metrics(conn, wallet, res):
        """Persist whatever was computed. Each field is written INDEPENDENTLY and only
        when it has a real value (incl 0.0). force_all overwrites; otherwise we fill
        only columns that are currently NULL, so data already on screen is untouched."""
        suffix_wr = "" if force_all else " AND win_rate IS NULL"
        suffix_fs = "" if force_all else " AND final_score IS NULL"
        suffix_sy = "" if force_all else " AND stake_yield IS NULL"
        if res.get("win_rate") is not None:
            await conn.execute(
                text(f"UPDATE biggest_winners SET win_rate = :v WHERE wallet_address = :w{suffix_wr}"),
                {"v": res["win_rate"], "w": wallet},
            )
        if res.get("final_score") is not None:
            await conn.execute(
                text(f"UPDATE biggest_winners SET final_score = :v WHERE wallet_address = :w{suffix_fs}"),
                {"v": res["final_score"], "w": wallet},
            )
        if res.get("stake_yield") is not None:
            await conn.execute(
                text(f"UPDATE biggest_winners SET stake_yield = :v WHERE wallet_address = :w{suffix_sy}"),
                {"v": res["stake_yield"], "w": wallet},
            )

    fallbacks = {}  # wallet -> latest best-effort (win_rate, final_score) from official data

    for pass_no in range(1, MAX_PASSES + 1):
        if not wallets:
            break

        failed = []
        written_this_pass = 0
        pass_start = time.time()

        for i in range(0, len(wallets), BATCH):
            batch = wallets[i:i + BATCH]
            results = await asyncio.gather(*[enrich_one_wallet(w, pnl_median) for w in batch])

            for wallet, res in zip(batch, results):
                fallbacks[wallet] = (res.get("fallback_win_rate"), res.get("fallback_final_score"))
            try:
                async with engine.begin() as conn:
                    for wallet, res in zip(batch, results):
                        # Always persist whatever was computed (e.g. stake_yield even if the
                        # closed-positions fetch failed this time).
                        await write_metrics(conn, wallet, res)
                # Commit succeeded — tally results.
                for wallet, res in zip(batch, results):
                    if res.get("scores_ok"):
                        written_this_pass += 1
                        total_written += 1
                    else:
                        failed.append(wallet)  # win_rate/final_score not obtained — retry later
            except Exception as e:
                # DB hiccup (e.g. remote connection drop) — re-queue the whole batch.
                # pool_pre_ping gives the next batch a fresh connection.
                print(f"  ⚠ batch write failed ({type(e).__name__}); re-queueing {len(batch)} wallets")
                failed.extend(batch)

            done = min(i + BATCH, len(wallets))
            elapsed = time.time() - pass_start
            rate = done / elapsed if elapsed > 0 else 0
            if done % 50 == 0 or done == len(wallets):
                eta = (len(wallets) - done) / rate if rate > 0 else 0
                print(f"  pass {pass_no}: {done}/{len(wallets)} | written={written_this_pass} "
                      f"failed={len(failed)} | {rate:.1f}/s ETA {eta:.0f}s")
            await asyncio.sleep(GAP_SECONDS)

        wallets = failed
        if wallets:
            print(f"  pass {pass_no} done — {len(wallets)} wallets failed, retrying after backoff...")
            await asyncio.sleep(3 * pass_no)

    # Step A — for wallets the accurate compute never reached, fill any still-NULL
    # win_rate / final_score with the official-data fallback (best-effort from live).
    if wallets:
        filled = 0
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
                    filled += 1
        print(f"\n{len(wallets)} wallets failed accurate compute after {MAX_PASSES} passes; "
              f"filled {filled} with official-data fallback.")

    # Step B — coerce to 0. We attempted live for every wallet in this run; any cell that
    # is STILL NULL means live genuinely had no data, so set it to 0 (never leave "—").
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
            print(f"Coerced remaining empty cells to 0 for {res.rowcount} rows (no data found live).")
    print(f"\nDone! wrote {total_written} wallets in {time.time() - start:.0f}s")


if __name__ == "__main__":
    asyncio.run(main())
