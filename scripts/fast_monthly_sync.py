import asyncio
import sys
import os
from sqlalchemy import text
from datetime import datetime
import json

# Add current directory to path
sys.path.append(os.getcwd())

from app.db.session import AsyncSessionLocal
from app.services.leaderboard_service import (
    calculate_trader_metrics_with_time_filter,
    calculate_scores_and_rank
)

async def main():
    print("=" * 80)
    print("🚀 Starting Fast Monthly Leaderboard Sync (Top 50 traders)...")
    print("=" * 80)
    
    try:
        async with AsyncSessionLocal() as session:
            # 1. Get the 50 traders with the most trades currently in the DB
            print("🔍 Finding traders with the most synced data...")
            stmt = text("""
                SELECT id, wallet_address, pseudonym, profile_image 
                FROM trader_leaderboard tl
                JOIN (
                    SELECT trader_id, count(*) as c 
                    FROM trader_trades 
                    GROUP BY trader_id 
                    ORDER BY c DESC 
                    LIMIT 50
                ) tt ON tl.id = tt.trader_id
            """)
            result = await session.execute(stmt)
            traders = []
            for row in result.fetchall():
                traders.append({
                    "id": row[0],
                    "wallet_address": row[1],
                    "pseudonym": row[2],
                    "profile_image": row[3]
                })
            
            if not traders:
                print("❌ No traders with data found.")
                return

            print(f"✅ Found {len(traders)} traders. Calculating 30-day metrics...")
            
            # 2. Calculate metrics
            valid_metrics = []
            for t in traders:
                try:
                    m = await calculate_trader_metrics_with_time_filter(
                        session, t["wallet_address"], period='30d', use_scraped_data=True
                    )
                    if m and m.get('total_trades', 0) > 0:
                        valid_metrics.append(m)
                    else:
                        # If no 30d metrics, skip for this monthly view
                        pass
                except Exception as e:
                    print(f"⚠️ Error calculating for {t['wallet_address']}: {e}")

            if not valid_metrics:
                print("❌ No 30-day metrics found for these traders yet.")
                print("This means all their synced trades are older than 30 days.")
                return

            print(f"✅ Calculated metrics for {len(valid_metrics)} traders. Ranking...")

            # 3. Rank and Score
            ranked_metrics = calculate_scores_and_rank(valid_metrics)
            for t in ranked_metrics:
                t["volume"] = t.get("buy_volume", 0.0) + t.get("sell_volume", 0.0)
            
            # Sort by Volume for the volume leaderboard
            ranked_metrics.sort(key=lambda x: x["volume"], reverse=True)

            # 4. Store in monthly_volume_leaderboard
            print(f"💾 Storing {len(ranked_metrics)} entries in monthly_volume_leaderboard...")
            fetched_at = datetime.utcnow()
            for idx, trader in enumerate(ranked_metrics, 1):
                data = {
                    "wallet": trader["wallet_address"],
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
                    "winning_trades": trader.get("winning_trades", 0),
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
                    "raw_data": json.dumps(trader),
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
                        ON CONFLICT (wallet_address) DO UPDATE SET
                            rank = EXCLUDED.rank,
                            pnl = EXCLUDED.pnl,
                            volume = EXCLUDED.volume,
                            roi = EXCLUDED.roi,
                            win_rate = EXCLUDED.win_rate,
                            final_score = EXCLUDED.final_score,
                            updated_at = EXCLUDED.updated_at
                    """),
                    data
                )
            await session.commit()
            print("=" * 80)
            print(f"✅ SUCCESS: {len(ranked_metrics)} traders synced to monthly leaderboard.")
            print("=" * 80)
            
    except Exception as e:
        print(f"\n❌ ERROR: {e}")
        import traceback
        traceback.print_exc()

if __name__ == "__main__":
    asyncio.run(main())
