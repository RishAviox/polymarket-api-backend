import asyncio
import sys
import os

# Ensure the backend directory is in the path
sys.path.append(os.getcwd())

from sqlalchemy import text, inspect
from app.db.session import engine
# Import ALL models to ensure they are registered with Base.metadata
from app.db.models import (
    Base,
    PolymarketTraderList,
    PolymarketTraderActivePosition,
    PolymarketTraderClosedPosition,
    PolymarketTraderTrade,
    PolymarketTraderActivity,
    PolymarketTraderLeaderboardPosition,
    PolymarketTraderPnl,
    PolymarketTraderValue
)

async def reset_tables():
    print("🔄 Starting database schema reset for Polymarket Trader tables...")
    async with engine.begin() as conn:
        # Tables to drop (in specific order or with CASCADE)
        tables = [
            "polymarket_trader_active_positions",
            "polymarket_trader_closed_positions",
            "polymarket_trader_trades",
            "polymarket_trader_activity",
            "polymarket_trader_leaderboard_positions",
            "polymarket_trader_pnl",
            "polymarket_trader_value",
            "polymarket_traderlist"
        ]
        
        for t in tables:
            print(f"🗑️ Dropping table {t} (if exists)...")
            drop_stmt = f"DROP TABLE IF EXISTS {t}"
            if "sqlite" not in str(conn.engine.url):
                drop_stmt += " CASCADE"
            await conn.execute(text(drop_stmt))
            
        print("🏗️ Re-creating tables from models...")
        await conn.run_sync(Base.metadata.create_all)
        print("✅ Tables re-created successfully.")

    # Verification step
    print("🔍 Verifying new schema...")
    async with engine.connect() as conn:
        def check_columns(connection):
            inspector = inspect(connection)
            columns = [c['name'] for c in inspector.get_columns("polymarket_trader_active_positions")]
            return columns

        cols = await conn.run_sync(check_columns)
        print(f"📋 Columns in 'polymarket_trader_active_positions': {cols}")
        if 'size' in cols:
            print("✨ SUCCESS: 'size' column found!")
        else:
            print("❌ ERROR: 'size' column still missing!")

if __name__ == "__main__":
    try:
        asyncio.run(reset_tables())
    except Exception as e:
        print(f"💥 Fatal error during reset: {e}")
        sys.exit(1)
