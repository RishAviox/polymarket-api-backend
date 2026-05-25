"""
Pre-populate biggest_winners DB table with scoring data.
Uses lightweight API calls (leaderboard stats only) — no heavy position fetching.

Usage:
    python scripts/populate_biggest_winners.py
"""
import asyncio
import sys
import os
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def fetch_wallet_stats(wallet: str) -> dict:
    """Lightweight: fetch win_rate + final_score from leaderboard + profile stats only."""
    from app.services.data_fetcher import async_client

    stats = {"win_rate": None, "final_score": None, "all_time_pnl": None, "profileImage": None}

    try:
        # 1. Leaderboard stats (all-time PnL)
        r = await async_client.get("https://data-api.polymarket.com/v1/leaderboard", params={
            "timePeriod": "all", "orderBy": "PNL", "limit": 1, "offset": 0,
            "category": "overall",
        }, timeout=10)
        # This doesn't filter by user — skip, use profile instead

        # 2. Profile stats (win rate, trades)
        r2 = await async_client.get(f"https://polymarket.com/api/profile/stats", params={
            "address": wallet
        }, timeout=10)
        if r2.status_code == 200:
            profile = r2.json()
            if isinstance(profile, dict):
                trades = profile.get("trades", 0) or 0
                # No win rate from this endpoint directly

        # 3. User profile (name, image)
        r3 = await async_client.get(f"https://polymarket.com/api/users/{wallet}", timeout=10)
        if r3.status_code == 200:
            user = r3.json()
            if isinstance(user, dict):
                stats["profileImage"] = user.get("profileImage")

    except Exception:
        pass

    return stats


async def enrich_and_save(period: str, category: str = "overall", limit: int = 100):
    from app.services.data_fetcher import fetch_biggest_winners_by_period, async_client
    from app.services.biggest_winners_db import save_winners_to_db

    print(f"\n{'='*60}")
    print(f"Period: {period} | Category: {category} | Limit: {limit}")
    print(f"{'='*60}")

    # 1. Fetch winners list
    t0 = time.time()
    winners = await fetch_biggest_winners_by_period(time_period=period, limit=limit, category=category)
    print(f"  Fetched {len(winners)} traders ({time.time()-t0:.1f}s)")

    if not winners:
        print("  No winners found.")
        return

    # 2. Quick enrichment: fetch leaderboard all-time stats per wallet (lightweight)
    BATCH = 20  # 20 concurrent — these are lightweight single API calls
    enriched = []

    for batch_start in range(0, len(winners), BATCH):
        batch = winners[batch_start:batch_start + BATCH]
        tasks = []
        for w in batch:
            wallet = w.get("user", "")
            tasks.append(quick_enrich(wallet, w, period, async_client))
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for r in results:
            if isinstance(r, dict):
                enriched.append(r)
            elif isinstance(r, BaseException):
                enriched.append(batch[0] if batch else {})  # fallback

        done = min(batch_start + BATCH, len(winners))
        print(f"  Enriched {done}/{len(winners)}")

    # 3. Save to DB
    saved = await save_winners_to_db(period, enriched, category=category)
    print(f"  Saved {saved} to DB")


async def quick_enrich(wallet: str, winner: dict, period: str, client) -> dict:
    """Lightweight enrichment — only leaderboard stats, no position fetching."""
    pnl = float(winner.get("pnl", 0.0))
    vol = float(winner.get("vol", 0.0))
    result = {
        "user": wallet,
        "userName": winner.get("userName"),
        "xUsername": winner.get("xUsername"),
        "profileImage": winner.get("profileImage"),
        "pnl": pnl,
        "all_time_pnl": pnl,  # Always set — for "all" period it IS all-time, for others it's the period PnL as fallback
        "vol": vol,
        "rank": winner.get("rank", 0),
        "final_score": None,
        "win_rate": None,
        "stake_yield": (pnl / vol * 100) if vol > 0 else None,
    }

    if not wallet:
        return result

    try:
        # Fetch all-time leaderboard stats for this wallet (single lightweight call)
        r = await asyncio.wait_for(
            client.get("https://data-api.polymarket.com/v1/leaderboard", params={
                "timePeriod": "all", "user": wallet,
            }),
            timeout=10.0,
        )
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, list) and data:
                entry = data[0]
                at_pnl = entry.get("pnl")
                at_vol = entry.get("vol")
                if at_pnl is not None:
                    result["all_time_pnl"] = float(at_pnl)
                if at_vol and float(at_vol) > 0:
                    result["stake_yield"] = (float(at_pnl or 0) / float(at_vol)) * 100
    except Exception:
        pass

    # Try to get profile stats (win rate) — lightweight call
    try:
        r2 = await asyncio.wait_for(
            client.get(f"https://data-api.polymarket.com/positions", params={
                "user": wallet, "status": "closed", "limit": 1,
            }),
            timeout=5.0,
        )
        # Can't get win rate from a single call — would need full position fetch
        # Skip for speed — win rate will be populated when user visits profile page
    except Exception:
        pass

    return result


async def main():
    start = time.time()

    periods = ["all", "month", "week", "day"]
    for period in periods:
        await enrich_and_save(period, "overall", 100)

    elapsed = time.time() - start
    print(f"\nDone! Total time: {elapsed:.0f}s")
    print("Win rate + final rating will populate when users visit individual profile pages.")


if __name__ == "__main__":
    asyncio.run(main())
