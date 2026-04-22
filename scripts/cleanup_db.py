import os
import sys
import asyncio

# Try to find 'app' directory
script_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(script_dir)
backend_dir = os.path.join(parent_dir, 'backend')

if os.path.isdir(os.path.join(parent_dir, 'app')):
    sys.path.append(parent_dir)
elif os.path.isdir(os.path.join(backend_dir, 'app')):
    sys.path.append(backend_dir)
else:
    # Fallback to parent just in case
    sys.path.append(parent_dir)

from sqlalchemy import text
from app.db.session import AsyncSessionLocal

async def cleanup_db():
    """Drops unused tables from the database."""
    tables_to_drop = [
        "markets",
        "market_sync_status"
    ]
    
    print(f"🚀 Starting database cleanup...")
    
    async with AsyncSessionLocal() as session:
        for table in tables_to_drop:
            try:
                print(f"🗑️  Dropping table: {table}...")
                await session.execute(text(f"DROP TABLE IF EXISTS {table} CASCADE;"))
                await session.commit()
                print(f"✅ Table {table} dropped successfully.")
            except Exception as e:
                await session.rollback()
                print(f"❌ Error dropping table {table}: {e}")
                
    print("✨ Database cleanup complete!")

if __name__ == "__main__":
    asyncio.run(cleanup_db())
