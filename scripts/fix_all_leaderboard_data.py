import asyncio
import sys
import os
from sqlalchemy import select, desc

# Add current directory to path so we can import app
sys.path.append(os.getcwd())

from app.db.session import AsyncSessionLocal
from app.db.models import TraderLeaderboard
from app.services.leaderboard_storage_service import calculate_and_store_leaderboard_entries

async def main():
    """
    Focused script to create an accurate leaderboard for the top 100 traders.
    Uses "API-First" prioritization to ensure correct PnL and Volume from official API.
    """
    print("=" * 80)
    print("🚀 Starting Focused Leaderboard Data Fix (Top 100 Accuracy)...")
    print("=" * 80)
    
    try:
        async with AsyncSessionLocal() as session:
            # 1. Fetch TOP 100 wallets sorted by volume
            print("🔍 Fetching top 100 traders by volume from registry...")
            stmt = select(TraderLeaderboard.wallet_address).order_by(desc(TraderLeaderboard.volume)).limit(100)
            result = await session.execute(stmt)
            wallets = [row[0] for row in result.all()]
            
            if not wallets:
                # Fallback: Fetch any traders if volume is not yet set
                print("⚠️ No volume-ranked traders found. Fetching any 100 traders...")
                stmt = select(TraderLeaderboard.wallet_address).limit(100)
                result = await session.execute(stmt)
                wallets = [row[0] for row in result.all()]
                
            if not wallets:
                print("❌ No traders found in trader_leaderboard.")
                return

            print(f"✅ Target: {len(wallets)} traders. Starting API-First calculation...")
            
            # 2. Run the calculation for these specific traders
            # This will use calculate_trader_metrics_with_time_filter which has the API-First override
            result = await calculate_and_store_leaderboard_entries(
                session, 
                wallet_addresses=wallets,
                use_scraped_data=True
            )
            
            print("\n" + "=" * 80)
            print("✅ TOP 100 DATA FIX COMPLETE")
            print(f"Processed: {result.get('processed', 0)}")
            print(f"Created/Updated in leaderboard_entries: {result.get('updated', 0) + result.get('created', 0)}")
            print(f"Errors:    {result.get('errors', 0)}")
            print("=" * 80)
            print("\nLeaderboard entries have been updated for Top 100 traders using Polymarket Data API.")
            
    except Exception as e:
        print(f"\n❌ CRITICAL ERROR: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(main())
