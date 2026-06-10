"""
READ-ONLY coverage report for the biggest_winners table.

Counts how many rows are missing win_rate / stake_yield / final_score, overall and
for a specific period+category. Writes NOTHING — safe to run anytime.

Usage:
    python scripts/report_null_coverage.py                 # summary for all periods
    python scripts/report_null_coverage.py day overall      # detail for one period+category
"""
import asyncio
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def main():
    from sqlalchemy import text
    from app.db.session import engine

    period = sys.argv[1] if len(sys.argv) > 1 else None
    category = sys.argv[2] if len(sys.argv) > 2 else "overall"

    async with engine.begin() as conn:
        # Per period+category breakdown
        rows = (await conn.execute(text(
            """
            SELECT period, category,
                   COUNT(*)                                             AS total,
                   COUNT(*) FILTER (WHERE win_rate    IS NULL)          AS null_wr,
                   COUNT(*) FILTER (WHERE stake_yield IS NULL)          AS null_sy,
                   COUNT(*) FILTER (WHERE final_score IS NULL)          AS null_fs
            FROM biggest_winners
            GROUP BY period, category
            ORDER BY period, category
            """
        ))).fetchall()

        print(f"{'period':6} {'category':14} {'total':>6} {'null_wr':>8} {'null_sy':>8} {'null_fs':>8}")
        print("-" * 56)
        for r in rows:
            print(f"{r[0]:6} {r[1]:14} {r[2]:>6} {r[3]:>8} {r[4]:>8} {r[5]:>8}")

        # Distinct wallets missing ANY metric (this is what enrich_win_rates.py targets)
        distinct_missing = (await conn.execute(text(
            "SELECT COUNT(DISTINCT wallet_address) FROM biggest_winners "
            "WHERE win_rate IS NULL OR stake_yield IS NULL OR final_score IS NULL"
        ))).scalar()
        print(f"\nDistinct wallets missing any metric (all periods): {distinct_missing}")

        if period:
            print(f"\n=== Detail: period='{period}' category='{category}' ===")
            d = (await conn.execute(text(
                """
                SELECT COUNT(*) AS total,
                       COUNT(*) FILTER (WHERE win_rate    IS NULL) AS null_wr,
                       COUNT(*) FILTER (WHERE stake_yield IS NULL) AS null_sy,
                       COUNT(*) FILTER (WHERE final_score IS NULL) AS null_fs
                FROM biggest_winners WHERE period = :p AND category = :c
                """
            ), {"p": period, "c": category})).first()
            print(f"total={d[0]}  null_win_rate={d[1]}  null_stake_yield={d[2]}  null_final_score={d[3]}")

            sample = (await conn.execute(text(
                """
                SELECT rank, wallet_address, name, win_rate, stake_yield, final_score
                FROM biggest_winners
                WHERE period = :p AND category = :c
                  AND (win_rate IS NULL OR stake_yield IS NULL OR final_score IS NULL)
                ORDER BY rank ASC LIMIT 25
                """
            ), {"p": period, "c": category})).fetchall()
            if sample:
                print(f"\nSample missing rows (up to 25):")
                print(f"{'rank':>5}  {'wallet':42}  {'name':18} {'wr':>6} {'sy':>8} {'fs':>6}")
                for s in sample:
                    name = (s[2] or "")[:18]
                    print(f"{s[0]:>5}  {s[1]:42}  {name:18} "
                          f"{('—' if s[3] is None else f'{float(s[3]):.1f}'):>6} "
                          f"{('—' if s[4] is None else f'{float(s[4]):.1f}'):>8} "
                          f"{('—' if s[5] is None else f'{float(s[5]):.1f}'):>6}")
            else:
                print("No missing rows for this period+category. ✅")


if __name__ == "__main__":
    asyncio.run(main())
