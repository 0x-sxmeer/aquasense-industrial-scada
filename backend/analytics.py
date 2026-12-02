"""Pure mathematical, BIS IS 10500:2012, AI diagnostics, DES forecast & calibration logic."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from backend.config import CALIBRATION_SPECS, PARAM_ORDER, PARAMS

_EPS = 1e-9


def effective_warn_bounds(k: str) -> tuple[float, float]:
    """Return (warn_lo, warn_hi) applying 8% safe-span margin where acc == perm.

    Excludes zero lower bounds (tur, tds) so 0.0 remains S0 Acceptable.
    """
    p = PARAMS[k]
    span_acc = p.acc_hi - p.acc_lo
    margin = round(0.08 * span_acc, 9)
    warn_lo = p.acc_lo + margin if (p.acc_lo == p.perm_lo and p.acc_lo > 0.0) else p.acc_lo
    warn_hi = p.acc_hi - margin if (p.acc_hi == p.perm_hi) else p.acc_hi
    return warn_lo, warn_hi


def eval_state(k: str, v: float) -> int:
    """Evaluate BIS IS 10500:2012 + Fig. 4 8% safe-span state: 0=S0, 1=S1, 2=S2."""
    if not math.isfinite(v):
        return 2
    p = PARAMS[k]
    if v < p.perm_lo or v > p.perm_hi:
        return 2
    warn_lo, warn_hi = effective_warn_bounds(k)
    if v < warn_lo - _EPS or v > warn_hi + _EPS:
        return 1
    return 0


def sub_score(k: str, v: float) -> float:
    """Compute BIS/CPCB sub-score in [0.0, 100.0] (S0=100, S1=75, S2<=60)."""
    if not math.isfinite(v):
        return 0.0
    p = PARAMS[k]
    state = eval_state(k, v)
    if state == 0:
        return 100.0

    if state == 1:
        return 75.0

    span = max(1.0, p.perm_hi - p.perm_lo)
    dev = (v - p.perm_hi) if v > p.perm_hi else (p.perm_lo - v)
    half_scale = 0.5 * span
    if v < p.perm_lo and p.perm_lo > 0.0:
        half_scale = min(half_scale, max(0.05, 0.5 * p.perm_lo))
    return max(0.0, 60.0 * (1.0 - min(1.0, dev / half_scale)))


def compute_wqi(
    readings: Mapping[str, float],
    exclude_keys: set[str] | None = None,
) -> float:
    """Compute weighted composite WQI clamped to [0.0, 100.0]."""
    excluded = exclude_keys or set()
    weighted_sum = 0.0
    total_weight = 0.0
    for k in PARAM_ORDER:
        if k in excluded or k not in readings:
            continue
        w = PARAMS[k].weight
        weighted_sum += w * sub_score(k, float(readings[k]))
        total_weight += w
    if total_weight <= 0.0:
        return 0.0
    q = weighted_sum / total_weight
    return round(min(100.0, max(0.0, q)), 6)


def wqi_band(q: float) -> str:
    """Return BIS/CPCB quality band: Good (>=85), Fair (60-84), Poor (<60)."""
    score = round(q)
    if score >= 85:
        return "Good"
    if score >= 60:
        return "Fair"
    return "Poor"


def compute_window_stats(
    history: Sequence[Mapping[str, Any]],
    current: Mapping[str, float],
) -> tuple[dict[str, float], dict[str, float]]:
    """Compute rolling 20-sample Z-score and variance (plus N>=10 flatline check)."""
    z_scores: dict[str, float] = {}
    variances: dict[str, float] = {}

    for k in PARAM_ORDER:
        p = PARAMS[k]
        cur_val = float(current[k])
        prior_win = [
            float(r[k])
            for r in history[-20:]
            if k in r and r[k] is not None and math.isfinite(float(r[k]))
        ]
        if len(prior_win) >= 8 and math.isfinite(cur_val):
            mean = sum(prior_win) / len(prior_win)
            prior_var = sum((x - mean) ** 2 for x in prior_win) / len(prior_win)
            z = (cur_val - mean) / max(math.sqrt(prior_var), p.noise)
        else:
            z = 0.0

        cur_win = [
            float(r[k])
            for r in history[-19:]
            if k in r and r[k] is not None and math.isfinite(float(r[k]))
        ]
        if math.isfinite(cur_val):
            cur_win.append(cur_val)
        if len(cur_win) >= 8:
            cur_mean = sum(cur_win) / len(cur_win)
            var = sum((x - cur_mean) ** 2 for x in cur_win) / len(cur_win)
        else:
            var = p.noise * p.noise

        # Detect N >= 10 consecutive flatline on non-flow channels immediately
        if k != "flow" and len(history) >= 9 and math.isfinite(cur_val):
            win10 = [
                float(r[k])
                for r in history[-9:]
                if k in r and r[k] is not None and math.isfinite(float(r[k]))
            ] + [cur_val]
            if len(win10) >= 10:
                mean10 = sum(win10) / len(win10)
                var10 = sum((x - mean10) ** 2 for x in win10) / len(win10)
                if var10 < 1e-7:
                    var = var10

        z_scores[k] = z
        variances[k] = var

    return z_scores, variances


@dataclass(frozen=True)
class DiagnosticsResult:
    ai_state: str
    diagnosis: str
    badge_class: str
    confidence: int
    recommendation: str
    dm: float
    flatline_key: str | None
    flatline_param: str | None
    biofouled_keys: tuple[str, ...]
    per_sensor: list[dict[str, Any]]

    def to_api_dict(
        self,
        z_scores: Mapping[str, float],
        variances: Mapping[str, float],
        forecasts: Mapping[str, Any],
    ) -> dict[str, Any]:
        return {
            "aiState": self.ai_state,
            "diagnosis": self.diagnosis,
            "badgeClass": self.badge_class,
            "confidence": self.confidence,
            "recommendation": self.recommendation,
            "dm": round(self.dm, 4),
            "flatlineKey": self.flatline_key,
            "flatlineParam": self.flatline_param,
            "biofouledKeys": list(self.biofouled_keys),
            "zScores": {k: round(float(z_scores[k]), 4) for k in PARAM_ORDER},
            "variances": {k: float(variances[k]) for k in PARAM_ORDER},
            "forecasts": dict(forecasts),
            "perSensor": self.per_sensor,
        }


def compute_diagnostics(
    history_len: int,
    z_scores: Mapping[str, float],
    variances: Mapping[str, float],
    states: Mapping[str, int],
) -> DiagnosticsResult:
    """Classify Nominal (S0), Biofouling Flatline (SF), or Contamination (S2)."""
    sum_sq = 0.0
    biofouled: list[str] = []
    total_breached = 0
    non_biofouled_breached = 0
    per_sensor: list[dict[str, Any]] = []

    for k in PARAM_ORDER:
        z = float(z_scores[k])
        var = float(variances[k])
        st = int(states[k])
        sum_sq += z * z

        is_flat = history_len >= 10 and var < 1e-7 and k != "flow"
        if is_flat:
            biofouled.append(k)

        is_breached = abs(z) > 2.5 or st == 2
        if is_breached:
            total_breached += 1
            if not is_flat:
                non_biofouled_breached += 1

        if is_flat:
            diag_label = "FLATLINE / BIOFOULED"
        elif abs(z) > 3.0:
            diag_label = "ANOMALY SPIKE"
        elif st == 2:
            diag_label = "LIMIT BREACH"
        else:
            diag_label = "NORMAL"

        per_sensor.append(
            {
                "key": k,
                "name": PARAMS[k].name,
                "z": round(z, 3),
                "v": var,
                "diag": diag_label,
            }
        )

    dm = math.sqrt(sum_sq / len(PARAM_ORDER))
    biofouled_tuple = tuple(biofouled)
    first_key = biofouled[0] if biofouled else None
    first_name = PARAMS[first_key].name if first_key else None

    if biofouled and (non_biofouled_breached == 0 or (len(biofouled) == 1 and non_biofouled_breached <= 1)):
        return DiagnosticsResult(
            ai_state="SF",
            diagnosis=f"Sensor Biofouling / {first_name} Flatline Fault",
            badge_class="b-s1",
            confidence=94,
            recommendation=(
                f"Isolated variance collapse detected on {first_name} while correlated "
                "channels remain stable. Auto-wiper initiated; false XV-101 diversion inhibited."
            ),
            dm=dm,
            flatline_key=first_key,
            flatline_param=first_name,
            biofouled_keys=biofouled_tuple,
            per_sensor=per_sensor,
        )

    if total_breached >= 2 or dm > 2.2:
        return DiagnosticsResult(
            ai_state="S2",
            diagnosis="Correlated Contamination Event",
            badge_class="b-s2",
            confidence=min(99, round(82 + dm * 5)),
            recommendation=(
                "Multiple correlated parameters shifting together. "
                "Auto-diversion to Equalization Tank recommended."
            ),
            dm=dm,
            flatline_key=first_key,
            flatline_param=first_name,
            biofouled_keys=biofouled_tuple,
            per_sensor=per_sensor,
        )

    return DiagnosticsResult(
        ai_state="S0",
        diagnosis="Nominal Process",
        badge_class="b-s0",
        confidence=96,
        recommendation="All cross-correlated channels operating within expected variance.",
        dm=dm,
        flatline_key=None,
        flatline_param=None,
        biofouled_keys=(),
        per_sensor=per_sensor,
    )


def forecast_param(
    k: str,
    values: Sequence[float],
    alpha: float = 0.35,
    beta: float = 0.15,
) -> dict[str, Any]:
    """Forecast +30m and +60m using Holt's Double Exponential Smoothing."""
    vals = [float(x) for x in values[-25:] if x is not None and math.isfinite(float(x))]
    if not vals:
        return {
            "slopePerMin": 0.0,
            "f30": 0.0,
            "f60": 0.0,
            "eta": "Safe (>60m)",
        }

    latest = vals[-1]
    if len(vals) < 4:
        clamped = max(0.0, latest)
        slope_per_min = 0.0
        f30 = clamped
        f60 = clamped
    else:
        level = vals[0]
        trend = vals[1] - vals[0]
        for val in vals[1:]:
            prev_level = level
            level = alpha * val + (1.0 - alpha) * (level + trend)
            trend = beta * (level - prev_level) + (1.0 - beta) * trend
        slope_per_min = trend * 0.6
        f30 = max(0.0, level + slope_per_min * 30.0)
        f60 = max(0.0, level + slope_per_min * 60.0)

    if eval_state(k, latest) == 2:
        eta = "BREACHED"
    elif eval_state(k, f30) == 2:
        eta = "< 30 min"
    elif eval_state(k, f60) == 2:
        eta = "30–60 min"
    else:
        eta = "Safe (>60m)"

    d = PARAMS[k].decimals
    return {
        "slopePerMin": round(slope_per_min, 6),
        "f30": round(f30, d),
        "f60": round(f60, d),
        "eta": eta,
    }


