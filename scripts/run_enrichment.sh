#!/bin/bash
# ============================================
# Polyrating Full Data Pipeline
# ============================================
# Runs automatically every 6 hours:
#   Step 1: Scrape top 3000 traders from Polymarket API
#   Step 2: Save to DB for all period x category combos
#   Step 3: Enrich win_rate + final_score using profile-stat pipeline
#   Step 4: Sleep 6 hours, repeat
#
# SETUP (run once on server):
#   chmod +x scripts/run_enrichment.sh
#   nohup bash scripts/run_enrichment.sh > /var/log/polyrating-enrichment.log 2>&1 &
#
# CHECK STATUS:
#   tail -f /var/log/polyrating-enrichment.log
#
# STOP:
#   pkill -f run_enrichment.sh
# ============================================

cd "$(dirname "$0")/.."
source venv/bin/activate

echo "======================================"
echo "Polyrating Full Data Pipeline"
echo "Started: $(date)"
echo "======================================"

while true; do
    echo ""
    echo "========================================"
    echo "CYCLE START: $(date)"
    echo "========================================"

    # ──────────────────────────────────────
    # Step 1: Scrape top 3K traders CSV
    # ──────────────────────────────────────
    echo ""
    echo "[Step 1/4] Scraping top 3000 traders from Polymarket..."
    python scripts/fetch_30k_traders.py
    echo "[Step 1/4] Done: $(date)"

    # ──────────────────────────────────────
    # Step 2: Fetch all period x category combos + save to DB
    # Step 3: Enrich win_rate + final_score
    # ──────────────────────────────────────
    echo ""
    echo "[Step 2-3/4] Enriching all filters (period x category + scoring)..."
    python scripts/enrich_all_filters.py
    echo "[Step 2-3/4] Done: $(date)"

    # ──────────────────────────────────────
    # Step 4: Verify top 20 traders
    # ──────────────────────────────────────
    echo ""
    echo "[Step 4/4] Verifying top 20 traders..."
    python scripts/verify_and_fix_scores.py
    echo "[Step 4/4] Done: $(date)"

    echo ""
    echo "========================================"
    echo "CYCLE COMPLETE: $(date)"
    echo "Starting next cycle immediately..."
    echo "========================================"
done
