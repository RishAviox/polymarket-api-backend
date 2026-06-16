import time
from typing import Dict, Any, List, Optional
from sqlalchemy.future import select
from sqlalchemy import desc, func, text
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import datetime
from decimal import Decimal
from collections import Counter

from app.db.models import (
    Trader, Position, ClosedPosition, Activity, 
    UserPnL, AggregatedMetrics, ProfileStats, Trade
)
from app.services.leaderboard_service import (
    calculate_trader_metrics_with_time_filter,
    calculate_scores_and_rank_with_percentiles,
    process_trader_data_points,
    calculate_scores_and_rank
)
from app.services.pnl_median_service import get_pnl_median_from_population
from app.services.confidence_scoring import calculate_confidence_score, calculate_confidence_with_details
from app.services.data_fetcher import fetch_category_stats
from app.services.user_tags import calculate_user_tag

# --- Helper function to categorize market (shared across functions) ---
def categorize_market(title: str, slug: str) -> str:
    """Categorize market into the standard Polymarket categories."""
    title_lower = (title or "").lower()
    slug_lower = (slug or "").lower()
    combined = f"{title_lower} {slug_lower}"
    
    # Elections (check first as it's more specific)
    if any(keyword in combined for keyword in ['election', 'electoral', 'vote', 'voting', 'ballot']):
        return "Elections"
    
    # Politics (check before geopolitics)
    if any(keyword in combined for keyword in ['politics', 'political', 'president', 'trump', 'biden', 'senate', 
                                                'congress', 'democrat', 'republican', 'party', 'campaign']):
        return "Politics"
    
    # Geopolitics
    if any(keyword in combined for keyword in ['geopolitics', 'geopolitical', 'war', 'conflict', 'military', 
                                                'nato', 'alliance', 'diplomacy', 'sanctions']):
        return "Geopolitics"
    
    # Sports
    if any(keyword in combined for keyword in ['sports', 'sport', 'nfl', 'nba', 'mlb', 'soccer', 'football', 
                                                'basketball', 'baseball', 'hockey', 'tennis', 'golf', 'game', 
                                                'match', 'championship', 'super bowl', 'world cup', 'olympics', 
                                                'tournament', 'league']):
        return "Sports"
    
    # Crypto
    if any(keyword in combined for keyword in ['crypto', 'cryptocurrency', 'bitcoin', 'btc', 'ethereum', 'eth', 
                                                'blockchain', 'defi', 'nft', 'token', 'coin', 'altcoin', 
                                                'dogecoin', 'solana', 'cardano']):
        return "Crypto"
    
    # Tech
    if any(keyword in combined for keyword in ['tech', 'technology', 'ai', 'artificial intelligence', 'software', 
                                                'hardware', 'startup', 'silicon valley', 'apple', 'google', 
                                                'microsoft', 'meta', 'amazon', 'tesla', 'nvidia', 'chip', 
                                                'semiconductor']):
        return "Tech"
    
    # Finance
    if any(keyword in combined for keyword in ['finance', 'financial', 'bank', 'banking', 'investment', 'trading', 
                                                'stock', 'market', 'hedge fund', 'private equity', 'venture capital']):
        return "Finance"
    
    # Economy
    if any(keyword in combined for keyword in ['economy', 'economic', 'gdp', 'unemployment', 'inflation', 'recession', 
                                                'growth', 'productivity', 'trade', 'commerce', 'business cycle']):
        return "Economy"
    
    # Earnings
    if any(keyword in combined for keyword in ['earnings', 'revenue', 'profit', 'quarterly', 'q1', 'q2', 'q3', 'q4', 
                                                'eps', 'guidance', 'beat', 'miss']):
        return "Earnings"
    
    # Climate & Science
    if any(keyword in combined for keyword in ['climate', 'environment', 'environmental', 'science', 'scientific', 
                                                'research', 'global warming', 'carbon', 'emissions', 'renewable', 
                                                'solar', 'wind', 'energy', 'green', 'sustainability']):
        return "Climate & Science"
    
    # Culture
    if any(keyword in combined for keyword in ['culture', 'cultural', 'entertainment', 'movie', 'film', 'music', 
                                                'celebrity', 'tv', 'television', 'award', 'oscar', 'grammy', 
                                                'fashion', 'art', 'media']):
        return "Culture"
    
    # World
    if any(keyword in combined for keyword in ['world', 'global', 'international', 'country', 'nation', 
                                                'united nations', 'un', 'eu', 'european union']):
        return "World"
    
    return "Other"

def calculate_market_distribution(active_positions: List[Any], closed_positions: List[Any]) -> tuple[List[Dict[str, Any]], str]:
    """
    Calculate market distribution statistics from active and closed positions.
    Handles both SQLAlchemy objects and Dictionary objects.
    """
    market_distribution = []
    primary_edge = "No trading data available."
    market_category_stats = {}
    
    try:
        # Helper to safely get values from Dict or Object
        def get_val(item, keys, default=None):
            if isinstance(item, dict):
                for k in keys:
                    if k in item: return item[k]
            else:
                for k in keys:
                    if hasattr(item, k): return getattr(item, k)
            return default

        # Process closed positions
        for cp in closed_positions:
            market_title = get_val(cp, ["title"], "Unknown") or "Unknown"
            market_slug = get_val(cp, ["slug", "market_slug"], "Unknown") or "Unknown"
            category = categorize_market(market_title, market_slug)

            # Stake
            total_bought = float(get_val(cp, ["total_bought", "totalBought", "size"], 0) or 0)
            avg_price = float(get_val(cp, ["avg_price", "avgPrice"], 0) or 0)
            stake = total_bought * avg_price
            
            pnl = float(get_val(cp, ["realized_pnl", "realizedPnl"], 0) or 0)

            if category not in market_category_stats:
                market_category_stats[category] = {
                    "capital": 0.0,
                    "total_pnl": 0.0,
                    "wins": 0,
                    "losses": 0,
                    "trades": 0,
                    "markets": set(),
                    "worst_loss": 0.0
                }

            market_category_stats[category]["capital"] += stake
            market_category_stats[category]["total_pnl"] += pnl
            market_category_stats[category]["trades"] += 1
            market_category_stats[category]["markets"].add(market_slug)

            if pnl > 0:
                market_category_stats[category]["wins"] += 1
            elif pnl < 0:
                market_category_stats[category]["losses"] += 1
                if pnl < market_category_stats[category]["worst_loss"]:
                    market_category_stats[category]["worst_loss"] = pnl

        # Process active positions
        for pos in active_positions:
            market_title = get_val(pos, ["title"], "Unknown") or "Unknown"
            market_slug = get_val(pos, ["slug", "market_slug"], "Unknown") or "Unknown"
            category = categorize_market(market_title, market_slug)

            # Calculate capital from Size * Price to be safe (avoid global market volume in initial_value)
            size = float(get_val(pos, ["size", "totalBought", "total_bought"], 0) or 0)
            avg_price = float(get_val(pos, ["avgBuyPrice", "avg_buy_price", "avgPrice", "avg_price"], 0) or 0)
            capital = size * avg_price
            
            # Fallback to initial_value ONLY if calculation yields 0 and initial_value is reasonable (< 1M)
            if capital == 0:
                iv = float(get_val(pos, ["initial_value", "initialValue"], 0) or 0)
                if iv < 1_000_000: # Sanity check: User likely didn't bet $1M+ on a single position
                    capital = iv

            if category not in market_category_stats:
                market_category_stats[category] = {
                    "capital": 0.0,
                    "total_pnl": 0.0,
                    "wins": 0,
                    "losses": 0,
                    "trades": 0,
                    "markets": set(),
                    "worst_loss": 0.0
                }
            
            market_category_stats[category]["capital"] += capital
            market_category_stats[category]["trades"] += 1  # Count active positions as trades too
            market_category_stats[category]["markets"].add(market_slug)

        # Calculate ROI and Win Rate for each category
        total_capital = sum(stats["capital"] for stats in market_category_stats.values())
        
        for category, stats in market_category_stats.items():
            capital = stats["capital"]
            total_pnl = stats["total_pnl"]
            wins = stats["wins"]
            losses = stats["losses"]
            total_trades = stats["trades"]
            
            # Calculate ROI %
            roi_percent = (total_pnl / capital * 100) if capital > 0 else 0.0
            
            # Calculate Win Rate %
            win_rate_percent = (wins / total_trades * 100) if total_trades > 0 else 0.0
            
            # Calculate capital percentage
            capital_percent = (capital / total_capital * 100) if total_capital > 0 else 0.0
            
            # Calculate risk (worst loss / capital)
            risk_score = abs(stats.get("worst_loss", 0)) / capital if capital > 0 else 0.0
            
            market_distribution.append({
                "category": category,
                "market": category,  # For display
                "capital": round(capital, 2),
                "capital_percent": round(capital_percent, 2),
                "roi_percent": round(roi_percent, 2),
                "win_rate_percent": round(win_rate_percent, 2),
                "trades_count": total_trades,
                "wins": wins,
                "losses": losses,
                "total_pnl": round(total_pnl, 2),
                "risk_score": round(risk_score, 4),
                "unique_markets": len(stats["markets"])
            })
        
        # Sort by capital (descending)
        market_distribution.sort(key=lambda x: x["capital"], reverse=True)
        
        # Determine primary edge
        if market_distribution:
            primary_category = market_distribution[0]
            primary_edge = f"Primary edge in {primary_category['category']} markets with "
            if primary_category['roi_percent'] > 0:
                primary_edge += f"{'high' if primary_category['roi_percent'] > 50 else 'consistent'} ROI "
            else:
                primary_edge += "moderate ROI "
            
            if primary_category['risk_score'] < 0.1:
                primary_edge += "and low risk."
            elif primary_category['risk_score'] < 0.3:
                primary_edge += "and moderate risk."
            else:
                primary_edge += "and high risk."
        else:
            primary_edge = "No trading data available."

    except Exception as e:
        import traceback
        print(f"Error calculating market distribution: {e}")
        print(traceback.format_exc())
        return [], "Unable to calculate market distribution."

    return market_distribution, primary_edge

