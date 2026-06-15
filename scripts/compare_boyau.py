"""One-off: compare PROFILE vs LEADERBOARD-enrich vs STORED-DB for a single wallet."""
import asyncio
import sys
sys.path.insert(0, ".")

from sqlalchemy import text
from app.db.session import AsyncSessionLocal
from app.services.dashboard_service import get_profile_stat_data
from app.services.winner_enrichment import enrich_one_wallet
from app.services.scoring_engine import get_polyrating_bonus

WALLET = sys.argv[1] if len(sys.argv) > 1 else "0xe734e7bf7cfb9e464681f71822f6c2f6be514f0c"


async def main():
    # 1) PROFILE page function (force refresh to bypass cache)
    prof = await get_profile_stat_data(WALLET, force_refresh=True)
    sm = prof.get("scoring_metrics", {})
    p_final = sm.get("final_score")
    p_wr = sm.get("win_rate")
    p_roi = sm.get("roi")
    # What the profile PAGE actually renders (ProfileStat.tsx:762)
    n = int(sm.get("total_trades", 0) or 0)
    swr = float(sm.get("score_win_rate", 0.0) or 0.0)
    p_display = 0.0 if n < 20 else min(99.9, (p_final or 0.0) * (1 + get_polyrating_bonus(n, swr)))
    print("=== PROFILE (get_profile_stat_data) ===")
    print(f"  PROFILE PAGE DISPLAY (final_score x bonus) = {round(p_display, 4)}   <-- the 82.1 on screen")
    print(f"  base final_score = {p_final}")
    print(f"  win_rate    = {p_wr}")
    print(f"  roi/stake   = {p_roi}")
    print(f"  score_win_rate={sm.get('score_win_rate')} score_roi={sm.get('score_roi')} "
          f"score_pnl={sm.get('score_pnl')} score_risk={sm.get('score_risk')}")
    print(f"  total_pnl={sm.get('total_pnl')} confidence%={sm.get('confidence_percent')} "
          f"n_pred={sm.get('total_trades_with_pnl')} max_dd={sm.get('max_drawdown')}")

    # 2) LEADERBOARD enrichment function
    enr = await enrich_one_wallet(WALLET, pnl_median=0.0)
    print("\n=== LEADERBOARD (enrich_one_wallet) ===")
    print(f"  final_score = {enr.get('final_score')}")
    print(f"  win_rate    = {enr.get('win_rate')}")
    print(f"  stake_yield = {enr.get('stake_yield')}")
    print(f"  total_pnl={enr.get('total_pnl')} volume={enr.get('volume')} scores_ok={enr.get('scores_ok')}")

    # 3) STORED DB row (what the leaderboard table actually shows)
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(text(
            "SELECT period, category, rank, win_rate, stake_yield, final_score, all_time_pnl, enriched_at, updated_at "
            "FROM biggest_winners WHERE wallet_address = :w ORDER BY rank ASC"
        ), {"w": WALLET})).fetchall()
    print("\n=== STORED DB rows (biggest_winners) ===")
    for r in rows:
        print(f"  period={r[0]:<6} cat={r[1]:<10} rank={r[2]:<5} wr={r[3]} sy={r[4]} "
              f"final={r[5]} atp={r[6]} enriched_at={r[7]} updated_at={r[8]}")


asyncio.run(main())
