"""
Sync trades and activities for all traders stored in the autocomplete trader list.

Source of wallets:
  - polymarket_traders (master registry used for autocomplete)

Destination tables:
  - trader_leaderboard (ensures FK target exists for positions)
  - trader_trades
  - trader_activity

Run:
  cd backend
  python -m scripts.sync_trades_from_traderlist --limit 100
"""

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Allow "app.*" imports when running as a script
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.core.config import settings
from app.db.models import Base
from app.db.session import AsyncSessionLocal, engine
from app.services.data_fetcher import fetch_user_trades, fetch_user_activity

BASE_DELAY_SECONDS = 0
BATCH_COMMIT_SIZE = 10
MAX_RETRIES = 3
MAX_DELAY_SECONDS = 30.0

def get_utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)

def _normalize_wallet(wallet: Optional[str]) -> Optional[str]:
    if not wallet:
        return None
    wallet = wallet.strip()
    if not wallet.startswith("0x") or len(wallet) != 42:
        return None
    return wallet.lower()

async def _ensure_tables() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        
        # We can reuse the same tracking table or create a new one for trades
        await conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS trader_sync_trades_log (
                    wallet_address VARCHAR(255) PRIMARY KEY,
                    last_synced_at TIMESTAMP NOT NULL
                )
                """
            )
        )

async def _fetch_trader_wallets_from_autocomplete(
    session: AsyncSession,
    limit: Optional[int] = None,
) -> List[Dict]:
    sql = """
        SELECT
            wallet_address,
            username,
            pseudonym,
            profile_image,
            verified_badge,
            all_time_rank
        FROM polymarket_traders
        WHERE wallet_address IS NOT NULL AND wallet_address != ''
        ORDER BY
            CASE WHEN all_time_rank IS NULL THEN 1 ELSE 0 END,
            all_time_rank ASC,
            wallet_address ASC
    """
    if limit is not None:
        sql += " LIMIT :limit"
        res = await session.execute(text(sql), {"limit": limit})
    else:
        res = await session.execute(text(sql))
    rows = res.mappings().all()
    traders: List[Dict] = []
    for r in rows:
        wallet = _normalize_wallet(r.get("wallet_address"))
        if not wallet:
            continue
        traders.append(
            {
                "wallet_address": wallet,
                "username": r.get("username"),
                "pseudonym": r.get("pseudonym"),
                "profile_image": r.get("profile_image"),
                "verified_badge": bool(r.get("verified_badge", False)),
            }
        )
    return traders

async def _get_or_create_trader_leaderboard_id(
    session: AsyncSession,
    wallet_address: str,
    *,
    username: Optional[str],
    pseudonym: Optional[str],
    profile_image: Optional[str],
    verified_badge: bool,
) -> int:
    # 1) Try existing
    res = await session.execute(
        text("SELECT id FROM trader_leaderboard WHERE wallet_address = :w"),
        {"w": wallet_address},
    )
    row = res.first()
    if row:
        return int(row[0])

    # 2) Insert minimal row
    now = get_utcnow()
    await session.execute(
        text(
            """
            INSERT INTO trader_leaderboard (
                wallet_address,
                rank,
                name,
                pseudonym,
                profile_image,
                verified_badge,
                raw_data,
                created_at,
                updated_at
            ) VALUES (
                :wallet_address,
                NULL,
                :name,
                :pseudonym,
                :profile_image,
                :verified_badge,
                :raw_data,
                :created_at,
                :updated_at
            )
            """
        ),
        {
            "wallet_address": wallet_address,
            "name": username,
            "pseudonym": pseudonym,
            "profile_image": profile_image,
            "verified_badge": verified_badge,
            "raw_data": json.dumps(
                {
                    "source": "polymarket_traders",
                    "wallet_address": wallet_address,
                    "username": username,
                    "pseudonym": pseudonym,
                    "profile_image": profile_image,
                    "verified_badge": verified_badge,
                }
            ),
            "created_at": now,
            "updated_at": now,
        },
    )

    # 3) Re-select id
    res2 = await session.execute(
        text("SELECT id FROM trader_leaderboard WHERE wallet_address = :w"),
        {"w": wallet_address},
    )
    row2 = res2.first()
    if not row2:
        raise RuntimeError(f"Failed to create trader_leaderboard row for {wallet_address}")
    return int(row2[0])

async def _save_trade(session: AsyncSession, trader_id: int, trade: Dict) -> bool:
    transaction_hash = trade.get("transactionHash") or trade.get("transaction_hash")
    timestamp = trade.get("timestamp")
    asset = trade.get("asset")

    if not transaction_hash or not timestamp or not asset:
        return False

    now = get_utcnow()
    
    try:
        await session.execute(
            text(
                """
                INSERT INTO trader_trades (
                    trader_id, side, asset, condition_id, size, price,
                    timestamp, title, slug, icon, event_slug, outcome,
                    outcome_index, name, pseudonym, bio, profile_image,
                    profile_image_optimized, transaction_hash, raw_data,
                    created_at, updated_at
                ) VALUES (
                    :trader_id, :side, :asset, :condition_id, :size, :price,
                    :timestamp, :title, :slug, :icon, :event_slug, :outcome,
                    :outcome_index, :name, :pseudonym, :bio, :profile_image,
                    :profile_image_optimized, :transaction_hash, :raw_data,
                    :created_at, :updated_at
                )
                ON CONFLICT (trader_id, transaction_hash, timestamp, asset)
                DO NOTHING
                """
            ),
            {
                "trader_id": trader_id,
                "side": trade.get("side", ""),
                "asset": asset,
                "condition_id": trade.get("conditionId") or trade.get("condition_id", ""),
                "size": trade.get("size", 0),
                "price": trade.get("price", 0),
                "timestamp": int(timestamp),
                "title": trade.get("title"),
                "slug": trade.get("slug"),
                "icon": trade.get("icon"),
                "event_slug": trade.get("eventSlug") or trade.get("event_slug"),
                "outcome": trade.get("outcome"),
                "outcome_index": trade.get("outcomeIndex") or trade.get("outcome_index"),
                "name": trade.get("name"),
                "pseudonym": trade.get("pseudonym"),
                "bio": trade.get("bio"),
                "profile_image": trade.get("profileImage") or trade.get("profile_image"),
                "profile_image_optimized": trade.get("profileImageOptimized") or trade.get("profile_image_optimized"),
                "transaction_hash": transaction_hash,
                "raw_data": json.dumps(trade),
                "created_at": now,
                "updated_at": now,
            },
        )
        return True
    except Exception as e:
        print(f"        [DEBUG] Error saving trade: {e}")
        return False

async def _save_activity(session: AsyncSession, trader_id: int, activity: Dict) -> bool:
    transaction_hash = activity.get("transactionHash") or activity.get("transaction_hash")
    timestamp = activity.get("timestamp")
    condition_id = activity.get("conditionId") or activity.get("condition_id")

    if not transaction_hash or not timestamp:
        # Some activities might lack condition_id, but need tx hash and timestamp
        return False

    now = get_utcnow()
    
    try:
        await session.execute(
            text(
                """
                INSERT INTO trader_activity (
                    trader_id, timestamp, condition_id, type, size, usdc_size,
                    transaction_hash, price, asset, side, outcome_index,
                    title, slug, icon, event_slug, outcome, name, pseudonym,
                    bio, profile_image, profile_image_optimized, raw_data,
                    created_at, updated_at
                ) VALUES (
                    :trader_id, :timestamp, :condition_id, :type, :size, :usdc_size,
                    :transaction_hash, :price, :asset, :side, :outcome_index,
                    :title, :slug, :icon, :event_slug, :outcome, :name, :pseudonym,
                    :bio, :profile_image, :profile_image_optimized, :raw_data,
                    :created_at, :updated_at
                )
                ON CONFLICT (trader_id, transaction_hash, timestamp, condition_id)
                DO NOTHING
                """
            ),
            {
                "trader_id": trader_id,
                "timestamp": int(timestamp),
                "condition_id": condition_id,
                "type": activity.get("type", "UNKNOWN"),
                "size": activity.get("size", 0),
                "usdc_size": activity.get("usdcSize") or activity.get("usdc_size", 0),
                "transaction_hash": transaction_hash,
                "price": activity.get("price", 0),
                "asset": activity.get("asset"),
                "side": activity.get("side"),
                "outcome_index": activity.get("outcomeIndex") or activity.get("outcome_index"),
                "title": activity.get("title"),
                "slug": activity.get("slug"),
                "icon": activity.get("icon"),
                "event_slug": activity.get("eventSlug") or activity.get("event_slug"),
                "outcome": activity.get("outcome"),
                "name": activity.get("name"),
                "pseudonym": activity.get("pseudonym"),
                "bio": activity.get("bio"),
                "profile_image": activity.get("profileImage") or activity.get("profile_image"),
                "profile_image_optimized": activity.get("profileImageOptimized") or activity.get("profile_image_optimized"),
                "raw_data": json.dumps(activity),
                "created_at": now,
                "updated_at": now,
            },
        )
        return True
    except Exception as e:
        print(f"        [DEBUG] Error saving activity: {e}")
        return False

async def _process_one_wallet(
    session: AsyncSession,
    *,
    wallet_address: str,
    username: Optional[str],
    pseudonym: Optional[str],
    profile_image: Optional[str],
    verified_badge: bool,
    retry: int = 0,
) -> Tuple[int, int, str]:
    try:
        # Check if we already successfully synced this wallet today
        start_of_day = get_utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        res = await session.execute(
            text("SELECT 1 FROM trader_sync_trades_log WHERE wallet_address = :w AND last_synced_at >= :start_of_day"),
            {"w": wallet_address, "start_of_day": start_of_day}
        )
        if res.first():
            return 0, 0, "skipped (already synced today)"

        trader_id = await _get_or_create_trader_leaderboard_id(
            session,
            wallet_address,
            username=username,
            pseudonym=pseudonym,
            profile_image=profile_image,
            verified_badge=verified_badge,
        )

        trades = await fetch_user_trades(wallet_address)
        activities = await fetch_user_activity(wallet_address)
        
        saved_trades = 0
        saved_activities = 0
        
        if trades:
            for trade in trades:
                if await _save_trade(session, trader_id, trade):
                    saved_trades += 1
                    
        if activities:
            for activity in activities:
                if await _save_activity(session, trader_id, activity):
                    saved_activities += 1

        # Mark the trader as synced for today
        await session.execute(
            text(
                """
                INSERT INTO trader_sync_trades_log (wallet_address, last_synced_at)
                VALUES (:w, :now)
                ON CONFLICT (wallet_address)
                DO UPDATE SET last_synced_at = EXCLUDED.last_synced_at
                """
            ),
            {"w": wallet_address, "now": get_utcnow()}
        )

        return saved_trades, saved_activities, "completed"
    except Exception as e:
        if retry < MAX_RETRIES:
            delay = min(BASE_DELAY_SECONDS * (2 ** retry), MAX_DELAY_SECONDS)
            await asyncio.sleep(delay)
            return await _process_one_wallet(
                session,
                wallet_address=wallet_address,
                username=username,
                pseudonym=pseudonym,
                profile_image=profile_image,
                verified_badge=verified_badge,
                retry=retry + 1,
            )
        return 0, 0, f"error: {e}"

async def main(limit: Optional[int], dry_run: bool) -> int:
    print("=" * 80)
    print("Sync trades and activities from traderlist (polymarket_traders → trader_trades & trader_activity)")
    print("=" * 80)
    print(f"DB: {settings.DATABASE_URL}")

    await _ensure_tables()

    async with AsyncSessionLocal() as session:
        traders = await _fetch_trader_wallets_from_autocomplete(session, limit=limit)
        print(f"\n📋 Loaded {len(traders)} traders from polymarket_traders\n")

        if dry_run:
            for t in traders[:10]:
                print(f"Would process: {t['wallet_address']} ({t.get('username') or ''})")
            return 0

        total_trades = 0
        total_activities = 0
        total_skipped = 0
        total_errors = 0
        start = time.time()

        for idx, t in enumerate(traders, 1):
            wallet = t["wallet_address"]
            short = wallet[:10]
            print(f"[{idx}/{len(traders)}] {short}… fetching trades & activities")

            t_count, a_count, status = await _process_one_wallet(
                session,
                wallet_address=wallet,
                username=t.get("username"),
                pseudonym=t.get("pseudonym"),
                profile_image=t.get("profile_image"),
                verified_badge=bool(t.get("verified_badge", False)),
            )

            total_trades += t_count
            total_activities += a_count
            
            if status.startswith("skipped"):
                total_skipped += 1
                print(f"  - {status}")
            elif status.startswith("error"):
                total_errors += 1
                print(f"  ✗ {status}")
            else:
                print(f"  ✓ saved {t_count} trades, {a_count} activities")

            if idx % BATCH_COMMIT_SIZE == 0:
                await session.commit()
                print("  💾 committed batch")

            # Removed artificial sleep to maximize processing speed

        await session.commit()

        elapsed = time.time() - start
        print("\n" + "=" * 80)
        print("DONE")
        print(f"Traders processed: {len(traders)}")
        print(f"Skipped (already synced today): {total_skipped}")
        print(f"Trades inserted:     {total_trades}")
        print(f"Activities inserted: {total_activities}")
        print(f"Errors:             {total_errors}")
        print(f"Elapsed:            {elapsed/60:.2f} min")
        print("=" * 80)

    return 0

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="Limit number of traders")
    parser.add_argument("--dry-run", action="store_true", help="Print first wallets and exit")
    args = parser.parse_args()

    raise SystemExit(asyncio.run(main(limit=args.limit, dry_run=args.dry_run)))
