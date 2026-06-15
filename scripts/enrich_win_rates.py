"""
Enrich win_rate + final_score + stake_yield for every biggest_winners row.

Uses the lightweight, resilient enrichment (app.services.winner_enrichment) which runs
the SAME scoring formula as the profile page but fetches only the 3 endpoints needed,
retries on failure, and fills stake_yield even when the leaderboard volume is 0.

Key behavior (REFRESH mode — keeps the leaderboard matching the live profile):
  * Each metric is recomputed the SAME way as the profile page and OVERWRITES the stored
    value (so the leaderboard tracks the profile instead of freezing at first write).
  * A value is overwritten ONLY when it was successfully computed — a failed/timed-out
    fetch never clobbers a good value with junk (COALESCE(:new, existing)).
  * stake_yield is always all-time ROI (matches the profile), never per-period ROI.
  * Targets rows that are NULL or stale (enriched_at older than STALE_HOURS), oldest
    first, capped per run so the continuous loop rotates through the whole active set.
  * Any cell that genuinely has no live data after all retries is set to 0 (never "—").

Usage:
    python scripts/enrich_win_rates.py          # refresh NULL + stale rows (rotation)
    python scripts/enrich_win_rates.py --all    # refresh EVERY wallet now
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
STALE_HOURS = 12    # refresh a wallet's metrics if last computed more than this long ago
REFRESH_LIMIT = 6000  # max distinct wallets per run (rotation bound; loop covers the rest)
VISIBLE_TOP = 3000  # only refresh wallets shown on the leaderboard (top N by rank per
                    # period+category). The ~40k accumulated off-screen wallets are skipped
                    # — they aren't displayed, so refreshing them every cycle is wasted work.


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
        # Scope to the VISIBLE leaderboard only (top N by rank in each period+category).
        # --all  -> every visible wallet, regardless of staleness (force a full refresh).
        # default-> visible wallets that are NULL or stale (>STALE_HOURS), oldest-first,
        #           capped so the continuous loop rotates through the rest.
        # (VISIBLE_TOP / STALE_HOURS / REFRESH_LIMIT are ints — safe to inline.)
        stale_clause = "" if force_all else (
            " AND (win_rate IS NULL OR final_score IS NULL OR stake_yield IS NULL"
            f" OR enriched_at IS NULL OR enriched_at < now() - interval '{STALE_HOURS} hours')"
        )
        limit_clause = "" if force_all else f" LIMIT {REFRESH_LIMIT}"
        async with engine.begin() as conn:
            r = await conn.execute(text(
                f"""
                WITH visible AS (
                    SELECT wallet_address, rank, win_rate, final_score, stake_yield, enriched_at,
                           ROW_NUMBER() OVER (PARTITION BY period, category ORDER BY rank ASC) AS rn
                    FROM biggest_winners
                )
                SELECT wallet_address FROM visible
                WHERE rn <= {VISIBLE_TOP}{stale_clause}
                GROUP BY wallet_address
                ORDER BY MIN(rank) ASC{limit_clause}
                """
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
        """REFRESH: overwrite each metric with the freshly-computed value, but only when
        it was actually computed — COALESCE(:new, existing) keeps the last good value if
        this fetch failed (so we never clobber with junk). enriched_at is always stamped
        so the rotation won't re-pick this wallet again for STALE_HOURS. Updates ALL of
        the wallet's period rows (win rate / stake yield / rating are all-time)."""
        await conn.execute(
            text("""
                UPDATE biggest_winners SET
                    win_rate       = COALESCE(:wr, win_rate),
                    final_score    = COALESCE(:fs, final_score),
                    stake_yield    = COALESCE(:sy, stake_yield),
                    all_time_pnl   = COALESCE(:atp, all_time_pnl),
                    total_trades   = COALESCE(:pred, total_trades),
                    score_win_rate = COALESCE(:swr, score_win_rate),
                    enriched_at    = NOW()
                WHERE wallet_address = :w
            """),
            {"wr": res.get("win_rate"), "fs": res.get("final_score"),
             "sy": res.get("stake_yield"), "atp": res.get("total_pnl"),
             "pred": res.get("predictions"), "swr": res.get("score_win_rate"), "w": wallet},
        )

    fallbacks = {}  # wallet -> latest best-effort (win_rate, final_score) from official data
    protect = set()  # active traders (volume>0) whose fetch failed — do NOT coerce to 0
                     # (a wrong 0% is worse than "—"; leave NULL so the next run retries)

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
                fallbacks[wallet] = (res.get("fallback_win_rate"), res.get("fallback_final_score"),
                                     res.get("fallback_predictions"), res.get("fallback_score_win_rate"))
                if res.get("scores_ok"):
                    protect.discard(wallet)  # succeeded — safe to keep/normal
                elif (res.get("volume") or 0) > 0:
                    protect.add(wallet)      # active trader, fetch failed → don't zero it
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
                fb_wr, fb_fs, fb_pred, fb_swr = fallbacks.get(wallet, (None, None, None, None))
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
                if fb_pred is not None:
                    await conn.execute(
                        text("UPDATE biggest_winners SET total_trades = :v "
                             "WHERE wallet_address = :w AND total_trades IS NULL"),
                        {"v": fb_pred, "w": wallet},
                    )
                if fb_swr is not None:
                    await conn.execute(
                        text("UPDATE biggest_winners SET score_win_rate = :v "
                             "WHERE wallet_address = :w AND score_win_rate IS NULL"),
                        {"v": fb_swr, "w": wallet},
                    )
                if fb_wr is not None or fb_fs is not None:
                    filled += 1
        print(f"\n{len(wallets)} wallets failed accurate compute after {MAX_PASSES} passes; "
              f"filled {filled} with official-data fallback.")

    # Step B — coerce to 0. Any cell STILL NULL means live had no data → set 0 (no "—").
    # EXCEPT active traders (volume>0) whose fetch merely failed: leave them NULL so the
    # next run retries — a wrong 0% on a real trader is worse than a brief "—".
    coerce_targets = [w for w in original_targets if w not in protect]
    if coerce_targets:
        async with engine.begin() as conn:
            res = await conn.execute(
                text("""
                    UPDATE biggest_winners SET
                        win_rate    = COALESCE(win_rate, 0),
                        stake_yield = COALESCE(stake_yield, 0),
                        final_score = COALESCE(final_score, 0),
                        enriched_at = COALESCE(enriched_at, NOW())
                    WHERE wallet_address = ANY(:wallets)
                      AND (win_rate IS NULL OR stake_yield IS NULL OR final_score IS NULL)
                """),
                {"wallets": coerce_targets},
            )
            print(f"Coerced remaining empty cells to 0 for {res.rowcount} rows. "
                  f"Protected {len(protect)} active traders from wrong-0 (left for retry).")
    print(f"\nDone! wrote {total_written} wallets in {time.time() - start:.0f}s")


if __name__ == "__main__":
    asyncio.run(main())
