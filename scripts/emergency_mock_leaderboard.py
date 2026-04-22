import sqlite3
import random
import time
from datetime import datetime

# Configuration
DB_PATH = "polymarket.db"
TOTAL_TRADERS = 500

MOCK_NAMES = [
    "Vitalik", "SBF_Survivor", "WhaleWatcher", "DiamondHands", "MoonBoy",
    "PaperHands", "AlphaSealer", "BetaTester", "GammaGainer", "DeltaTrader",
    "SigmaMale", "OmegaProfit", "ZetaZero", "ThetaHunter", "KappaKing",
    "LambdaLord", "MuMaster", "NuNomad", "XiExpert", "PiPlayer",
    "RhoRider", "TauTactician", "PhiPhilosopher", "ChiChampion", "PsiPro",
    "MarketMaker", "OrderFlow", "LiquidityProvider", "Arbitrageur", "Scalper",
    "SwingTrader", "TrendFollower", "HedgeFundie", "RetailRekt", "SmartMoney",
    "WallStreetBets", "CryptoTwitter", "Degenerate", "LeverageLord", "RiskTaker",
    "SafeBet", "SureThing", "LuckyGuess", "SkillMatters", "Chartist",
    "Fundamentalist", "Quant", "MacroGuru", "Technician", "SentimentBot"
]

def generate_random_wallet():
    return "0x" + "".join(random.choices("0123456789abcdef", k=40))

def main():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    print(f"Generating {TOTAL_TRADERS} mock traders for Polymarket Leaderboard Demo...")
    
    # 1. Clear existing data
    cursor.execute("DELETE FROM leaderboard_entries")
    cursor.execute("DELETE FROM trader_leaderboard")
    cursor.execute("DELETE FROM leaderboard_metadata")
    cursor.execute("DELETE FROM trader_calculated_scores")
    
    # NEW: Clear volume tables
    cursor.execute("DELETE FROM daily_volume_leaderboard")
    cursor.execute("DELETE FROM weekly_volume_leaderboard")
    cursor.execute("DELETE FROM monthly_volume_leaderboard")

    now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    traders_data = []

    for i in range(TOTAL_TRADERS):
        wallet = generate_random_wallet()
        base_name = random.choice(MOCK_NAMES)
        name = f"{base_name}_{random.randint(100, 999)}" if i > 50 else base_name
        
        # Realism: Top traders have multi-million dollar volume and 100k+ PnL
        # PnL follows Power Law
        pnl = (1000000 / (i + 1)) * (0.7 + random.random() * 0.6)
        vol = pnl * random.uniform(8, 25)
        roi = (pnl / vol) * 100
        trades = random.randint(100, 5000)
        win_rate = 55 + random.uniform(0, 20) - (i / 15)
        win_rate = max(40, min(92, win_rate))
        
        # Ingest into trader_leaderboard
        cursor.execute("""
            INSERT INTO trader_leaderboard 
            (wallet_address, rank, name, pseudonym, pnl, volume, roi, win_rate, trades_count, verified_badge, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (wallet, i+1, name, name, pnl, vol, roi, win_rate, trades, 1 if i < 10 else 0, now, now))
        
        # Calculate Mock Scores (0-1 range for internal scoring)
        s_win = win_rate / 100.0
        s_roi = min(0.99, (roi / 40.0))
        s_pnl = min(0.99, (pnl / 100000.0))
        s_risk = random.uniform(0.05, 0.25)
        conf = 0.9 + (trades / 10000) * 0.1
        
        # Formula: 0.225*W + 0.225*ROI + 0.50*PnL + 0.05*(1-Risk)
        final_score = (0.225 * s_win + 0.225 * s_roi + 0.50 * s_pnl + 0.05 * (1 - s_risk)) * conf * 100
        final_score = min(99.9, max(1, final_score))

        # Ingest into leaderboard_entries (All Time)
        cursor.execute("""
            INSERT INTO leaderboard_entries 
            (wallet_address, name, pseudonym, total_pnl, roi, win_rate, total_trades, 
             total_trades_with_pnl, winning_trades, w_shrunk, roi_shrunk, pnl_shrunk,
             score_win_rate, score_roi, score_pnl, score_risk, final_score, 
             total_stakes, winning_stakes, sum_sq_stakes, max_stake, worst_loss,
             population_size, calculated_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (wallet, name, name, pnl, roi, win_rate, trades, 
              trades, int(trades * (win_rate/100)), s_win, s_roi, s_pnl,
              s_win, s_roi, s_pnl, s_risk, final_score, 
              vol, vol * (win_rate/100) * 1.1, vol*vol/trades, vol/5, -pnl/3,
              TOTAL_TRADERS, now, now, now))
              
        # NEW: Ingest into Volume-based tables (Daily, Weekly, Monthly)
        for table in ["daily_volume_leaderboard", "weekly_volume_leaderboard", "monthly_volume_leaderboard"]:
            cursor.execute(f"""
                INSERT INTO {table} 
                (wallet_address, rank, name, pseudonym, pnl, volume, roi, win_rate, total_trades, 
                total_trades_with_pnl, winning_trades, total_stakes, score_win_rate, 
                score_roi, score_pnl, score_risk, final_score, w_shrunk, roi_shrunk, pnl_shrunk, 
                verified_badge, fetched_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (wallet, i+1, name, name, pnl, vol, roi, win_rate, trades, 
                  trades, int(trades * (win_rate/100)), vol, s_win, 
                  s_roi, s_pnl, s_risk, final_score, s_win, s_roi, s_pnl, 
                  1 if i < 10 else 0, now, now, now))
              
        traders_data.append((s_win, s_roi, s_pnl, roi, pnl))

    # Calculate percentiles and medians for metadata
    def get_p(vals, p):
        s = sorted(vals)
        return s[int(len(s) * p)]

    ws = [t[0] for t in traders_data]
    rs = [t[1] for t in traders_data]
    ps = [t[2] for t in traders_data]
    r_raw = [t[3] for t in traders_data]
    p_raw = [t[4] for t in traders_data]

    cursor.execute("""
        INSERT INTO leaderboard_metadata 
        (w_shrunk_1_percent, w_shrunk_99_percent, roi_shrunk_1_percent, roi_shrunk_99_percent,
         pnl_shrunk_1_percent, pnl_shrunk_99_percent, roi_median, pnl_median, 
         population_size, total_traders, calculated_at, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (get_p(ws, 0.01), get_p(ws, 0.99), get_p(rs, 0.01), get_p(rs, 0.99),
          get_p(ps, 0.01), get_p(ps, 0.99), get_p(r_raw, 0.5), get_p(p_raw, 0.5),
          TOTAL_TRADERS, TOTAL_TRADERS, now, now, now))

    conn.commit()
    conn.close()
    print(f"✅ SUCCESS! 500 Mock Traders generated in polymarket.db.")
    print(f"Data is now populated for All Time, Daily, Weekly, and Monthly filters.")

if __name__ == "__main__":
    main()
