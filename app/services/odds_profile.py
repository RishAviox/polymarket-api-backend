"""
Odds Profile — bucket-based analysis of a trader's entry odds.

Buckets (in cents):
  0–10c   = Contrarian
  10–25c
  25–40c
  40–60c  = Balanced
  60–75c
  75–90c
  90–100c = Bond Trader

Metrics per bucket:
  1. % of trades     = bucket_trades / total_trades
  2. % of volume     = bucket_stake / total_stake
  3. Avg PnL/trade   = bucket_pnl / bucket_trades
  4. Hit rate         = bucket_wins / bucket_trades
  5. Avg size         = bucket_stake / bucket_trades
  6. % of total PnL   = bucket_pnl / total_pnl (only when total_pnl > 0)

Tags:
  "contrarian"   if > 50% trades in 0–10c
  "bond_trader"  if > 50% trades in 90–100c
"""

import math
from typing import Any, Dict, List, Optional


ODDS_BUCKETS = [
    {"bucket": "0-10",   "label": "Contrarian",  "min": 0,  "max": 10},
    {"bucket": "10-25",  "label": "10–25c",      "min": 10, "max": 25},
    {"bucket": "25-40",  "label": "25–40c",      "min": 25, "max": 40},
    {"bucket": "40-60",  "label": "Balanced",     "min": 40, "max": 60},
    {"bucket": "60-75",  "label": "60–75c",       "min": 60, "max": 75},
    {"bucket": "75-90",  "label": "75–90c",       "min": 75, "max": 90},
    {"bucket": "90-100", "label": "Bond Trader",  "min": 90, "max": 100},
]


def _safe_div(num: float, den: float) -> float:
    if not math.isfinite(num) or not math.isfinite(den) or den == 0:
        return 0.0
    return num / den


def _get_bucket(entry_odds: float) -> Optional[str]:
    """Return bucket name for a given entry odds (0–100 scale)."""
    for b in ODDS_BUCKETS:
        if b["max"] == 100:
            if entry_odds >= b["min"] and entry_odds <= b["max"]:
                return b["bucket"]
        else:
            if entry_odds >= b["min"] and entry_odds < b["max"]:
                return b["bucket"]
    return None


def _get_entry_odds(position: Dict[str, Any]) -> Optional[float]:
    """
    Extract entry odds from a closed position.
    Polymarket avg_price / avgPrice is the entry probability (0.0–1.0).
    Convert to cents (0–100).
    """
    price = position.get("avgPrice") or position.get(
        "avg_price") or position.get("price")
    if price is None:
        return None
    price = float(price)
    # If price is already in 0–100 range (some APIs return cents directly)
    if price > 1.0:
        return price if 0 <= price <= 100 else None
    # Probability 0.0–1.0 → cents
    odds = price * 100.0
    return odds if 0 <= odds <= 100 else None


def calculate_odds_profile(
    closed_positions: List[Dict[str, Any]],
    tag_threshold: float = 0.5,
) -> Dict[str, Any]:
    """
    Calculate odds profile from a list of closed positions.

    Each position should have:
      - avgPrice / avg_price: entry probability (0–1) or cents (0–100)
      - totalBought / total_bought + avgPrice: stake
      - realizedPnl / realized_pnl: PnL

    Returns:
      {
        "buckets": [ { bucket, label, tradeCount, ... }, ... ],
        "tags": ["contrarian"] or ["bond_trader"] or [],
        "total_trades": int,
        "total_stake": float,
        "total_pnl": float,
      }
    """
    # Initialize bucket accumulators
    groups: Dict[str, Dict[str, Any]] = {}
    for b in ODDS_BUCKETS:
        groups[b["bucket"]] = {
            "trades": 0,
            "stake": 0.0,
            "pnl": 0.0,
            "wins": 0,
        }

    total_trades = 0
    total_stake = 0.0
    total_pnl = 0.0
    skipped_no_odds = 0

    for pos in closed_positions:
        entry_odds = _get_entry_odds(pos)
        if entry_odds is None:
            skipped_no_odds += 1
            continue

        bucket_name = _get_bucket(entry_odds)
        if bucket_name is None:
            continue

        # Extract stake and PnL
        bought = float(pos.get("totalBought") or pos.get(
            "total_bought") or pos.get("size") or 0)
        avg_price = float(pos.get("avgPrice") or pos.get("avg_price") or 0)
        stake = bought * avg_price if avg_price <= 1.0 else bought
        pnl = float(pos.get("realizedPnl") or pos.get(
            "realized_pnl") or pos.get("pnl") or 0)

        if not math.isfinite(stake) or not math.isfinite(pnl):
            continue

        g = groups[bucket_name]
        g["trades"] += 1
        g["stake"] += stake
        g["pnl"] += pnl
        if pnl > 0:
            g["wins"] += 1

        total_trades += 1
        total_stake += stake
        total_pnl += pnl

    # Build result buckets
    buckets = []
    for b in ODDS_BUCKETS:
        g = groups[b["bucket"]]
        tc = g["trades"]

        buckets.append({
            "bucket": b["bucket"],
            "label": b["label"],
            "min_odds": b["min"],
            "max_odds": b["max"],
            "trade_count": tc,
            "total_stake": round(g["stake"], 2),
            "total_pnl": round(g["pnl"], 2),
            "percent_of_trades": round(_safe_div(tc, total_trades), 4),
            "percent_of_volume": round(_safe_div(g["stake"], total_stake), 4),
            "avg_pnl_per_trade": round(_safe_div(g["pnl"], tc), 2),
            "hit_rate": round(_safe_div(g["wins"], tc), 4),
            "avg_size": round(_safe_div(g["stake"], tc), 2),
            "percent_of_total_pnl": round(_safe_div(g["pnl"], total_pnl), 4) if total_pnl > 0 else None,
        })

    # Tags
    tags = []
    contrarian = next((b for b in buckets if b["bucket"] == "0-10"), None)
    bond = next((b for b in buckets if b["bucket"] == "90-100"), None)
    if contrarian and contrarian["percent_of_trades"] >= tag_threshold:
        tags.append("contrarian")
    if bond and bond["percent_of_trades"] >= tag_threshold:
        tags.append("bond_trader")

    return {
        "buckets": buckets,
        "tags": tags,
        "total_trades": total_trades,
        << << << < HEAD
        "total_positions": len(closed_positions),
        "skipped_no_odds": skipped_no_odds,
        == == == =
        >>>>>> > 2e2399ddeab485e411e81db5f8fc03ec699498b2
        "total_stake": round(total_stake, 2),
        "total_pnl": round(total_pnl, 2),
    }
