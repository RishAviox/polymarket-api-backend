"""
Fetch 30,000 traders from Polymarket Leaderboard API and save to CSV.

Usage:
    python scripts/fetch_30k_traders.py

Output:
    data/traders_3k.csv
"""
import asyncio
import csv
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.data_fetcher import async_client

API_URL = "https://data-api.polymarket.com/v1/leaderboard"
PAGE_SIZE = 50  # Polymarket API caps at 50 per page
TARGET = 3000
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
OUTPUT_FILE = os.path.join(OUTPUT_DIR, "traders_3k.csv")

CSV_HEADERS = [
    "rank",
    "wallet_address",
    "name",
    "pseudonym",
    "pnl",
    "volume",
    "profile_image",
]


async def fetch_page(offset: int) -> list:
    """Fetch one page of leaderboard data."""
    try:
        response = await async_client.get(API_URL, params={
            "timePeriod": "all",
            "orderBy": "VOL",
            "limit": PAGE_SIZE,
            "offset": offset,
            "category": "overall",
        })
        if response.status_code >= 400:
            return []
        data = response.json()
        return data if isinstance(data, list) else []
    except Exception as e:
        print(f"  Error at offset={offset}: {e}")
        return []


async def fetch_batch(offsets: list) -> list:
    """Fetch multiple pages concurrently."""
    tasks = [fetch_page(offset) for offset in offsets]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    all_traders = []
    for r in results:
        if isinstance(r, list):
            all_traders.extend(r)
    return all_traders


async def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    print(f"Fetching {TARGET:,} traders from Polymarket Leaderboard API...")
    print(f"Page size: {PAGE_SIZE}, Concurrent batches: 10")
    print()

    seen_wallets = set()
    unique_traders = []
    offset = 0
    batch_size = 20  # 20 concurrent requests at a time (1000 per batch)
    start_time = time.time()

    while len(unique_traders) < TARGET:
        # Build batch of offsets
        offsets = [offset + (i * PAGE_SIZE) for i in range(batch_size)]
        batch = await fetch_batch(offsets)

        if not batch:
            print(f"  No more data after offset={offset}. Stopping.")
            break

        # Deduplicate on the fly
        new_count = 0
        for t in batch:
            wallet = t.get("proxyWallet", "")
            if wallet and wallet not in seen_wallets:
                seen_wallets.add(wallet)
                unique_traders.append(t)
                new_count += 1

        offset += batch_size * PAGE_SIZE

        elapsed = time.time() - start_time
        rate = len(unique_traders) / elapsed if elapsed > 0 else 0
        eta = (TARGET - len(unique_traders)) / rate if rate > 0 else 0
        print(f"  Unique: {len(unique_traders):>6,}  |  offset={offset:>7,}  |  +{new_count} new  |  {rate:.0f}/s  |  ETA: {eta:.0f}s")

        # Brief pause to avoid rate limiting
        await asyncio.sleep(0.2)

    elapsed = time.time() - start_time
    print()
    print(f"Total unique: {len(unique_traders):,} traders in {elapsed:.1f}s")

    # Write CSV
    with open(OUTPUT_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_HEADERS)
        writer.writeheader()
        for i, t in enumerate(unique_traders):
            writer.writerow({
                "rank": t.get("rank", i + 1),
                "wallet_address": t.get("proxyWallet", ""),
                "name": t.get("userName", ""),
                "pseudonym": t.get("xUsername", ""),
                "pnl": t.get("pnl", 0),
                "volume": t.get("vol", 0),
                "profile_image": t.get("profileImage", ""),
            })

    file_size = os.path.getsize(OUTPUT_FILE)
    print(f"Saved CSV to: {OUTPUT_FILE}")
    print(f"File size: {file_size / 1024:.1f} KB")

    # Also save to DB (biggest_winners table, period=all, category=overall)
    print(f"\nSaving {len(unique_traders):,} traders to DB...")
    from app.services.biggest_winners_db import save_winners_to_db

    db_data = []
    for i, t in enumerate(unique_traders):
        pnl = float(t.get("pnl", 0))
        vol = float(t.get("vol", 0))
        db_data.append({
            "user": t.get("proxyWallet", ""),
            "userName": t.get("userName", ""),
            "xUsername": t.get("xUsername", ""),
            "profileImage": t.get("profileImage", ""),
            "pnl": pnl,
            "all_time_pnl": pnl,
            "vol": vol,
            "rank": t.get("rank", i + 1),
            "win_rate": None,
            "stake_yield": (pnl / vol * 100) if vol > 0 else None,
            "final_score": None,
        })

    saved = await save_winners_to_db("all", db_data, category="overall")
    print(f"Saved {saved} traders to DB (period=all, category=overall)")


if __name__ == "__main__":
    asyncio.run(main())
