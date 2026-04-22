import asyncio
import sys
import os
from sqlalchemy import text

# Add current directory to path so we can import app
sys.path.append(os.getcwd())

from app.db.session import AsyncSessionLocal
from app.services.leaderboard_storage_service import calculate_and_store_leaderboard_entries

async def main():
    """
    Fast sync script that only processes the top 50 traders who already have 
    synced data in the database.
    """
    print("=" * 80)
    print("🚀 Starting Fast Leaderboard Sync (Top 50 traders with data)...")
    print("=" * 80)
    
    try:
        async with AsyncSessionLocal() as session:
            # 1. Get the 50 traders with the most trades currently in the DB
            print("🔍 Finding traders with the most synced data...")
            stmt = text("""
                SELECT wallet_address 
                FROM trader_leaderboard tl
                JOIN (
                    SELECT trader_id, count(*) as c 
                    FROM trader_trades 
                    GROUP BY trader_id 
                    ORDER BY c DESC 
                    LIMIT 50
                ) tt ON tl.id = tt.trader_id
            """)
            result = await session.execute(stmt)
            wallets = [row[0] for row in result.fetchall()]
            
            if not wallets:
                print("❌ No traders with data found in trader_trades yet.")
                print("Please wait for your main sync script to finish more traders.")
                return

            print(f"✅ Found {len(wallets)} traders with existing data. Starting calculation...")
            
            # 2. Run the calculation for just those traders
            # This will populate 'leaderboard_entries' for the "All time" view.
            result = await calculate_and_store_leaderboard_entries(
                session, 
                wallet_addresses=wallets,
                use_scraped_data=True
            )
            
            print("\n" + "=" * 80)
            print("✅ FAST CALCULATION COMPLETE")
            print(f"Processed: {result.get('processed', 0)}")
            print(f"Created:   {result.get('created', 0)}")
            print(f"Updated:   {result.get('updated', 0)}")
            print("=" * 80)
            print("\nRefresh your browser and check 'All time' to see the data!")
            
    except Exception as e:
        print(f"\n❌ ERROR: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(main())
