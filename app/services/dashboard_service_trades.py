from typing import Any, Dict, List
from datetime import datetime, timedelta

# Limit for lightweight activity-only fetch (faster than full profile-stat)
ACTIVITY_TRADES_LIMIT = 150


RECENT_TRADES_LIMIT = 10


async def get_recent_trades(wallet_address: str, limit: int = RECENT_TRADES_LIMIT) -> Dict[str, Any]:
    """
    Fetch the most recent trades for a wallet with full details (title, timestamp, side, price).
    Used by the "Recent 10 Trades" tab in ProfileStat.
    """
    from app.services.data_fetcher import fetch_user_trades

    trades_data = await fetch_user_trades(wallet_address, limit=limit)
    if not trades_data:
        return {"trades": []}
    # Sort by timestamp descending (newest first), then take up to `limit`
    sorted_trades = sorted(trades_data, key=lambda t: t.get("timestamp") or 0, reverse=True)
    trades = []
    for t in sorted_trades[:limit]:
        trades.append({
            "title": t.get("title") or t.get("market_slug") or "Market",
            "timestamp": t.get("timestamp"),
            "side": t.get("side"),  # BUY or SELL
            "price": float(t.get("price") or 0),
            "size": float(t.get("size") or 0),
        })
    return {"trades": trades}


async def get_activities_only(wallet_address: str) -> Dict[str, Any]:
    """
    Fetch only trades and map to activities for the Activity tab.
    Much faster than full profile-stat refetch (no positions, closed positions, PnL, profile, etc.).
    """
    from app.services.data_fetcher import fetch_user_trades

    trades_data = await fetch_user_trades(wallet_address, limit=ACTIVITY_TRADES_LIMIT)
    activities = []
    for t in trades_data or []:
        act = {
            "type": "TRADE",
            "title": t.get("title") or t.get("market_slug") or "Market",
            "slug": t.get("market_slug"),
            "side": t.get("side"),
            "size": t.get("size"),
            "usdcSize": float(t.get("size") or 0) * float(t.get("price") or 0),
            "usdc_size": float(t.get("size") or 0) * float(t.get("price") or 0),
            "price": t.get("price"),
            "timestamp": t.get("timestamp"),
            "transactionHash": t.get("match_id") or t.get("transactionHash") or "",
            "transaction_hash": t.get("match_id") or t.get("transactionHash") or "",
            "asset": t.get("asset"),
            "outcome": t.get("outcome"),
        }
        activities.append(act)
    return {"activities": activities}


def _slice_pnl_by_filter(full_pnl: List[Dict], filter_type: str) -> List[Dict]:
    """
    Slice/filter real PnL series by filter type. Always uses real PnL data so the graph shows accurate cumulative PnL.
    """
    if not full_pnl:
        return []
    sorted_pnl = sorted(full_pnl, key=lambda x: x.get("t") or 0)
    now_sec = int(datetime.utcnow().timestamp())
    if filter_type == "recent10":
        return sorted_pnl[-10:]
    if filter_type == "7days":
        cutoff = now_sec - (7 * 24 * 3600)
        return [p for p in sorted_pnl if (p.get("t") or 0) >= cutoff]
    if filter_type == "30days":
        cutoff = now_sec - (30 * 24 * 3600)
        return [p for p in sorted_pnl if (p.get("t") or 0) >= cutoff]
    return sorted_pnl


def _is_flat_pnl(pnl_list: List[Dict]) -> bool:
    """True if the series has no variation (all same 'p' value) or is empty."""
    if not pnl_list or len(pnl_list) < 2:
        return True
    first_p = pnl_list[0].get("p")
    for pt in pnl_list[1:]:
        if pt.get("p") != first_p:
            return False
    return True


def _normalize_ts(ts: Any) -> int:
    """Normalize timestamp to Unix seconds."""
    if ts is None:
        return 0
    if isinstance(ts, (int, float)):
        return int(ts) if ts < 1e12 else int(ts / 1000)
    if isinstance(ts, str):
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            return int(dt.timestamp())
        except Exception:
            return 0
    return 0


def _build_cumulative_pnl_from_closed_positions(closed_positions: List[Dict]) -> List[Dict]:
    """
    Build a cumulative PnL time series from closed positions so the performance graph
    shows actual value over time. Returns list of { "t": unix_sec, "p": cumulative_realized_pnl } sorted by t.
    """
    if not closed_positions:
        return []
    points = []
    for cp in closed_positions:
        ts = cp.get("timestamp") or cp.get("time") or cp.get("closedAt") or cp.get("updatedAt")
        t_sec = _normalize_ts(ts)
        pnl = float(cp.get("realizedPnl") or cp.get("realized_pnl") or 0)
        points.append((t_sec, pnl))
    points.sort(key=lambda x: x[0])
    cumulative = 0.0
    result = []
    for t_sec, pnl in points:
        cumulative += pnl
        result.append({"t": t_sec, "p": round(cumulative, 2)})
    return result


async def get_filtered_trades(wallet_address: str, filter_type: str = "all") -> Dict[str, Any]:
    """
    Fetch trade/PnL history for a wallet. For "all" we always use closed positions so the full
    series shows actual cumulative PnL. For other filters we use the Polymarket User PnL API,
    falling back to closed-positions when the API returns empty or flat data.
    """
    from app.services.data_fetcher import fetch_user_pnl, fetch_closed_positions

    # "All Trades": always build from closed positions so the full timeline is accurate (API often flat/wrong for "all")
    if filter_type == "all":
        closed = await fetch_closed_positions(wallet_address, limit=None)
        full_pnl = _build_cumulative_pnl_from_closed_positions(closed or [])
        source = "Closed positions (cumulative PnL)"
    else:
        user_pnl = await fetch_user_pnl(wallet_address)
        full_pnl = list(user_pnl) if user_pnl else []
        if not full_pnl or _is_flat_pnl(full_pnl):
            closed = await fetch_closed_positions(wallet_address, limit=None)
            full_pnl = _build_cumulative_pnl_from_closed_positions(closed or [])
            source = "Closed positions (cumulative PnL)"
        else:
            source = "Polymarket User PnL API"

    pnl_data = _slice_pnl_by_filter(full_pnl, filter_type)

    return {
        "trades": pnl_data,
        "count": len(pnl_data),
        "filter": filter_type,
        "data_origin": {
            "live": True,
            "source": source,
        },
    }
