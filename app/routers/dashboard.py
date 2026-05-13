from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Dict, Any, List

from app.db.session import get_db
from app.services.dashboard_service import get_db_dashboard_data, get_profile_stat_data, search_user_by_name, get_market_distribution_api, autocomplete_traders
from app.services.dashboard_service_trades import get_filtered_trades, get_activities_only, get_recent_trades
from app.services.sync_service import sync_trader_full_data

router = APIRouter(
    prefix="/dashboard",
    tags=["Dashboard"]
)


@router.get("/stats", response_model=Dict[str, Any])
async def get_dashboard_stats(
    session: AsyncSession = Depends(get_db),
    period: str = "all",
):
    """
    Get global dashboard statistics, optionally filtered by time period.
    period: "24h" | "7d" | "30d" | "all" — all metrics (volume, traders, trades) use this window where supported.
    """
    try:
        from app.services.dashboard_service import get_global_dashboard_stats
        return await get_global_dashboard_stats(session, period=period)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching dashboard stats: {str(e)}")

@router.post("/sync/{wallet_address}", response_model=Dict[str, Any])
async def sync_dashboard_data(
    wallet_address: str,
    background_tasks: BackgroundTasks,
    background: bool = True
):
    """
    Fetch everything from Polymarket for a specific wallet and store it in the DB.
    """
    if not wallet_address.startswith("0x") or len(wallet_address) != 42:
        raise HTTPException(status_code=400, detail="Invalid wallet address")
        
    if background:
        # Trigger sync in background
        background_tasks.add_task(sync_trader_full_data, wallet_address)
        return {"message": "Sync initiated in background", "wallet_address": wallet_address}
    else:
        # Run synchronously and return stats
        try:
            stats = await sync_trader_full_data(wallet_address)
            return {"message": "Sync completed", "wallet_address": wallet_address, "stats": stats}
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Sync failed: {str(e)}")

@router.get("/db/{wallet_address}", response_model=Dict[str, Any])
async def get_dashboard_db(
    wallet_address: str,
    session: AsyncSession = Depends(get_db)
):
    """
    Get comprehensive dashboard data for a wallet directly from the local database.
    Does NOT call external APIs (Poly/Gamma).
    """
    if not wallet_address.startswith("0x") or len(wallet_address) != 42:
        raise HTTPException(status_code=400, detail="Invalid wallet address")
        
    try:
        data = await get_db_dashboard_data(session, wallet_address)
        return data
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/profile-stat/{wallet_address}", response_model=Dict[str, Any])
async def get_profile_stat(
    wallet_address: str,
    skip_trades: bool = False
):
    """
    Get comprehensive profile statistics for a wallet by fetching directly from Polymarket APIs.
    Bypasses the local database.
    
    Args:
        wallet_address: Wallet address
        skip_trades: Skip fetching trade history for faster initial load
    """
    if not wallet_address.startswith("0x") or len(wallet_address) != 42:
        raise HTTPException(status_code=400, detail="Invalid wallet address")
        
    try:
        data = await get_profile_stat_data(wallet_address, skip_trades=skip_trades)
        return data
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/profile-stat/{wallet_address}/trades", response_model=Dict[str, Any])
async def get_profile_stat_trades(
    wallet_address: str,
    filter: str = "all"
):
    """
    Get filtered trade history for a wallet.
    
    Args:
        wallet_address: Wallet address
        filter: Filter type - "recent10", "7days", "30days", "all" (all return full trade history)
    """
    if not wallet_address.startswith("0x") or len(wallet_address) != 42:
        raise HTTPException(status_code=400, detail="Invalid wallet address")
    
    valid_filters = ["recent10", "7days", "30days", "all"]
    if filter not in valid_filters:
        raise HTTPException(status_code=400, detail=f"Invalid filter. Must be one of: {', '.join(valid_filters)}")
        
    try:
        data = await get_filtered_trades(wallet_address, filter)
        return data
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/profile-stat/{wallet_address}/recent-trades", response_model=Dict[str, Any])
async def get_profile_stat_recent_trades(wallet_address: str, limit: int = 10):
    """
    Fetch the most recent trades for a wallet with full details (trade name, date, side, price).
    Used by the "Recent 10 Trades" tab in ProfileStat.
    """
    if not wallet_address.startswith("0x") or len(wallet_address) != 42:
        raise HTTPException(status_code=400, detail="Invalid wallet address")
    if limit < 1 or limit > 50:
        limit = 10
    try:
        return await get_recent_trades(wallet_address, limit=limit)
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/profile-stat/{wallet_address}/activities", response_model=Dict[str, Any])
async def get_profile_stat_activities(wallet_address: str):
    """
    Lightweight fetch for Activity tab: only trades mapped to activities.
    Avoids full profile-stat refetch so the Activity tab loads quickly.
    """
    if not wallet_address.startswith("0x") or len(wallet_address) != 42:
        raise HTTPException(status_code=400, detail="Invalid wallet address")
    try:
        return await get_activities_only(wallet_address)
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


def _normalize_wallet(s: str) -> str:
    """Lowercase Ethereum address (0x + 40 hex) for consistent lookup."""
    s = (s or "").strip()
    if s.startswith("0x") and len(s) == 42:
        return s[:2] + s[2:].lower()
    return s