async def get_db_dashboard_data(session: AsyncSession, wallet_address: str) -> Dict[str, Any]:
    """
    Aggregate all necessary data for the wallet dashboard from the local database.
    """
    # 1. Fetch Trader & Metrics
    stmt = select(Trader).where(Trader.wallet_address == wallet_address).order_by(desc(Trader.updated_at))
    result = await session.execute(stmt)
    trader = result.scalars().first()
    
    # 2. Fetch Profile Stats
    stmt = select(ProfileStats).where(ProfileStats.proxy_address == wallet_address).order_by(desc(ProfileStats.updated_at))
    result = await session.execute(stmt)
    profile_stats = result.scalars().first()
    
    # 3. Fetch Aggregated Metrics
    agg_metrics = None
    if trader:
        stmt = select(AggregatedMetrics).where(AggregatedMetrics.trader_id == trader.id).order_by(desc(AggregatedMetrics.updated_at))
        result = await session.execute(stmt)
        agg_metrics = result.scalars().first()

    # 4. Fetch Active Positions
    stmt = select(Position).where(Position.proxy_wallet == wallet_address)
    result = await session.execute(stmt)
    active_positions = result.scalars().all()
    
    # 5. Fetch Closed Positions
    stmt = select(ClosedPosition).where(ClosedPosition.proxy_wallet == wallet_address).order_by(ClosedPosition.timestamp.desc())
    result = await session.execute(stmt)
    closed_positions = result.scalars().all()
    
    # 6. Fetch All Activities (no limit for complete activity list)
    stmt = select(Activity).where(Activity.proxy_wallet == wallet_address).order_by(Activity.timestamp.desc())
    result = await session.execute(stmt)
    activities = result.scalars().all()
    
    # 7. Fetch All Trades for market distribution and trade count
    stmt = select(Trade).where(Trade.proxy_wallet == wallet_address).order_by(Trade.timestamp.desc())
    result = await session.execute(stmt)
    all_trades = result.scalars().all()
    
    # 8. Fetch PnL History
    stmt = select(UserPnL).where(
        UserPnL.user_address == wallet_address,
        UserPnL.interval == "1m",
        UserPnL.fidelity == "1d"
    ).order_by(UserPnL.timestamp.asc())
    result = await session.execute(stmt)
    pnl_history = result.scalars().all()
    
    # --- derived calculations ---
    
    # Username Fallback: Try Activity table if name/pseudonym missing from Trader/Profile
    username = trader.name if trader and trader.name else (profile_stats.username if profile_stats and profile_stats.username else "Unknown")
    if username == "Unknown" and activities:
        # Check first few activities for name or pseudonym
        for a in activities:
            if a.name:
                username = a.name
                break
            if a.pseudonym:
                username = a.pseudonym
                break

    # Portfolio Value calculation
    # 1. Use aggregated value if available (now includes cash via sync)
    # 2. Fallback to positions sum
    portfolio_value = float(agg_metrics.portfolio_value) if agg_metrics and agg_metrics.portfolio_value else sum(float(p.current_value or 0) for p in active_positions)
    
    # Largest Win / Worst Loss / Realized PnL from Closed Positions
    largest_win = 0.0
    worst_loss = 0.0
    realized_pnl_total = 0.0
    
    for cp in closed_positions:
        pnl = float(cp.realized_pnl or 0)
        realized_pnl_total += pnl
        if pnl > largest_win:
            largest_win = pnl
        if pnl < worst_loss:
            worst_loss = pnl
            
    # Also check profile stats for largest win if available
    if profile_stats and profile_stats.largest_win:
        if float(profile_stats.largest_win) > largest_win:
            largest_win = float(profile_stats.largest_win)

    # Calculate realized PnL from closed positions
    realized_pnl_total = sum(float(cp.realized_pnl or 0) for cp in closed_positions)
    
    # Calculate investment
    total_investment = sum(float(cp.total_bought or 0) * float(cp.avg_price or 0) for cp in closed_positions)
    if active_positions:
        total_investment += sum(float(p.initial_value or 0) for p in active_positions)

    # ROI Calculation: ((realized_pnl + unrealized_pnl) / total_investment) * 100
    unrealized_pnl = sum(float(p.cash_pnl or 0) for p in active_positions)
    
    # Priority for total_pnl: 
    # 1. Calculated (Realized + Unrealized) - most reliable based on our DB
    # 2. Agg metrics (fallback)
    total_pnl_calculated = realized_pnl_total + unrealized_pnl
    total_pnl = total_pnl_calculated
    
    roi = (total_pnl / total_investment * 100) if total_investment > 0 else 0.0

    # Win Rate from closed positions
    total_closed = len(closed_positions)
    wins = sum(1 for cp in closed_positions if (cp.realized_pnl or 0) > 0)
    win_rate = (wins / total_closed * 100) if total_closed > 0 else 0.0
    
    # Construct Response Objects matching Frontend Expectations
    
    # ProfileStatsResponse
    profile_data = {
        "username": username,
        "trades": profile_stats.trades if profile_stats else len(closed_positions),
        "largestWin": largest_win,
        "views": profile_stats.views if profile_stats else 0,
        "joinDate": profile_stats.join_date if profile_stats and profile_stats.join_date else None,
    }
    
    # UserLeaderboardData
    leaderboard_data = {
        "address": wallet_address,
        "userName": username,
        "profileImage": trader.profile_image if trader else None,
        "vol": total_investment,
        "pnl": total_pnl,
        "rank": 0,
        "verifiedBadge": False,
        "xUsername": None
    }
    
    # PortfolioStats
    portfolio_data = {
        "performance_metrics": {
            "portfolio_value": portfolio_value,
            "total_pnl": total_pnl,
            "realized_pnl": realized_pnl_total,
            "unrealized_pnl": unrealized_pnl,
            "roi": roi,
            "total_investment": total_investment,
            "win_rate": win_rate,
            "worst_loss": worst_loss,
            "max_drawdown": 0.0 # Default value, will be updated if trader_metrics is available
        },
        "positions_summary": {
            "open_positions_count": len(active_positions),
            "closed_positions_count": len(closed_positions)
        }
    }
    
    # TradeHistory (for graph)
    trade_history_data = {
        "trades": [
            {"timestamp": int(p.timestamp), "pnl": float(p.pnl)}
            for p in pnl_history
        ]
    }
    
    if not trade_history_data["trades"] and closed_positions:
         trade_history_data["trades"] = [
            {"timestamp": int(cp.timestamp), "pnl": float(cp.realized_pnl or 0)}
            for cp in closed_positions
         ][:20] # Limit fallback trades for graph performance

    # --- Calculate Advanced Scoring Metrics ---
    scoring_metrics = {}
    try:
        # Calculate raw trader metrics using the same function as leaderboard
        trader_metrics = await calculate_trader_metrics_with_time_filter(
            session, wallet_address, period='all'
        )
        
        if trader_metrics:
            # Get PnL median from population (needed for scoring)
            pnl_median = await get_pnl_median_from_population()
            
            # Calculate scores using the same function as leaderboard
            # We need to pass a list with just this trader, but we need population medians
            traders_list = [trader_metrics]
            scoring_result = calculate_scores_and_rank_with_percentiles(
                traders_list,
                pnl_median=pnl_median
            )
            
            if scoring_result.get("traders") and len(scoring_result["traders"]) > 0:
                scored_trader = scoring_result["traders"][0]
                
                # Calculate Custom Win Score (User Request)
                # W_score = 0.5 * W_trade + 0.5 * W_stake
                
                # W_trade = win_rate_percent / 100
                w_trade = scored_trader.get("win_rate", 0.0) / 100.0
                
                # W_stake = winning_stakes / total_stakes
                total_stakes_val = scored_trader.get("total_stakes", 0.0)
                winning_stakes_val = scored_trader.get("winning_stakes", 0.0)
                w_stake = (winning_stakes_val / total_stakes_val) if total_stakes_val > 0 else 0.0
                
                # Combined Score
                win_score_custom = 0.5 * w_trade + 0.5 * w_stake
                
                # Extract all scoring metrics
                scoring_metrics = {
                    "total_pnl": scored_trader.get("total_pnl", 0.0),
                    "roi": scored_trader.get("roi", 0.0),
                    "win_rate": scored_trader.get("win_rate", 0.0),
                    "win_rate_percent": scored_trader.get("win_rate", 0.0),  # Same as win_rate but as percentage
                    "W_shrunk": scored_trader.get("W_shrunk", 0.0),
                    "roi_shrunk": scored_trader.get("roi_shrunk", 0.0),
                    "pnl_shrunk": scored_trader.get("pnl_shrunk", 0.0),
                    "score_win_rate": scored_trader.get("score_win_rate", 0.0),
                    "score_roi": scored_trader.get("score_roi", 0.0),
                    "score_pnl": scored_trader.get("score_pnl", 0.0),
                    "score_risk": scored_trader.get("score_risk", 0.0),
                    "final_score": scored_trader.get("final_score", 0.0),
                    "total_trades": scored_trader.get("total_trades", 0),
                    "total_trades_with_pnl": scored_trader.get("total_trades_with_pnl", 0),
                    "winning_trades": scored_trader.get("winning_trades", 0),
                    "total_stakes": scored_trader.get("total_stakes", 0.0),
                    "winning_stakes": scored_trader.get("winning_stakes", 0.0),
                    "losing_stakes": scored_trader.get("total_stakes", 0.0) - scored_trader.get("winning_stakes", 0.0),
                    "max_stake": scored_trader.get("max_stake", 0.0),
                    "worst_loss": scored_trader.get("worst_loss", 0.0),
                    "max_drawdown": scored_trader.get("max_drawdown", 0.0),
                    "losing_trades": scored_trader.get("total_trades_with_pnl", 0) - scored_trader.get("winning_trades", 0),
                    # New Custom Metrics
                    "w_trade": round(w_trade, 4),
                    "w_stake": round(w_stake, 4),
                    "win_score_blended": round(win_score_custom, 4),
                    "stake_volatility": scored_trader.get("stake_volatility", 0.0),
                }
                
                # Calculate Confidence Score based on number of trades
                num_predictions = scored_trader.get("total_trades_with_pnl", 0)
                confidence_details = calculate_confidence_with_details(num_predictions)
                
                # Add confidence metrics to scoring_metrics
                scoring_metrics.update({
                    "confidence_score": confidence_details["confidence_score"],
                    "confidence_percent": confidence_details["confidence_percent"],
                    "confidence_level": confidence_details["confidence_level"],
                })
    except Exception as e:
        # If scoring calculation fails, use basic metrics
        import traceback
        print(f"Error calculating scoring metrics: {e}")
        print(traceback.format_exc())
        
        # Fallback calculation if possible
        try:
             # Basic estimates from available local variables if fallback
             w_trade_fallback = win_rate / 100.0 if 'win_rate' in locals() else 0.0
             # We might not have total_stakes available easily here without iterating again, 
             # but we can try from closed_positions if we want a better fallback.
             # For now, keep it simple.
             win_score_fallback = 0.5 * w_trade_fallback # Assuming w_stake is 0 if unknown
        except:
             win_score_fallback = 0.0

        scoring_metrics = {
            "total_pnl": total_pnl,
            "roi": roi,
            "win_rate": win_rate,
            "win_rate_percent": win_rate,
            "total_trades": len(set(cp.condition_id for cp in closed_positions)) + len(set(p.condition_id for p in active_positions)),
            "win_score_blended": 0.0 # Default failure
        }

    # --- Calculate Winning Streaks ---
    longest_streak = 0
    current_streak = 0
    total_wins = 0
    total_losses = 0
    
    try:
        # Sort closed positions by timestamp (oldest first)
        # Handle cases where timestamp might be missing or None
        sorted_closed = sorted(closed_positions, key=lambda cp: cp.timestamp or 0)
        
        # Reset counters
        longest_streak = 0
        current_streak = 0
        total_wins = 0
        total_losses = 0
        
        for cp in sorted_closed:
            pnl = float(cp.realized_pnl or 0)
            if pnl > 0:
                # Winning trade
                total_wins += 1
                current_streak += 1
                longest_streak = max(longest_streak, current_streak)
            else:
                # Losing trade (pnl <= 0 counts as loss/streak breaker)
                total_losses += 1
                current_streak = 0

        # Override with scoring_metrics if available and different (should be rare)
        if scoring_metrics and "winning_trades" in scoring_metrics:
            total_wins = scoring_metrics["winning_trades"]
            total_losses = scoring_metrics.get("losing_trades", total_losses)
    except Exception as e:
        print(f"Error calculating streaks: {e}")
    
    # --- Calculate Rewards Earned ---
    rewards_earned = 0.0
    try:
        for activity in activities:
            if activity.type == "REWARD":
                rewards_earned += float(activity.usdc_size or 0)
    except Exception as e:
        print(f"Error calculating rewards: {e}")
    
    # --- Calculate Total Volume ---
    # optimization: Prefer official Leaderboard API volume (fast & accurate).
    # If missing, fallback to summing Closed + Active positions (which are fetched fully).
    # Do NOT rely on 'all_trades' for volume sum anymore, as we now Limit trades to 1000 for speed.
    total_volume = 0.0
    
    if leaderboard_data and leaderboard_data.get("volume", 0) > 0:
        total_volume = float(leaderboard_data.get("volume"))
    else:
        try:
            # Fallback: Sum Closed + Active Positions (Full History)
            for cp in closed_positions:
                stake = float(cp.total_bought or 0) * float(cp.avg_price or 0)
                total_volume += stake
            
            for pos in active_positions:
                stake = float(pos.initial_value or 0)
                total_volume += stake
                
            # Note: We skip 'all_trades' here because it's now truncated (1000 items).
            # Using partial trades list would under-report volume. 
            # Positions data is full history (limit=None), so it's the better fallback.
        except Exception as e:
            print(f"Error calculating total volume fallback: {e}")
            total_volume = float(agg_metrics.total_volume) if agg_metrics and agg_metrics.total_volume else total_investment

    
        # --- Calculate Detailed Market Distribution ---
    # Moved to separate endpoint /dashboard/market-distribution
    market_distribution = []
    primary_edge = "See detailed distribution tab"
    
    # --- Calculate Profit Trend (Last 7 Days) ---
    profit_trend = []
    try:
        from datetime import datetime, timedelta
        
        # Get last 7 days
        today = datetime.utcnow()
        days_data = {}
        
        # Initialize all 7 days with 0 profit
        for i in range(7):
            day = today - timedelta(days=6-i)
            day_key = day.strftime("%Y-%m-%d")
            days_data[day_key] = {
                "date": day.strftime("%a"),  # Mon, Tue, etc.
                "full_date": day_key,
                "profit": 0.0
            }
        
        # Aggregate PnL by day from closed positions
        for cp in closed_positions:
            if cp.timestamp:
                # Convert timestamp to date
                trade_date = datetime.fromtimestamp(cp.timestamp)
                day_key = trade_date.strftime("%Y-%m-%d")
                
                # Check if within last 7 days
                if day_key in days_data:
                    days_data[day_key]["profit"] += float(cp.realized_pnl or 0)
        
        # Convert to list and calculate cumulative profit
        cumulative_profit = 0.0
        for day_key in sorted(days_data.keys()):
            day_data = days_data[day_key]
            cumulative_profit += day_data["profit"]
            profit_trend.append({
                "day": day_data["date"],
                "date": day_data["full_date"],
                "profit": round(day_data["profit"], 2),
                "cumulative_profit": round(cumulative_profit, 2)
            })
    except Exception as e:
        import traceback
        print(f"Error calculating profit trend: {e}")
        print(traceback.format_exc())
        profit_trend = []

    # --- Total Number of Trades ---
    total_trades_count = len(all_trades) if all_trades else 0

    result_data = {
        "profile": profile_data,
        "leaderboard": leaderboard_data,
        "portfolio": portfolio_data,
        "positions": [row_to_dict(p) for p in active_positions],
        "closed_positions": [row_to_dict(cp) for cp in closed_positions],
        "activities": [row_to_dict(a) for a in activities],  # All activities included
        "trade_history": trade_history_data,
        "scoring_metrics": scoring_metrics,  # All calculated scoring metrics
        "market_distribution": market_distribution,  # Market distribution with ROI, Win Rate
        "primary_edge": primary_edge,
        "total_trades": total_trades_count,  # Total number of trades
        "streaks": {
            "longest_streak": trader_metrics.get("streaks", {}).get("longest_streak", 0),
            "current_streak": trader_metrics.get("streaks", {}).get("current_streak", 0),
            "total_wins": trader_metrics.get("streaks", {}).get("total_wins", 0),
            "total_losses": trader_metrics.get("streaks", {}).get("total_losses", 0),
        },
        "rewards_earned": trader_metrics.get("rewards_earned", 0.0),
        "total_volume": total_volume,
        "profit_trend": profit_trend,  # Last 7 days profit trend
        "largest_win": trader_metrics.get("largest_win", 0.0),
    }

    # Save to Cache
    _DASHBOARD_CACHE[wallet_address] = (time.time(), result_data)
    
    return result_data



