import psycopg2
import os
import sys
from dotenv import load_dotenv

# Load .env for DATABASE_URL (RDS)
load_dotenv()

POSTGRES_URL = os.getenv("DATABASE_URL")

def verify():
    # psycopg2 does not support +asyncpg scheme, so we need to clean it
    pg_url = POSTGRES_URL.replace("postgresql+asyncpg", "postgresql")
    print(f"🔗 Connecting to RDS for verification: {pg_url[:30]}...")
    
    try:
        conn = psycopg2.connect(pg_url)
        cursor = conn.cursor()
    except Exception as e:
        print(f"❌ CONNECTION ERROR: Failed to connect to RDS. Details: {e}")
        return

    # 1. Count Total Entries
    print("\n📊 Checking Database Counts:")
    cursor.execute("SELECT count(*) FROM trader_leaderboard")
    print(f" - trader_leaderboard: {cursor.fetchone()[0]} entries")
    
    cursor.execute("SELECT count(*) FROM leaderboard_entries")
    print(f" - leaderboard_entries: {cursor.fetchone()[0]} entries")


    # 2. Check Metadata
    print("\n📈 Checking Leaderboard Metadata (Latest):")
    cursor.execute("""
        SELECT pnl_median, roi_median, population_size, calculated_at 
        FROM leaderboard_metadata 
        ORDER BY calculated_at DESC LIMIT 1
    """)
    metadata = cursor.fetchone()
    if metadata:
        print(f" - PnL Median:      {metadata[0]:.2f}")
        print(f" - ROI Median:      {metadata[1]:.2f}")
        print(f" - Population Size: {metadata[2]}")
        print(f" - Timestamp:       {metadata[3]}")

    # 3. Check Top 10 Ranked Traders
    print("\n🏆 Top 10 Ranked Traders (leaderboard_entries):")
    print("-" * 100)
    print(f"{'Rank':<5} | {'Wallet Address (Partial)':<20} | {'Name':<20} | {'PnL':<15} | {'ROI %':<10} | {'Score':<10}")
    print("-" * 100)
    
    cursor.execute("""
        SELECT rank, wallet_address, name, total_pnl, roi, final_score 
        FROM leaderboard_entries 
        ORDER BY rank ASC LIMIT 10
    """)
    rows = cursor.fetchall()
    for row in rows:
        wallet_partial = f"{row[1][:10]}...{row[1][-6:]}" if row[1] else "N/A"
        print(f"{row[0]:<5} | {wallet_partial:<20} | {row[2]:<20} | ${row[3]:<14.2f} | {row[4]:<9.2f} | {row[5]:<9.2f}")
    print("-" * 100)

    conn.close()

if __name__ == "__main__":
    verify()