def compute_plume_eta(dist_km: float, vel_ms: float) -> int:
    """Compute downstream plume arrival ETA in minutes with zero-safe defaults."""
    d = dist_km if dist_km > 0.0 else 1.0
    v = vel_ms if vel_ms > 0.0 else 0.5
    return round((d * 1000.0) / (v * 60.0))


def evaluate_calibration(
    key: str,
    ref: float,
    meas: float,
    prev_fails: int,
) -> tuple[bool, int, str]:
    """Evaluate a calibration check against CPCB July 2025 tolerances."""
    if key not in CALIBRATION_SPECS:
        raise KeyError(f"Unknown calibration parameter: {key}")
    if not (math.isfinite(ref) and math.isfinite(meas)):
        raise ValueError("Reference and measured values must be finite numbers")

    spec = CALIBRATION_SPECS[key]
    abs_dev = round(abs(meas - ref), 9)
    if spec.mode == "abs":
        out_of_tol = abs_dev > spec.tolerance
    else:
        if ref > 0.0:
            pct_dev = round((abs_dev / abs(ref)) * 100.0, 9)
            out_of_tol = pct_dev > spec.tolerance
        else:
            out_of_tol = abs_dev > spec.zero_ref_abs_tol

    new_fails = (prev_fails + 1) if out_of_tol else 0
    if new_fails >= 2:
        status = "MANDATORY RECALIBRATION"
    elif out_of_tol:
        status = "OUT OF TOLERANCE (1/2)"
    elif key == "nabl":
        status = "CERTIFIED"
    else:
        status = "COMPLIANT"

    return out_of_tol, new_fails, status
