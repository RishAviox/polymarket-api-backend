# Polymarket Analytics Platform — Backend

## Quick Start

```bash
cd polymarket-api-backend
python -m venv venv
source venv/bin/activate  # Linux/Mac
# or: venv\Scripts\activate  # Windows
pip install -r requirements.txt
```

### Environment

Copy `.env.example` to `.env` and fill in:
```
DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/dbname
ENABLE_ACTIVITY_BROADCASTER=true
```

### Database Setup

```bash
# Auto-creates tables on startup, or manually:
python -c "import asyncio; from app.db.session import init_db; asyncio.run(init_db())"

# Create biggest_winners table (if needed):
python migrations/create_biggest_winners_table.py

# Add category support:
python migrations/add_categories_to_biggest_winners.py
```

### Run Server

```bash
# Development (with hot reload)
uvicorn app.main:app --host 0.0.0.0 --port 9090 --reload

# Production (with workers)
uvicorn app.main:app --host 0.0.0.0 --port 9090 --workers 4
```

---

## Scripts

### Enrich All Filters (win_rate + final_score)

Enriches ALL period x category combinations with accurate scoring data.

```bash
# Run once (all periods x all categories + win_rate + final_score)
python scripts/enrich_all_filters.py

# Enrich only missing win_rate + final_score
python scripts/enrich_win_rates.py

# Force re-enrich ALL wallets (even already enriched)
python scripts/enrich_win_rates.py --all
```

### Verify & Fix Scores

Compares DB values vs profile-stat pipeline values, auto-fixes mismatches.

```bash
# Check top 20 traders
python scripts/verify_and_fix_scores.py

# Check specific wallets
python scripts/verify_and_fix_scores.py 0xWALLET1 0xWALLET2
```

### Fetch 30K Traders CSV

```bash
python scripts/fetch_30k_traders.py
# Output: data/traders_30k.csv
```

### Populate Biggest Winners

Quick populate with PnL + stake yield (no full scoring).

```bash
python scripts/populate_biggest_winners.py
```

---

## Auto-Enrichment Service (Server)

Runs enrichment every 6 hours automatically. Setup once on server:

```bash
# 1. Make executable
chmod +x scripts/run_enrichment.sh

# 2. Start in background (survives SSH disconnect)
nohup bash scripts/run_enrichment.sh > /var/log/polyrating-enrichment.log 2>&1 &

# 3. Check status
tail -f /var/log/polyrating-enrichment.log

# 4. Stop
pkill -f run_enrichment.sh
```

### What the auto-enrichment does:
- **Phase 1** (fast ~2 min): Fetches 100 traders for each period x category combo (4 periods x 11 categories = 44 combos) from Polymarket API. Saves PnL + stake yield to DB.
- **Phase 2** (slower ~30 min): Enriches all unique wallets with win_rate + final_score using the same scoring pipeline as the profile page.
- **Repeats every 6 hours**

---

## On Server Startup

The backend auto-runs on startup (`app/main.py`):

1. **Auto-migrate**: Creates new tables + adds missing columns to existing tables
2. **Activity broadcaster**: WebSocket feed for live trades (if `ENABLE_ACTIVITY_BROADCASTER=true`)
3. **Auto-populate winners**: Fetches 3000 traders per period, saves to DB, enriches win_rate in background
4. **Refresh cycle**: Every 60 minutes, re-fetches traders from Polymarket API

---

## API Endpoints

### Dashboard
- `GET /dashboard/stats` — Global market stats
- `GET /dashboard/market-count` — Total markets count
- `GET /dashboard/profile-stat/{wallet}` — Full trader profile + scoring
- `GET /dashboard/market-distribution/{wallet}` — Category breakdown
- `GET /dashboard/odds-profile/{wallet}` — Odds profile analysis

### Biggest Winners
- `GET /leaderboard/live/biggest-winners?time_period=all&category=overall&limit=3000`
  - `time_period`: `day`, `week`, `month`, `all`
  - `category`: `overall`, `politics`, `sports`, `crypto`, `finance`, `pop-culture`, `tech`, `economy`, `weather`, `geopolitics`, `elections`
- `GET /leaderboard/categories` — Available categories

### WebSocket
- `ws://host/ws/activity` — Live trade feed

---

## Database Tables

| Table | Purpose |
|---|---|
| `biggest_winners` | Cached leaderboard data (period x category x wallet) |
| `polymarket_categories` | Market categories from Polymarket |
| `leaderboard_entries` | Full scoring data per wallet |
| `trader_leaderboard` | All traders from Polymarket leaderboard API |

---

## Architecture

```
Frontend (React/Vite)
    |  API calls
Backend (FastAPI + PostgreSQL)
    |  Fetches from
Polymarket APIs (data-api, gamma-api, CLOB WS)
    |  Stores in
PostgreSQL (biggest_winners, leaderboard_entries)
    |  Background
Auto-enrichment (every 6h) + Auto-populate (every 60m)
```
