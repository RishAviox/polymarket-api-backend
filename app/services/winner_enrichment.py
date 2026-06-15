"""
Robust, lightweight enrichment for biggest-winners rows (win_rate, final_score, stake_yield).

Why this module exists
----------------------
The leaderboard table (`biggest_winners`) showed "—" for some traders' Win Rate and
Stake Yield. The frontend renders "—" only when the DB column is NULL. Those NULLs
came from the old enrichment path. Root causes that this module fixes:

1. A legitimately-computed value of 0 was dropped. The old enrichment only wrote a
   metric when `value > 0`, so a real 0% win rate (or a wallet whose closed positions
   failed to load) was stored as NULL -> rendered as "—".
2. stake_yield (= ROI = pnl / volume) was left NULL whenever the period's leaderboard
   row reported volume == 0, even though the trader has real all-time volume.
3. Enrichment ran through get_profile_stat_data() which fetches 9 Polymarket endpoints
   per wallet; under rate-limiting many calls timed out and were never retried, so the
   NULLs were never recovered.

This module fetches only the 3 endpoints actually required for win_rate + final_score
+ stake_yield (closed positions, active positions, official leaderboard stats), retries
on failure with backoff, falls back to official all-time volume for ROI, and returns
real values (including 0.0) so the caller can store them. The scoring formula is the
exact same pipeline used by the profile page (process_trader_data_points +
calculate_scores_and_rank_with_percentiles), so the numbers stay consistent everywhere.
"""

import asyncio
from typing import Any, Dict, List, Optional

from app.services.leaderboard_service import (
    process_trader_data_points,
    calculate_scores_and_rank_with_percentiles,
)
from app.services.scoring_engine import get_polyrating_bonus


def _apply_profile_display_bonus(
    final_score: float, total_trades: int, score_win_rate: float
) -> float:
    """
    Make the stored leaderboard final_score equal the number the PROFILE PAGE shows.

    The profile page does NOT render the backend final_score directly. In
    ProfileStat.tsx the displayed Final Rating is:

        n = total_trades
        displayScore = (n < 20) ? 0
                     : min(99.9, final_score * (1 + getPolyratingBonus(n, score_win_rate)))

    (see useProfileStat.ts line 33 — win_score is mapped from the backend's
    score_win_rate — and ProfileStat.tsx line 762). getPolyratingBonus is the SAME
    bonus the backend already folded into final_score, so the profile effectively
    applies it a SECOND time at render. score_win_rate is on a 0-100 scale, so for
    any trader with >=100 predictions the bonus saturates at +10%.

    The leaderboard table shows the stored final_score raw, so to make
    leaderboard == profile for every trader we replicate that exact display
    transform here and store the result.
    """
    if total_trades < 20:
        return 0.0
    bonus = get_polyrating_bonus(total_trades, score_win_rate)
    return min(99.9, max(0.0, final_score * (1.0 + bonus)))


def _move_resolved_to_closed(
    active_positions: List[Dict], closed_positions: List[Dict]
) -> tuple[List[Dict], List[Dict]]:
    """
    Mirror the heuristic in get_profile_stat_data: an "active" position whose
    current price / current value is 0 is actually a resolved (lost) market, so it
    must be counted as a closed trade. Keeping this identical means win_rate and
    final_score match the profile page exactly.
    """
    actual_active: List[Dict] = []
    newly_closed: List[Dict] = []
    for pos in active_positions or []:
        avg_price = float(pos.get("avgPrice") or pos.get("avg_price") or 0)
        cur_price = float(pos.get("curPrice") or pos.get("cur_price") or 0)
        current_value = float(pos.get("currentValue") or pos.get("current_value") or 0)
        total_bought = float(pos.get("totalBought") or pos.get("total_bought") or 0)

        # Normalise snake_case so process_trader_data_points reads them consistently.
        pos["avg_price"] = avg_price
        pos["cur_price"] = cur_price
        pos["initial_value"] = float(pos.get("initialValue") or pos.get("initial_value") or 0)
        pos["current_value"] = current_value
        pos["cash_pnl"] = float(pos.get("cashPnl") or pos.get("cash_pnl") or 0)
        pos["realized_pnl"] = float(pos.get("realizedPnl") or pos.get("realized_pnl") or 0)
        pos["total_bought"] = total_bought

        if cur_price == 0 or current_value == 0:
            size = float(pos.get("size") or total_bought or 0)
            realized = (0.0 - avg_price) * size  # final price assumed 0 -> loss
            cp = pos.copy()
            cp["realizedPnl"] = realized
            cp["realized_pnl"] = realized
            cp["curPrice"] = 0.0
            cp["cur_price"] = 0.0
            cp["resolved"] = True
            newly_closed.append(cp)
        else:
            actual_active.append(pos)

    return actual_active, newly_closed + (closed_positions or [])


