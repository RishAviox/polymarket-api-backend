import asyncio
import httpx
import json
import sys
import os
import time
import argparse
import subprocess
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

sys.path.append(os.getcwd())

from app.db.session import AsyncSessionLocal
from app.db.models import (
    PolymarketTraderList,
    PolymarketTraderActivePosition,
    PolymarketTraderClosedPosition,
    PolymarketTraderTrade,
    PolymarketTraderActivity,
    PolymarketTraderLeaderboardPosition,
    PolymarketTraderPnl,
    PolymarketTraderValue
)
from app.services.leaderboard_storage_service import update_single_trader_leaderboard

API_BASE_URL = "https://data-api.polymarket.com"
PNL_API_URL = "https://user-pnl-api.polymarket.com"
SYNC_STATE_FILE = "sync_state.json"

PAGINATED_ENDPOINTS = {
    'positions',
    'closed_positions',
    'trades',
    'activity'
}

def safe_int(val):
    try: return int(val) if val is not None else None
    except: return None

def safe_float(val):
    try: return float(val) if val is not None else None
    except: return None


async def async_retry(func, *args, max_retries=5, base_delay=2, url=None, **kwargs):
    for attempt in range(max_retries):
        try:
            return await func(*args, **kwargs)
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if status == 429:
                delay = min(60, 10 * (attempt + 1))
                print(f"🛑 429 Rate Limit → sleeping {delay}s...")
            elif status >= 500:
                delay = base_delay * (2 ** attempt)
                print(f"⚠️ Server error {status} → retry in {delay}s")
            elif status in [400, 404]:
                # Many traders won't have records for every endpoint (e.g. no PnL or no politics rank)
                return None
            else:
                print(f"❌ Non-retryable error {status} for {url or 'unknown'}")
                return None
        except (httpx.RequestError, httpx.TimeoutException) as e:
            delay = base_delay * (2 ** attempt)
            print(f"⚠️ Network error {type(e).__name__} → retry in {delay}s")
        if attempt == max_retries - 1:
            print(f"❌ Max retries reached for {url or 'unknown'}")
            return None
        await asyncio.sleep(delay)
    return None


async def fetch_single(client, url):
    async def _do():
        res = await client.get(url, timeout=15.0)
        res.raise_for_status()
        return res.json()
    return await async_retry(_do, url=url)


async def fetch_all_pages(client, base_url, limit=100, wallet=None):
    offset = 0
    all_data = []
    
    # Determine label for logging
    label = "records"
    if "/trades" in base_url: label = "trades"
    elif "/activity" in base_url: label = "activities"
    elif "/positions" in base_url: label = "positions"
    elif "/closed-positions" in base_url: label = "closed positions"

    while True:
        separator = "&" if "?" in base_url else "?"
        url = f"{base_url}{separator}limit={limit}&offset={offset}"
        
        async def _do():
            res = await client.get(url, timeout=15.0)
            res.raise_for_status()
            return res.json()

        data = await async_retry(_do, url=url)
        
        if not data:
            break
            
        if isinstance(data, dict):
            if "error" in data:
                break
            data = [data]
            
        all_data.extend(data)
        
        if len(data) < limit:
            break
            
        offset += limit
        # print(f"    📡 Fetched {len(all_data)} {label} for {wallet or 'unknown'}...")
        await asyncio.sleep(0.3)
        
    if all_data:
        print(f"    📡 Fetched {len(all_data)} {label} for {wallet or 'unknown'}...")
            
    return all_data


async def save_with_conflict(db_session, model, data_list, constraint_name, batch_size=200):
    if not data_list:
        return
    
    # Process in batches to avoid driver parameter limits (65,535 max) and timeouts
    for i in range(0, len(data_list), batch_size):
        batch = data_list[i:i + batch_size]
        stmt = insert(model).values(batch)
        stmt = stmt.on_conflict_do_nothing(constraint=constraint_name)
        await db_session.execute(stmt)


