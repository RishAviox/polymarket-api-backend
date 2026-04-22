import asyncio
import sys
import os

# Add current directory to path so we can import app
sys.path.append(os.getcwd())

from app.db.session import AsyncSessionLocal
from app.services.leaderboard_storage_service import calculate_and_store_leaderboard_entries

async def main():
    """
    Triggers the calculation and storage of all-time leaderboard entries.
    This reads from trader_trades, trader_activity, etc., and populates leaderboard_entries.
    """
    print("=" * 80)
    print("🚀 Starting All-time Leaderboard calculation...")
    print("=" * 80)
    
    try:
        async with AsyncSessionLocal() as session:
            # This service function handles the heavy lifting:
            # 1. Fetching all unique wallets from the DB
            # 2. Calculating advanced metrics (PnL, ROI, Win Rate, etc.)
            # 3. Computing the multi-factor Score
            # 4. Updating the leaderboard_entries table
            result = await calculate_and_store_leaderboard_entries(session, use_scraped_data=True)
            
            print("\n" + "=" * 80)
            print("✅ CALCULATION COMPLETE")
            print(f"Processed: {result.get('processed', 0)}")
            print(f"Created:   {result.get('created', 0)}")
            print(f"Updated:   {result.get('updated', 0)}")
            print(f"Errors:    {result.get('errors', 0)}")
            print("=" * 80)
            
    except Exception as e:
        print(f"\n❌ CRITICAL ERROR: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(main())