def _fallback_from_official(
    official_pnl: float,
    official_vol: float,
    api_win_rate: Optional[float],
    api_total_trades: Optional[int],
    pnl_median: Optional[float],
) -> tuple[Optional[float], Optional[float]]:
    """
    Best-effort (win_rate, final_score) from official leaderboard data ONLY — no
    per-wallet position fetch. Used as a last resort so a row is never left blank when
    the accurate position-based compute keeps failing.

    Approximations vs the exact pipeline:
      * win_rate: Polymarket's API winRate (None if the API didn't provide it).
      * stake-weighted win rate ~ trade win rate (we have no per-position stakes).
      * volume is used as the stake proxy; no whale/risk/drawdown detail (risk defaults).
    The PnL and ROI score components — which carry 65% of the rating weight — are exact,
    so the fallback rating is close, and it is always superseded by an accurate compute
    when one succeeds (callers fill only still-NULL columns).
    """
    if official_vol <= 0 and not official_pnl and api_win_rate is None:
        return None, None  # nothing to base a fallback on

    wr = float(api_win_rate) if api_win_rate is not None else 0.0
    total_stakes = official_vol if official_vol > 0 else abs(official_pnl)
    metrics = {
        "wallet_address": "fallback",
        "total_pnl": official_pnl,
        "total_volume": official_vol,
        "roi": (official_pnl / official_vol * 100.0) if official_vol > 0 else 0.0,
        "win_rate": wr,
        "winning_stakes": total_stakes * (wr / 100.0),  # so stake win rate ~ trade win rate
        "total_stakes": total_stakes,
        "worst_loss": 0.0,
        "all_losses": [],
        "total_trades": int(api_total_trades or 0),
        "total_trades_with_pnl": int(api_total_trades or 0),
        "max_stake": 0.0,
        "equity_curve": [0.0],
        "average_win": 0.0,
        "winning_trade_pnls": [],
        "all_trade_pnls": [],
    }
    try:
        scored = calculate_scores_and_rank_with_percentiles([metrics], pnl_median=pnl_median)["traders"][0]
        fb_win_rate = round(float(scored.get("win_rate", 0.0) or 0.0), 4) if api_win_rate is not None else None
        # Same profile-display transform as the accurate path, so a fallback row
        # still matches the profile page.
        fb_final = round(
            _apply_profile_display_bonus(
                float(scored.get("final_score", 0.0) or 0.0),
                int(scored.get("total_trades", 0) or 0),
                float(scored.get("score_win_rate", 0.0) or 0.0),
            ),
            4,
        )
        return fb_win_rate, fb_final
    except Exception:
        return (round(wr, 4) if api_win_rate is not None else None), None


