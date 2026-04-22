"""Utility script to list unique trader wallets stored in the orders table.

Usage (from project root):
    python -m backend.extract_unique_wallets_from_orders
or:
    PYTHONPATH=. python backend/extract_unique_wallets_from_orders.py
"""

import asyncio
from typing import Set

from sqlalchemy import select

from app.db.session import AsyncSessionLocal
from app.db.models import Order


async def get_unique_wallets() -> Set[str]:
    """Return a set of unique wallet addresses appearing in orders (user or taker)."""
    async with AsyncSessionLocal() as session:
        # Distinct users
        user_result = await session.execute(select(Order.user).distinct())
        users = {addr for addr in user_result.scalars().all() if addr}

        # Distinct takers
        taker_result = await session.execute(select(Order.taker).distinct())
        takers = {addr for addr in taker_result.scalars().all() if addr}

        return users | takers


async def main() -> None:
    wallets = await get_unique_wallets()
    sorted_wallets = sorted(wallets)

    print(f"Total unique wallets in orders (user+taker): {len(sorted_wallets)}")
    for addr in sorted_wallets:
        print(addr)


if __name__ == "__main__":
    asyncio.run(main())