def _normalize_closed_position(pos: Dict[str, Any]) -> Dict[str, Any]:
    """
    Normalize closed position data from API for frontend display.
    Ensures fields like size, avgPrice, realizedPnl are correctly populated.
    """
    # Create a copy to avoid mutating original
    normalized = pos.copy()
    
    # 1. Size / Total Bought
    # API v1 uses 'totalBought' for the position size usually
    size = pos.get("size")
    if size is None:
        size = pos.get("totalBought") or pos.get("total_bought") or 0.0
    normalized["size"] = float(size)
    
    # 2. Avg Price
    avg_price = pos.get("avgPrice") or pos.get("avg_price")
    if avg_price is None:
        avg_price = 0.0
    normalized["avgPrice"] = float(avg_price)
    normalized["avg_price"] = float(avg_price)

    # 3. Realized PnL
    pnl = pos.get("realizedPnl") or pos.get("realized_pnl") or pos.get("pnl")
    if pnl is None:
        pnl = 0.0
    normalized["realizedPnl"] = float(pnl)
    normalized["realized_pnl"] = float(pnl)
    
    # 4. Exit Price
    # API might not return exitPrice. We can sometimes derive it?
    # realizedPnl = (exitPrice - avgPrice) * size
    # exitPrice = (realizedPnl / size) + avgPrice  (if size != 0)
    exit_price = pos.get("exitPrice") or pos.get("exit_price")
    if exit_price is None:
        if normalized["size"] > 0:
            exit_price = (normalized["realizedPnl"] / normalized["size"]) + normalized["avgPrice"]
        else:
            exit_price = 0.0
            
    normalized["exitPrice"] = float(exit_price)
    normalized["exit_price"] = float(exit_price)
    
    # 5. Timestamp / Date
    timestamp = pos.get("timestamp") or pos.get("closedAt") or pos.get("updatedAt") or pos.get("time")
    if timestamp:
        # If it's a string (ISO format), try to convert to unix timestamp
        if isinstance(timestamp, str):
             try:
                 # minimalistic approach, assuming simple ISO or similar
                 from dateutil import parser
                 dt = parser.parse(timestamp)
                 timestamp = dt.timestamp()
             except:
                 # If parsing fails, leave as is or set to 0?
                 # Frontend handles string dates in new Date(), so maybe leave as string if not parseable?
                 # But our frontend logic prefers number for * 1000.
                 # Let's try to keep it as number if possible.
                 pass
    
    normalized["timestamp"] = timestamp
    # Also ensure created_at is present as fallback
    if "created_at" not in normalized and timestamp:
        normalized["created_at"] = timestamp

    return normalized


# Simple In-Memory Cache for Dashboard Data
# Format: { wallet_address: (timestamp, data_dict) }
_DASHBOARD_CACHE = {}
CACHE_TTL = 120  # Seconds - Increased from 30 to 120 for better performance

# Per-wallet raw data for incremental updates: avoid refetching all positions/closed/activities every time.
# When cache is fresh we fetch only the first page (newest) and merge with this.
_WALLET_RAW_CACHE: Dict[str, Dict[str, Any]] = {}
_WALLET_RAW_CACHE_TTL = 12 * 3600  # 12 hours
_MAX_POSITIONS_CACHED = 500
_MAX_CLOSED_CACHED = 2000


def _position_id(item: Dict) -> str:
    return str(item.get("conditionId") or item.get("condition_id") or item.get("asset") or id(item))


def _closed_position_id(item: Dict) -> str:
    return str(item.get("asset") or item.get("id") or item.get("conditionId") or id(item))


def _merge_by_id(
    new_page: List[Dict],
    cached: List[Dict],
    id_fn,
    max_size: int,
) -> List[Dict]:
    """Merge new page (newest) with cached; by id, new wins. Cap total size."""
    by_id: Dict[str, Dict] = {}
    for item in new_page:
        if isinstance(item, dict):
            by_id[id_fn(item)] = item
    for item in (cached or []):
        if not isinstance(item, dict):
            continue
        k = id_fn(item)
        if k not in by_id:
            by_id[k] = item
    out = list(by_id.values())
    # Keep newest first (new_page order is newest first; then append cached)
    if len(out) > max_size:
        out = out[:max_size]
    return out

# Cache for biggest winners of month (API + scoring enrichment)
_BIGGEST_WINNERS_CACHE: Dict[str, Any] = {}
_BIGGEST_WINNERS_CACHE_TTL = 12 * 3600  # 12 hours when populated by scheduler or file

# Per-period cache for biggest winners with scoring (day, week, all)
_WINNERS_PERIOD_CACHE: Dict[str, Dict[str, Any]] = {}  # { "day": {"ts": ..., "data": [...]}, ... }
_WINNERS_PERIOD_CACHE_TTL = 3600  # 1 hour for non-monthly periods

