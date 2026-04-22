import asyncio
import sys
import os

# Ensure the backend directory is in the path
sys.path.append(os.getcwd())

from sqlalchemy import text
from app.db.session import engine

async def fix_column_lengths():
    """ Alters table columns to remove length constraints from asset/condition IDs. """
    
    # Mapping of table to columns that need fixing
    fixes = [
        ("positions", ["condition_id"]),
        ("orders", ["condition_id", "tx_hash", "order_hash"]),
        ("activities", ["condition_id", "transaction_hash"]),
        ("trades", ["condition_id", "transaction_hash"]),
        ("closed_positions", ["condition_id"]),
        ("trader_positions", ["condition_id"]),
        ("trader_activity", ["condition_id", "transaction_hash"]),
        ("trader_closed_positions", ["condition_id"]),
        ("trader_trades", ["condition_id", "transaction_hash"]),
        ("trader_position_history", ["asset", "condition_id", "transaction_hash"]),
        ("polymarket_trader_active_positions", ["condition_id"]),
        ("polymarket_trader_closed_positions", ["condition_id"]),
        ("polymarket_trader_trades", ["transaction_hash", "condition_id"]),
        ("polymarket_trader_activity", ["transaction_hash", "condition_id"]),
    ]
    
    print("🚀 Starting database migration to fix column length constraints...")
    
    is_sqlite = "sqlite" in str(engine.url)
    
    async with engine.begin() as conn:
        for table, columns in fixes:
            for column in columns:
                try:
                    print(f"🔧 Fixing {table}.{column}...")
                    
                    if is_sqlite:
                        # SQLite doesn't support ALTER COLUMN TYPE easily.
                        # However, SQLite VARCHAR/String is already dynamic length by default 
                        # so the (66) hint doesn't actually enforce a hard limit like Postgres.
                        # But we can still "refresh" if needed.
                        print(f"  (Skipping {column} fix for SQLite as it handles dynamic strings natively)")
                    else:
                        # PostgreSQL syntax
                        await conn.execute(text(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE TEXT;"))
                        print(f"  ✅ Fixed {table}.{column}")
                        
                except Exception as e:
                    print(f"  ❌ Error fixing {table}.{column}: {e}")
                    
    print("\n✨ Database migration complete!")
    print("The column constraints have been removed. You can now restart your sync.")

if __name__ == "__main__":
    try:
        asyncio.run(fix_column_lengths())
    except Exception as e:
        print(f"💥 Fatal error during migration: {e}")
        sys.exit(1)
