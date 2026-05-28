"""
Risk score calculation — equity-curve drawdown based scoring.

Output convention:
  risk_score  0-100  where  100 = Very Stable (low risk)
                            0   = Highly Volatile (high risk)

This is the OPPOSITE of the legacy calculate_risk_score() which returned
0-1 where higher meant MORE risky.  The caller in leaderboard_service.py
converts to the old convention so the rest of the pipeline is unaffected.

Scoring approach:
  - Reference scale: trimmed mean of |PnL| (p10-p90) — removes outliers
  - Only dd_rolling (p70 rolling drawdown) drives the score
  - Loss severity and max drawdown score are set to 0 (retained for display only)
  - Larger rolling windows for smoother drawdown measurement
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
    drawdown_score: Optional[float]       # 0-100 (dd_rolling only)
    loss_severity_score: Optional[float]  # 0-100 (set to 0, kept for display)
    max_drawdown_units: float
    max_drawdown_pct: Optional[float]     # max drawdown as % of peak
    second_max_drawdown_units: Optional[float]  # 2nd worst drawdown
    second_max_drawdown_pct: Optional[float]    # 2nd worst as % of peak
    p90_drawdown_units: Optional[float]   # now actually p70
    max_drawdown_normalized: Optional[float]
    p90_drawdown_normalized: Optional[float]  # now actually p70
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
# Window size selection (increased for smoother rolling drawdown)
# ---------------------------------------------------------------------------

def _get_window_size(total_predictions: int) -> int:
    """
    Rolling drawdown window based on sample size.
    Increased window sizes to smooth out drawdown spikes.
      < 100    -> 0  (skip rolling drawdowns)
      100-499  -> 75
      500-4999 -> 150
      5000+    -> 350
    """
    if total_predictions < 100:
        return 0
    if total_predictions < 500:
        return 75
    if total_predictions < 5000:
        return 150
    return 350


# ---------------------------------------------------------------------------
# Reference scale — trimmed mean (p10-p90)
# ---------------------------------------------------------------------------

def _get_trimmed_mean_reference_scale(
    all_trade_pnls: List[float],
    lower_percentile: float = 0.10,
    upper_percentile: float = 0.90,
) -> Optional[float]:
    """
    Trimmed mean reference scale using absolute PnL.
    1. Convert all trade PnLs to absolute values
    2. Remove invalid / zero values
    3. Compute lower and upper percentile thresholds
    4. Keep values within that range
    5. Return the average of the trimmed set

    Using avg (not median) and trimming outliers gives a larger, more
    representative reference scale — reducing false "Highly Volatile" scores.
    """
    if not all_trade_pnls:
        return None

    abs_pnls = [abs(v) for v in all_trade_pnls if math.isfinite(v) and v != 0]
    if not abs_pnls:
        return None

    sorted_pnls = sorted(abs_pnls)
    lower_bound = _percentile(sorted_pnls, lower_percentile)
    upper_bound = _percentile(sorted_pnls, upper_percentile)

    trimmed = [v for v in sorted_pnls if v >= lower_bound and v <= upper_bound]
    if not trimmed:
        return None

    mean = sum(trimmed) / len(trimmed)
    return mean if mean > 0 else None


def _get_reference_scale(
    average_win: float,
    winning_trade_pnls: List[float],
    all_trade_pnls: List[float],
) -> Optional[float]:
    """
    Normalisation anchor (priority order):
      1. Trimmed mean |PnL| (p10-p90) of all trades — preferred
      2. Trimmed mean of winning-trade PnL — fallback
      3. average_win — last resort
    """
    if all_trade_pnls:
        ref = _get_trimmed_mean_reference_scale(all_trade_pnls)
        if ref and ref > 0:
            return ref

    if winning_trade_pnls:
        ref = _get_trimmed_mean_reference_scale(winning_trade_pnls)
        if ref and ref > 0:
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


def _compute_top_drawdowns(equity_curve: List[float], n: int = 2) -> List[dict]:
    """
    Find top N distinct drawdown events from equity curve.
    Each drawdown is {units, peak_value, trough_value, peak_idx, trough_idx, pct}.
    Percentage = drop / abs(peak) * 100 — handles negative peaks too.
    """
    if len(equity_curve) < 2:
        return []

    events = []
    peak = equity_curve[0]
    peak_idx = 0
    trough = peak
    trough_idx = 0
    in_drawdown = False

    def _calc_pct(drop: float, peak_val: float) -> float:
        """Calculate drawdown % relative to peak. Handles 0 and negative peaks."""
        abs_peak = abs(peak_val)
        if abs_peak < 0.01:
            # Peak is ~0 — use total equity range as denominator
            eq_range = max(equity_curve) - min(equity_curve)
            return (drop / eq_range * 100) if eq_range > 0 else 0.0
        return (drop / abs_peak * 100)

    for i, value in enumerate(equity_curve):
        if value > peak:
            if in_drawdown and (peak - trough) > 0:
                drop = peak - trough
                events.append({
                    "units": drop,
                    "peak_value": peak,
                    "trough_value": trough,
                    "peak_idx": peak_idx,
                    "trough_idx": trough_idx,
                    "pct": round(_calc_pct(drop, peak), 2),
                })
            peak = value
            peak_idx = i
            trough = value
            trough_idx = i
            in_drawdown = False
        elif value < trough:
            trough = value
            trough_idx = i
            in_drawdown = True

    # Capture final drawdown if still in one
    if in_drawdown and (peak - trough) > 0:
        drop = peak - trough
        events.append({
            "units": drop,
            "peak_value": peak,
            "trough_value": trough,
            "peak_idx": peak_idx,
            "trough_idx": trough_idx,
            "pct": round(_calc_pct(drop, peak), 2),
        })

    events.sort(key=lambda e: e["units"], reverse=True)
    return events[:n]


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
            "p70_drawdown_units": None,
            "max_drawdown_normalized": None,
            "p70_drawdown_normalized": None,
        }

    max_drawdown_normalized = max_drawdown_units / reference_scale
    # dd_max is computed but NOT used in final score (set to 0)
    # Only dd_rolling drives the score

    window_size = _get_window_size(total_predictions)

    if window_size == 0:
        # Small sample (< 100 trades): no rolling window, use max drawdown
        # Wider threshold for small samples — small trade counts naturally
        # produce spiky drawdowns relative to typical trade size
        dd_threshold = 25.0 if total_predictions < 20 else 8.0
        dd_max = 1.0 - min(max_drawdown_normalized / dd_threshold, 1.0)
        return {
            "drawdown_score": _clamp(dd_max * 100.0),
            "max_drawdown_units": max_drawdown_units,
            "p70_drawdown_units": None,
            "max_drawdown_normalized": max_drawdown_normalized,
            "p70_drawdown_normalized": None,
        }

    rolling = _compute_rolling_drawdown_units(equity_curve, window_size)

    if not rolling:
        dd_threshold = 25.0 if total_predictions < 20 else 8.0
        dd_max = 1.0 - min(max_drawdown_normalized / dd_threshold, 1.0)
        return {
            "drawdown_score": _clamp(dd_max * 100.0),
            "max_drawdown_units": max_drawdown_units,
            "p70_drawdown_units": None,
            "max_drawdown_normalized": max_drawdown_normalized,
            "p70_drawdown_normalized": None,
        }

    # P70 rolling drawdown (changed from P90 — less sensitive to extreme spikes)
    p70_drawdown_units = _percentile(rolling, 0.70)
    p70_drawdown_normalized = p70_drawdown_units / reference_scale

    # dd_rolling drives the score. Threshold = 2 for 100+ trades
    dd_rolling = 1.0 - min(p70_drawdown_normalized / 2.0, 1.0)

    # Score = 100% dd_rolling
    drawdown_score = _clamp(100.0 * dd_rolling)

    return {
        "drawdown_score": drawdown_score,
        "max_drawdown_units": max_drawdown_units,
        "p70_drawdown_units": p70_drawdown_units,
        "max_drawdown_normalized": max_drawdown_normalized,
        "p70_drawdown_normalized": p70_drawdown_normalized,
    }


# ---------------------------------------------------------------------------
# Loss severity (retained for display, NOT used in final score)
# ---------------------------------------------------------------------------

def _compute_loss_severity(largest_loss: float, reference_scale: Optional[float]) -> Optional[float]:
    """Compute loss severity for display only. Not used in risk_score."""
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
    total_predictions   Number of closed trades.
    largest_loss        Most negative single-trade PnL (negative float).
    average_win         Average winning-trade PnL (fallback reference scale).
    winning_trade_pnls  Positive PnL values from winning trades only.
    all_trade_pnls      All realized PnL values (preferred reference scale).

    Returns
    -------
    RiskScoreComponents
      risk_score = None          fewer than 5 predictions
      risk_score = 0-100         100 = Very Stable, 0 = Highly Volatile

    Scoring
    -------
    - Reference scale: trimmed mean of |PnL| (p10-p90)
    - Score = dd_rolling only (p70 rolling drawdown, threshold=2)
    - Loss severity and dd_max: computed for display, NOT in final score
    - Confidence penalties:
        < 5 trades  : Insufficient Data
        5-19 trades : max drawdown only, -20 penalty
        20-99 trades: dd_rolling (or max dd if no rolling), -15 penalty
        100+ trades : dd_rolling, no penalty
    """
    if winning_trade_pnls is None:
        winning_trade_pnls = []
    if all_trade_pnls is None:
        all_trade_pnls = []

    # Fewer than 5 predictions -> truly not enough data
    if total_predictions < 5:
        return RiskScoreComponents(
            risk_score=None,
            drawdown_score=None,
            loss_severity_score=None,
            max_drawdown_units=0.0,
            max_drawdown_pct=None,
            second_max_drawdown_units=None,
            second_max_drawdown_pct=None,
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

    # Loss severity: computed for display only, NOT used in risk_score
    loss_severity_score = _compute_loss_severity(largest_loss, reference_scale)

    risk_score: Optional[float] = None
    if drawdown_score is not None:
        risk_score = drawdown_score

        if total_predictions < 20:
            # Very small sample: moderate penalty (threshold already widened)
            risk_score = _clamp(risk_score - 10.0, 0.0, 100.0)
        elif total_predictions < 100:
            # Small sample: moderate penalty
            risk_score = _clamp(risk_score - 15.0, 0.0, 100.0)

        risk_score = round(risk_score, 1)

    def _r4(v: Optional[float]) -> Optional[float]:
        return round(v, 4) if v is not None else None

    # Top 2 drawdowns for display
    top_dds = _compute_top_drawdowns(equity_curve, n=2)
    dd1 = top_dds[0] if len(top_dds) > 0 else None
    dd2 = top_dds[1] if len(top_dds) > 1 else None

    return RiskScoreComponents(
        risk_score=risk_score,
        drawdown_score=round(drawdown_score, 1) if drawdown_score is not None else None,
        loss_severity_score=round(loss_severity_score, 1) if loss_severity_score is not None else None,
        max_drawdown_units=round(dd1["units"], 4) if dd1 else round(dd["max_drawdown_units"], 4),
        max_drawdown_pct=round(dd1["pct"], 2) if dd1 else None,
        second_max_drawdown_units=round(dd2["units"], 4) if dd2 else None,
        second_max_drawdown_pct=round(dd2["pct"], 2) if dd2 else None,
        p90_drawdown_units=_r4(dd.get("p70_drawdown_units")),
        max_drawdown_normalized=_r4(dd.get("max_drawdown_normalized")),
        p90_drawdown_normalized=_r4(dd.get("p70_drawdown_normalized")),
        largest_loss=largest_loss,
        reference_scale=_r4(reference_scale),
        total_predictions=total_predictions,
        label=get_risk_label(risk_score),
    )