async def fetch_biggest_winners_month_with_scoring(limit: int = 20, force_refresh: bool = False) -> List[Dict]:
    """
    Fetch top N biggest winners of the month from Polymarket API, then enrich each
    with all-time scoring (final_score, win_rate, stake_yield/roi) from profile-stat.
    Uses in-memory cache (12h TTL). Scheduler refreshes every 12h and persists to file.
    """
    import time
    import asyncio
    now = time.time()
    if not force_refresh and _BIGGEST_WINNERS_CACHE and (now - _BIGGEST_WINNERS_CACHE.get("ts", 0)) < _BIGGEST_WINNERS_CACHE_TTL:
        return _BIGGEST_WINNERS_CACHE.get("data", [])[:limit]
    # On first request with empty cache, try loading from scheduler's persisted file
    if not force_refresh and not _BIGGEST_WINNERS_CACHE.get("data"):
        try:
            from app.services.biggest_winners_scheduler import load_biggest_winners_from_file
            loaded = load_biggest_winners_from_file()
            if loaded:
                _BIGGEST_WINNERS_CACHE["ts"] = now
                _BIGGEST_WINNERS_CACHE["data"] = loaded
                return loaded[:limit]
        except Exception:
            pass

    from app.services.data_fetcher import fetch_biggest_winners_of_month
    winners = await fetch_biggest_winners_of_month(limit=limit)
    if not winners:
        return []

    # Rate limit: 2 concurrent wallets, 2.5s delay between starting each to avoid Polymarket block
    semaphore = asyncio.Semaphore(2)
    RATE_LIMIT_DELAY = 2.5  # seconds between starting each wallet fetch

    from app.services.data_fetcher import fetch_leaderboard_stats

    async def scoring_for_wallet(wallet: str, index: int) -> Dict[str, Any]:
        await asyncio.sleep(index * RATE_LIMIT_DELAY)  # Stagger start to avoid burst
        async with semaphore:
            try:
                # Fetch monthly PnL explicitly (leaderboard list can return wrong/all-time pnl for month column)
                monthly_stats = await fetch_leaderboard_stats(wallet, time_period="month", order_by="PNL")
                monthly_pnl = monthly_stats.get("pnl")
                if monthly_pnl is not None:
                    monthly_pnl = float(monthly_pnl)

                data = await asyncio.wait_for(
                    get_profile_stat_data(wallet, force_refresh=True, skip_trades=True),
                    timeout=90.0,  # Allow full fetch of all positions (no limit)
                )
                metrics = data.get("scoring_metrics") or data.get("metrics") or {}
                profile = data.get("profile") or {}
                profile_image = profile.get("profileImage")
                # All-time PnL from leaderboard (official) when available
                leaderboard = data.get("leaderboard") or {}
                all_time_pnl = metrics.get("total_pnl") or leaderboard.get("pnl")
                if all_time_pnl is not None:
                    all_time_pnl = float(all_time_pnl)
                return {
                    "final_score": metrics.get("final_score"),
                    "win_rate": metrics.get("win_rate"),
                    "roi": metrics.get("roi"),
                    "profileImage": profile_image,
                    "all_time_pnl": all_time_pnl,
                    "monthly_pnl": monthly_pnl,
                }
            except Exception:
                return {"final_score": None, "win_rate": None, "roi": None, "profileImage": None, "all_time_pnl": None, "monthly_pnl": None}

    tasks = [scoring_for_wallet(w.get("user") or "", i) for i, w in enumerate(winners)]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    enriched: List[Dict] = []
    for i, w in enumerate(winners):
        sc = results[i] if not isinstance(results[i], BaseException) else {}
        if isinstance(results[i], BaseException):
            sc = {}
        # Prefer profileImage from userData API; monthly PnL from explicit leaderboard timePeriod=month
        profile_image = sc.get("profileImage") or w.get("profileImage")
        monthly_pnl = sc.get("monthly_pnl")
        if monthly_pnl is None:
            monthly_pnl = float(w.get("pnl", 0.0))
        else:
            monthly_pnl = float(monthly_pnl)
        all_time_pnl = sc.get("all_time_pnl")
        enriched.append({
            "user": w.get("user") or "",
            "userName": w.get("userName"),
            "xUsername": w.get("xUsername"),
            "profileImage": profile_image,
            "pnl": monthly_pnl,
            "all_time_pnl": all_time_pnl,
            "vol": float(w.get("vol", 0.0)),
            "rank": w.get("rank") or (i + 1),
            "final_score": sc.get("final_score"),
            "finalScore": sc.get("final_score"),
            "win_rate": sc.get("win_rate"),
            "stake_yield": sc.get("roi"),
        })
    _BIGGEST_WINNERS_CACHE["ts"] = now
    _BIGGEST_WINNERS_CACHE["data"] = enriched

    # Save monthly to DB
    try:
        from app.services.biggest_winners_db import save_winners_to_db
        import asyncio
        await save_winners_to_db("month", enriched)
        print(f"[WINNERS] Saved {len(enriched)} monthly winners to DB")
    except Exception as db_err:
        print(f"[WINNERS] Monthly DB save failed: {db_err}")

    return enriched


_WINNERS_ENRICHING: Dict[str, bool] = {}  # Track in-progress enrichment per period


async def _enrich_winners_background(time_period: str, limit: int = 20, category: str = "overall") -> None:
    """Background task: fetch winners and enrich with scoring, then cache."""
    import time as _time
    import asyncio

    cache_key = f"{time_period}_{category}"
    if _WINNERS_ENRICHING.get(cache_key):
        return  # Already enriching this period+category
    _WINNERS_ENRICHING[cache_key] = True

    try:
        from app.services.data_fetcher import fetch_biggest_winners_by_period

        winners = await fetch_biggest_winners_by_period(time_period=time_period, limit=limit, category=category)
        if not winners:
            return

        # First: cache unenriched data immediately so next request has PnL at least
        unenriched = []
        for i, w in enumerate(winners):
            unenriched.append({
                "user": w.get("user") or "",
                "userName": w.get("userName"),
                "xUsername": w.get("xUsername"),
                "profileImage": w.get("profileImage"),
                "pnl": float(w.get("pnl", 0.0)),
                "all_time_pnl": float(w.get("pnl", 0.0)) if time_period == "all" else None,
                "vol": float(w.get("vol", 0.0)),
                "rank": w.get("rank") or (i + 1),
                "final_score": None, "finalScore": None,
                "win_rate": None, "stake_yield": None,
            })
        # Only set unenriched if cache is completely empty (don't overwrite enriched data)
        if not _WINNERS_PERIOD_CACHE.get(cache_key, {}).get("data"):
            _WINNERS_PERIOD_CACHE[cache_key] = {"ts": _time.time(), "data": unenriched, "enriched": False}

        # For non-overall categories, skip heavy enrichment — just save unenriched to DB
        if category != "overall":
            try:
                from app.services.biggest_winners_db import save_winners_to_db
                saved = await save_winners_to_db(time_period, unenriched, category=category)
                print(f"[WINNERS] Saved {saved} unenriched winners to DB for period={time_period} category={category}")
            except Exception as db_err:
                print(f"[WINNERS] DB save failed: {db_err}")
            _WINNERS_ENRICHING[cache_key] = False
            return

        # Full enrichment only for "overall" category
        SCORING_BATCH = 5

        async def scoring_for_wallet(wallet: str) -> Dict[str, Any]:
            try:
                data = await asyncio.wait_for(
                    get_profile_stat_data(wallet, force_refresh=False, skip_trades=True),
                    timeout=45.0,
                )
                metrics = data.get("scoring_metrics") or {}
                profile = data.get("profile") or {}
                return {
                    "final_score": metrics.get("final_score"),
                    "win_rate": metrics.get("win_rate"),
                    "roi": metrics.get("roi"),
                    "profileImage": profile.get("profileImage"),
                    "all_time_pnl": metrics.get("total_pnl"),
                }
            except Exception:
                return {}

        # Batch enrichment: 5 at a time with pause between batches
        results = []
        for batch_start in range(0, len(winners), SCORING_BATCH):
            batch = winners[batch_start:batch_start + SCORING_BATCH]
            batch_tasks = [scoring_for_wallet(w.get("user") or "") for w in batch]
            batch_results = await asyncio.gather(*batch_tasks, return_exceptions=True)
            results.extend(batch_results)
            done = min(batch_start + SCORING_BATCH, len(winners))
            print(f"[WINNERS] Enriched {done}/{len(winners)} for period={time_period}")
            if batch_start + SCORING_BATCH < len(winners):
                await asyncio.sleep(1.0)

        enriched: List[Dict] = []
        for i, w in enumerate(winners):
            sc = results[i] if not isinstance(results[i], BaseException) else {}
            if isinstance(results[i], BaseException):
                sc = {}
            period_pnl = float(w.get("pnl", 0.0))
            # all_time_pnl: from enrichment, or from Step 1 quick fetch, or period PnL as fallback
            at_pnl = sc.get("all_time_pnl") or unenriched[i].get("all_time_pnl")
            # For "all" period, the period PnL IS all-time PnL
            if at_pnl is None and time_period == "all":
                at_pnl = period_pnl
            enriched.append({
                "user": w.get("user") or "",
                "userName": w.get("userName"),
                "xUsername": w.get("xUsername"),
                "profileImage": sc.get("profileImage") or w.get("profileImage"),
                "pnl": period_pnl,
                "all_time_pnl": at_pnl,
                "vol": float(w.get("vol", 0.0)),
                "rank": w.get("rank") or (i + 1),
                "final_score": sc.get("final_score"),
                "finalScore": sc.get("final_score"),
                "win_rate": sc.get("win_rate"),
                "stake_yield": sc.get("roi"),
            })

        _WINNERS_PERIOD_CACHE[cache_key] = {"ts": _time.time(), "data": enriched, "enriched": True}
        print(f"[WINNERS] Enriched {len(enriched)} winners for period={time_period} category={category}")

        # Save to DB for instant reads on next request
        try:
            from app.services.biggest_winners_db import save_winners_to_db
            saved = await save_winners_to_db(time_period, enriched, category=category)
            print(f"[WINNERS] Saved {saved} to DB for period={time_period} category={category}")
        except Exception as db_err:
            print(f"[WINNERS] DB save failed for period={time_period} category={category}: {db_err}")
    except Exception as e:
        print(f"[WINNERS] Enrichment failed for period={time_period} category={category}: {e}")
    finally:
        _WINNERS_ENRICHING[cache_key] = False