@router.get("/search/{query}", response_model=Dict[str, Any])
async def search_wallet_or_user(
    query: str,
    session: AsyncSession = Depends(get_db)
):
    """
    Search for a wallet address, Polymarket username, or X username.
    - If query is 42-char hex (after trim), assumes wallet address.
    - Else, searches by username or X username (with or without @) in DB and fallbacks.
    """
    query = (query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="Search query cannot be empty.")

    # 1. Check if valid wallet address (trim and normalize length check)
    if query.startswith("0x") and len(query) == 42:
        wallet = _normalize_wallet(query)
        return {
            "wallet_address": wallet,
            "type": "address",
            "name": None,
            "pseudonym": None
        }

    # 2. Lookup username in DB (return_source so we know which API resolved the X user)
    try:
        user_info = await search_user_by_name(session, query, return_source=True)
        if user_info:
            out = {
                "wallet_address": user_info["wallet_address"],
                "type": "username",
                "name": user_info["name"],
                "pseudonym": user_info["pseudonym"],
                "profile_image": user_info["profile_image"]
            }
            if "resolved_via" in user_info:
                out["resolved_via"] = user_info["resolved_via"]
            return out
        
        # Not found
        raise HTTPException(status_code=404, detail=f"User '{query}' not found")
        
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/autocomplete", response_model=List[Dict[str, Any]])
async def autocomplete_traders_endpoint(
    q: str = Query(..., min_length=1, description="Search prefix for username or X handle"),
    limit: int = Query(15, ge=1, le=30, description="Max number of suggestions"),
    session: AsyncSession = Depends(get_db),
):
    """
    Autocomplete traders by username or pseudonym (X handle).
    Uses the polymarket_traders table populated by fetch_trader_list (leaderboard data).
    """
    try:
        return await autocomplete_traders(session, q.strip(), limit=limit)
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/add-user", response_model=Dict[str, Any])
async def add_user_mapping(
    username: str,
    wallet_address: str,
    session: AsyncSession = Depends(get_db)
):
    """
    Manually add a username -> wallet address mapping to the database.
    Useful for adding users that can't be found via API due to Cloudflare blocking.
    
    Example: POST /dashboard/add-user?username=weflyhigh&wallet_address=0x03e8a544e97eeff5753bc1e90d46e5ef22af1697
    """
    import re
    from app.db.models import Trader
    
    username = (username or "").strip()
    wallet_address = (wallet_address or "").strip().lower()
    
    if not username:
        raise HTTPException(status_code=400, detail="Username cannot be empty")
    
    if not wallet_address.startswith("0x") or len(wallet_address) != 42:
        raise HTTPException(status_code=400, detail="Invalid wallet address format")
    
    if not re.match(r"^0x[a-fA-F0-9]{40}$", wallet_address):
        raise HTTPException(status_code=400, detail="Invalid wallet address")
    
    try:
        # Check if already exists
        from sqlalchemy import select
        stmt = select(Trader).where(Trader.wallet_address == wallet_address)
        result = await session.execute(stmt)
        existing = result.scalars().first()
        
        if existing:
            # Update the name if different
            if existing.name != username:
                existing.name = username
                await session.commit()
                return {"message": "User updated", "username": username, "wallet_address": wallet_address}
            return {"message": "User already exists", "username": existing.name, "wallet_address": wallet_address}
        
        # Add new user
        new_trader = Trader(
            wallet_address=wallet_address,
            name=username,
            pseudonym=None,
            profile_image=None
        )
        session.add(new_trader)
        await session.commit()
        return {"message": "User added successfully", "username": username, "wallet_address": wallet_address}
        
    except Exception as e:
        await session.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to add user: {str(e)}")


@router.get("/odds-profile/{wallet_address}", response_model=Dict[str, Any])
async def get_odds_profile(wallet_address: str):
    """
    Get odds profile analysis for a wallet — bucket-based entry odds breakdown.
    Shows how a trader distributes trades across probability ranges.
    """
    if not wallet_address.startswith("0x") or len(wallet_address) != 42:
        raise HTTPException(status_code=400, detail="Invalid wallet address")
    try:
        from app.services.data_fetcher import fetch_closed_positions
        from app.services.odds_profile import calculate_odds_profile

        closed_positions = await fetch_closed_positions(wallet_address, limit=None)
        result = calculate_odds_profile(closed_positions)
        return result
    except Exception as e:
        print(f"Error computing odds profile: {e}")
        return {"buckets": [], "tags": [], "total_trades": 0, "total_stake": 0, "total_pnl": 0}


@router.get("/market-distribution/{wallet_address}", response_model=Dict[str, Any])
async def get_market_distribution(
    wallet_address: str
):
    """
    Get market distribution stats from Leaderboard API (Parallel Fetch).
    Separate endpoint to avoid blocking main dashboard load.
    """
    if not wallet_address.startswith("0x") or len(wallet_address) != 42:
        raise HTTPException(status_code=400, detail="Invalid wallet address")
        
    try:
        data = await get_market_distribution_api(wallet_address)
        return data
    except Exception as e:
        # Return empty distribution on error to avoid crashing UI
        print(f"Error fetching market distribution: {e}")
        return {"market_distribution": []}


@router.get("/market-count")
async def get_market_count_fast():
    """
    Get total market count, total events, and active (live) count.
    """
    try:
        from app.services.data_fetcher import fetch_total_markets_count, fetch_active_events_count
        from datetime import datetime

        # One lightweight call so Active Markets (Live) shows exact value
        active = await fetch_active_events_count()
        total = await fetch_total_markets_count(include_resolved=True)
        return {
            "success": True,
            "counts": {
                "total": total,
                "total_events": total,
                "active": active,
            },
            "timestamp": datetime.utcnow().isoformat(),
            "from_cache": False,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch market count: {str(e)}")



