"""
Risk score calculation — Python port of the TypeScript computeRiskScore module.

Output convention:
  risk_score  0-100  where  100 = Very Stable (low risk)
                            0   = Highly Volatile (high risk)

This is the OPPOSITE of the legacy calculate_risk_score() which returned
0-1 where higher meant MORE risky.  The caller in leaderboard_service.py
converts to the old convention so the rest of the pipeline is unaffected.
"""

import math
from dataclasses import dataclass
from typing import List, Optional


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

@dataclass
class RiskScoreComponents:
    risk_score: Optional[float]           # 0-100, higher = more stable
    drawdown_score: Optional[float]       # 0-100
    loss_severity_score: Optional[float]  # 0-100
    max_drawdown_units: float
    p90_drawdown_units: Optional[float]
    max_drawdown_normalized: Optional[float]
    p90_drawdown_normalized: Optional[float]
    largest_loss: float
    reference_scale: Optional[float]
    total_predictions: int
    label: str                            # human-readable label


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _clamp(value: float, min_val: float = 0.0, max_val: float = 100.0) -> float:
    return max(min_val, min(max_val, value))


def _percentile(arr: List[float], p: float) -> float:
    """Linear-interpolation percentile (mirrors TypeScript implementation)."""
    if not arr:
        return 0.0
    sorted_arr = sorted(arr)
    index = (len(sorted_arr) - 1) * p
    lower = math.floor(index)
    upper = math.ceil(index)
    if lower == upper:
        return sorted_arr[lower]
    weight = index - lower
    return sorted_arr[lower] * (1 - weight) + sorted_arr[upper] * weight


def _median(arr: List[float]) -> float:
    if not arr:
        return 0.0
    sorted_arr = sorted(arr)
    mid = len(sorted_arr) // 2
    if len(sorted_arr) % 2 == 0:
        return (sorted_arr[mid - 1] + sorted_arr[mid]) / 2
    return sorted_arr[mid]


# ---------------------------------------------------------------------------
# Window size selection
# ---------------------------------------------------------------------------

def _get_window_size(total_predictions: int) -> int:
    """
    Rolling drawdown window based on sample size.
      < 100    -> 0  (skip rolling drawdowns)
      100-499  -> 50
      500-4999 -> 100
      5000+    -> 250
    """
    if total_predictions < 100:
        return 0
    if total_predictions < 500:
        return 50
    if total_predictions < 5000:
        return 100
    return 250


# ---------------------------------------------------------------------------
# Reference scale
# ---------------------------------------------------------------------------

def _get_reference_scale(
    average_win: float,
    winning_trade_pnls: List[float],
    all_trade_pnls: List[float],
) -> Optional[float]:
    """
    Normalisation anchor (priority order):
      1. Median |PnL| of all trades
      2. Median winning-trade PnL
      3. average_win
    """
    if all_trade_pnls:
        abs_pnls = [abs(v) for v in all_trade_pnls if math.isfinite(v) and v != 0]
        if abs_pnls:
            ref = _median(abs_pnls)
            if ref > 0:
                return ref

    if winning_trade_pnls:
        wins = [v for v in winning_trade_pnls if math.isfinite(v) and v > 0]
        if wins:
            ref = _median(wins)
            if ref > 0:
                return ref

    return average_win if average_win > 0 else None


# ---------------------------------------------------------------------------
# Drawdown computation
# ---------------------------------------------------------------------------

def _compute_max_drawdown_units(equity_curve: List[float]) -> float:
    if len(equity_curve) < 2:
        return 0.0
    peak = equity_curve[0]
    max_drop = 0.0
    for value in equity_curve:
        if value > peak:
            peak = value
        drop = peak - value
        if drop > max_drop:
            max_drop = drop
    return max_drop


def _compute_rolling_drawdown_units(equity_curve: List[float], window_size: int) -> List[float]:
    drawdowns: List[float] = []
    if window_size <= 1 or len(equity_curve) < window_size:
        return drawdowns
    for i in range(len(equity_curve) - window_size + 1):
        window = equity_curve[i : i + window_size]
        peak = window[0]
        max_drop = 0.0
        for value in window:
            if value > peak:
                peak = value
            drop = peak - value
            if drop > max_drop:
                max_drop = drop
        drawdowns.append(max_drop)
    return drawdowns


def _compute_drawdown_metrics(
    equity_curve: List[float],
    total_predictions: int,
    reference_scale: Optional[float],
) -> dict:
    max_drawdown_units = _compute_max_drawdown_units(equity_curve)

    if len(equity_curve) < 2 or not reference_scale or reference_scale <= 0:
        return {
            "drawdown_score": None,
            "max_drawdown_units": max_drawdown_units,
            "p90_drawdown_units": None,
            "max_drawdown_normalized": None,
            "p90_drawdown_normalized": None,
        }

    max_drawdown_normalized = max_drawdown_units / reference_scale
    dd_max = 1.0 - min(max_drawdown_normalized / 3.0, 1.0)

    window_size = _get_window_size(total_predictions)

    if window_size == 0:
        # Small sample: use max drawdown only
        return {
            "drawdown_score": _clamp(dd_max * 100.0),
            "max_drawdown_units": max_drawdown_units,
            "p90_drawdown_units": None,
            "max_drawdown_normalized": max_drawdown_normalized,
            "p90_drawdown_normalized": None,
        }

    rolling = _compute_rolling_drawdown_units(equity_curve, window_size)

    if not rolling:
        return {
            "drawdown_score": _clamp(dd_max * 100.0),
            "max_drawdown_units": max_drawdown_units,
            "p90_drawdown_units": None,
            "max_drawdown_normalized": max_drawdown_normalized,
            "p90_drawdown_normalized": None,
        }

    p90_drawdown_units = _percentile(rolling, 0.9)
    p90_drawdown_normalized = p90_drawdown_units / reference_scale
    dd_rolling = 1.0 - min(p90_drawdown_normalized / 2.0, 1.0)
    # 60% max drawdown, 40% rolling P90
    drawdown_score = _clamp(100.0 * (0.6 * dd_max + 0.4 * dd_rolling))

    return {
        "drawdown_score": drawdown_score,
        "max_drawdown_units": max_drawdown_units,
        "p90_drawdown_units": p90_drawdown_units,
        "max_drawdown_normalized": max_drawdown_normalized,
        "p90_drawdown_normalized": p90_drawdown_normalized,
    }


