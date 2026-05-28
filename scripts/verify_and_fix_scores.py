"""
Verify and fix win_rate + final_score for specific wallets.
Compares DB values vs profile-stat pipeline values, then fixes mismatches.

Usage:
    python scripts/verify_and_fix_scores.py
    python scripts/verify_and_fix_scores.py 0xwallet1 0xwallet2
"""
import asyncio
import sys
import os
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def main():
    from sqlalchemy import text
    from app.db.session import engine
    from app.services.dashboard_service import get_profile_stat_data

    # Get wallets from args or use top 20 from DB
    if len(sys.argv) > 1:
        wallets = sys.argv[1:]
        print(f"Checking {len(wallets)} specific wallets")
    else:
        async with engine.begin() as conn:
            r = await conn.execute(text(
                "SELECT wallet_address, name FROM biggest_winners "
                "WHERE period = 'all' AND category = 'overall' "
                "ORDER BY pnl DESC LIMIT 20"
            ))
            rows = r.fetchall()
            wallets = [row[0] for row in rows]
            wallet_names = {row[0]: row[1] or '' for row in rows}
        print(f"Checking top 20 wallets by PnL")

    if 'wallet_names' not in dir():
        wallet_names = {}

    print(f"{'NAME':<18} {'WALLET':<14} {'DB_WR':>8} {'REAL_WR':>8} {'DB_FS':>8} {'REAL_FS':>8} {'STATUS'}")
    print("-" * 75)

    fixed = 0
    for wallet in wallets:
        # Get DB values
        async with engine.begin() as conn:
            r = await conn.execute(text(
                "SELECT win_rate, final_score FROM biggest_winners "
                "WHERE wallet_address = :w AND period = 'all' AND category = 'overall' LIMIT 1"
            ), {"w": wallet})
            row = r.fetchone()
            db_wr = float(row[0]) if row and row[0] else 0
            db_fs = float(row[1]) if row and row[1] else 0

        # Get real values from profile-stat (same pipeline as profile page)
        try:
            data = await asyncio.wait_for(
                get_profile_stat_data(wallet, force_refresh=False, skip_trades=True),
                timeout=45.0,
            )
            metrics = data.get("scoring_metrics") or {}
            real_wr = metrics.get("win_rate") or 0
            real_fs = metrics.get("final_score") or 0
        except Exception as e:
            name = wallet_names.get(wallet, '')[:16]
            print(f"{name:<18} {wallet[:12]}.. {'ERR':>8} {'ERR':>8} {'ERR':>8} {'ERR':>8} FAILED: {e}")
            continue

        # Compare
        wr_match = abs(db_wr - real_wr) < 1.0  # Within 1% tolerance
        fs_match = abs(db_fs - real_fs) < 2.0  # Within 2 points tolerance
        status = "OK" if wr_match and fs_match else "MISMATCH"

        name = wallet_names.get(wallet, '')[:16]
        print(f"{name:<18} {wallet[:12]}.. {db_wr:>7.1f}% {real_wr:>7.1f}% {db_fs:>7.1f} {real_fs:>7.1f}  {status}")

        # Fix if mismatch
        if not wr_match or not fs_match:
            async with engine.begin() as conn:
                await conn.execute(text(
                    "UPDATE biggest_winners SET win_rate = :wr, final_score = :fs "
                    "WHERE wallet_address = :w"
                ), {"wr": real_wr, "fs": real_fs, "w": wallet})
            fixed += 1

        await asyncio.sleep(0.3)

    print(f"\nFixed {fixed} wallets with mismatched values")


if __name__ == "__main__":
    asyncio.run(main())
