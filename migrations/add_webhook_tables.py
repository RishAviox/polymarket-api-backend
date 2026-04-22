#!/usr/bin/env python3
"""
Migration script to add webhook ingestion tables and update existing tables.
"""

import asyncio
import sys
import os

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker
from sqlalchemy import text
from dotenv import load_dotenv

current_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(current_dir)
sys.path.append(project_root)

load_dotenv(os.path.join(project_root, ".env"))

try:
    from app.core.config import settings
    DATABASE_URL = settings.DATABASE_URL
except ImportError:
    DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost/polymarket")

async def run_migration():
    engine = create_async_engine(DATABASE_URL, echo=True)
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    
    async with async_session() as session:
        try:
            print("="*60)
            print("Starting migration: Webhook Ingestion Schema")
            print("="*60)
            
            print("Creating webhook_events table...")
            await session.execute(text("""
                CREATE TABLE IF NOT EXISTS webhook_events (
                    id SERIAL PRIMARY KEY,
                    event_id VARCHAR(255) UNIQUE,
                    event_type VARCHAR(50) NOT NULL,
                    source VARCHAR(50) NOT NULL,
                    payload JSONB NOT NULL,
                    status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
                    error_message TEXT,
                    retry_count INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    processed_at TIMESTAMP
                );
            """))
            await session.execute(text("CREATE INDEX IF NOT EXISTS idx_webhook_events_status ON webhook_events(status);"))
            await session.execute(text("CREATE INDEX IF NOT EXISTS idx_webhook_events_event_type ON webhook_events(event_type);"))

            print("Creating trader_position_history table...")
            await session.execute(text("""
                CREATE TABLE IF NOT EXISTS trader_position_history (
                    id SERIAL PRIMARY KEY,
                    trader_id INTEGER NOT NULL REFERENCES trader_leaderboard(id),
                    asset VARCHAR(255) NOT NULL,
                    condition_id VARCHAR(66) NOT NULL,
                    timestamp INTEGER NOT NULL,
                    size NUMERIC(20, 8) NOT NULL,
                    avg_price NUMERIC(10, 6) NOT NULL,
                    realized_pnl NUMERIC(20, 8),
                    transaction_hash VARCHAR(66),
                    webhook_event_id INTEGER REFERENCES webhook_events(id),
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """))
            await session.execute(text("CREATE INDEX IF NOT EXISTS idx_tp_history_trader_asset ON trader_position_history(trader_id, asset);"))
            await session.execute(text("CREATE INDEX IF NOT EXISTS idx_tp_history_webhook_event ON trader_position_history(webhook_event_id);"))

            print("Updating existing tables...")
            await session.execute(text("ALTER TABLE trader_trades ADD COLUMN IF NOT EXISTS webhook_event_id INTEGER;"))
            await session.execute(text("ALTER TABLE trader_activity ADD COLUMN IF NOT EXISTS webhook_event_id INTEGER;"))
            await session.execute(text("ALTER TABLE trader_positions ADD COLUMN IF NOT EXISTS last_webhook_event_id INTEGER;"))
            await session.execute(text("ALTER TABLE trader_closed_positions ADD COLUMN IF NOT EXISTS webhook_event_id INTEGER;"))

            await session.execute(text("CREATE INDEX IF NOT EXISTS idx_trader_trades_webhook_event ON trader_trades(webhook_event_id);"))
            await session.execute(text("CREATE INDEX IF NOT EXISTS idx_trader_activity_webhook_event ON trader_activity(webhook_event_id);"))
            
            await session.commit()
            print("✅ Migration completed successfully!")
            
        except Exception as e:
            print(f"❌ Error during migration: {e}")
            await session.rollback()
            raise
        finally:
            await engine.dispose()

if __name__ == "__main__":
    asyncio.run(run_migration())
