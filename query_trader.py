import asyncio
from app.db.session import AsyncSessionLocal
from sqlalchemy import text

async def main():
    async with AsyncSessionLocal() as session:
        res = await session.execute(text("SELECT wallet_address FROM polymarket_traders WHERE wallet_address LIKE '0x63d43bbb%'"))
        print(res.scalars().all())

asyncio.run(main())
