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

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost/polymarket")

async def verify():
    engine = create_async_engine(DATABASE_URL, echo=False)
    async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    
    async with async_session() as session:
        try:
            print("\n--- Verifying Tables ---")
            for table in ['webhook_events', 'trader_position_history']:
                result = await session.execute(text(f"""
                    SELECT EXISTS (
                        SELECT FROM information_schema.tables 
                        WHERE table_name = '{table}'
                    );
                """))
                exists = result.scalar()
                print(f"Table '{table}' exists: {exists}")
                
            print("\n--- Verifying Columns ---")
            checks = [
                ('trader_trades', 'webhook_event_id'),
                ('trader_activity', 'webhook_event_id'),
                ('trader_positions', 'last_webhook_event_id'),
                ('trader_closed_positions', 'webhook_event_id')
            ]
            
            for table, col in checks:
                result = await session.execute(text(f"""
                    SELECT EXISTS (
                        SELECT FROM information_schema.columns 
                        WHERE table_name = '{table}' AND column_name = '{col}'
                    );
                """))
                exists = result.scalar()
                print(f"Column '{col}' exists in '{table}': {exists}")
                
        finally:
            await engine.dispose()

if __name__ == "__main__":
    asyncio.run(verify())
