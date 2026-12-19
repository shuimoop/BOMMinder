"""Decoupled Confidence-Based Audit Tri-State Router for BOMMinder.

Routes every BOM row into one of three workbench states using validation-frozen
thresholds (calibrated on held-out July ow_val orders):
  - Red    (Missing / OOV) : K=0 hard stop OR guarded action == MISSING (p_miss >= tau*)
  - Yellow (Human Audit)   : Non-red row with Axis 1 (tau_low <= p_miss < tau*)
                             OR Axis 2 (K >= 2 and 1 - p_pick >= tau_pick)
  - Green  (Auto-Pass)     : High-confidence row (Keep Original or Active Replace)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

RouteState = Literal["green", "yellow", "red"]


@dataclass(frozen=True)
class RouterConfig:
    """Validation-frozen confidence-based audit routing thresholds."""

    name: str
    tau_miss: float
    tau_low: float
    tau_pick: float  # Threshold on selection uncertainty u_sel = 1 - p_pick


# Exact frozen thresholds for Qwen3.5-9B Row SFT+GRPO (P2-FS) on ow_val (37 orders)
ROUTER_PRESETS: dict[str, RouterConfig] = {
    "val_5pct": RouterConfig(
        name="Val 5% Audit Budget",
        tau_miss=0.8176,
        tau_low=0.1645,
        tau_pick=0.1645,
    ),
    "val_10pct": RouterConfig(
        name="Val 10% Audit Budget",
        tau_miss=0.8176,
        tau_low=0.0097,
        tau_pick=0.0873,
    ),
}


@dataclass(frozen=True)
class RouteDecision:
    """Tri-state routing outcome consumed by the BOMMinder audit workbench."""

    state: RouteState
    sub_state: str  # keep_original | active_replace | audit_axis1 | audit_axis2 | audit_both | missing_k0 | missing_kge1
    audit_axis: str | None  # None | "axis1_ood" | "axis2_pick" | "both"
    p_miss: float
    p_pick: float
    u_sel: float


def route_row(
    *,
    pool_size: int,
    guarded_action: str,
    p_miss: float,
    p_pick: float,
    is_ref_pick: bool = True,
    config: RouterConfig = ROUTER_PRESETS["val_10pct"],
) -> RouteDecision:
    """Assign a BOM row to Green (Auto-Pass), Yellow (Human Audit), or Red (Missing/OOV)."""
    p_miss = min(1.0, max(0.0, float(p_miss)))
    p_pk = min(1.0, max(0.0, float(p_pick)))
    u_sel = max(0.0, 1.0 - p_pk)

    # 1. Stage 1 deterministic K=0 hard stop
    if pool_size <= 0:
        return RouteDecision(
            state="red",
            sub_state="missing_k0",
            audit_axis=None,
            p_miss=1.0,
            p_pick=0.0,
            u_sel=1.0,
        )

    # 2. Guarded Stage 2 semantic OOV missing-part detection
    if guarded_action.upper() == "MISSING":
        return RouteDecision(
            state="red",
            sub_state="missing_kge1",
            audit_axis=None,
            p_miss=p_miss,
            p_pick=p_pk,
            u_sel=u_sel,
        )

    # 3. Decoupled Confidence-Based Audit Gray-Zone Audit (Yellow)
    axis1_hit = p_miss >= config.tau_low
    axis2_hit = pool_size >= 2 and u_sel >= config.tau_pick
    if axis1_hit and axis2_hit:
        return RouteDecision("yellow", "audit_both", "both", p_miss, p_pk, u_sel)
    if axis1_hit:
        return RouteDecision("yellow", "audit_axis1", "axis1_ood", p_miss, p_pk, u_sel)
    if axis2_hit:
        return RouteDecision("yellow", "audit_axis2", "axis2_pick", p_miss, p_pk, u_sel)

    # 4. High-Confidence Auto-Pass (Green)
    sub = "keep_original" if is_ref_pick else "active_replace"
    return RouteDecision("green", sub, None, p_miss, p_pk, u_sel)