async def fetch_biggest_winners_with_scoring(time_period: str = "month", limit: int = 20, force_refresh: bool = False) -> List[Dict]:
    """
    Fetch top N biggest winners for ANY time period, enriched with scoring.
    Returns cached data instantly. Triggers background enrichment if cache is stale/empty.
    """
    import time as _time
    import asyncio

    # Month: use existing function (backed by scheduler + file cache)
    if time_period == "month":
        return await fetch_biggest_winners_month_with_scoring(limit=limit, force_refresh=force_refresh)

    now = _time.time()
    cached = _WINNERS_PERIOD_CACHE.get(time_period, {})
    cache_age = now - cached.get("ts", 0) if cached else float("inf")
    has_data = bool(cached.get("data"))

    # If cache is fresh, return it
    if has_data and cache_age < _WINNERS_PERIOD_CACHE_TTL and not force_refresh:
        return cached["data"][:limit]

    # If cache is stale or empty, trigger background enrichment
    if not _WINNERS_ENRICHING.get(time_period):
        asyncio.create_task(_enrich_winners_background(time_period, limit))

    # Return whatever we have (may be stale, unenriched, or empty)
    if has_data:
        return cached["data"][:limit]

    # No cache at all — do a quick unenriched fetch so we return something fast
    from app.services.data_fetcher import fetch_biggest_winners_by_period
    winners = await fetch_biggest_winners_by_period(time_period=time_period, limit=limit)
    result = []
    for i, w in enumerate(winners):
        vol = float(w.get("vol", 0.0))
        pnl = float(w.get("pnl", 0.0))
        result.append({
            "user": w.get("user") or "",
            "userName": w.get("userName"),
            "xUsername": w.get("xUsername"),
            "profileImage": w.get("profileImage"),
            "pnl": pnl,
            "all_time_pnl": pnl if time_period == "all" else None,
            "vol": vol,
            "rank": w.get("rank") or (i + 1),
            "final_score": None, "finalScore": None,
            "win_rate": None,
            "stake_yield": (pnl / vol * 100) if vol > 0 else None,
        })
    _WINNERS_PERIOD_CACHE[time_period] = {"ts": now, "data": result, "enriched": False}
    return result


async def get_global_dashboard_stats(session: AsyncSession, period: str = "all") -> Dict[str, Any]:
    """
    Get global dashboard statistics, optionally filtered by time period.
    period: "24h" | "7d" | "30d" | "all" — applies to volume, total traders, and total trades.
    TVL, open interest, total markets are always current snapshot.
    """
    try:
        from app.services.data_fetcher import (
            fetch_markets,
            fetch_leaderboard_total_count,
            fetch_open_interest,
            fetch_volume_and_tvl_from_gamma_events,
            fetch_total_markets_count,
            fetch_total_trades_count,
            _get_cutoff_timestamp_for_period,
        )
        from app.services.leaderboard_storage_service import get_leaderboard_from_db
        from app.db.models import TraderLeaderboard, TraderTrade
        from sqlalchemy import func, select, case

        import asyncio
        period = (period or "all").lower()
        if period not in ("24h", "7d", "30d", "all"):
            period = "all"

        # Biggest winners: only from file (populated by 12 AM job). No live API calls on dashboard.

        total_markets = None

        # Run independent API calls in parallel for faster load (markets limit=300 to reduce Gamma requests)
        DASHBOARD_MARKETS_LIMIT = 300
        if total_markets is not None:
            # Use cached total_markets; skip fetch_total_markets_count
            markets_res, open_interest, api_traders_result = await asyncio.gather(
                fetch_markets(status="active", limit=DASHBOARD_MARKETS_LIMIT),
                fetch_open_interest(),
                fetch_leaderboard_total_count(time_period=period),
                return_exceptions=True,
            )
        else:
            markets_res, total_markets_res, open_interest, api_traders_result = await asyncio.gather(
                fetch_markets(status="active", limit=DASHBOARD_MARKETS_LIMIT),
                fetch_total_markets_count(include_resolved=False),
                fetch_open_interest(),
                fetch_leaderboard_total_count(time_period=period),
                return_exceptions=True,
            )
            total_markets = total_markets_res if not isinstance(total_markets_res, Exception) else 0
        if isinstance(markets_res, Exception):
            api_markets, pagination = [], {}
        else:
            api_markets, pagination = markets_res
        if isinstance(total_markets, Exception):
            total_markets = 0
        if isinstance(open_interest, Exception):
            open_interest = 0
        if isinstance(api_traders_result, Exception):
            api_traders_result = None

        # Volume: by period (Gamma provides volume24hr, volume1wk, volume1mo per event)
        total_volume = 0.0
        tvl = 0.0
        if period == "24h":
            for m in api_markets:
                total_volume += float(m.get("volume24hr", 0) or 0)
                tvl += float(m.get("liquidity", 0) or 0)
        elif period == "7d":
            for m in api_markets:
                total_volume += float(m.get("volume1wk", 0) or 0)
                tvl += float(m.get("liquidity", 0) or 0)
        elif period == "30d":
            for m in api_markets:
                total_volume += float(m.get("volume1mo", 0) or 0)
                tvl += float(m.get("liquidity", 0) or 0)
        else:
            for m in api_markets:
                total_volume += float(m.get("volume", 0) or 0)
                tvl += float(m.get("liquidity", 0) or 0)

        if total_volume == 0 and len(api_markets) == 0:
            total_volume, tvl, _ = await fetch_volume_and_tvl_from_gamma_events(limit=500)

        if open_interest == 0:
            open_interest = sum(float(m.get("openInterest", 0) or 0) for m in api_markets)

        # Total traders
        total_traders = 0
        total_traders_source = "db"
        if api_traders_result is not None and api_traders_result >= 0:
            total_traders = api_traders_result
            total_traders_source = "api"
        if total_traders_source == "db":
            stmt = select(func.count(TraderLeaderboard.id))
            result = await session.execute(stmt)
            total_traders = result.scalar() or 0

        # 3. Total trades: for "all" prefer DB so count is not capped by API (~4k); for 24h/7d/30d try API then DB
        total_trades = 0
        total_buys = 0
        total_sells = 0
        total_trades_source = "db"
        cutoff = _get_cutoff_timestamp_for_period(period)

        if period == "all":
            # All-time: use DB count (uncapped). Only call API if DB has no trades.
            if cutoff:
                stmt = select(
                    func.count(TraderTrade.id),
                    func.sum(case((TraderTrade.side == 'BUY', 1), else_=0)),
                    func.sum(case((TraderTrade.side == 'SELL', 1), else_=0))
                ).where(TraderTrade.timestamp >= cutoff)
            else:
                stmt = select(
                    func.count(TraderTrade.id),
                    func.sum(case((TraderTrade.side == 'BUY', 1), else_=0)),
                    func.sum(case((TraderTrade.side == 'SELL', 1), else_=0))
                )
            result = await session.execute(stmt)
            trade_stats = result.first()
            total_trades = trade_stats[0] or 0
            total_buys = trade_stats[1] or 0
            total_sells = trade_stats[2] or 0
            if total_trades == 0:
                try:
                    api_trades = await fetch_total_trades_count(period=period)
                    if api_trades is not None:
                        total_trades, total_buys, total_sells = api_trades
                        total_trades_source = "api"
                except Exception:
                    pass
        else:
            try:
                api_trades = await fetch_total_trades_count(period=period)
                if api_trades is not None:
                    total_trades, total_buys, total_sells = api_trades
                    total_trades_source = "api"
            except Exception:
                pass
            if total_trades_source == "db":
                if cutoff:
                    stmt = select(
                        func.count(TraderTrade.id),
                        func.sum(case((TraderTrade.side == 'BUY', 1), else_=0)),
                        func.sum(case((TraderTrade.side == 'SELL', 1), else_=0))
                    ).where(TraderTrade.timestamp >= cutoff)
                else:
                    stmt = select(
                        func.count(TraderTrade.id),
                        func.sum(case((TraderTrade.side == 'BUY', 1), else_=0)),
                        func.sum(case((TraderTrade.side == 'SELL', 1), else_=0))
                    )
                result = await session.execute(stmt)
                trade_stats = result.first()
                total_trades = trade_stats[0] or 0
                total_buys = trade_stats[1] or 0
                total_sells = trade_stats[2] or 0

        lp_rewards = 0

        # Biggest winners: stored data only (from scheduler file / in-memory cache). No Polymarket API.
        biggest_winners_month: List[Dict] = []
        try:
            from app.services.biggest_winners_scheduler import get_stored_biggest_winners
            biggest_winners_month = get_stored_biggest_winners(limit=3000)
            if not biggest_winners_month and _BIGGEST_WINNERS_CACHE.get("data"):
                biggest_winners_month = (_BIGGEST_WINNERS_CACHE["data"] or [])[:20]
        except Exception:
            pass

        top_performers: List[Dict] = []
        try:
            db_performers = await get_leaderboard_from_db(
                session, limit=10, offset=0, sort_by="final_score", sort_desc=True
            )
            for e in db_performers:
                top_performers.append({
                    "proxyAddress": e.get("wallet_address", ""),
                    "name": e.get("name"),
                    "pseudonym": e.get("pseudonym"),
                    "profileImage": e.get("profile_image"),
                    "finalScore": e.get("final_score", 0.0),
                    "rankingTag": "By final score",
                })
        except Exception:
            pass
        biggest_winner_month = biggest_winners_month[0] if biggest_winners_month else None

        return {
            "period": period,
            "biggest_winner_month": biggest_winner_month,
            "biggest_winners_month": biggest_winners_month,
            "top_performers": top_performers,
            "total_volume": f"${total_volume:,.2f}",
            "tvl": f"${tvl:,.2f}",
            "open_interest": f"${open_interest:,.2f}",
            "markets_volume": f"${total_volume:,.2f}",
            "total_markets": str(total_markets),
            "total_traders": str(total_traders),
            "total_traders_source": total_traders_source,
            "lp_rewards": f"${lp_rewards:,.2f}",
            "total_trades": str(total_trades),
            "total_trades_source": total_trades_source,
            "total_buys": str(total_buys),
            "total_sells": str(total_sells),
        }
        
    except Exception as e:
        import traceback
        print(f"Error fetching global dashboard stats: {e}")
        traceback.print_exc()
        return {
            "period": "all",
            "biggest_winner_month": None,
            "biggest_winners_month": [],
            "top_performers": [],
            "total_volume": "Error",
            "tvl": "Error",
            "open_interest": "Error",
            "markets_volume": "Error",
            "total_markets": "0",
            "total_traders": "0",
            "total_traders_source": "db",
            "lp_rewards": "0",
            "total_trades": "0",
            "total_trades_source": "db",
            "total_buys": "0",
            "total_sells": "0",
        }


