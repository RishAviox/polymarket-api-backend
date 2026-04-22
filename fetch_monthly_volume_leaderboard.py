"""
Script to fetch monthly volume leaderboard data by syncing all unique traders 
robustly (preventing duplication) and calculating 30-day metrics directly from the local Database.
Features highly parallel processing for max speed.
"""

import asyncio
import json
import os
import sys
from typing import Dict, List, Optional
from datetime import datetime
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db.models import MonthlyVolumeLeaderboard, Base
from app.services.leaderboard_service import (
    calculate_trader_metrics_with_time_filter,
    calculate_scores_and_rank
)

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

# Import robust deduplicated tracking scripts
from scripts.sync_trades_from_traderlist import (
    _ensure_tables as ensure_trades_tables,
    _fetch_trader_wallets_from_autocomplete,
    _process_one_wallet as sync_trades_one_wallet
)
from scripts.sync_active_positions_from_traderlist import (
    _ensure_tables as ensure_positions_tables,
    _process_one_wallet as sync_positions_one_wallet
)

# Concurrency limits for parallel processing
# SYNC_CONCURRENCY must respect Polymarket/Cloudflare API rate limits (e.g. 5-10/sec)
SYNC_CONCURRENCY = 10
# METRIC_CONCURRENCY is purely local database reads/computations so it can be much higher
METRIC_CONCURRENCY = 20

async def check_table_exists(engine) -> bool:
    """Check if monthly_volume_leaderboard table exists."""
    async with engine.begin() as conn:
        result = await conn.execute(
            text("""
                SELECT EXISTS (
                    SELECT FROM information_schema.tables 
                    WHERE table_name = 'monthly_volume_leaderboard'
                )
            """)
        )
        return result.scalar()


async def create_table(engine):
    """Create monthly_volume_leaderboard table if it doesn't exist."""
    table_exists = await check_table_exists(engine)
    if not table_exists:
        print("Creating monthly_volume_leaderboard table...")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[MonthlyVolumeLeaderboard.__table__])
        print("✅ Table created successfully!")
    else:
        print("✅ Table monthly_volume_leaderboard already exists")


async def clear_table(session: AsyncSession):
    """Clear all records from monthly_volume_leaderboard table."""
    print("🧹 Clearing existing data from monthly_volume_leaderboard...")
    await session.execute(text("TRUNCATE TABLE monthly_volume_leaderboard"))
    await session.commit()
    print("✅ Table cleared")


async def sync_all_trader_data(AsyncSessionLocal, traders: List[Dict]):
    """Sync trades, activities, and positions for all traders in PARALLEL."""
    print(f"\n🚀 Parallel Syncing data for {len(traders)} unique traders...")
    state = {
        "total_trades": 0,
        "total_activities": 0,
        "total_active_pos": 0,
        "total_closed_pos": 0,
        "completed": 0
    }
    
    semaphore = asyncio.Semaphore(SYNC_CONCURRENCY)
    
    async def process_trader(t: Dict):
        wallet = t["wallet_address"]
        async with semaphore:
            # Create a dedicated DB session per concurrent task to avoid race conditions
            async with AsyncSessionLocal() as session:
                try:
                    # 1. Sync Trades & Activities robustly (skips if already synced today)
                    t_count, a_count, _ = await sync_trades_one_wallet(
                        session,
                        wallet_address=wallet,
                        username=t.get("username"),
                        pseudonym=t.get("pseudonym"),
                        profile_image=t.get("profile_image"),
                        verified_badge=bool(t.get("verified_badge", False))
                    )
                    
                    # 2. Sync Positions (Active and Closed) robustly
                    p_act_count, p_cls_count, _ = await sync_positions_one_wallet(
                        session,
                        wallet_address=wallet,
                        username=t.get("username"),
                        pseudonym=t.get("pseudonym"),
                        profile_image=t.get("profile_image"),
                        verified_badge=bool(t.get("verified_badge", False))
                    )
                    
                    await session.commit()
                    
                    state["total_trades"] += t_count
                    state["total_activities"] += a_count
                    state["total_active_pos"] += p_act_count
                    state["total_closed_pos"] += p_cls_count
                    
                    # Pace requests to prevent Cloudflare/429 blocks
                    await asyncio.sleep(0.5)
                except Exception as e:
                    print(f"\n⚠️ Error syncing {wallet}: {e}")
                finally:
                    state["completed"] += 1
                    sys.stdout.write(f"\r[{state['completed']}/{len(traders)}] {wallet[:10]}… syncing tracking data")
                    sys.stdout.flush()

    # Launch all concurrently with semaphore throttle
    tasks = [process_trader(t) for t in traders]
    await asyncio.gather(*tasks) # type: ignore
    
    sys.stdout.write("\n")
    print(f"✅ Parallel Sync complete! Inserted {state['total_trades']} trades, {state['total_activities']} activities, {state['total_active_pos']} active pos, {state['total_closed_pos']} closed pos.")