async def process_trader(client, trader_id, wallet):
    await asyncio.sleep(0.2)
    
    apis = {
        'positions': f"{API_BASE_URL}/positions?user={wallet}",
        'closed_positions': f"{API_BASE_URL}/closed-positions?user={wallet}",
        'trades': f"{API_BASE_URL}/trades?user={wallet}",
        'activity': f"{API_BASE_URL}/activity?user={wallet}",
        'leaderboard_overall': f"{API_BASE_URL}/v1/leaderboard?timePeriod=all&orderBy=VOL&limit=1&offset=0&category=overall&user={wallet}",
        'pnl': f"{PNL_API_URL}/user-pnl?user_address={wallet}&interval=all&fidelity=1d",
        'value': f"{API_BASE_URL}/value?user={wallet}",
    }

    tasks = []
    keys = []
    
    for k, url in apis.items():
        if k in PAGINATED_ENDPOINTS:
            tasks.append(fetch_all_pages(client, url, wallet=wallet))
        else:
            tasks.append(fetch_single(client, url))
        keys.append(k)
        
    responses = await asyncio.gather(*tasks)
    results = dict(zip(keys, responses))
    
    async with AsyncSessionLocal() as db_session:
        # Save Active Positions
        active_pos_data = []
        for entry in (results.get('positions') or []):
            active_pos_data.append({
                "trader_id": trader_id,
                "asset": entry.get('asset'),
                "condition_id": entry.get('conditionId'),
                "size": safe_float(entry.get('size')),
                "avg_price": safe_float(entry.get('avgPrice')),
                "initial_value": safe_float(entry.get('initialValue')),
                "current_value": safe_float(entry.get('currentValue')),
                "cash_pnl": safe_float(entry.get('cashPnl')),
                "percent_pnl": safe_float(entry.get('percentPnl')),
                "total_bought": safe_float(entry.get('totalBought')),
                "realized_pnl": safe_float(entry.get('realizedPnl')),
                "cur_price": safe_float(entry.get('curPrice')),
                "raw_data": json.dumps(entry)
            })
        await save_with_conflict(db_session, PolymarketTraderActivePosition, active_pos_data, 'uq_poly_trader_active_pos')
        
        # Save Closed Positions
        closed_pos_data = []
        for entry in (results.get('closed_positions') or []):
            closed_pos_data.append({
                "trader_id": trader_id,
                "asset": entry.get('asset'),
                "condition_id": entry.get('conditionId'),
                "avg_price": safe_float(entry.get('avgPrice')),
                "total_bought": safe_float(entry.get('totalBought')),
                "realized_pnl": safe_float(entry.get('realizedPnl')),
                "cur_price": safe_float(entry.get('curPrice')),
                "timestamp": safe_int(entry.get('timestamp')),
                "raw_data": json.dumps(entry)
            })
        await save_with_conflict(db_session, PolymarketTraderClosedPosition, closed_pos_data, 'uq_poly_trader_closed_pos')

        # Save Trades
        trade_data = []
        for entry in (results.get('trades') or []):
            trade_data.append({
                "trader_id": trader_id,
                "transaction_hash": entry.get('transactionHash'),
                "side": entry.get('side'),
                "asset": entry.get('asset'),
                "condition_id": entry.get('conditionId'),
                "size": safe_float(entry.get('size')),
                "price": safe_float(entry.get('price')),
                "timestamp": safe_int(entry.get('timestamp')),
                "raw_data": json.dumps(entry)
            })
        await save_with_conflict(db_session, PolymarketTraderTrade, trade_data, 'uq_poly_trader_trade')

        # Save Activity
        activity_data = []
        for entry in (results.get('activity') or []):
            activity_data.append({
                "trader_id": trader_id,
                "transaction_hash": entry.get('transactionHash'),
                "timestamp": safe_int(entry.get('timestamp')),
                "condition_id": entry.get('conditionId'),
                "type": entry.get('type'),
                "size": safe_float(entry.get('size')),
                "usdc_size": safe_float(entry.get('usdcSize')),
                "price": safe_float(entry.get('price')),
                "asset": entry.get('asset'),
                "side": entry.get('side'),
                "raw_data": json.dumps(entry)
            })
        await save_with_conflict(db_session, PolymarketTraderActivity, activity_data, 'uq_poly_trader_activity')

        # Save Leaderboard Positions
        lb_pos_data = []
        for entry in (results.get('leaderboard_overall') or []):
            lb_pos_data.append({
                "trader_id": trader_id,
                "category": "overall",
                "raw_data": json.dumps(entry)
            })
        await save_with_conflict(db_session, PolymarketTraderLeaderboardPosition, lb_pos_data, 'uq_poly_trader_leaderboard_pos')

        # Save PNL
        pnl_data = []
        for entry in (results.get('pnl') or []):
            pnl_data.append({
                "trader_id": trader_id,
                "pnl": safe_float(entry.get('pnl')),
                "timestamp": safe_int(entry.get('timestamp')),
                "raw_data": json.dumps(entry)
            })
        await save_with_conflict(db_session, PolymarketTraderPnl, pnl_data, 'uq_poly_trader_pnl')

        # Save Value
        if results.get('value'):
            val = results['value'][0] if isinstance(results['value'], list) else results['value']
            if isinstance(val, dict):
                # Updating value per trader: simply use UPSERT or basic fetch & update to avoid duplication
                stmt = select(PolymarketTraderValue).where(PolymarketTraderValue.trader_id == trader_id)
                res = await db_session.execute(stmt)
                existing_val = res.scalar_one_or_none()
                if existing_val:
                    existing_val.value = safe_float(val.get('value'))
                    existing_val.raw_data = json.dumps(results['value'])
                else:
                    db_session.add(PolymarketTraderValue(
                        trader_id=trader_id,
                        value=safe_float(val.get('value')),
                        raw_data=json.dumps(results['value'])
                    ))

        await db_session.commit()

        try:
            await update_single_trader_leaderboard(db_session, wallet)
            # Notify API for real-time broadcast
            try:
                # We use a short timeout to not block sync
                async with httpx.AsyncClient() as notify_client:
                    await notify_client.post(
                        "http://localhost:8000/api/v1/leaderboard/update-notify",
                        json={"wallet_address": wallet},
                        timeout=1.0
                    )
            except Exception as notify_err:
                # Silent failure for notification
                pass
        except Exception as e:
            print(f"Note: Error calling leaderboard storage service for {wallet}: {e}")