async def get_profile_stat_data(wallet_address: str, force_refresh: bool = False, skip_trades: bool = False) -> Dict[str, Any]:
    """
    Aggregate ALL necessary data for the wallet profile stats by fetching directly from Polymarket APIs.
    Bypasses the local database. Results are cached (Redis, with in-memory fallback) for
    settings.CACHE_TTL_PROFILE_STAT seconds; pass force_refresh=True to bypass + refresh.

    Args:
        wallet_address: Wallet address to fetch data for
        force_refresh: Skip the cache and recompute (then overwrite the cached value)
        skip_trades: Skip fetching trade history (for initial load performance)
    """
    import asyncio
    from app.core.cache import cache_get_json, cache_set_json
    from app.core.config import settings
    from app.services.data_fetcher import (
        fetch_positions_for_wallet,
        fetch_closed_positions,
        fetch_user_activity,
        fetch_user_trades,
        fetch_user_pnl,
        fetch_profile_stats,
        fetch_portfolio_value,
        fetch_leaderboard_stats,
        fetch_user_traded_count,
        fetch_user_profile_data_v2,
        fetch_traders_from_leaderboard,
        fetch_wallet_address_from_profile_page,
    )

    # Cache: profile-stat is the heaviest endpoint (9 Polymarket calls, up to 90s).
    # Key by wallet + skip_trades since the two variants return different payloads.
    _cache_key = f"profilestat:{wallet_address.lower()}:{int(bool(skip_trades))}"
    if not force_refresh:
        _cached = await cache_get_json(_cache_key)
        if _cached is not None:
            return _cached

    # No limit: fetch all closed positions in parallel for full scoring and market distribution.
    tasks = {
        "positions": fetch_positions_for_wallet(wallet_address, max_positions=(settings.CLOSED_POSITIONS_CAP or None)),
        "closed_positions": fetch_closed_positions(wallet_address, limit=None, max_positions=(settings.CLOSED_POSITIONS_CAP or None)),
        "user_pnl": fetch_user_pnl(wallet_address),
        "profile": fetch_profile_stats(wallet_address),
        "portfolio_value": fetch_portfolio_value(wallet_address),
        "leaderboard": fetch_leaderboard_stats(wallet_address, order_by="VOL"),
        "leaderboard_pnl": fetch_leaderboard_stats(wallet_address, order_by="PNL"),
        "traded_count": fetch_user_traded_count(wallet_address),
        "profile_v2": fetch_user_profile_data_v2(wallet_address),
    }
    if not skip_trades:
        tasks["trades"] = fetch_user_trades(wallet_address, limit=10)
    



    import time
    t0 = time.time()
    # Timeout: 90s for full fetch (all positions) so we get complete PnL; caller can use shorter
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*tasks.values(), return_exceptions=True),
            timeout=90.0
        )
    except asyncio.TimeoutError:
        print(f"⚠️ [TIMEOUT] Dashboard fetch exceeded 90s timeout for {wallet_address}")
        # Return partial results with defaults
        results = [Exception("Timeout")] * len(tasks)
    t1 = time.time()
    print(f"⏱️ [TIMING] Dashboard parallel fetch took {round(t1 - t0, 3)}s")
    
    # Log individual task times if possible (future improvement) or just inspect total
    
    f = dict(zip(tasks.keys(), results))
    
    # Check for exceptions and handle timeouts
    for key, res in f.items():
        if isinstance(res, Exception):
            print(f"⚠️ Error fetching {key}: {res}")
            # Set default empty values for failed fetches
            if key == "positions":
                f[key] = []
            elif key == "closed_positions":
                f[key] = []
            elif key == "trades":
                f[key] = []
            elif key == "activities":
                f[key] = []
            elif key == "user_pnl":
                f[key] = []
            elif key in ["profile", "leaderboard", "leaderboard_pnl", "profile_v2"]:
                f[key] = {}
            elif key in ["portfolio_value", "traded_count"]:
                f[key] = 0

    # Optimization: Reconstruct "activities" for Trade History using "trades" data
    # This avoids the heavy fetch_user_activity call while keeping the Trade History tab functional.
    # The "Activity" tab will only show Trades (no rewards/redeems) which is acceptable for speed.
    activities_from_trades = []
    trades_data = f.get("trades", []) or []
    
    for t in trades_data:
        # Map trade object to activity schema expected by frontend
        # Schema: type, title, side, size, price, timestamp, transactionHash
        act = {
            "type": "TRADE",
            "title": t.get("title") or t.get("market_slug") or "Market",
            "slug": t.get("market_slug"),
            "side": t.get("side"),
            "size": t.get("size"),
            "usdcSize": float(t.get("size") or 0) * float(t.get("price") or 0), # Approx value
            "usdc_size": float(t.get("size") or 0) * float(t.get("price") or 0),
            "price": t.get("price"),
            "timestamp": t.get("timestamp"),
            "transactionHash": t.get("match_id") or t.get("transactionHash") or "", 
            "transaction_hash": t.get("match_id") or t.get("transactionHash") or "",
            "asset": t.get("asset"),
            "outcome": t.get("outcome")
        }
        activities_from_trades.append(act)
        
    f["activities"] = activities_from_trades

    # Helper to handle exceptions
    def safe_get(key, default=[]):
        val = f.get(key)
        return val if not isinstance(val, Exception) and val is not None else default

    active_positions = safe_get("positions", [])
    closed_positions = safe_get("closed_positions", [])
    activities = safe_get("activities", [])
    trades_list = safe_get("trades", [])
    user_pnl = safe_get("user_pnl", [])
    profile_stats = safe_get("profile", {})
    portfolio_value = safe_get("portfolio_value", 0.0)
    leaderboard_stats = safe_get("leaderboard", {})
    leaderboard_pnl_stats = safe_get("leaderboard_pnl", {})
    traded_count = safe_get("traded_count", 0)
    profile_v2 = safe_get("profile_v2", {})

    # 1.5. Check for resolved positions in active positions and move them to closed
    actual_active_positions = []
    newly_closed_positions = []
    
    # Execute checks using heuristic (No external API calls)
    # User heuristic: if curPrice is 0 or currentValue is 0, the market is resolved/closed.
    for pos in active_positions:
        # Normalize keys (fill snake_case from camelCase)
        pos["avg_price"] = float(pos.get("avgPrice") or pos.get("avg_price") or 0)
        pos["cur_price"] = float(pos.get("curPrice") or pos.get("cur_price") or 0)
        pos["initial_value"] = float(pos.get("initialValue") or pos.get("initial_value") or 0)
        pos["current_value"] = float(pos.get("currentValue") or pos.get("current_value") or 0)
        pos["cash_pnl"] = float(pos.get("cashPnl") or pos.get("cash_pnl") or 0)
        pos["percent_pnl"] = float(pos.get("percentPnl") or pos.get("percent_pnl") or 0)
        pos["realized_pnl"] = float(pos.get("realizedPnl") or pos.get("realized_pnl") or 0)
        pos["total_bought"] = float(pos.get("totalBought") or pos.get("total_bought") or 0)
        
        cur_price = pos["cur_price"]
        current_value = pos["current_value"]
        
        # Check if market is resolved based on heuristic
        # If curPrice is 0 (or currentValue is 0), then market is closed
        if cur_price == 0 or current_value == 0:
            # Position is resolved! Move to closed
            
            # Use current metrics for final PnL
            avg_price = pos["avg_price"]
            size = float(pos.get("size") or pos["total_bought"] or 0)
            
            # If curPrice is 0, we assume the final price/payout is 0 (Loss)
            final_price = 0.0 
            
            realized_pnl = (final_price - avg_price) * size
            
            # Create a closed position object
            cp = pos.copy()
            cp["realizedPnl"] = realized_pnl
            cp["realized_pnl"] = realized_pnl
            cp["curPrice"] = final_price
            cp["cur_price"] = final_price
            cp["resolved"] = True
            
            newly_closed_positions.append(cp)
        else:
            actual_active_positions.append(pos)
            
    active_positions = actual_active_positions
    closed_positions = newly_closed_positions + closed_positions

    # Username Fallback
    username = profile_stats.get("username") if profile_stats else "Unknown"
    if (not username or username == "Unknown") and activities:
        for a in activities:
            if a.get("name"):
                username = a.get("name")
                break
            if a.get("pseudonym"):
                username = a.get("pseudonym")
                break

    # 2. Advanced Performance Calculations (Shared Logic)
    # This ensures live results match the backend/leaderboard logic exactly.
    trader_metrics = process_trader_data_points(
        wallet_address,
        trades_list,
        active_positions,
        activities,
        closed_positions,
        {"name": username}
    )

    # total_trades / total_trades_with_pnl = the positions we ACTUALLY scored — the
    # denominator for win_rate and the scoring inputs. Must NOT be Polymarket's lifetime
    # trade count (often >> positions) or it would wreck win_rate (170 wins / 78,104).
    # (Previously this max()'d in profile_stats["trades"], but that endpoint is blocked on
    # the server and returns the lifetime count on the laptop — inconsistent. Use positions.)
    position_based_count = len(closed_positions) + len(active_positions)
    if position_based_count > 0:
        trader_metrics["total_trades"] = position_based_count
        trader_metrics["total_trades_with_pnl"] = position_based_count

    # Polymarket's lifetime "Predictions" count (data-api /traded) — DISPLAY ONLY. The exact
    # number shown on the trader's Polymarket profile. Never fed into scoring or win_rate;
    # surfaced as scoring_metrics["predictions"] for the UI.
    polymarket_predictions = int(traded_count) if traded_count else position_based_count

    # Override PnL and volume with official Polymarket leaderboard values BEFORE scoring
    # so that final_score, ROI, and the displayed metrics all use the same source of truth.
    _official_rank = leaderboard_stats.get("rank", 0)
    _official_pnl = leaderboard_stats.get("pnl", 0.0)
    _official_vol = leaderboard_stats.get("volume", 0.0)
    _use_official = (_official_rank and _official_rank > 0) or (abs(_official_vol) > 0)
    if _use_official:
        trader_metrics["total_pnl"] = _official_pnl
        trader_metrics["total_volume"] = _official_vol
        if _official_vol > 0:
            trader_metrics["roi"] = (_official_pnl / _official_vol) * 100.0

    # Calculate Scores using Population Medians for consistency
    pnl_median = await get_pnl_median_from_population()
    scoring_result = calculate_scores_and_rank_with_percentiles(
        [trader_metrics],
        pnl_median=pnl_median
    )
    
    scored_trader = scoring_result["traders"][0] if scoring_result.get("traders") else trader_metrics
    
    # Custom Blended Win Score
    w_trade = scored_trader.get("win_rate", 0.0) / 100.0
    total_stakes_val = scored_trader.get("total_stakes", 0.0)
    winning_stakes_val = scored_trader.get("winning_stakes", 0.0)
    w_stake = (winning_stakes_val / total_stakes_val) if total_stakes_val > 0 else 0.0
    win_score_blended = 0.5 * w_trade + 0.5 * w_stake

    try:
        # Explicitly calculate PnL breakdowns for Live Dashboard
        # Support both camelCase (API) and snake_case (Internal)
        
        if active_positions:
            pass
        if closed_positions:
            pass

        unrealized_pnl = sum(float(p.get("cashPnl") or p.get("cash_pnl") or 0) for p in (active_positions or []))
        realized_pnl = sum(float(cp.get("realizedPnl") or cp.get("realized_pnl") or 0) for cp in (closed_positions or []))
        # Total gains (sum of positive realized PnL) and total losses (sum of absolute negative realized PnL) for dashboard
        total_gains = 0.0
        total_losses = 0.0
        for cp in (closed_positions or []):
            pnl = float(cp.get("realizedPnl") or cp.get("realized_pnl") or 0)
            if pnl > 0:
                total_gains += pnl
            elif pnl < 0:
                total_losses += abs(pnl)
        
        # Calculate Max Stake from active and closed
        max_stake = 0.0
        for p in (active_positions or []):
            # Check initialValue or initial_value
            stake = float(p.get("initialValue") or p.get("initial_value") or 0)
            if stake > max_stake:
                max_stake = stake
        
        for cp in (closed_positions or []):
             # Check for size/avgPrice variants
             size = float(cp.get("totalBought") or cp.get("total_bought") or cp.get("size") or 0)
             price = float(cp.get("avgPrice") or cp.get("avg_price") or 0)
             stake = size * price
             
             if stake > max_stake:
                 max_stake = stake

        # Winning vs Losing Stakes
        winning_stakes = scored_trader.get("winning_stakes", 0.0)
        total_stakes = scored_trader.get("total_stakes", 0.0)
        losing_stakes = total_stakes - winning_stakes
    except Exception as e:
        print(f"Error calculating detailed metrics: {e}")
        import traceback
        print(traceback.format_exc())
        unrealized_pnl = 0.0
        realized_pnl = 0.0
        total_gains = 0.0
        total_losses = 0.0
        max_stake = 0.0
        winning_stakes = 0.0
        losing_stakes = 0.0


    # Confidence Score
    num_predictions = scored_trader.get("total_trades_with_pnl", 0)
    confidence_details = calculate_confidence_with_details(num_predictions)

    scoring_metrics = {
        "total_pnl": scored_trader.get("total_pnl", 0.0),
        "roi": scored_trader.get("roi", 0.0),
        "win_rate": scored_trader.get("win_rate", 0.0),
        "win_rate_percent": scored_trader.get("win_rate", 0.0),
        "score_win_rate": scored_trader.get("score_win_rate", 0.0),
        "score_roi": scored_trader.get("score_roi", 0.0),
        "score_pnl": scored_trader.get("score_pnl", 0.0),
        "score_risk": scored_trader.get("risk_score", scored_trader.get("score_risk", 0.0) / 100.0),
        "risk_components": scored_trader.get("risk_components", {}),
        "final_score": scored_trader.get("final_score", 0.0),
        "total_trades": max(scored_trader.get("total_trades_with_pnl", 0), scored_trader.get("total_trades", 0)),
        # Lifetime predictions from Polymarket's /traded API — DISPLAY ONLY (matches the
        # "Predictions" number on the Polymarket profile). Not used in any score.
        "predictions": polymarket_predictions,
        "total_trades_with_pnl": scored_trader.get("total_trades_with_pnl", 0),
        "winning_trades": scored_trader.get("winning_trades", 0),
        "losing_trades": scored_trader.get("streaks", {}).get("total_losses", 0) or scored_trader.get("losing_trades", 0),
        "total_stakes": scored_trader.get("total_stakes", 0.0),
        "winning_stakes": scored_trader.get("winning_stakes", 0.0),
        "worst_loss": scored_trader.get("worst_loss", 0.0),
        "largest_win": trader_metrics.get("largest_win", 0.0),
        "max_drawdown": scored_trader.get("max_drawdown", 0.0),
        "stake_volatility": scored_trader.get("stake_volatility", 0.0),
        "buy_volume": trader_metrics.get("buy_volume", 0.0),
        "sell_volume": trader_metrics.get("sell_volume", 0.0),
        "total_volume": trader_metrics.get("buy_volume", 0.0) + trader_metrics.get("sell_volume", 0.0),
        "confidence_score": confidence_details["confidence_score"],
        "win_score_blended": win_score_blended,
        "streaks": trader_metrics.get("streaks", {
            "longest_streak": 0,
            "current_streak": 0,
            "total_wins": 0,
            "total_losses": 0
        }),
        # Detailed Metrics for Dashboard
        "unrealized_pnl": unrealized_pnl,
        "realized_pnl": realized_pnl,
        "max_stake": max_stake,
        "volume_rank": leaderboard_stats.get("rank"),
        "pnl_rank": leaderboard_pnl_stats.get("rank"),
        "winning_stakes": winning_stakes,
        "losing_stakes": losing_stakes,
        "w_trade": w_trade,
        "w_stake": w_stake,
        "stake_weighted_win_rate": w_stake * 100.0,  # Convert to percentage
        "open_positions": len(active_positions),
        "closed_positions": len(closed_positions),
        "total_gains": total_gains,
        "total_losses": total_losses,
    }

    # Sync display metrics with the official values already used for scoring.
    # _use_official/_official_pnl/_official_vol were set above before calculate_scores_and_rank_with_percentiles.
    official_rank = _official_rank
    if _use_official:
        scoring_metrics["total_pnl"] = _official_pnl
        scoring_metrics["total_volume"] = _official_vol
        scoring_metrics["buy_volume"] = _official_vol
        if _official_vol > 0:
            scoring_metrics["roi"] = (_official_pnl / _official_vol) * 100.0

    # total_trades stays the POSITION-BASED count we actually scored (set above). The
    # Polymarket lifetime trade count lives in scoring_metrics["predictions"] (display
    # only) so it never inflates the win_rate denominator or the scoring inputs.

    # Tag rules: only when predictions < 30, by PnL tier (see user_tags.py)
    num_predictions = scoring_metrics.get("total_trades", 0) or 0
    total_pnl = scoring_metrics.get("total_pnl", 0.0) or 0.0
    user_tag = calculate_user_tag(float(total_pnl), int(num_predictions))
    if user_tag:
        scoring_metrics["user_tag"] = user_tag

    # Update username and profile image from official userData API
    username = profile_v2.get("name") or profile_v2.get("pseudonym") or username
    profile_image = profile_v2.get("profileImage") or (profile_stats.get("profileImage") if profile_stats else None)

    # Categorize positions using our fast categorization function (no API calls needed)
    # This is much faster than fetching market data for each position
    for pos in active_positions:
        title = pos.get("title") or ""
        slug = pos.get("slug") or pos.get("market_slug") or ""
        pos["category"] = categorize_market(title, slug)
    
    for pos in closed_positions:
        title = pos.get("title") or ""
        slug = pos.get("slug") or pos.get("market_slug") or ""
        pos["category"] = categorize_market(title, slug)

    # Calculate market distribution for Live Dashboard logic
    market_distribution, primary_edge = calculate_market_distribution(active_positions, closed_positions)

    # Data origin: all profile-stat data is from Polymarket APIs (no placeholder/mock)
    data_origin = {
        "live": True,
        "sources": [
            "Polymarket Data API (positions, closed positions)",
            "Polymarket User PnL API (portfolio performance graph)",
            "Polymarket Profile API",
            "Polymarket Portfolio Value API",
        ],
    }

    out = {
        "profile": {
            "username": username,
            "trades": scoring_metrics["total_trades"],
            "largestWin": scoring_metrics["largest_win"],
            "views": profile_stats.get("views", 0),
            "joinDate": profile_stats.get("joinDate"),
            "profileImage": profile_image
        },
        "leaderboard": {
            "address": wallet_address,
            "userName": username,
            "vol": scoring_metrics["total_volume"],
            "pnl": scoring_metrics["total_pnl"],
            "rank": official_rank
        },
        "portfolio": {
            "performance_metrics": scoring_metrics,
            "positions_summary": {
                "open_positions_count": len(active_positions),
                "closed_positions_count": len(closed_positions),
                "current_value": portfolio_value
            }
        },
        "scoring_metrics": scoring_metrics,
        "positions": active_positions,
        "closed_positions": [_normalize_closed_position(cp) for cp in closed_positions],
        "activities": activities,
        "trade_history": {
            "trades": user_pnl
        },
        "streaks": scoring_metrics["streaks"],
        "rewards_earned": trader_metrics.get("rewards_earned", 0.0),
        "total_volume": scoring_metrics["total_volume"],
        "portfolio_value": portfolio_value,
        "market_distribution": market_distribution,
        "primary_edge": primary_edge,
        "data_origin": data_origin,
    }

    # Cache the assembled payload (best-effort; never blocks the response).
    try:
        await cache_set_json(_cache_key, out, settings.CACHE_TTL_PROFILE_STAT)
    except Exception:
        pass

    return out