async def calculate_and_store_leaderboard(AsyncSessionLocal, traders: List[Dict]):
    """Calculate 30-day metrics natively from DB concurrently and store to leaderboard table."""
    print(f"\n🏆 Calculating 30-day metrics for all traders concurrently...")
    
    semaphore = asyncio.Semaphore(METRIC_CONCURRENCY)
    state = {"completed": 0}
    
    async def fetch_trader_metrics(wallet: str):
        async with semaphore:
            async with AsyncSessionLocal() as session:
                try:
                    # Calculate metrics directly from DB tables strictly over '30d' window
                    metrics = await calculate_trader_metrics_with_time_filter(
                        session, wallet, period='30d', use_scraped_data=True
                    )
                    return metrics
                except Exception as e:
                    print(f"\n⚠️ Error fetching derived metrics for {wallet}: {e}")
                    return None
                finally:
                    state["completed"] += 1
                    sys.stdout.write(f"\r[{state['completed']}/{len(traders)}] Computing local DB metrics...")
                    sys.stdout.flush()
                
    tasks = [fetch_trader_metrics(t["wallet_address"]) for t in traders]
    results = await asyncio.gather(*tasks) # type: ignore
    sys.stdout.write("\n")
    
    valid_metrics = [r for r in results if r is not None and r.get('total_trades', 0) > 0]
    
    print(f"Found {len(valid_metrics)} traders with active metrics in the last 30 days.")
    
    if not valid_metrics:
        print("No metrics to store. Exiting.")
        return
        
    # Apply the existing win rate/ROI calculation and score/percentile logics!
    ranked_metrics = calculate_scores_and_rank(valid_metrics)
    
    # Calculate global volume (Buy + Sell from Activities) to use for Volume Leaderboard
    for t in ranked_metrics:
        # Generate the total 'volume' metric matching the original API spec
        t["volume"] = t.get("buy_volume", 0.0) + t.get("sell_volume", 0.0)
    
    # Sort strictly by Volume descending to assign Rank
    ranked_metrics.sort(key=lambda x: x["volume"], reverse=True)
    
    fetched_at = datetime.utcnow()
    
    print(f"💾 Updating Monthly Volume Leaderboard table with {len(ranked_metrics)} ranked traders...")
    
    # Insert results (this is fast enough linearly)
    async with AsyncSessionLocal() as session:
        for idx, trader in enumerate(ranked_metrics, 1):
            wallet = trader["wallet_address"]
            raw_data = json.dumps(trader)
            
            data = {
                "wallet": wallet,
                "rank": idx,
                "name": trader.get("name"),
                "pseudonym": trader.get("pseudonym"),
                "profile_image": trader.get("profile_image"),
                "pnl": float(trader.get("total_pnl", 0.0)),
                "volume": float(trader["volume"]),
                "roi": float(trader.get("roi", 0.0)),
                "win_rate": float(trader.get("win_rate", 0.0)),
                "total_trades": trader.get("total_trades", 0),
                "total_trades_with_pnl": trader.get("total_trades_with_pnl", 0),
                "winning_trades": trader.get("winning_trades", 0), # Maps from winning_trades_count to winning_trades db col
                "total_stakes": float(trader.get("total_stakes", 0.0)),
                "score_win_rate": float(trader.get("score_win_rate", 0.0)),
                "score_roi": float(trader.get("score_roi", 0.0)),
                "score_pnl": float(trader.get("score_pnl", 0.0)),
                "score_risk": float(trader.get("score_risk", 0.0)),
                "final_score": float(trader.get("final_score", 0.0)),
                "w_shrunk": float(trader.get("W_shrunk", 0.0)),
                "roi_shrunk": float(trader.get("roi_shrunk", 0.0)),
                "pnl_shrunk": float(trader.get("pnl_shrunk", 0.0)),
                "verified_badge": False,
                "raw_data": raw_data,
                "fetched_at": fetched_at,
                "updated_at": datetime.utcnow(),
                "created_at": datetime.utcnow()
            }
            
            await session.execute(
                text("""
                    INSERT INTO monthly_volume_leaderboard 
                    (wallet_address, rank, name, pseudonym, profile_image, pnl, volume, 
                     roi, win_rate, total_trades, total_trades_with_pnl, winning_trades, total_stakes,
                     score_win_rate, score_roi, score_pnl, score_risk, final_score,
                     w_shrunk, roi_shrunk, pnl_shrunk,
                     verified_badge, raw_data, fetched_at, created_at, updated_at)
                    VALUES 
                    (:wallet, :rank, :name, :pseudonym, :profile_image, :pnl, :volume,
                     :roi, :win_rate, :total_trades, :total_trades_with_pnl, :winning_trades, :total_stakes,
                     :score_win_rate, :score_roi, :score_pnl, :score_risk, :final_score,
                     :w_shrunk, :roi_shrunk, :pnl_shrunk,
                     :verified_badge, :raw_data, :fetched_at, :created_at, :updated_at)
                """),
                data
            )
            
        await session.commit()
    print("✅ Monthly Volume Leaderboard updated successfully!")