# ---------------------------------------------------------------------------
# Loss severity
# ---------------------------------------------------------------------------

def _compute_loss_severity(largest_loss: float, reference_scale: Optional[float]) -> Optional[float]:
    if not reference_scale or reference_scale <= 0:
        return None
    loss_ratio = abs(largest_loss) / reference_scale
    normalized = 1.0 - min(loss_ratio / 3.0, 1.0)
    return _clamp(normalized * 100.0)


# ---------------------------------------------------------------------------
# Label
# ---------------------------------------------------------------------------

def get_risk_label(score: Optional[float]) -> str:
    if score is None:
        return "Insufficient Data"
    if score >= 85:
        return "Very Stable"
    if score >= 70:
        return "Controlled"
    if score >= 55:
        return "Moderate Risk"
    if score >= 40:
        return "Aggressive"
    return "Highly Volatile"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def compute_risk_score(
    equity_curve: List[float],
    total_predictions: int,
    largest_loss: float,
    average_win: float,
    winning_trade_pnls: Optional[List[float]] = None,
    all_trade_pnls: Optional[List[float]] = None,
) -> RiskScoreComponents:
    """
    Compute risk score from an equity curve and trade-level data.

    Parameters
    ----------
    equity_curve        Cumulative realized PnL, e.g. [0, 10, 18, 12, 25].
                        Built in process_trader_data_points().
    total_predictions   Number of closed trades (drives window sizing and
                        low-confidence rules).
    largest_loss        Most negative single-trade PnL (negative float).
    average_win         Average winning-trade PnL (fallback reference scale).
    winning_trade_pnls  Positive PnL values from winning trades only.
    all_trade_pnls      All realized PnL values (preferred reference scale).

    Returns
    -------
    RiskScoreComponents
      risk_score = None          fewer than 20 predictions (Insufficient Data)
      risk_score = 0-100         100 = Very Stable, 0 = Highly Volatile

    Blending rules
    --------------
    < 20 predictions  : Insufficient Data
    20-99 predictions : 80% drawdown + 20% loss severity, then -15 penalty
    100+ predictions  : 70% drawdown + 30% loss severity (no penalty)
    """
    if winning_trade_pnls is None:
        winning_trade_pnls = []
    if all_trade_pnls is None:
        all_trade_pnls = []

    # Fewer than 20 predictions -> not enough data to score
    if total_predictions < 20:
        return RiskScoreComponents(
            risk_score=None,
            drawdown_score=None,
            loss_severity_score=None,
            max_drawdown_units=0.0,
            p90_drawdown_units=None,
            max_drawdown_normalized=None,
            p90_drawdown_normalized=None,
            largest_loss=largest_loss,
            reference_scale=None,
            total_predictions=total_predictions,
            label="Insufficient Data",
        )

    reference_scale = _get_reference_scale(average_win, winning_trade_pnls, all_trade_pnls)

    dd = _compute_drawdown_metrics(equity_curve, total_predictions, reference_scale)
    drawdown_score: Optional[float] = dd["drawdown_score"]
    loss_severity_score = _compute_loss_severity(largest_loss, reference_scale)

    risk_score: Optional[float] = None
    if drawdown_score is not None and loss_severity_score is not None:
        if total_predictions < 100:
            # Small sample: drawdown-heavy blend + low-confidence penalty
            risk_score = 0.8 * drawdown_score + 0.2 * loss_severity_score
            risk_score = _clamp(risk_score - 15.0, 0.0, 100.0)
        else:
            risk_score = 0.7 * drawdown_score + 0.3 * loss_severity_score

        risk_score = round(risk_score, 1)

    def _r4(v: Optional[float]) -> Optional[float]:
        return round(v, 4) if v is not None else None

    return RiskScoreComponents(
        risk_score=risk_score,
        drawdown_score=round(drawdown_score, 1) if drawdown_score is not None else None,
        loss_severity_score=round(loss_severity_score, 1) if loss_severity_score is not None else None,
        max_drawdown_units=round(dd["max_drawdown_units"], 4),
        p90_drawdown_units=_r4(dd["p90_drawdown_units"]),
        max_drawdown_normalized=_r4(dd["max_drawdown_normalized"]),
        p90_drawdown_normalized=_r4(dd["p90_drawdown_normalized"]),
        largest_loss=largest_loss,
        reference_scale=_r4(reference_scale),
        total_predictions=total_predictions,
        label=get_risk_label(risk_score),
    )
