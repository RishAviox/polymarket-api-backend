"""Leaderboard service for ranking traders by various metrics."""

from typing import List, Dict, Optional
from datetime import datetime, timedelta
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, distinct
from decimal import Decimal
import math
from app.db.models import (
    Trade, Position, Activity, ClosedPosition,
    PolymarketTraderList, PolymarketTraderActivePosition,
    PolymarketTraderClosedPosition, PolymarketTraderTrade,
    PolymarketTraderActivity, PolymarketTraderPnl, PolymarketTraderValue
)
from app.core.scoring_config import ScoringConfig, default_scoring_config
from app.services.confidence_scoring import calculate_confidence_score
from app.services.scoring_engine import (
    calculate_pnl_score,
    calculate_new_roi_score,
    get_polyrating_bonus,
    get_stake_yield_bonus_pct,
)
from app.services.user_tags import calculate_user_tag

def calculate_median(values: List[float]) -> float:
    """Calculate median of a list of numbers."""
    if not values:
        return 0.0
    sorted_v = sorted(values)
    n = len(sorted_v)
    if n % 2 == 1:
        return sorted_v[n // 2]
    else:
        return (sorted_v[n // 2 - 1] + sorted_v[n // 2]) / 2.0

def calculate_win_score(w_trade: float, w_stake: float) -> float:
    """
    Calculate blended win score.
    W_score = 0.5 * W_trade + 0.5 * W_stake
    Input ranges: 0-1
    Output range: 0-1
    """
    return 0.5 * w_trade + 0.5 * w_stake


def get_time_filter(timestamp: int, period: str) -> bool:
    """
    Check if a timestamp falls within the specified time period.
    
    Args:
        timestamp: Unix timestamp
        period: Time period ('7d', '30d', 'all')
    
    Returns:
        True if timestamp is within period, False otherwise
    """
    if period == 'all':
        return True
    
    now = datetime.utcnow()
    if period == '7d':
        cutoff = now - timedelta(days=7)
    elif period == '30d':
        cutoff = now - timedelta(days=30)
    else:
        return True
    
    cutoff_timestamp = int(cutoff.timestamp())
    return timestamp >= cutoff_timestamp


async def get_unique_wallet_addresses(session: AsyncSession) -> List[str]:
    """
    Get all unique wallet addresses from trades, positions, and activities.
    
    Args:
        session: Database session
    
    Returns:
        List of unique wallet addresses
    """
    wallets = set()
    
    # Get from trades
    stmt = select(distinct(Trade.proxy_wallet))
    result = await session.execute(stmt)
    trade_wallets = [row[0] for row in result.all()]
    wallets.update(trade_wallets)
    
    # Get from positions
    stmt = select(distinct(Position.proxy_wallet))
    result = await session.execute(stmt)
    position_wallets = [row[0] for row in result.all()]
    wallets.update(position_wallets)
    
    # Get from activities
    stmt = select(distinct(Activity.proxy_wallet))
    result = await session.execute(stmt)
    activity_wallets = [row[0] for row in result.all()]
    wallets.update(activity_wallets)
    
    return list(wallets)


def process_trader_data_points(
    wallet_address: str,
    trades: List[Dict],
    positions: List[Dict],
    activities: List[Dict],
    closed_positions: List[Dict],
    trader_info: Optional[Dict] = None
) -> Dict:
    """
    Core logic for calculating trader metrics from raw data points.
    Bypasses database sessions.
    """
    total_realized_pnl = Decimal('0')
    total_unrealized_pnl = Decimal('0')
    total_rewards = Decimal('0')
    total_current_value = Decimal('0')
    total_stakes = Decimal('0')
    winning_trades_count = 0
    total_trades_with_pnl = 0
    stakes_of_wins = Decimal('0')
    sum_sq_stakes = Decimal('0')
    worst_loss = Decimal('0')
    all_losses = []
    stakes_list = []
    all_trade_pnls: list = []       # every realized PnL (wins + losses)
    winning_trade_pnls: list = []   # positive realized PnL values only
    total_win_pnl = 0.0             # sum of winning PnL (for average_win)
    
    # Buy/Sell Volume (New tracked metrics)
    buy_volume = Decimal('0')
    sell_volume = Decimal('0')
    
    # 1. Activities (Rewards, Buy/Sell Volume)
    for activity in activities:
        # Standardize keys (live responses use camelCase or snake_case)
        a_type = activity.get("type")
        size = Decimal(str(activity.get("usdcSize") or activity.get("usdc_size") or 0))
        side = str(activity.get("side") or "").upper()
        
        if a_type == "REWARD":
            total_rewards += size
        
        if side == "BUY":
            buy_volume += size
        elif side == "SELL":
            sell_volume += size

    # 2. Closed Positions (Stakes, Realized PnL, Win Rate)
    # Sort for MDD — positions with missing/zero timestamps go to the END so they don't
    # create a fake early peak that inflates the max drawdown calculation.
    def _ts(x):
        t = x.get("timestamp") or x.get("time") or 0
        return t if t > 0 else float('inf')
    sorted_closed = sorted(closed_positions, key=_ts)
    running_pnl_accumulator = 0.0
    equity_curve = [0.0]
    
    # Win Rate & Streaks
    wins = 0
    total_losses = 0
    largest_win = 0.0
    
    # Streaks
    longest_streak = 0
    current_streak = 0
    temp_streak = 0

    for cp in sorted_closed:
        # Standardize keys
        bought = Decimal(str(cp.get("totalBought") or cp.get("total_bought") or 0))
        price = Decimal(str(cp.get("avgPrice") or cp.get("avg_price") or 0))
        stake = bought * price
        total_stakes += stake
        sum_sq_stakes += stake ** 2
        stakes_list.append(stake)
        
        realized_pnl = Decimal(str(cp.get("realizedPnl") or cp.get("realized_pnl") or 0))
        total_realized_pnl += realized_pnl
        
        pnl_val = float(realized_pnl)
        running_pnl_accumulator += pnl_val
        equity_curve.append(running_pnl_accumulator)
        
        total_trades_with_pnl += 1
        all_trade_pnls.append(pnl_val)
        if pnl_val > 0:
            winning_trades_count += 1
            stakes_of_wins += stake
            wins += 1
            temp_streak += 1
            current_streak = temp_streak
            longest_streak = max(longest_streak, temp_streak)
            if pnl_val > largest_win: largest_win = pnl_val
            winning_trade_pnls.append(pnl_val)
            total_win_pnl += pnl_val
        elif pnl_val < 0:
            total_losses += 1
            temp_streak = 0
            current_streak = 0
            all_losses.append(pnl_val)
            if worst_loss == Decimal('0') or realized_pnl < worst_loss:
                worst_loss = realized_pnl

    # 3. Active Positions (Risk, Current Value)
    for pos in positions:
        stake = Decimal(str(pos.get("initialValue") or pos.get("initial_value") or 0))
        if stake > 0:
            total_stakes += stake
            sum_sq_stakes += stake ** 2
            stakes_list.append(stake)
        
        cash_pnl = Decimal(str(pos.get("cashPnl") or pos.get("cash_pnl") or 0))
        if cash_pnl < 0:
            all_losses.append(float(cash_pnl))
            if worst_loss == Decimal('0') or cash_pnl < worst_loss:
                worst_loss = cash_pnl
        
        total_current_value += Decimal(str(pos.get("currentValue") or pos.get("current_value") or 0))
        total_unrealized_pnl += cash_pnl # In Polymarket, positioning cashPnl is total pnl for that position

    # 4. Final Aggregations
    total_pnl = total_realized_pnl + total_unrealized_pnl + total_rewards
    
    # Max Stake (Average of top 5)
    max_stake = Decimal('0')
    if stakes_list:
        sorted_stakes = sorted(stakes_list, reverse=True)
        top_n = min(5, len(sorted_stakes))
        max_stake = sum(sorted_stakes[:top_n]) / Decimal(str(top_n)) if top_n > 0 else Decimal('0')

    from app.services.scoring_engine import calculate_max_drawdown
    max_drawdown = calculate_max_drawdown(equity_curve)
    
    roi = (total_pnl / total_stakes * 100) if total_stakes > 0 else Decimal('0')
    win_rate = (Decimal(str(winning_trades_count)) / Decimal(str(total_trades_with_pnl)) * 100) if total_trades_with_pnl > 0 else Decimal('0')
    
    # Stake Volatility
    stake_volatility = 0.0
    if stakes_list:
        n = len(stakes_list)
        mean_stake = float(total_stakes) / n
        if mean_stake > 0:
            variance = (float(sum_sq_stakes) / n) - (mean_stake ** 2)
            std_dev = max(0, variance) ** 0.5
            stake_volatility = std_dev / mean_stake

    # Unique markets
    closed_market_ids = {cp.get("conditionId") or cp.get("condition_id") for cp in closed_positions if cp.get("conditionId") or cp.get("condition_id")}
    active_market_ids = {p.get("conditionId") or p.get("condition_id") for p in positions if p.get("conditionId") or p.get("condition_id")}
    unique_markets = len(closed_market_ids | active_market_ids)
    
    # Total trades (Predictions)
    # Polymarket "Predictions" count usually matches total number of trades/activities
    total_trades_count = len(trades) if trades else unique_markets
    
    # Calculate user tag based on PnL and prediction count
    user_tag = calculate_user_tag(float(total_pnl), total_trades_count)

    return {
        "wallet_address": wallet_address,
        "name": trader_info.get("name") if trader_info else None,
        "pseudonym": trader_info.get("pseudonym") if trader_info else None,
        "profile_image": trader_info.get("profile_image") if trader_info else None,
        "total_pnl": float(total_pnl),
        "roi": float(roi),
        "win_rate": float(win_rate),
        "total_trades": total_trades_count,
        "unique_markets": unique_markets,
        "total_trades_with_pnl": total_trades_with_pnl,
        "winning_trades": winning_trades_count,
        "winning_trades_count": winning_trades_count,
        "total_stakes": float(total_stakes),
        "winning_stakes": float(stakes_of_wins),
        "worst_loss": float(worst_loss),
        "max_drawdown": float(max_drawdown),
        "all_losses": all_losses,
        "max_stake": float(max_stake),
        "sum_sq_stakes": float(sum_sq_stakes),
        "stake_volatility": float(stake_volatility),
        "portfolio_value": float(total_current_value),
        "buy_volume": float(buy_volume),
        "sell_volume": float(sell_volume),
        "largest_win": float(largest_win),
        "equity_curve": equity_curve,
        "all_trade_pnls": all_trade_pnls,
        "winning_trade_pnls": winning_trade_pnls,
        "average_win": (total_win_pnl / winning_trades_count) if winning_trades_count > 0 else 0.0,
        "user_tag": user_tag,
        "streaks": {
            "longest_streak": longest_streak,
            "current_streak": current_streak,
            "total_wins": wins,
            "total_losses": total_losses
        }
    }


async def calculate_trader_metrics_with_time_filter(
    session: AsyncSession,
    wallet_address: str,
    period: str = 'all',
    use_scraped_data: bool = False,
    skip_api_override: bool = False
) -> Optional[Dict]:
    """
    Calculate PnL metrics for a trader with time filtering.
    """
    if use_scraped_data:
        from app.services.trader_detail_service import (
            get_scraped_trades_for_calc,
            get_scraped_positions_for_calc,
            get_scraped_activities_for_calc,
            get_scraped_closed_positions_for_calc
        )
        trades = await get_scraped_trades_for_calc(session, wallet_address)
        positions = await get_scraped_positions_for_calc(session, wallet_address)
        activities = await get_scraped_activities_for_calc(session, wallet_address)
        closed_positions = await get_scraped_closed_positions_for_calc(session, wallet_address)
        
        # Helper to convert object to dict if needed (scraped accessors return dicts already, but lets be safe)
        # They return dicts, so no need for row_to_dict
        
        # Scraped data already has timestamps, but lets ensure object attribute access vs dict access is handled
        # process_trader_data_points handles dicts.
        
        # Filter by time - scraped data is dicts, so use ['timestamp'] or .get('timestamp')
        if period != 'all':
            cutoff = int((datetime.utcnow() - timedelta(days=7 if period == '7d' else 30)).timestamp())
            trades = [t for t in trades if t.get('timestamp', 0) >= cutoff]
            closed_positions = [cp for cp in closed_positions if cp.get('timestamp', 0) >= cutoff]
            activities = [a for a in activities if a.get('timestamp', 0) >= cutoff]
            
        if not trades and not positions and not activities:
            return None
            
        # Prepare info from scraped profile/trades
        trader_info = {}
        if trades:
            trader_info = {
                "name": trades[0].get("name"),
                "pseudonym": trades[0].get("pseudonym"),
                "profile_image": trades[0].get("profile_image_optimized") or trades[0].get("profile_image")
            }
            
        calculated_metrics = process_trader_data_points(
            wallet_address,
            trades,
            positions,
            activities,
            closed_positions,
            trader_info
        ) or {
            "wallet_address": wallet_address,
            "total_pnl": 0.0,
            "total_stakes": 0.0,
            "roi": 0.0,
            "total_trades": 0,
            "win_rate": 0.0,
            "name": None,
            "pseudonym": None,
            "profile_image": None
        }

        # API-First Override: Always try to override PnL and Volume from official API if available
        if not skip_api_override:
            from app.services.data_fetcher import async_fetch_user_leaderboard_data
            try:
                # Map '7d'/'30d' to '7d'/'30d' for the API, otherwise 'all'
                api_period = period if period in ['7d', '30d'] else 'all'
                api_data = await async_fetch_user_leaderboard_data(wallet_address, category='overall', time_period=api_period)
                if api_data:
                    # Override PnL and Volume (Stakes) with official metrics
                    calculated_metrics['total_pnl'] = float(api_data.get('pnl', calculated_metrics['total_pnl']))
                    calculated_metrics['total_stakes'] = float(api_data.get('vol', calculated_metrics['total_stakes']))
                    
                    if calculated_metrics['total_stakes'] > 0:
                        calculated_metrics['roi'] = (calculated_metrics['total_pnl'] / calculated_metrics['total_stakes']) * 100
                    
                    if api_data.get('userName'):
                        calculated_metrics['name'] = api_data.get('userName')
                        calculated_metrics['pseudonym'] = api_data.get('userName')
                    if api_data.get('profileImage'):
                        calculated_metrics['profile_image'] = api_data.get('profileImage')
                    
                    return calculated_metrics
            except Exception as e:
                print(f"Warning: Failed to fetch API override for {wallet_address} ({period}): {e}")

        if not trades and not positions and not activities:
            return None

        return calculated_metrics

    else:
        # ORIGINAL LOGIC using Portfolio tables
        from app.services.trade_service import get_trades_from_db
        from app.services.position_service import get_positions_from_db
        from app.services.activity_service import get_activities_from_db
        from app.services.dashboard_service import row_to_dict
        
        trades = await get_trades_from_db(session, wallet_address)
        positions = await get_positions_from_db(session, wallet_address)
        activities = await get_activities_from_db(session, wallet_address)
        
        stmt = select(ClosedPosition).where(ClosedPosition.proxy_wallet == wallet_address)
        result = await session.execute(stmt)
        closed_positions = result.scalars().all()
        
        # Filter by time
        if period != 'all':
            cutoff = int((datetime.utcnow() - timedelta(days=7 if period == '7d' else 30)).timestamp())
            trades = [t for t in trades if t.timestamp >= cutoff]
            closed_positions = [cp for cp in closed_positions if cp.timestamp >= cutoff]
            activities = [a for a in activities if a.timestamp >= cutoff]
        
        # Prepare info
        trader_info = {}
        if trades:
            trader_info = {
                "name": trades[0].name,
                "pseudonym": trades[0].pseudonym,
                "profile_image": trades[0].profile_image_optimized or trades[0].profile_image
            }

        calculated_metrics = process_trader_data_points(
            wallet_address,
            [row_to_dict(t) for t in trades],
            [row_to_dict(p) for p in positions],
            [row_to_dict(a) for a in activities],
            [row_to_dict(cp) for cp in closed_positions],
            trader_info
        ) or {
            "wallet_address": wallet_address,
            "total_pnl": 0.0,
            "total_stakes": 0.0,
            "roi": 0.0,
            "total_trades": 0,
            "win_rate": 0.0,
            "name": None,
            "pseudonym": None,
            "profile_image": None
        }

        # API-First Override: Always try to override PnL and Volume from official API if available
        if not skip_api_override:
            from app.services.data_fetcher import async_fetch_user_leaderboard_data
            try:
                # Map '7d'/'30d' to '7d'/'30d' for the API, otherwise 'all'
                api_period = period if period in ['7d', '30d'] else 'all'
                api_data = await async_fetch_user_leaderboard_data(wallet_address, category='overall', time_period=api_period)
                if api_data:
                    calculated_metrics['total_pnl'] = float(api_data.get('pnl', calculated_metrics['total_pnl']))
                    calculated_metrics['total_stakes'] = float(api_data.get('vol', calculated_metrics['total_stakes']))
                    if calculated_metrics['total_stakes'] > 0:
                        calculated_metrics['roi'] = (calculated_metrics['total_pnl'] / calculated_metrics['total_stakes']) * 100
                    
                    if api_data.get('userName'):
                        calculated_metrics['name'] = api_data.get('userName')
                        calculated_metrics['pseudonym'] = api_data.get('userName')
                    if api_data.get('profileImage'):
                        calculated_metrics['profile_image'] = api_data.get('profileImage')
                    
                    return calculated_metrics
            except Exception as e:
                print(f"Warning: Failed to fetch API override for {wallet_address} ({period}): {e}")

        if not trades and not positions and not activities:
            return None

        return calculated_metrics

async def calculate_trader_metrics_from_polymarket_tables(
    session: AsyncSession,
    wallet_address: str,
    period: str = 'all'
) -> Optional[Dict]:
    """
    Calculate PnL metrics for a trader using the new PolymarketTrader* tables.
    """
    import json
    from datetime import datetime, timedelta
    # 1. Get trader ID
    stmt = select(PolymarketTraderList.id).where(PolymarketTraderList.wallet_address == wallet_address)
    result = await session.execute(stmt)
    trader_id = result.scalar()
    if not trader_id:
        return None

    # Helper for fast paginated fetching of raw_data using Keyset Pagination (WHERE id > :last_id)
    async def fetch_paginated_raw(model, t_id, label="records"):
        last_id = 0
        all_raw = []
        while True:
            # Use Keyset Pagination (id > last_id) for much better performance as the list grow
            chunk_stmt = select(model.id, model.raw_data)\
                .where(model.trader_id == t_id)\
                .where(model.id > last_id)\
                .order_by(model.id.asc())\
                .limit(2000) # Increased batch size for faster throughput
            
            chunk_result = await session.execute(chunk_stmt)
            batch = chunk_result.all() # Fetch both id and raw_data
            if not batch:
                break
            
            for row_id, raw_data in batch:
                all_raw.append(raw_data)
                last_id = row_id # Track last_id for the next page
            
            count = len(all_raw)
            if count >= 2000 and count % 2000 == 0:
                print(f"    📡 Fetched {count} {label} for {wallet_address} (Keyset)...")
        return all_raw

    # 2. Fetch all raw data from polymarket tables using pagination
    print(f"📊 Calculating metrics for {wallet_address}...")
    
    # Trades
    trades_raw = await fetch_paginated_raw(PolymarketTraderTrade, trader_id, "trades")
    trades = [json.loads(r) for r in trades_raw]

    # Positions
    positions_raw = await fetch_paginated_raw(PolymarketTraderActivePosition, trader_id, "positions")
    positions = [json.loads(r) for r in positions_raw]

    # Activity
    activities_raw = await fetch_paginated_raw(PolymarketTraderActivity, trader_id, "activities")
    activities = [json.loads(r) for r in activities_raw]

    # Closed Positions
    closed_raw = await fetch_paginated_raw(PolymarketTraderClosedPosition, trader_id, "closed positions")
    closed_positions = [json.loads(r) for r in closed_raw]

    # PnL & Value (for Overrides) - These are small, single queries are fine
    stmt = select(PolymarketTraderPnl).where(PolymarketTraderPnl.trader_id == trader_id).order_by(PolymarketTraderPnl.timestamp.desc()).limit(1)
    pnl_obj = (await session.execute(stmt)).scalar_one_or_none()
    
    stmt = select(PolymarketTraderValue).where(PolymarketTraderValue.trader_id == trader_id).limit(1)
    value_obj = (await session.execute(stmt)).scalar_one_or_none()

    # 3. Filter by time if needed
    if period != 'all':
        cutoff = int((datetime.utcnow() - timedelta(days=7 if period == '7d' else 30)).timestamp())
        trades = [t for t in trades if t.get('timestamp', 0) >= cutoff]
        closed_positions = [cp for cp in closed_positions if cp.get('timestamp', 0) >= cutoff]
        activities = [a for a in activities if a.get('timestamp', 0) >= cutoff]

    if not trades and not positions and not activities:
        return None

    # 4. Calculate metrics
    trader_info = {}
    if trades:
        trader_info = {
            "name": trades[0].get("name") or trades[0].get("userName"),
            "pseudonym": trades[0].get("pseudonym") or trades[0].get("userName"),
            "profile_image": trades[0].get("profileImageOptimized") or trades[0].get("profileImage")
        }

    print(f"    📊 Calculating metrics for {wallet_address}...")
    metrics = process_trader_data_points(
        wallet_address,
        trades,
        positions,
        activities,
        closed_positions,
        trader_info
    )
    print(f"    ✅ Calculation complete for {wallet_address}.")

    # 5. Overrides from specific API records (PnL and Value)
    if pnl_obj:
        metrics['total_pnl'] = float(pnl_obj.pnl) if pnl_obj.pnl is not None else metrics['total_pnl']
    if value_obj:
        metrics['portfolio_value'] = float(value_obj.value) if value_obj.value is not None else metrics['portfolio_value']
    
    # Re-calculate ROI if PnL changed
    if metrics.get('total_stakes', 0) > 0:
        metrics['roi'] = (metrics['total_pnl'] / metrics['total_stakes']) * 100

    return metrics


async def get_leaderboard_by_pnl(
    session: AsyncSession,
    period: str = 'all',
    limit: int = 100
) -> List[Dict]:
    """
    Get leaderboard sorted by Total PnL.
    
    Args:
        session: Database session
        period: Time period ('7d', '30d', 'all')
        limit: Maximum number of traders to return
    
    Returns:
        List of trader metrics sorted by total PnL (descending)
    """
    wallets = await get_unique_wallet_addresses(session)
    
    # Calculate metrics for each wallet
    leaderboard = []
    for wallet in wallets:
        try:
            metrics = await calculate_trader_metrics_with_time_filter(
                session, wallet, period
            )
            if metrics and metrics['total_trades'] > 0:  # Only include traders with trades
                leaderboard.append(metrics)
        except Exception as e:
            # Skip traders with errors
            print(f"Error calculating metrics for {wallet}: {e}")
            continue
    
    # Calculate scores
    leaderboard = calculate_scores_and_rank(leaderboard)
    
    # Sort by total PnL (descending)
    leaderboard.sort(key=lambda x: x['total_pnl'], reverse=True)
    
    # Add rank
    for rank, trader in enumerate(leaderboard, 1):
        trader['rank'] = rank
    
    return leaderboard[:limit]


async def get_leaderboard_by_roi(
    session: AsyncSession,
    period: str = 'all',
    limit: int = 100
) -> List[Dict]:
    """
    Get leaderboard sorted by ROI.
    
    Args:
        session: Database session
        period: Time period ('7d', '30d', 'all')
        limit: Maximum number of traders to return
    
    Returns:
        List of trader metrics sorted by ROI (descending)
    """
    wallets = await get_unique_wallet_addresses(session)
    
    # Calculate metrics for each wallet
    leaderboard = []
    for wallet in wallets:
        try:
            metrics = await calculate_trader_metrics_with_time_filter(
                session, wallet, period
            )
            # Only include traders with trades and stakes > 0
            if metrics and metrics['total_stakes'] > 0:
                leaderboard.append(metrics)
        except Exception as e:
            # Skip traders with errors
            print(f"Error calculating metrics for {wallet}: {e}")
            continue
    
    # Calculate scores
    leaderboard = calculate_scores_and_rank(leaderboard)
    
    # Sort by ROI (descending)
    leaderboard.sort(key=lambda x: x['roi'], reverse=True)
    
    # Add rank
    for rank, trader in enumerate(leaderboard, 1):
        trader['rank'] = rank
    
    return leaderboard[:limit]


async def get_leaderboard_by_win_rate(
    session: AsyncSession,
    period: str = 'all',
    limit: int = 100
) -> List[Dict]:
    """
    Get leaderboard sorted by Win Rate.
    
    Args:
        session: Database session
        period: Time period ('7d', '30d', 'all')
        limit: Maximum number of traders to return
    
    Returns:
        List of trader metrics sorted by win rate (descending)
    """
    wallets = await get_unique_wallet_addresses(session)
    
    # Calculate metrics for each wallet
    leaderboard = []
    for wallet in wallets:
        try:
            metrics = await calculate_trader_metrics_with_time_filter(
                session, wallet, period
            )
            # Only include traders with trades that have PnL calculated
            if metrics and metrics['total_trades_with_pnl'] > 0:
                leaderboard.append(metrics)
        except Exception as e:
            # Skip traders with errors
            print(f"Error calculating metrics for {wallet}: {e}")
            continue
    
    # Calculate scores
    leaderboard = calculate_scores_and_rank(leaderboard)
    
    # Sort by win rate (descending)
    leaderboard.sort(key=lambda x: x['win_rate'], reverse=True)
    
    # Add rank
    for rank, trader in enumerate(leaderboard, 1):
        trader['rank'] = rank
    
    return leaderboard[:limit]
    
    
def get_percentile_value(values: List[float], percentile: float) -> float:
    """
    Get the value at a specific percentile (0-100).
    """
    if not values:
        return 0.0
    sorted_values = sorted(values)
    k = (len(sorted_values) - 1) * (percentile / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_values[int(k)]
    d0 = sorted_values[int(f)] * (c - k)
    d1 = sorted_values[int(c)] * (k - f)
    return d0 + d1


def clamp(n: float, minn: float, maxn: float) -> float:
    return max(min(n, maxn), minn)


def calculate_risk_score(
    worst_loss: float,
    total_stake: float,
    config: ScoringConfig,
    all_losses: Optional[List[float]] = None
) -> float:
    """
    Calculate Risk Score = |Worst Loss| / Total Stake (output range: 0 → 1).
    
    If config.risk_n_worst_losses > 1 and all_losses is provided, uses average of N worst losses.
    Otherwise uses single worst loss.
    
    Args:
        worst_loss: Single worst loss value
        total_stake: Total stake/capital
        config: Scoring configuration
        all_losses: Optional list of all losses for calculating average of N worst
    
    Returns:
        Risk score in range [0, 1]
    """
    if total_stake <= 0:
        return 0.0
    
    # Calculate worst loss value (single or average of N)
    if config.risk_n_worst_losses > 1 and all_losses:
        # Average of N worst losses
        losses = sorted([abs(loss) for loss in all_losses if loss < 0], reverse=True)
        n = min(config.risk_n_worst_losses, len(losses))
        if n > 0:
            avg_worst_loss = sum(losses[:n]) / n
        else:
            avg_worst_loss = abs(worst_loss)
    else:
        # Single worst loss (current behavior)
        avg_worst_loss = abs(worst_loss)
    
    # Risk Score = |Worst Loss| / Total Stake
    risk_score = avg_worst_loss / total_stake
    
    # Ensure output range: 0 → 1 (clamp if exceeds 1)
    return clamp(risk_score, 0.0, 1.0)


def calculate_scores_and_rank(
    traders_metrics: List[Dict],
    config: Optional[ScoringConfig] = None
) -> List[Dict]:
    """
    Calculate advanced scores for a list of traders.
    
    Args:
        traders_metrics: List of trader metrics dictionaries
        config: Scoring configuration (uses default if not provided)
    
    Returns:
        List of traders with calculated scores
    """
    if not traders_metrics:
        return []
    
    # Use default config if not provided
    if config is None:
        config = default_scoring_config
    config.validate()
        
    # Filter valid traders for population stats (meets minimum activity threshold)
    population_metrics = [
        t for t in traders_metrics 
        if t.get('total_trades', 0) >= config.min_trades_threshold
    ]
    
    # Fallback if no active traders
    if not population_metrics:
        population_metrics = traders_metrics 

    # --- PnL Population Median (for Formula 3) ---
    pnl_adjs_pop = []
    
    for t in population_metrics:
        pnl_total = t.get('total_pnl', 0.0)
        S = t.get('total_stakes', 0.0)
        max_s = t.get('max_stake', 0.0)
        
        ratio = 0.0
        if S > 0:
            ratio = max_s / S
            
        pnl_adj = pnl_total / (1 + config.shrink_alpha * ratio)
        pnl_adjs_pop.append(pnl_adj)
        
    # Calculate PnL median using exact traditional formula
    pnl_m = calculate_median(pnl_adjs_pop)

    # --- ROI Population Median (for Formula 2) ---
    rois_pop = [t.get('roi', 0.0) for t in population_metrics]
    # Calculate ROI median using exact traditional formula
    roi_m = calculate_median(rois_pop)

    # Calculate Shrunk Values for ALL traders
    # --- NEW Scoring Implementation (Replaces Shrunk/Percentile Logic) ---
    
    for t in traders_metrics:
        # --- Consolidated Scoring starts here ---
        total_stakes = t.get('total_stakes', 0.0)
        pnl_total = t.get('total_pnl', 0.0)
        roi_raw = t.get('roi', 0.0)
        winning_stakes = t.get('winning_stakes', 0.0)
        worst_loss = t.get('worst_loss', 0.0)
        all_losses = t.get('all_losses', None)
        total_trades = t.get('total_trades', 0)
        num_predictions = t.get('total_trades_with_pnl', 0)

        # 1. Component Scores (Deterministic 0-1)
        win_rate_trade = (t.get('win_rate', 0.0) / 100.0)
        win_rate_stake = (winning_stakes / total_stakes) if total_stakes > 0 else 0.0
        t['score_win_rate'] = calculate_win_score(win_rate_trade, win_rate_stake)
        t['score_roi'] = calculate_new_roi_score(roi_raw / 100.0)
        t['score_pnl'] = calculate_pnl_score(pnl_total)

        # Equity-curve risk score (replaces simple worst_loss/total_stakes ratio)
        from app.services.risk_scoring import compute_risk_score as _compute_risk_score
        _risk = _compute_risk_score(
            equity_curve=t.get('equity_curve', [0.0]),
            total_predictions=num_predictions,
            largest_loss=worst_loss,
            average_win=t.get('average_win', 0.0),
            winning_trade_pnls=t.get('winning_trade_pnls', []),
            all_trade_pnls=t.get('all_trade_pnls', []),
        )
        t['risk_components'] = {
            'label': _risk.label,
            'risk_score': _risk.risk_score,
            'drawdown_score': _risk.drawdown_score,
            'loss_severity_score': _risk.loss_severity_score,
            'max_drawdown_units': _risk.max_drawdown_units,
            'max_drawdown_pct': _risk.max_drawdown_pct,
            'second_max_drawdown_units': _risk.second_max_drawdown_units,
            'second_max_drawdown_pct': _risk.second_max_drawdown_pct,
            'p90_drawdown_units': _risk.p90_drawdown_units,
            'reference_scale': _risk.reference_scale,
        }
        # Log risk score breakdown for review
        _wallet = t.get('wallet_address', 'unknown')[:10]
        print(f"[RISK] {_wallet}.. | predictions={num_predictions} | "
              f"ref_scale=${_risk.reference_scale or 0:,.2f} | "
              f"max_dd=${_risk.max_drawdown_units:,.2f} | "
              f"p90_dd=${_risk.p90_drawdown_units or 0:,.2f} | "
              f"worst_loss=${abs(worst_loss):,.2f} | "
              f"dd_score={_risk.drawdown_score} | "
              f"loss_sev={_risk.loss_severity_score} | "
              f"risk_score={_risk.risk_score}/100 -> \"{_risk.label}\"")
        # Convert to 0-1 where higher = more risky (pipeline convention)
        t['score_risk'] = (1.0 - _risk.risk_score / 100.0) if _risk.risk_score is not None else 0.5
        N_eff = float(total_trades)
        W = win_rate_stake
        t['W_shrunk'] = (W * N_eff + config.shrink_baseline_win_rate * config.shrink_kw) / (N_eff + config.shrink_kw)
        t['roi_shrunk'] = (roi_raw * N_eff + roi_m * config.shrink_kr) / (N_eff + config.shrink_kr)
        max_s = t.get('max_stake', 0.0)
        ratio = (max_s / total_stakes) if total_stakes > 0 else 0.0
        pnl_adj = pnl_total / (1 + config.shrink_alpha * ratio)
        t['pnl_shrunk'] = (pnl_adj * N_eff + pnl_m * config.shrink_kp) / (N_eff + config.shrink_kp)

        # 3. Final Rating Calculation
        confidence_multiplier = calculate_confidence_score(num_predictions)
        t['confidence_score'] = confidence_multiplier

        weighted_sum = (
            config.weight_win_rate * t['score_win_rate'] +
            config.weight_roi * t['score_roi'] +
            config.weight_pnl * t['score_pnl'] +
            config.weight_risk * risk_factor
        )

        final_score = 100.0 * confidence_multiplier * weighted_sum

        # Bonuses
        polyrating_bonus = get_polyrating_bonus(total_trades, t['score_win_rate'])
        final_score *= (1.0 + polyrating_bonus)

        stake_yield_bonus_pct = get_stake_yield_bonus_pct(num_predictions, roi_raw)
        final_score *= (1.0 + stake_yield_bonus_pct / 100.0)

        t['final_score'] = clamp(final_score, 0, 99.9)
        t['risk_score'] = t['score_risk']

        # Scale for UI Compatibility
        t['score_win_rate'] *= 100.0
        t['score_roi'] *= 100.0
        t['score_pnl'] *= 100.0
        t['score_risk'] *= 100.0
    return traders_metrics


def calculate_scores_and_rank_with_percentiles(
    traders_metrics: List[Dict],
    config: Optional[ScoringConfig] = None,
    pnl_median: Optional[float] = None,
    roi_median: Optional[float] = None
) -> Dict:
    """
    Calculate advanced scores for a list of traders and return with percentile information.
    
    Args:
        traders_metrics: List of trader metrics dictionaries
        config: Scoring configuration (uses default if not provided)
        pnl_median: Optional pre-calculated PnL median
        roi_median: Optional pre-calculated ROI median
    
    Returns:
        Dict containing:
        - traders: List of traders with all scores
        - percentiles: Dict with percentile values (configurable lower/upper)
        - medians: Dict with median values used in calculations
        - population_size: Number of traders meeting minimum activity threshold
    """
    if not traders_metrics:
        return {
            "traders": [],
            "percentiles": {
                "w_shrunk_lower_percent": 0.0,
                "w_shrunk_upper_percent": 0.0,
                "roi_shrunk_lower_percent": 0.0,
                "roi_shrunk_upper_percent": 0.0,
                "pnl_shrunk_lower_percent": 0.0,
                "pnl_shrunk_upper_percent": 0.0,
            },
            "medians": {
                "roi_median": 0.0,
                "pnl_median": 0.0,
            },
            "population_size": 0,
            "total_traders": 0
        }
    
    # Use default config if not provided
    if config is None:
        config = default_scoring_config
    config.validate()
        
    # Filter valid traders for population stats (meets minimum activity threshold)
    population_metrics = [
        t for t in traders_metrics 
        if t.get('total_trades', 0) >= config.min_trades_threshold
    ]
    
    # Fallback if no active traders
    if not population_metrics:
        population_metrics = traders_metrics 

    # --- PnL Population Median (for Formula 3) ---
    if pnl_median is not None:
        pnl_m = pnl_median
    else:
        pnl_adjs_pop = []
        
        for t in population_metrics:
            pnl_total = t.get('total_pnl', 0.0)
            S = t.get('total_stakes', 0.0)
            max_s = t.get('max_stake', 0.0)
            
            ratio = 0.0
            if S > 0:
                ratio = max_s / S
                
            pnl_adj = pnl_total / (1 + config.shrink_alpha * ratio)
            pnl_adjs_pop.append(pnl_adj)
            
        pnl_m = sorted(pnl_adjs_pop)[len(pnl_adjs_pop) // 2] if pnl_adjs_pop else 0.0

    # --- ROI Population Median (for Formula 2) ---
    # Use provided median from database, or calculate from current population
    if roi_median is not None:
        roi_m = roi_median
    else:
        # Calculate from current population (fallback for backward compatibility)
        rois_pop = [t.get('roi', 0.0) for t in population_metrics]
        # Calculate ROI median using exact traditional formula
        if not rois_pop:
            roi_m = 0.0
        else:
            rois_pop.sort()
            n = len(rois_pop)
            if n % 2 == 1:
                roi_m = rois_pop[n // 2]
            else:
                roi_m = (rois_pop[n // 2 - 1] + rois_pop[n // 2]) / 2.0

    # --- NEW Scoring Implementation (Deterministic) ---
    for t in traders_metrics:
        # --- Consolidated Scoring starts here ---
        total_stakes = t.get('total_stakes', 0.0)
        pnl_total = t.get('total_pnl', 0.0)
        roi_raw = t.get('roi', 0.0)
        winning_stakes = t.get('winning_stakes', 0.0)
        worst_loss = t.get('worst_loss', 0.0)
        all_losses = t.get('all_losses', None)
        total_trades = t.get('total_trades', 0)
        num_predictions = t.get('total_trades_with_pnl', 0)

        # 1. Component Scores (Deterministic 0-1)
        win_rate_trade = (t.get('win_rate', 0.0) / 100.0)
        win_rate_stake = (winning_stakes / total_stakes) if total_stakes > 0 else 0.0
        t['score_win_rate'] = calculate_win_score(win_rate_trade, win_rate_stake)
        t['score_roi'] = calculate_new_roi_score(roi_raw / 100.0)
        t['score_pnl'] = calculate_pnl_score(pnl_total)

        # Equity-curve risk score (replaces simple worst_loss/total_stakes ratio)
        from app.services.risk_scoring import compute_risk_score as _compute_risk_score
        _risk = _compute_risk_score(
            equity_curve=t.get('equity_curve', [0.0]),
            total_predictions=num_predictions,
            largest_loss=worst_loss,
            average_win=t.get('average_win', 0.0),
            winning_trade_pnls=t.get('winning_trade_pnls', []),
            all_trade_pnls=t.get('all_trade_pnls', []),
        )
        t['risk_components'] = {
            'label': _risk.label,
            'risk_score': _risk.risk_score,
            'drawdown_score': _risk.drawdown_score,
            'loss_severity_score': _risk.loss_severity_score,
            'max_drawdown_units': _risk.max_drawdown_units,
            'max_drawdown_pct': _risk.max_drawdown_pct,
            'second_max_drawdown_units': _risk.second_max_drawdown_units,
            'second_max_drawdown_pct': _risk.second_max_drawdown_pct,
            'p90_drawdown_units': _risk.p90_drawdown_units,
            'reference_scale': _risk.reference_scale,
        }
        # Log risk score breakdown for review
        _wallet = t.get('wallet_address', 'unknown')[:10]
        print(f"[RISK] {_wallet}.. | predictions={num_predictions} | "
              f"ref_scale=${_risk.reference_scale or 0:,.2f} | "
              f"max_dd=${_risk.max_drawdown_units:,.2f} | "
              f"p90_dd=${_risk.p90_drawdown_units or 0:,.2f} | "
              f"worst_loss=${abs(worst_loss):,.2f} | "
              f"dd_score={_risk.drawdown_score} | "
              f"loss_sev={_risk.loss_severity_score} | "
              f"risk_score={_risk.risk_score}/100 -> \"{_risk.label}\"")
        # Convert to 0-1 where higher = more risky (pipeline convention)
        t['score_risk'] = (1.0 - _risk.risk_score / 100.0) if _risk.risk_score is not None else 0.5
        risk_factor = 1.0 - t['score_risk']

        # 2. Bayesian Shrinkage (Metadata/Display)
        N_eff = float(total_trades)
        W = win_rate_stake
        t['W_shrunk'] = (W * N_eff + config.shrink_baseline_win_rate * config.shrink_kw) / (N_eff + config.shrink_kw)
        t['roi_shrunk'] = (roi_raw * N_eff + roi_m * config.shrink_kr) / (N_eff + config.shrink_kr)
        max_s = t.get('max_stake', 0.0)
        ratio = (max_s / total_stakes) if total_stakes > 0 else 0.0
        pnl_adj = pnl_total / (1 + config.shrink_alpha * ratio)
        t['pnl_shrunk'] = (pnl_adj * N_eff + pnl_m * config.shrink_kp) / (N_eff + config.shrink_kp)

        # 3. Final Rating Calculation
        confidence_multiplier = calculate_confidence_score(num_predictions)
        t['confidence_score'] = confidence_multiplier

        weighted_sum = (
            config.weight_win_rate * t['score_win_rate'] +
            config.weight_roi * t['score_roi'] +
            config.weight_pnl * t['score_pnl'] +
            config.weight_risk * risk_factor
        )

        final_score = 100.0 * confidence_multiplier * weighted_sum

        # Bonuses
        polyrating_bonus = get_polyrating_bonus(total_trades, t['score_win_rate'])
        final_score *= (1.0 + polyrating_bonus)

        stake_yield_bonus_pct = get_stake_yield_bonus_pct(num_predictions, roi_raw)
        final_score *= (1.0 + stake_yield_bonus_pct / 100.0)

        t['final_score'] = clamp(final_score, 0, 99.9)
        t['risk_score'] = t['score_risk']

        # Scale for UI Compatibility
        t['score_win_rate'] *= 100.0
        t['score_roi'] *= 100.0
        t['score_pnl'] *= 100.0
        t['score_risk'] *= 100.0

    # Calculate population-wide percentiles for display
    w_shrunk_vals = [t.get('W_shrunk', 0.0) for t in population_metrics]
    roi_shrunk_vals = [t.get('roi_shrunk', 0.0) for t in population_metrics]
    pnl_shrunk_vals = [t.get('pnl_shrunk', 0.0) for t in population_metrics]
    
    w_1 = get_percentile_value(w_shrunk_vals, config.percentile_lower)
    w_99 = get_percentile_value(w_shrunk_vals, config.percentile_upper)
    r_1 = get_percentile_value(roi_shrunk_vals, config.percentile_lower)
    r_99 = get_percentile_value(roi_shrunk_vals, config.percentile_upper)
    p_1 = get_percentile_value(pnl_shrunk_vals, config.percentile_lower)
    p_99 = get_percentile_value(pnl_shrunk_vals, config.percentile_upper)

    return {
        "traders": traders_metrics,
        "percentiles": {
            f"w_shrunk_{config.percentile_lower}_percent": w_1,
            f"w_shrunk_{config.percentile_upper}_percent": w_99,
            f"roi_shrunk_{config.percentile_lower}_percent": r_1,
            f"roi_shrunk_{config.percentile_upper}_percent": r_99,
            f"pnl_shrunk_{config.percentile_lower}_percent": p_1,
            f"pnl_shrunk_{config.percentile_upper}_percent": p_99,
        },
        "medians": {
            "roi_median": float(roi_m),
            "pnl_median": float(pnl_m),
        },
        "population_size": len(population_metrics),
        "total_traders": len(traders_metrics)
    }

