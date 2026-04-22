"""
Sync active positions for all traders stored in the autocomplete trader list.

Source of wallets:
  - polymarket_traders (master registry used for autocomplete)

Destination tables:
  - trader_leaderboard (ensures FK target exists for positions)
  - trader_positions (active positions)
  - trader_closed_positions (positions with current_value == 0 are treated as closed)

Run:
  cd backend
  python -m scripts.sync_active_positions_from_traderlist --limit 100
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

from app.core.config import settings  # noqa: E402
from app.db.models import Base  # noqa: E402
from app.db.session import AsyncSessionLocal, engine  # noqa: E402
from app.services.data_fetcher import fetch_positions_for_wallet  # noqa: E402


BASE_DELAY_SECONDS = 0.7
BATCH_COMMIT_SIZE = 10
MAX_RETRIES = 3
MAX_DELAY_SECONDS = 30.0


def get_utcnow() -> datetime:
    """Returns a naive datetime object representing current UTC time.
    This avoids Python 3.12 deprecation warnings while keeping asyncpg 
    happy with naive TIMESTAMP database columns."""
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
        
        # Ensure our lightweight sync tracking table exists
        await conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS trader_sync_log (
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

    # 3) Re-select id (portable across Postgres/SQLite)
    res2 = await session.execute(
        text("SELECT id FROM trader_leaderboard WHERE wallet_address = :w"),
        {"w": wallet_address},
    )
    row2 = res2.first()
    if not row2:
        raise RuntimeError(f"Failed to create trader_leaderboard row for {wallet_address}")
    return int(row2[0])

async def _save_as_active_position(session: AsyncSession, trader_id: int, pos: Dict) -> bool:
    asset = pos.get("asset")
    condition_id = pos.get("conditionId") or pos.get("condition_id")
    if not asset or not condition_id:
        return False

    # Atomic upsert ensures we never create duplicates (even under races).
    now = get_utcnow()
    await session.execute(
        text(
            """
            INSERT INTO trader_positions (
                trader_id, asset, condition_id, size, avg_price, initial_value,
                current_value, cash_pnl, percent_pnl, total_bought, realized_pnl,
                percent_realized_pnl, cur_price, redeemable, mergeable, title,
                slug, icon, event_id, event_slug, outcome, outcome_index,
                opposite_outcome, opposite_asset, end_date, negative_risk,
                raw_data, created_at, updated_at
            ) VALUES (
                :trader_id, :asset, :condition_id, :size, :avg_price, :initial_value,
                :current_value, :cash_pnl, :percent_pnl, :total_bought, :realized_pnl,
                :percent_realized_pnl, :cur_price, :redeemable, :mergeable, :title,
                :slug, :icon, :event_id, :event_slug, :outcome, :outcome_index,
                :opposite_outcome, :opposite_asset, :end_date, :negative_risk,
                :raw_data, :created_at, :updated_at
            )
            ON CONFLICT (trader_id, asset, condition_id)
            DO UPDATE SET
                size = EXCLUDED.size,
                avg_price = EXCLUDED.avg_price,
                initial_value = EXCLUDED.initial_value,
                current_value = EXCLUDED.current_value,
                cash_pnl = EXCLUDED.cash_pnl,
                percent_pnl = EXCLUDED.percent_pnl,
                total_bought = EXCLUDED.total_bought,
                realized_pnl = EXCLUDED.realized_pnl,
                percent_realized_pnl = EXCLUDED.percent_realized_pnl,
                cur_price = EXCLUDED.cur_price,
                redeemable = EXCLUDED.redeemable,
                mergeable = EXCLUDED.mergeable,
                title = EXCLUDED.title,
                slug = EXCLUDED.slug,
                icon = EXCLUDED.icon,
                event_id = EXCLUDED.event_id,
                event_slug = EXCLUDED.event_slug,
                outcome = EXCLUDED.outcome,
                outcome_index = EXCLUDED.outcome_index,
                opposite_outcome = EXCLUDED.opposite_outcome,
                opposite_asset = EXCLUDED.opposite_asset,
                end_date = EXCLUDED.end_date,
                negative_risk = EXCLUDED.negative_risk,
                raw_data = EXCLUDED.raw_data,
                updated_at = EXCLUDED.updated_at
            """
        ),
        {
            "trader_id": trader_id,
            "asset": asset,
            "condition_id": condition_id,
            "size": pos.get("size") or 0,
            "avg_price": pos.get("avgPrice") or pos.get("avg_price") or 0,
            "initial_value": pos.get("initialValue") or pos.get("initial_value") or 0,
            "current_value": pos.get("currentValue") or pos.get("current_value") or 0,
            "cash_pnl": pos.get("cashPnl") or pos.get("cash_pnl") or 0,
            "percent_pnl": pos.get("percentPnl") or pos.get("percent_pnl") or 0,
            "total_bought": pos.get("totalBought") or pos.get("total_bought") or 0,
            "realized_pnl": pos.get("realizedPnl") or pos.get("realized_pnl") or 0,
            "percent_realized_pnl": pos.get("percentRealizedPnl") or pos.get("percent_realized_pnl") or 0,
            "cur_price": pos.get("curPrice") or pos.get("cur_price") or 0,
            "redeemable": pos.get("redeemable", False),
            "mergeable": pos.get("mergeable", False),
            "title": pos.get("title"),
            "slug": pos.get("slug"),
            "icon": pos.get("icon"),
            "event_id": pos.get("eventId") or pos.get("event_id"),
            "event_slug": pos.get("eventSlug") or pos.get("event_slug"),
            "outcome": pos.get("outcome"),
            "outcome_index": pos.get("outcomeIndex") or pos.get("outcome_index"),
            "opposite_outcome": pos.get("oppositeOutcome") or pos.get("opposite_outcome"),
            "opposite_asset": pos.get("oppositeAsset") or pos.get("opposite_asset"),
            "end_date": pos.get("endDate") or pos.get("end_date"),
            "negative_risk": pos.get("negativeRisk") or pos.get("negative_risk", False),
            "raw_data": json.dumps(pos),
            "created_at": now,
            "updated_at": now,
        },
    )

    return True


async def _save_as_closed_position(session: AsyncSession, trader_id: int, pos: Dict) -> bool:
    asset = pos.get("asset")
    condition_id = pos.get("conditionId") or pos.get("condition_id")
    if not asset or not condition_id:
        return False

    res = await session.execute(
        text(
            """
            SELECT id FROM trader_closed_positions
            WHERE trader_id = :trader_id AND asset = :asset AND condition_id = :condition_id
            """
        ),
        {"trader_id": trader_id, "asset": asset, "condition_id": condition_id},
    )
    if res.first() is not None:
        return False

    now = get_utcnow()
    timestamp = int(now.replace(tzinfo=timezone.utc).timestamp())
    
    await session.execute(
        text(
            """
            INSERT INTO trader_closed_positions (
                trader_id, asset, condition_id, avg_price, total_bought,
                realized_pnl, cur_price, title, slug, icon, event_slug,
                outcome, outcome_index, opposite_outcome, opposite_asset,
                end_date, timestamp, raw_data, created_at, updated_at
            ) VALUES (
                :trader_id, :asset, :condition_id, :avg_price, :total_bought,
                :realized_pnl, :cur_price, :title, :slug, :icon, :event_slug,
                :outcome, :outcome_index, :opposite_outcome, :opposite_asset,
                :end_date, :timestamp, :raw_data, :created_at, :updated_at
            )
            """
        ),
        {
            "trader_id": trader_id,
            "asset": asset,
            "condition_id": condition_id,
            "avg_price": pos.get("avgPrice") or pos.get("avg_price") or 0,
            "total_bought": pos.get("totalBought") or pos.get("total_bought") or 0,
            "realized_pnl": pos.get("realizedPnl") or pos.get("realized_pnl") or 0,
            "cur_price": pos.get("curPrice") or pos.get("cur_price") or 0,
            "title": pos.get("title"),
            "slug": pos.get("slug"),
            "icon": pos.get("icon"),
            "event_slug": pos.get("eventSlug") or pos.get("event_slug"),
            "outcome": pos.get("outcome"),
            "outcome_index": pos.get("outcomeIndex") or pos.get("outcome_index"),
            "opposite_outcome": pos.get("oppositeOutcome") or pos.get("opposite_outcome"),
            "opposite_asset": pos.get("oppositeAsset") or pos.get("opposite_asset"),
            "end_date": pos.get("endDate") or pos.get("end_date"),
            "timestamp": timestamp,
            "raw_data": json.dumps(pos),
            "created_at": now,
            "updated_at": now,
        },
    )
    return True
    

async def _classify_and_save_positions(
    session: AsyncSession, trader_id: int, positions: Sequence[Dict]
) -> Tuple[int, int]:
    active_count = 0
    closed_count = 0
    total = len(positions)
    
    if total > 0:
        print(f"      - Found {total} positions to process...")

    for i, pos in enumerate(positions, 1):
        if i % 100 == 0:
            print(f"        processing {i}/{total}...")
            
        savepoint = await session.begin_nested()
        try:
            current_value = pos.get("currentValue") or pos.get("current_value") or 0
            try:
                current_value_f = float(current_value)
            except (TypeError, ValueError):
                current_value_f = 0.0

            if current_value_f == 0:
                inserted = await _save_as_closed_position(session, trader_id, pos)
                if inserted:
                    closed_count += 1
            else:
                inserted = await _save_as_active_position(session, trader_id, pos)
                if inserted:
                    active_count += 1

            await savepoint.commit()
        except Exception as e:
            await savepoint.rollback()
            print(f"        [DEBUG] Error saving position: {e}")
            continue

    return active_count, closed_count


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
            text("SELECT 1 FROM trader_sync_log WHERE wallet_address = :w AND last_synced_at >= :start_of_day"),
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

        positions = await fetch_positions_for_wallet(wallet_address)
        
        if positions:
            active_count, closed_count = await _classify_and_save_positions(session, trader_id, positions)
        else:
            active_count, closed_count = 0, 0

        # Mark the trader as synced for today
        await session.execute(
            text(
                """
                INSERT INTO trader_sync_log (wallet_address, last_synced_at)
                VALUES (:w, :now)
                ON CONFLICT (wallet_address)
                DO UPDATE SET last_synced_at = EXCLUDED.last_synced_at
                """
            ),
            {"w": wallet_address, "now": get_utcnow()}
        )

        return active_count, closed_count, "completed"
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
    print("Sync active positions from traderlist (polymarket_traders → trader_positions)")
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

        total_active = 0
        total_closed = 0
        total_skipped = 0
        total_errors = 0
        start = time.time()

        for idx, t in enumerate(traders, 1):
            wallet = t["wallet_address"]
            short = wallet[:10]
            print(f"[{idx}/{len(traders)}] {short}… fetching positions")

            a, c, status = await _process_one_wallet(
                session,
                wallet_address=wallet,
                username=t.get("username"),
                pseudonym=t.get("pseudonym"),
                profile_image=t.get("profile_image"),
                verified_badge=bool(t.get("verified_badge", False)),
            )

            total_active += a
            total_closed += c
            
            if status.startswith("skipped"):
                total_skipped += 1
                print(f"  - {status}")
            elif status.startswith("error"):
                total_errors += 1
                print(f"  ✗ {status}")
            else:
                print(f"  ✓ saved {a} active, {c} closed")

            if idx % BATCH_COMMIT_SIZE == 0:
                await session.commit()
                print("  💾 committed batch")

            await asyncio.sleep(BASE_DELAY_SECONDS)

        await session.commit()

        elapsed = time.time() - start
        print("\n" + "=" * 80)
        print("DONE")
        print(f"Traders processed: {len(traders)}")
        print(f"Skipped (already synced today): {total_skipped}")
        print(f"Active inserted:   {total_active}")
        print(f"Closed inserted:   {total_closed}")
        print(f"Errors:           {total_errors}")
        print(f"Elapsed:          {elapsed/60:.2f} min")
        print("=" * 80)

    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="Limit number of traders from polymarket_traders")
    parser.add_argument("--dry-run", action="store_true", help="Print first wallets and exit")
    args = parser.parse_args()

    raise SystemExit(asyncio.run(main(limit=args.limit, dry_run=args.dry_run)))