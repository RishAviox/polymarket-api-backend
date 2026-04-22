import sqlite3
import json
import urllib.request
import time
from datetime import datetime
import math

# Configuration
DB_PATH = "polymarket.db"
API_URL = "https://data-api.polymarket.com/v1/leaderboard?timePeriod=all&orderBy=PNL&category=overall&limit=100&offset="
TOTAL_TRADERS_TARGET = 500

def fetch_leaderboard_page(offset):
    url = f"{API_URL}{offset}"
    print(f"Fetching {url}...")
    headers = {"User-Agent": "Mozilla/5.0"}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req) as response:
        return json.loads(response.read().decode())

def calculate_confidence_score(n_trades):
    if n_trades <= 0: return 0.0
    if n_trades >= 50: return 1.0
    return 0.5 + (0.5 * (n_trades / 50.0))

def calculate_pnl_score(pnl):
    if pnl <= 0: return 0.1
    # Log scale normalization for 0-1 range
    # 1k = 0.3, 10k = 0.5, 100k = 0.7, 1M = 0.9
    val = math.log10(max(1, pnl)) / 7.0
    return min(1.0, val)

def calculate_roi_score(roi):
    if roi <= 0: return 0.1
    # 0% = 0.1, 5% = 0.4, 10% = 0.6, 20% = 0.8, 50%+ = 1.0
    return min(1.0, 0.1 + (roi / 50.0) * 0.9)

def calculate_win_score(win_rate):
    # win_rate is 0-100
    return win_rate / 100.0

def main():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    # Ensure tables exist (minimal check)
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='trader_leaderboard'")
    if not cursor.fetchone():
        print("Error: trader_leaderboard table missing. Please run migrations or fix_all_leaderboard_data.py first to create schema.")
        return

    traders = []
    for offset in range(0, TOTAL_TRADERS_TARGET, 100):
        try:
            page = fetch_leaderboard_page(offset)
            if not page: break
            traders.extend(page)
            time.sleep(1) # Rate limit friendly
        except Exception as e:
            print(f"Error fetching page at offset {offset}: {e}")
            break

    print(f"Fetched {len(traders)} traders. Processing...")

    # Clear old entries to ensure fresh leaderboard for demo
    cursor.execute("DELETE FROM leaderboard_entries")
    
    processed_count = 0
    now = datetime.utcnow().isoformat()

    # Calculate medians for metadata
    pnls = [float(t.get('pnl', 0)) for t in traders if t.get('pnl')]
    rois = [float(t.get('roi', 0)) for t in traders if t.get('roi')]
    pnl_median = sorted(pnls)[len(pnls)//2] if pnls else 0.0
    roi_median = sorted(rois)[len(rois)//2] if rois else 0.0

    for i, t in enumerate(traders):
        wallet = (t.get('user') or t.get('proxyWallet')).lower()
        name = t.get('userName')
        pnl = float(t.get('pnl', 0))
        vol = float(t.get('vol', 0))
        roi = float(t.get('roi', 0))
        win_rate = float(t.get('winRate', 0))
        trades_count = int(t.get('totalTrades', 0))
        
        # Ingest into trader_leaderboard
        cursor.execute("""
            INSERT OR REPLACE INTO trader_leaderboard 
            (wallet_address, rank, name, pnl, volume, roi, win_rate, trades_count, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (wallet, i+1, name, pnl, vol, roi, win_rate, trades_count, now))

        # Calculate Scores
        s_pnl = calculate_pnl_score(pnl)
        s_roi = calculate_roi_score(roi)
        s_win = calculate_win_score(win_rate)
        s_risk = 0.2 # Placeholder risk score
        conf = calculate_confidence_score(trades_count)
        
        # Weighted sum: 0.225 Win + 0.225 ROI + 0.50 PnL + 0.05 (1-Risk)
        weighted_sum = (0.225 * s_win + 0.225 * s_roi + 0.50 * s_pnl + 0.05 * (1 - s_risk))
        final_score = 100.0 * conf * weighted_sum
        final_score = min(99.9, max(0, final_score))

        # Ingest into leaderboard_entries
        cursor.execute("""
            INSERT INTO leaderboard_entries 
            (wallet_address, name, pnl, volume, roi, win_rate, trades_count, 
             final_score, score_win_rate, score_roi, score_pnl, score_risk, confidence_score, rank, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (wallet, name, pnl, vol, roi, win_rate, trades_count, 
              final_score, s_win*100, s_roi*100, s_pnl*100, s_risk*100, conf, i+1, now))
        
        processed_count += 1

    # Update metadata
    cursor.execute("DELETE FROM leaderboard_metadata")
    cursor.execute("""
        INSERT INTO leaderboard_metadata (pnl_median, roi_median, population_size, updated_at)
        VALUES (?, ?, ?, ?)
    """, (pnl_median, roi_median, processed_count, now))

    conn.commit()
    conn.close()
    print(f"✅ Success! Processed {processed_count} traders into leaderboard_entries.")

if __name__ == "__main__":
    main()