async def enrich_one_wallet(
    wallet: str,
    pnl_median: Optional[float] = None,
    *,
    retries: int = 3,
    timeout: float = 75.0,
) -> Dict[str, Any]:
    """
    Compute win_rate, final_score and stake_yield for a single wallet.

    Each field is computed INDEPENDENTLY so a slow/failing closed-positions fetch
    never blocks the cheap stake-yield value:
      * stake_yield comes from the fast official leaderboard call (pnl / volume).
      * win_rate + final_score need closed positions (heavier, retried separately).

    Returns:
        {
          "win_rate": float|None,     # real value incl 0.0 when closed positions loaded
          "final_score": float|None,  # real value incl 0.0 when closed positions loaded
          "stake_yield": float|None,  # ROI %; None only if volume & stakes are both 0
          "total_pnl": float|None,
          "volume": float|None,
          "scores_ok": bool,          # True if win_rate/final_score were computed
        }

    A field is None ONLY when it genuinely could not be computed, so the caller can
    write each field independently and never overwrites good data with junk.
    """
    from app.services.data_fetcher import (
        fetch_closed_positions,
        fetch_positions_for_wallet,
        fetch_leaderboard_stats,
    )
    from app.core.config import settings
    _CAP = settings.CLOSED_POSITIONS_CAP  # whale cap (0 = no cap); see config

    # ---- Step 1: fast official stats (drives stake_yield, independent of closed) ----
    # Retry: this cheap call transiently returns vol=0 or fails under load. If we don't
    # get a positive volume, stake_yield can't be computed and the write keeps the OLD
    # (possibly per-period) value via COALESCE — which is exactly how a few top traders
    # kept a stale stake_yield. Retrying until vol>0 makes it reliable.
    official_pnl = 0.0
    official_vol = 0.0
    official_rank = 0
    api_win_rate: Optional[float] = None
    api_total_trades: Optional[int] = None
    for _attempt in range(3):
        try:
            lb = await asyncio.wait_for(
                fetch_leaderboard_stats(wallet, time_period="all", order_by="VOL"),
                timeout=20.0,
            )
            if isinstance(lb, dict):
                official_pnl = float(lb.get("pnl") or 0.0)
                official_vol = float(lb.get("volume") or 0.0)
                official_rank = lb.get("rank") or 0
                api_win_rate = lb.get("win_rate")
                api_total_trades = lb.get("total_trades")
        except Exception:
            pass
        if official_vol > 0:
            break  # got a usable volume → stake_yield computable
        await asyncio.sleep(1.0 * (_attempt + 1))

    stake_yield: Optional[float] = None
    if official_vol > 0:
        stake_yield = (official_pnl / official_vol) * 100.0

    # Best-effort fallback computed from the cheap official data only (no positions).
    # Used by callers ONLY as a last resort when the accurate position-based compute
    # never succeeds, so a row is never left blank ("—").
    fallback_win_rate, fallback_final_score = _fallback_from_official(
        official_pnl, official_vol, api_win_rate, api_total_trades, pnl_median
    )

    # ---- Step 2: closed + active positions for win_rate / final_score (retried) ----
    win_rate: Optional[float] = None
    final_score: Optional[float] = None
    total_pnl: Optional[float] = None
    scores_ok = False
    last_err: Optional[Exception] = None

    for attempt in range(retries + 1):
        try:
            closed, active = await asyncio.wait_for(
                asyncio.gather(
                    fetch_closed_positions(wallet, limit=None, max_positions=(_CAP or None)),
                    fetch_positions_for_wallet(wallet, max_positions=(_CAP or None)),
                ),
                timeout=timeout,
            )
            closed = closed if isinstance(closed, list) else []
            active = active if isinstance(active, list) else []

            active, closed = _move_resolved_to_closed(active, closed)
            metrics = process_trader_data_points(wallet, [], active, [], closed, {"name": None})

            # Predictions count from positions. Matches the profile page which sets
            # total_trades = closed + active positions.
            position_count = len(closed) + len(active)
            if position_count > 0:
                metrics["total_trades"] = max(int(metrics.get("total_trades", 0)), position_count)
                metrics["total_trades_with_pnl"] = max(
                    int(metrics.get("total_trades_with_pnl", 0)), position_count
                )

            # Official PnL / volume override (same source of truth as profile page).
            if official_vol > 0 or (official_rank and official_rank > 0):
                metrics["total_pnl"] = official_pnl
                metrics["total_volume"] = official_vol
                if official_vol > 0:
                    metrics["roi"] = (official_pnl / official_vol) * 100.0

            scored_res = calculate_scores_and_rank_with_percentiles([metrics], pnl_median=pnl_median)
            scored = scored_res["traders"][0] if scored_res.get("traders") else metrics

            win_rate = round(float(scored.get("win_rate", 0.0) or 0.0), 4)
            # Store the PROFILE-DISPLAYED rating (backend final_score after the
            # profile's render-time bonus) so leaderboard == profile. See
            # _apply_profile_display_bonus.
            final_score = round(
                _apply_profile_display_bonus(
                    float(scored.get("final_score", 0.0) or 0.0),
                    int(scored.get("total_trades", 0) or 0),
                    float(scored.get("score_win_rate", 0.0) or 0.0),
                ),
                4,
            )
            total_pnl = float(scored.get("total_pnl", 0.0) or 0.0)
            scores_ok = True

            # If the leaderboard volume was 0, derive stake_yield from staked ROI now
            # that we have position data, so it is still filled.
            if stake_yield is None:
                total_stakes = float(scored.get("total_stakes", 0.0) or 0.0)
                if total_stakes > 0:
                    stake_yield = (total_pnl / total_stakes) * 100.0
            break

        except Exception as e:  # noqa: BLE001 - retry on any failure (timeouts, rate limits, parse errors)
            last_err = e
            if attempt < retries:
                await asyncio.sleep(1.5 * (attempt + 1))  # linear backoff between attempts
            continue

    return {
        "win_rate": win_rate,
        "final_score": final_score,
        "stake_yield": round(stake_yield, 4) if stake_yield is not None else None,
        "total_pnl": total_pnl,
        "volume": official_vol or None,
        "scores_ok": scores_ok,
        # Last-resort values from official data, for rows the accurate compute can't reach.
        "fallback_win_rate": fallback_win_rate,
        "fallback_final_score": fallback_final_score,
        "error": (str(last_err) if last_err and not scores_ok else None),
    }