def _normalize_handle(s: str) -> str:
    """Strip leading @ and return lowercased string for comparison."""
    if not s or not isinstance(s, str):
        return ""
    return s.strip().lstrip("@").lower()


# Source labels for X user resolution (used by search and tests)
RESOLVE_SOURCE_DB = "db"
RESOLVE_SOURCE_LEADERBOARD = "leaderboard"
RESOLVE_SOURCE_PROFILE_PAGE = "profile_page"


def _with_source(info: Dict[str, Any], source: str, return_source: bool) -> Dict[str, Any]:
    """Add resolved_via key when return_source is True (avoids mutating original)."""
    if not return_source:
        return info
    out = dict(info)
    out["resolved_via"] = source
    return out


async def search_user_by_name_in_db(
    session: AsyncSession, search_term: str
) -> Optional[Dict[str, Any]]:
    """
    Look up a user by exact username or pseudonym in polymarket_traders, ProfileStats, or Trade.
    Returns dict with wallet_address, name, pseudonym, profile_image or None.
    """
    if not search_term:
        return None
    # polymarket_traders (from fetch_trader_list.py leaderboard data)
    try:
        stmt = text("""
            SELECT wallet_address, username, pseudonym, profile_image
            FROM polymarket_traders
            WHERE LOWER(TRIM(username)) = :q OR LOWER(TRIM(pseudonym)) = :q
            LIMIT 1
        """)
        result = await session.execute(stmt, {"q": search_term.lower()})
        row = result.first()
        if row:
            return {
                "wallet_address": row[0],
                "name": row[1],
                "pseudonym": row[2],
                "profile_image": row[3],
            }
    except Exception as e:
        print(f"polymarket_traders lookup error: {e}")
        await session.rollback()
    # ProfileStats
    stmt = select(ProfileStats.proxy_address).where(
        ProfileStats.username.isnot(None),
        func.lower(ProfileStats.username) == search_term.lower(),
    ).limit(1)
    result = await session.execute(stmt)
    row = result.first()
    if row:
        return {
            "wallet_address": row[0],
            "name": search_term,
            "pseudonym": None,
            "profile_image": None,
        }
    # Trade.pseudonym
    stmt = select(Trade.proxy_wallet).where(
        func.lower(Trade.pseudonym) == search_term.lower(),
    ).limit(1)
    result = await session.execute(stmt)
    row = result.first()
    if row:
        return {
            "wallet_address": row[0],
            "name": search_term,
            "pseudonym": search_term,
            "profile_image": None,
        }
    return None


