"""
Sync unique traders from local orders into polymarket_traders.

Steps:
- Read unique wallet addresses from the orders table (user + taker).
- For each wallet, query Polymarket leaderboard/profile API for that user.
- If we get data AND the wallet is not already in polymarket_traders, insert it.

Usage (from project root):
    PYTHONPATH=backend python backend/sync_unique_traders_from_orders.py
"""

import asyncio
from typing import Dict, Any, Optional

from sqlalchemy import text

from app.db.session import AsyncSessionLocal
from extract_unique_wallets_from_orders import get_unique_wallets
from fetch_trader_list import API_BASE_URL, upsert_trader
from app.services.data_fetcher import async_client


async def wallet_exists(session: AsyncSessionLocal, wallet: str) -> bool:
    """Return True if wallet already exists in polymarket_traders."""
    stmt = text(
        "SELECT 1 FROM polymarket_traders WHERE wallet_address = :wallet LIMIT 1"
    )
    result = await session.execute(stmt, {"wallet": wallet.lower()})
    return result.first() is not None


async def fetch_trader_profile(wallet: str) -> Optional[Dict[str, Any]]:
    """
    Fetch single-trader leaderboard/profile data for a wallet.

    Uses Polymarket data API leaderboard endpoint with ?user=<wallet>.
    Returns the trader dict or None if not found.
    """
    params = {
        "timePeriod": "all",
        "orderBy": "VOL",
        "limit": 1,
        "offset": 0,
        "category": "overall",
        "user": wallet,
    }

    try:
        resp = await async_client.get(API_BASE_URL, params=params)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        print(f"⚠️ Error fetching leaderboard profile for {wallet[:10]}...: {e}")
        return None

    if not data:
        return None

    # Endpoint returns a list; take the first entry
    trader = data[0]

    # Basic sanity check – ensure it actually corresponds to this wallet
    api_wallet = (
        trader.get("proxyWallet")
        or trader.get("wallet")
        or trader.get("address")
        or ""
    ).lower()

    if api_wallet and api_wallet != wallet.lower():
        print(
            f"⚠️ Mismatching wallet from API for {wallet[:10]}... "
            f"(got {api_wallet[:10]}...) – skipping"
        )
        return None

    return trader


async def sync_unique_traders_from_orders() -> None:
    """Main workflow to sync unique order wallets into polymarket_traders."""
    wallets = await get_unique_wallets()
    if not wallets:
        print("No wallets found in orders table.")
        return

    print(f"Found {len(wallets)} unique wallets in orders (user + taker).")

    inserted = 0
    skipped_existing = 0
    missing_profile = 0

    async with AsyncSessionLocal() as session:
        for idx, wallet in enumerate(sorted(wallets)):
            if not wallet:
                continue

            w = wallet.lower()

            # Skip if already present in polymarket_traders
            if await wallet_exists(session, w):
                skipped_existing += 1
                continue

            # Fetch profile / leaderboard data for this wallet
            trader = await fetch_trader_profile(w)
            if not trader:
                missing_profile += 1
                continue

            # Reuse existing upsert_trader logic (period="all")
            await upsert_trader(session, trader, period="all")
            inserted += 1

            # Commit periodically to keep transactions small
            if inserted % 20 == 0:
                await session.commit()
                print(
                    f"Progress: processed {idx + 1}/{len(wallets)} wallets – "
                    f"inserted={inserted}, skipped_existing={skipped_existing}, "
                    f"missing_profile={missing_profile}"
                )

        # Final commit
        await session.commit()

    print(
        f"Done. Inserted {inserted} new traders into polymarket_traders, "
        f"skipped {skipped_existing} existing wallets, "
        f"{missing_profile} wallets had no leaderboard/profile data."
    )


async def main() -> None:
    await sync_unique_traders_from_orders()


if __name__ == "__main__":
    asyncio.run(main())

