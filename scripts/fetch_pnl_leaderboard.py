import asyncio
import os
import sys
import argparse
from sqlalchemy import text
from datetime import datetime, timezone

# Add current directory to path
sys.path.append(os.getcwd())

from app.core.config import settings
from app.db.session import AsyncSessionLocal
from app.services.data_fetcher import fetch_traders_from_leaderboard
from app.services.trader_detail_service import fetch_and_save_trader_details

async def upsert_polymarket_trader(session, trader):
    """Upsert trader into polymarket_traders table."""
    wallet = trader["wallet_address"].lower()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    
    await session.execute(
        text("""
            INSERT INTO polymarket_traders (
                wallet_address, username, pseudonym, profile_image, verified_badge,
                all_time_rank, all_time_volume, all_time_pnl,
                first_seen_at, last_updated_at
            )
            VALUES (
                :wallet, :username, :pseudonym, :profile_image, :verified_badge,
                :rank, :volume, :pnl, :now, :now
            )
            ON CONFLICT (wallet_address)
            DO UPDATE SET
                username = EXCLUDED.username,
                pseudonym = EXCLUDED.pseudonym,
                profile_image = EXCLUDED.profile_image,
                verified_badge = EXCLUDED.verified_badge,
                all_time_rank = EXCLUDED.all_time_rank,
                all_time_volume = EXCLUDED.all_time_volume,
                all_time_pnl = EXCLUDED.all_time_pnl,
                last_updated_at = EXCLUDED.last_updated_at
        """),
        {
            "wallet": wallet,
            "username": trader.get("userName"),
            "pseudonym": trader.get("xUsername"),
            "profile_image": trader.get("profileImage"),
            "verified_badge": bool(trader.get("verifiedBadge", False)),
            "rank": trader.get("rank"),
            "volume": trader.get("vol", 0),
            "pnl": trader.get("pnl", 0),
            "now": now
        }
    )

async def upsert_trader_leaderboard(session, trader):
    """Upsert trader into trader_leaderboard table."""
    wallet = trader["wallet_address"].lower()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    
    await session.execute(
        text("""
            INSERT INTO trader_leaderboard (
                wallet_address, rank, name, pseudonym, profile_image,
                pnl, volume, roi, win_rate, trades_count, verified_badge,
                updated_at
            )
            VALUES (
                :wallet, :rank, :name, :pseudonym, :profile_image,
                :pnl, :volume, :roi, :win_rate, :trades_count, :verified_badge,
                :now
            )
            ON CONFLICT (wallet_address)
            DO UPDATE SET
                rank = EXCLUDED.rank,
                name = EXCLUDED.name,
                pseudonym = EXCLUDED.pseudonym,
                profile_image = EXCLUDED.profile_image,
                pnl = EXCLUDED.pnl,
                volume = EXCLUDED.volume,
                roi = EXCLUDED.roi,
                win_rate = EXCLUDED.win_rate,
                trades_count = EXCLUDED.trades_count,
                verified_badge = EXCLUDED.verified_badge,
                updated_at = EXCLUDED.updated_at
        """),
        {
            "wallet": wallet,
            "rank": trader.get("rank"),
            "name": trader.get("userName"),
            "pseudonym": trader.get("xUsername"),
            "profile_image": trader.get("profileImage"),
            "pnl": trader.get("pnl", 0),
            "volume": trader.get("vol", 0),
            "roi": trader.get("roi"),
            "win_rate": trader.get("winRate"),
            "trades_count": trader.get("totalTrades", 0),
            "verified_badge": bool(trader.get("verifiedBadge", False)),
            "now": now
        }
    )

async def main():
    parser = argparse.ArgumentParser(description="Fetch and sync all-time PnL leaderboard.")
    parser.add_argument("--limit", type=int, default=20, help="Number of top PnL traders to fetch.")
    parser.add_argument("--all", action="store_true", help="Sync detailed data for ALL traders in registry.")
    args = parser.parse_args()

    print("=" * 80)
    print(f"🚀 Fetching top {args.limit} traders by PnL (All-time)...")
    print("=" * 80)

    # 1. Fetch top PnL traders from API
    traders, _ = await fetch_traders_from_leaderboard(order_by="PNL", limit=args.limit)
    
    if not traders:
        print("❌ No traders found from leaderboard API.")
        return

    print(f"✅ Fetched {len(traders)} traders.")

    async with AsyncSessionLocal() as session:
        # 2. Sync these traders into both tables
        for trader in traders:
            print(f"📊 Syncing wallet {trader['wallet_address'][:10]}... (PnL: ${trader['pnl']:,.2f})")
            await upsert_polymarket_trader(session, trader)
            await upsert_trader_leaderboard(session, trader)
        
        await session.commit()
        print("✅ Registries updated.")

        # 3. Fetch detailed data for these 20 traders (and others if --all)
        wallets_to_sync = [t["wallet_address"] for t in traders]
        
        if args.all:
            print("\n🔍 Fetching all other traders from registry...")
            res = await session.execute(text("SELECT wallet_address FROM polymarket_traders"))
            all_wallets = [row[0] for row in res.fetchall()]
            # Ensure unique and maintain priority for the top 20
            wallets_to_sync = wallets_to_sync + [w for w in all_wallets if w not in wallets_to_sync]
            print(f"📊 Total traders to sync: {len(wallets_to_sync)}")

        print("\n🚀 Starting detailed data fetch (positions, trades, etc.)...")
        for i, wallet in enumerate(wallets_to_sync, 1):
            print(f"[{i}/{len(wallets_to_sync)}] Processing {wallet}...")
            try:
                # fetch_and_save_trader_details handles everything internally
                # and saves to trader_profile, trader_value, trader_positions, trader_trades, etc.
                result = await fetch_and_save_trader_details(session, wallet_address=wallet, force_refresh=True)
                print(f"   ✓ Details saved: {result.get('trades_saved', 0)} trades, {result.get('positions_saved', 0)} positions.")
            except Exception as e:
                print(f"   ❌ Error processing {wallet}: {e}")
            
            # Commit after each trader to ensure data is saved
            await session.commit()
            
            # Short sleep to avoid heavy rate limiting
            await asyncio.sleep(0.1)

    print("\n🎯 ALL-TIME PNL LEADERBOARD SYNC COMPLETE")
    print("=" * 80)

if __name__ == "__main__":
    asyncio.run(main())