def load_sync_state():
    if os.path.exists(SYNC_STATE_FILE):
        try:
            with open(SYNC_STATE_FILE, 'r') as f:
                return json.load(f)
        except: return {"offset": 0}
    return {"offset": 0}

def save_sync_state(offset):
    with open(SYNC_STATE_FILE, 'w') as f:
        json.dump({
            "offset": offset,
            "last_updated": int(time.time()),
            "readable_time": time.ctime()
        }, f)

async def main():
    parser = argparse.ArgumentParser(description="Polymarket Trader Data Fetcher")
    parser.add_argument("--wallet", help="Sync a specific wallet address")
    parser.add_argument("--file", help="Path to text file containing wallet addresses")
    parser.add_argument("--category", default="overall", choices=["overall", "pnl", "roi", "volume"], help="Leaderboard category")
    parser.add_argument("--time-period", default="all", choices=["all", "7d", "30d"], help="Leaderboard time period")
    parser.add_argument("--limit", type=int, default=100, help="Number of traders to fetch per page")
    parser.add_argument("--offset", type=int, help="Starting offset (overrides sync_state.json)")
    parser.add_argument("--clean", action="store_true", help="Delete existing trader data before fetching")
    parser.add_argument("--no-state", action="store_true", help="Do not save/load sync state")
    
    args = parser.parse_args()

    if args.clean:
        print("🧹 Cleaning existing data...")
        try:
            # We run the reset_polymarket_schema.py script using the same interpreter
            subprocess.run([sys.executable, "scripts/reset_polymarket_schema.py"], check=True)
            print("✅ Data cleaned successfully.")
        except Exception as e:
            print(f"❌ Error during cleaning: {e}")
            return

    print("🚀 Dynamic Polymarket Sync Started")
    headers = {
        'Accept': 'application/json',
        'User-Agent': 'Mozilla/5.0'
    }
    
    # Branch 1: Single Wallet
    if args.wallet:
        async with AsyncSessionLocal() as session:
            async with httpx.AsyncClient(headers=headers) as client:
                print(f"📡 Syncing single wallet: {args.wallet}")
                # UPSERT trader lookup
                stmt = select(PolymarketTraderList).where(PolymarketTraderList.wallet_address == args.wallet)
                res = await session.execute(stmt)
                trader = res.scalar_one_or_none()
                
                if not trader:
                    trader = PolymarketTraderList(wallet_address=args.wallet)
                    session.add(trader)
                    await session.commit()
                    await session.refresh(trader)
                
                await process_trader(client, trader.id, args.wallet)
                print(f"✅ Finished syncing wallet {args.wallet}")
        return

    # Branch 2: File of Wallets
    if args.file:
        if not os.path.exists(args.file):
            print(f"❌ File not found: {args.file}")
            return
            
        with open(args.file, 'r') as f:
            wallets = [line.strip() for line in f if line.strip()]
            
        print(f"📋 Found {len(wallets)} wallets in file.")
        async with AsyncSessionLocal() as session:
            async with httpx.AsyncClient(headers=headers) as client:
                for wallet in wallets:
                    print(f"📡 Syncing wallet from file: {wallet}")
                    stmt = select(PolymarketTraderList).where(PolymarketTraderList.wallet_address == wallet)
                    res = await session.execute(stmt)
                    trader = res.scalar_one_or_none()
                    
                    if not trader:
                        trader = PolymarketTraderList(wallet_address=wallet)
                        session.add(trader)
                        await session.commit()
                        await session.refresh(trader)
                    
                    await process_trader(client, trader.id, wallet)
        return

    # Branch 3: Leaderboard Sync (Default behavior)
    state = load_sync_state() if not args.no_state else {"offset": 0}
    offset = args.offset if args.offset is not None else state.get("offset", 0)
    
    category_map = {
        "overall": "overall",
        "pnl": "pnl",
        "roi": "roi",
        "volume": "volume"
    }
    api_category = category_map.get(args.category, "overall")
    
    # We will loop infinitely to fetch all the actual traders from Leaderboard APIs until exhaustion
    async with AsyncSessionLocal() as session:
        async with httpx.AsyncClient(headers=headers) as client:
            while True:
                print(f"📡 Fetching {args.category} leaderboard (period={args.time_period}) offset {offset}")
                url = f"{API_BASE_URL}/v1/leaderboard?timePeriod={args.time_period}&orderBy=VOL&limit=100&offset={offset}&category={api_category}"
                
                async def _get_lb():
                    res = await client.get(url, timeout=15.0)
                    res.raise_for_status()
                    return res.json()
                    
                results = await async_retry(_get_lb)
                
                if not results:
                    print(f"❌ Leaderboard ended or failed. Completed fetching.")
                    break
                    
                BATCH_SIZE = 3
                
                for i in range(0, len(results), BATCH_SIZE):
                    batch = results[i:i+BATCH_SIZE]
                    start_batch = time.time()
                    tasks = []
                    
                    for entry in batch:
                        wallet = entry.get('proxyWallet') or entry.get('wallet')
                        if not wallet:
                            continue
                            
                        # UPSERT trader lookup
                        stmt = select(PolymarketTraderList).where(PolymarketTraderList.wallet_address == wallet)
                        res = await session.execute(stmt)
                        trader = res.scalar_one_or_none()
                        
                        if not trader:
                            trader = PolymarketTraderList(
                                wallet_address=wallet,
                                rank=safe_int(entry.get('rank')),
                                volume=safe_float(entry.get('volume'))
                            )
                            session.add(trader)
                            await session.commit()
                            await session.refresh(trader)
                        
                        trader_id = trader.id
                        tasks.append(process_trader(client, trader_id, wallet))
                        
                    if tasks:
                        print(f"⚙️ Processing batch {i} (Syncing {len(tasks)} traders)...")
                        await asyncio.gather(*tasks)
                        elapsed = time.time() - start_batch
                        print(f"✅ Batch {i} processed in {elapsed:.1f}s.")
                        
                offset += 100
                if not args.no-state:
                    save_sync_state(offset)
                
                if len(results) < 100:
                    print("🏁 Leaderboard exhausted. Finishing.")
                    break
                
                await asyncio.sleep(1)

if __name__ == "__main__":
    asyncio.run(main())