async def autocomplete_traders(
    session: AsyncSession, q: str, limit: int = 15
) -> List[Dict[str, Any]]:
    """
    Return matching traders from polymarket_traders for autocomplete.
    Matches username or pseudonym (case-insensitive prefix/substring).
    """
    q = (q or "").strip()
    if len(q) < 2:
        return []
    search = f"%{q}%"
    try:
        stmt = text("""
            SELECT wallet_address, username, pseudonym, profile_image
            FROM polymarket_traders
            WHERE (username IS NOT NULL AND username ILIKE :search)
               OR (pseudonym IS NOT NULL AND pseudonym ILIKE :search)
            ORDER BY
                CASE WHEN username ILIKE :prefix THEN 0 ELSE 1 END,
                username NULLS LAST
            LIMIT :limit
        """)
        result = await session.execute(
            stmt,
            {"search": search, "prefix": f"{q}%", "limit": limit},
        )
        rows = result.fetchall()
        seen = set()
        out = []
        for row in rows:
            addr = row[0]
            if addr in seen:
                continue
            seen.add(addr)
            out.append({
                "wallet_address": addr,
                "username": row[1],
                "pseudonym": row[2],
                "profile_image": row[3],
            })
        return out
    except Exception as e:
        print(f"autocomplete_traders error: {e}")
        await session.rollback()
        return []


async def search_user_by_name(
    session: AsyncSession, query: str, *, return_source: bool = False
) -> Optional[Dict[str, Any]]:
    """
    Search for a user by Polymarket name or X username.
    First checks DB (polymarket_traders, ProfileStats, Trade), then API/leaderboard, then profile page.
    Returns a dict with wallet_address and name/pseudonym, or None if not found.
    When return_source=True, the dict includes "resolved_via": "leaderboard".
    """
    search_term = (query or "").strip()
    if not search_term:
        return None
    if search_term.startswith("@"):
        search_term = search_term[1:]
    
    # Step 0: DB lookup (polymarket_traders, ProfileStats, Trade)
    db_user = await search_user_by_name_in_db(session, search_term)
    if db_user:
        return _with_source(db_user, "database", return_source)
    
    # Step 1: API-only resolution (gamma-api, data-api, leaderboard top 500)
    try:
        from app.services.data_fetcher import resolve_username_via_api_only
        
        wallet_address = await resolve_username_via_api_only(search_term)
        if wallet_address:
            return _with_source({
                "wallet_address": wallet_address,
                "name": search_term,
                "pseudonym": None,
                "profile_image": None,
                "user_id": None
            }, RESOLVE_SOURCE_LEADERBOARD, return_source)
    except Exception as e:
        print(f"Error in API-only user lookup: {e}")

    # Step 2: Fallback – scrape Polymarket profile page (finds users outside the top leaderboard)
    try:
        from app.services.data_fetcher import fetch_wallet_address_from_profile_page
        
        print(f"API-only lookup failed for '{search_term}', trying profile page fallback...")
        wallet_address = await fetch_wallet_address_from_profile_page(search_term)
        if wallet_address:
            return _with_source({
                "wallet_address": wallet_address,
                "name": search_term,
                "pseudonym": None,
                "profile_image": None,
                "user_id": None
            }, RESOLVE_SOURCE_PROFILE_PAGE, return_source)
    except Exception as e:
        print(f"Error in profile page fallback: {e}")

    print(f"Could not resolve user: {search_term}")
    return None

async def enrich_positions_with_categories(positions: List[Dict], closed_positions: List[Dict]) -> None:
    """
    Enrich positions and closed positions with actual Polymarket categories from market tags.
    Modifies the position dictionaries in-place by adding a 'category' field.
    
    Args:
        positions: List of active position dictionaries
        closed_positions: List of closed position dictionaries
    """
    from app.services.data_fetcher import fetch_market_by_slug, get_market_category
    from app.core.constants import DEFAULT_CATEGORY
    import asyncio
    
    # Collect all unique slugs from both active and closed positions
    slugs_to_fetch = set()
    
    for pos in positions:
        slug = pos.get("slug") or pos.get("market_slug")
        if slug:
            slugs_to_fetch.add(slug)
    
    for pos in closed_positions:
        slug = pos.get("slug") or pos.get("market_slug")
        if slug:
            slugs_to_fetch.add(slug)
    
    if not slugs_to_fetch:
        # No slugs to fetch, set all to default category
        for pos in positions:
            pos["category"] = DEFAULT_CATEGORY
        for pos in closed_positions:
            pos["category"] = DEFAULT_CATEGORY
        return
    
    # Fetch all market data in parallel
    print(f"🔍 Fetching market data for {len(slugs_to_fetch)} unique markets to extract categories...")
    
    async def fetch_with_slug(slug: str):
        try:
            market = await fetch_market_by_slug(slug)
            if market:
                category = get_market_category(market)
                return (slug, category)
        except Exception as e:
            print(f"Error fetching market {slug}: {e}")
        return (slug, DEFAULT_CATEGORY)
    
    # Fetch all markets concurrently with semaphore to limit concurrent requests
    # Limit to 10 concurrent requests to avoid rate limiting
    semaphore = asyncio.Semaphore(10)
    
    async def fetch_with_slug_limited(slug: str):
        async with semaphore:
            return await fetch_with_slug(slug)
    
    tasks = [fetch_with_slug_limited(slug) for slug in slugs_to_fetch]
    
    # Add timeout to prevent hanging if there are many markets
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=15.0  # 15 second timeout for category enrichment
        )
    except asyncio.TimeoutError:
        print(f"⚠️ [TIMEOUT] Category enrichment exceeded 15s timeout for {len(slugs_to_fetch)} markets")
        # Return default category for all
        results = [(slug, DEFAULT_CATEGORY) for slug in slugs_to_fetch]
    
    # Build slug -> category mapping
    slug_to_category = {}
    for result in results:
        if isinstance(result, tuple) and len(result) == 2:
            slug, category = result
            slug_to_category[slug] = category
        elif isinstance(result, Exception):
            print(f"Exception during market fetch: {result}")
    
    print(f"✓ Fetched categories for {len(slug_to_category)} markets")
    
    # Enrich active positions
    for pos in positions:
        slug = pos.get("slug") or pos.get("market_slug")
        pos["category"] = slug_to_category.get(slug, DEFAULT_CATEGORY) if slug else DEFAULT_CATEGORY
    
    # Enrich closed positions
    for pos in closed_positions:
        slug = pos.get("slug") or pos.get("market_slug")
        pos["category"] = slug_to_category.get(slug, DEFAULT_CATEGORY) if slug else DEFAULT_CATEGORY


def row_to_dict(row) -> Dict[str, Any]:
    """Convert SQLAlchemy row to dictionary."""
    if hasattr(row, '__dict__'):
        d = {k: v for k, v in row.__dict__.items() if not k.startswith('_')}
        # Convert Decimal to float for JSON serialization
        for key, value in d.items():
            if isinstance(value, Decimal):
                d[key] = float(value)
        return d
    return {}


async def get_market_distribution_api(wallet_address: str) -> Dict[str, Any]:
    """
    Fetch market distribution stats from Polymarket API and calculate win rates from closed positions.
    Combines volume/PnL from Leaderboard API with win/loss statistics from closed positions.
    Fetches all closed positions using parallel processing (no limit).
    """
    from app.services.data_fetcher import fetch_closed_positions
    
    # Fetch category stats from Leaderboard API for volume/PnL
    target_categories = ["politics", "sports", "crypto", "finance", "culture", "mentions", "weather", "economics", "tech"]
    api_stats_map = await fetch_category_stats(wallet_address, target_categories)
    
    # Fetch all closed positions (parallel fetch inside fetch_closed_positions)
    closed_positions = await fetch_closed_positions(wallet_address, limit=None)
    
    # Calculate win/loss stats by category from closed positions
    category_trade_stats = {}
    
    for cp in closed_positions:
        market_title = cp.get("title", "Unknown") or "Unknown"
        market_slug = cp.get("slug", "Unknown") or "Unknown"
        category = categorize_market(market_title, market_slug).lower()
        
        # Get PnL to determine win/loss
        pnl = float(cp.get("realizedPnl") or cp.get("realized_pnl") or cp.get("pnl") or 0)
        
        if category not in category_trade_stats:
            category_trade_stats[category] = {
                "wins": 0,
                "losses": 0,
                "trades": 0,
                "markets": set()
            }
        
        category_trade_stats[category]["trades"] += 1
        category_trade_stats[category]["markets"].add(market_slug)
        
        if pnl > 0:
            category_trade_stats[category]["wins"] += 1
        elif pnl < 0:
            category_trade_stats[category]["losses"] += 1
    
    # Combine API stats with trade stats
    market_distribution = []
    total_capital_api = sum(s["volume"] for s in api_stats_map.values())
    
    for cat, stats in api_stats_map.items():
        vol = stats["volume"]
        pnl = stats["pnl"]
        
        # Get trade stats for this category
        trade_stats = category_trade_stats.get(cat, {"wins": 0, "losses": 0, "trades": 0, "markets": set()})
        
        # Calculate metrics
        roi = (pnl / vol * 100) if vol > 0 else 0.0
        capital_percent = (vol / total_capital_api * 100) if total_capital_api > 0 else 0.0
        win_rate = (trade_stats["wins"] / trade_stats["trades"] * 100) if trade_stats["trades"] > 0 else 0.0
        
        market_distribution.append({
            "category": cat.title(),
            "market": cat.title(),
            "capital": round(vol, 2),
            "capital_percent": round(capital_percent, 2),
            "roi_percent": round(roi, 2),
            "win_rate_percent": round(win_rate, 2),
            "trades_count": trade_stats["trades"],
            "wins": trade_stats["wins"],
            "losses": trade_stats["losses"],
            "total_pnl": round(pnl, 2),
            "risk_score": 0.0,
            "unique_markets": len(trade_stats["markets"])
        })
        
    market_distribution.sort(key=lambda x: x["capital"], reverse=True)
    
    return {"market_distribution": market_distribution}
