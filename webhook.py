import uvicorn
from fastapi import FastAPI, Request
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.exc import IntegrityError

# 1. Import your models from the models.py file you just created
# (I am using 'Order' as an example, but you can import 'Trade', 'Activity', etc.)
from models import Order, Base 

# 2. Set up the Database Connection
DATABASE_URL = "postgresql+asyncpg://digamber:user_123@localhost/polymarket"
engine = create_async_engine(DATABASE_URL, echo=False)
AsyncSessionLocal = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

app = FastAPI()

# Optional: A startup event to create tables if they don't exist yet
@app.on_event("startup")
async def startup():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    print("🗄️ Database tables verified/created.")

@app.post("/")
async def receive_goldsky_data(request: Request):
    try:
        payload = await request.json()
        records = payload.get('data', [])
        
        if not records:
             return {"status": "empty"}

        print(f"\n✅ RECEIVED {len(records)} NEW RECORDS FROM GOLDSKY!")
        
        # 3. Open a Database Session
        async with AsyncSessionLocal() as session:
            for record in records:
                
                # 4. Map the Goldsky data to your SQLAlchemy Model
                # 🔴 IMPORTANT: You must change the record.get() keys below to match 
                # exactly what prints out in your terminal from the Goldsky payload.
                try:
                    new_order = Order(
                        user=record.get('maker', 'UNKNOWN'), 
                        shares_normalized=record.get('makerAmount', 0),
                        timestamp=record.get('timestamp', 0),
                        
                        # Note: Your Order model has many nullable=False columns.
                        # You MUST provide dummy data or map them correctly from the payload
                        # otherwise the database will reject the insert.
                        token_id=record.get('token_id', 'unknown'),
                        token_label=record.get('token_label', 'Yes'),
                        side=record.get('side', 'BUY'),
                        market_slug=record.get('market_slug', 'unknown'),
                        condition_id=record.get('condition_id', 'unknown'),
                        shares=record.get('shares', 0),
                        price=record.get('price', 0),
                        tx_hash=record.get('transaction_hash', 'unknown'),
                        order_hash=record.get('id', 'unique_fallback'), 
                        taker=record.get('taker', 'unknown')
                    )
                    
                    session.add(new_order)
                    await session.commit()
                    print(f"💾 Successfully saved record for user: {new_order.user}")
                    
                except IntegrityError:
                    # This catches duplicate entries so your server doesn't crash
                    await session.rollback()
                    print("⚠️ Skipped duplicate record.")
                except Exception as db_error:
                    await session.rollback()
                    print(f"❌ Database insert error: {db_error}")
                    
        return {"status": "success"}

    except Exception as e:
        print(f"❌ Server error: {e}")
        return {"status": "error"}

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)