"""ow_guard_v2: Symbolic guardrail and calibrated OOV probability gate.

Combines three lightweight deterministic verification stages over Stage 2 logits:
  1. 4-Rule Reverse Firewall (suppresses spurious MISSING false alarms)
  2. Validation-Calibrated OOV Gate tau* = 0.8176 (calibrated on held-out ow_val)
  3. Forward Verifier (recovers explicit coating / sensor / protection OOV gaps)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Sequence

from .prompts import Candidate

# Six exterior component families governed by explicit powder-coating requirements
COATING_PARTS = frozenset(
    {
        "motor frame",
        "frame",
        "endshield",
        "drive-end endshield",
        "non-drive-end endshield",
        "fan cover",
        "terminal box",
        "terminal box cover",
        "bearing cap",
    }
)

# Component families governed by thermal protection sensors (PTC / PT100)
SENSOR_PARTS = frozenset(
    {
        "wound stator core",
        "stator",
        "terminal box hardware kit",
        "terminal box",
        "lead wire",
        "bearing assembly",
        "endshield",
    }
)

# Component families governed by salt-spray / fastener surface treatment
FASTENER_PARTS = frozenset(
    {
        "fastener",
        "screw",
        "bolt",
        "washer",
        "eyebolt",
        "terminal box hardware kit",
    }
)

RAL_RE = re.compile(r"\bRAL\s*([0-9]{4})\b", re.IGNORECASE)
PTC_RE = re.compile(r"\b(\d*PTC(?:-\d+)?)\b", re.IGNORECASE)
PT100_RE = re.compile(r"\b(PT100)\b", re.IGNORECASE)
SALT_RE = re.compile(r"\b(\d+\s*h(?:our)?s?\s*salt\s*spray)\b", re.IGNORECASE)


@dataclass(frozen=True)
class GuardrailConfig:
    """Calibrated guardrail parameters calibrated on held-out validation orders."""

    tau_miss: float = 0.8176
    enable_reverse_firewall: bool = True
    enable_tau_gate: bool = True
    enable_forward_verifier: bool = True


@dataclass
class GuardResult:
    """Final guarded decision and structured audit trail."""

    action: str  # "SELECT" | "MISSING"
    pick: int | None
    suggest_pick: int | None
    p_miss: float
    flags: list[str] = field(default_factory=list)
    model_reason: str = ""


def _normalize_part(name: str) -> str:
    return " ".join(name.strip().lower().split())


def _is_coating_part(part_name: str) -> bool:
    p = _normalize_part(part_name)
    return any(tok in p for tok in COATING_PARTS)


def _is_sensor_part(part_name: str) -> bool:
    p = _normalize_part(part_name)
    return any(tok in p for tok in SENSOR_PARTS)


def _is_fastener_part(part_name: str) -> bool:
    p = _normalize_part(part_name)
    return any(tok in p for tok in FASTENER_PARTS)


def _find_ref_idx(candidates: Sequence[Candidate], fallback: int | None = None) -> int:
    for c in candidates:
        if c.is_ref:
            return c.idx
    if fallback is not None and 1 <= fallback <= len(candidates):
        return fallback
    return 1


def _detect_forward_gap(
    part_name: str,
    order_specs: str,
    candidates: Sequence[Candidate],
) -> tuple[str | None, str]:
    """Deterministic forward check for explicit, part-relevant OOV gaps."""
    specs_upper = order_specs.upper()
    descriptions_upper = [c.description.upper() for c in candidates]

    # Forward Check A: Explicit RAL powder coating on an exterior painted part
    if _is_coating_part(part_name) and ("POWDER" in specs_upper or "COATING" in specs_upper):
        ral_codes = [f"RAL{m.group(1)}" for m in RAL_RE.finditer(order_specs)]
        for ral in ral_codes:
            if not any(ral in r for r in descriptions_upper):
                return "FORWARD_COATING_GAP", f"Explicit {ral} powder-coating requirement missing from all K={len(candidates)} candidates."

    # Forward Check B: Explicit PTC thermal sensor requirement
    if _is_sensor_part(part_name):
        ptc_matches = [m.group(1).upper() for m in PTC_RE.finditer(order_specs)]
        for ptc in ptc_matches:
            if not any("PTC" in r for r in descriptions_upper):
                return "FORWARD_PTC_THERMAL_GAP", f"Explicit {ptc} requirement absent from all K={len(candidates)} candidates."

        if PT100_RE.search(order_specs) and not any("PT100" in r for r in descriptions_upper):
            return "FORWARD_PT100_THERMAL_GAP", f"Explicit PT100 requirement absent from all K={len(candidates)} candidates."

    # Forward Check C: Explicit salt-spray test on fastener/hardware parts
    if _is_fastener_part(part_name):
        salt = SALT_RE.search(order_specs)
        if salt and not any("SALT" in r or "304" in r or "316" in r or "STAINLESS" in r for r in descriptions_upper):
            return "SALT_SPRAY_GAP", f"Explicit {salt.group(1)} requirement unsatisfied across pool."

    return None, ""


def apply_ow_guard_v2(
    *,
    part_name: str,
    order_specs: str,
    candidates: Sequence[Candidate],
    raw_action: str,
    raw_pick: int | None,
    raw_suggest_pick: int | None,
    p_miss: float,
    config: GuardrailConfig = GuardrailConfig(),
) -> GuardResult:
    """Apply ow_guard_v2 symbolic verification to a Stage 2 row prediction."""
    flags: list[str] = []
    action = raw_action.upper()
    pick = raw_pick
    suggest = raw_suggest_pick
    effective_p_miss = float(p_miss)
    model_reason = ""

    if not candidates:
        return GuardResult(
            action="MISSING",
            pick=None,
            suggest_pick=None,
            p_miss=1.0,
            flags=["K0_HARD_STOP"],
            model_reason="Stage 1 empty candidate pool (K=0); deterministic hard stop.",
        )

    fallback_idx = _find_ref_idx(candidates, suggest or pick)
    gap_code, gap_desc = _detect_forward_gap(part_name, order_specs, candidates)

    # ------------------------------------------------------------------
    # Step 1: 4-Rule Reverse Firewall (revert spurious MISSING alarms)
    # ------------------------------------------------------------------
    if config.enable_reverse_firewall and action == "MISSING":
        specs_upper = order_specs.upper()
        reverted = False

        # Rule R1: Whole-motor liquid paint must not trigger sub-part powder-coating OOV
        if not _is_coating_part(part_name) and RAL_RE.search(order_specs) and gap_code is None:
            flags.append("REV_FW_R1_NON_COATING_PART")
            reverted = True
        elif _is_coating_part(part_name) and "LIQUID PAINT" in specs_upper and "POWDER" not in specs_upper and gap_code is None:
            flags.append("REV_FW_R1_LIQUID_PAINT_SCOPE")
            reverted = True

        # Rule R2: Cross-part sensor/fastener requirement isolation (no part-relevant conflict)
        if not reverted and gap_code is None and not _is_sensor_part(part_name) and (PTC_RE.search(order_specs) or PT100_RE.search(order_specs)):
            flags.append("REV_FW_R2_CROSS_PART_ISOLATION")
            reverted = True

        # Rule R3: Reference candidate already satisfies all explicit part-relevant requirements
        if not reverted and gap_code is None and any(c.is_ref for c in candidates):
            has_explicit_ral = _is_coating_part(part_name) and bool(RAL_RE.search(order_specs))
            has_explicit_sensor = _is_sensor_part(part_name) and bool(PTC_RE.search(order_specs) or PT100_RE.search(order_specs))
            if not has_explicit_ral and not has_explicit_sensor and effective_p_miss < 0.95:
                flags.append("REV_FW_R3_NO_EXPLICIT_CONFLICT")
                reverted = True

        # Rule R4: Empty or routine order technical specs cannot justify OOV missing
        if not reverted and len(order_specs.strip()) < 4:
            flags.append("REV_FW_R4_EMPTY_SPECS")
            reverted = True

        if reverted:
            action = "SELECT"
            pick = suggest if (suggest is not None and 1 <= suggest <= len(candidates)) else fallback_idx
            suggest = None
            model_reason = "Reverse firewall reverted unsupported MISSING call to closest aligned candidate."

    # ------------------------------------------------------------------
    # Step 2: Validation-Frozen OOV Gate (tau* = 0.8176)
    # ------------------------------------------------------------------
    if config.enable_tau_gate and action == "MISSING" and effective_p_miss < config.tau_miss:
        flags.append(f"TAU_GATE_FALLBACK(p={effective_p_miss:.3f}<{config.tau_miss:.4f})")
        action = "SELECT"
        pick = suggest if (suggest is not None and 1 <= suggest <= len(candidates)) else fallback_idx
        suggest = None
        model_reason = f"p_miss below frozen threshold tau*={config.tau_miss:.4f}; routed via fallback pick."

    # ------------------------------------------------------------------
    # Step 3: Forward Verifier (recover explicit deterministic OOV gaps)
    # ------------------------------------------------------------------
    if config.enable_forward_verifier and gap_code is not None:
        flags.append(f"FWD_VERIFIER_{gap_code}")
        if action != "MISSING":
            suggest = pick if (pick is not None and 1 <= pick <= len(candidates)) else fallback_idx
            pick = None
            action = "MISSING"
        effective_p_miss = max(effective_p_miss, config.tau_miss)
        model_reason = gap_desc

    if not flags:
        flags.append("GUARD_PASS")

    return GuardResult(
        action=action,
        pick=pick,
        suggest_pick=suggest,
        p_miss=effective_p_miss,
        flags=flags,
        model_reason=model_reason or "Passed ow_guard_v2 symbolic verification.",
    )