async def main(limit: Optional[int] = None, dry_run: bool = False):
    engine = create_async_engine(settings.DATABASE_URL)
    try:
        # Pre-flight initialization of Tables and Tracker Tables
        await create_table(engine)
        await ensure_trades_tables()
        await ensure_positions_tables()
        
        AsyncSessionLocal = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
        
        # STEP 1: Fetch all unique wallets from system (autocomplete registry)
        async with AsyncSessionLocal() as session:
            traders = await _fetch_trader_wallets_from_autocomplete(session, limit=limit)
        
        if not traders:
            print("No traders found in polymarket_traders.")
            return
        
        if dry_run:
            print(f"Would process {len(traders)} traders. Exiting.")
            return

        # STEP 2: Use existing scripts to fetch trades, positions concurrently
        await sync_all_trader_data(AsyncSessionLocal, traders)
        
        # STEP 3: Clear existing monthly leaderboard before calculating fresh metrics
        async with AsyncSessionLocal() as session:
            await clear_table(session)
        
        # STEP 4: Calculate metrics explicitly using '30d' window from DB concurrently
        await calculate_and_store_leaderboard(AsyncSessionLocal, traders)
            
    finally:
        await engine.dispose()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    # The limit is kept as a CLI argument ONLY for testing purposes if you ever want to limit it!
    # By default (limit=None), it will fetch absolutely everything in parallel.
    parser.add_argument("--limit", type=int, default=None, help="Limit number of traders for testing only")
    parser.add_argument("--dry-run", action="store_true", help="Print first wallets and exit")
    args = parser.parse_args()

    asyncio.run(main(limit=args.limit, dry_run=args.dry_run))
