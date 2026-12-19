"""P2 / P2-FS five-section two-step prompt builder, JSON parser, and logprob extractor."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

DEFAULT_PREFIX = '{"action": "'

SYSTEM_PROMPT_P2 = (
    "You are an industrial electric-motor BOM adaptation specialist. "
    "Given [Order Specs], [Reference Part], and a deduplicated [Candidate Pool] "
    "aligned on structured hard fields, perform a strict two-step decision:\n"
    "1) Existence Verification (OOV Check): Output action=\"MISSING\" ONLY when an "
    "explicit, part-relevant requirement in [Order Specs] conflicts with ALL candidates "
    "in [Candidate Pool]. Always provide the closest engineering reference as "
    "suggest_pick (1..K).\n"
    "2) Candidate Selection: Otherwise output action=\"SELECT\" and pick 1..K. "
    "If [Order Specs] introduces no conflicting requirement for this part, inherit "
    "the reference description. Ignore requirements targeting other components.\n"
    "Return valid JSON only matching one of:\n"
    '  {"action": "SELECT", "pick": <1..K>, "suggest_pick": null, "reason": "<=30 chars"}\n'
    '  {"action": "MISSING", "pick": null, "suggest_pick": <1..K>, "reason": "<=30 chars"}'
)


@dataclass(frozen=True)
class Candidate:
    """Single deduplicated ERP candidate in pool C_i (1-indexed)."""

    idx: int
    code: str
    description: str
    is_ref: bool = False


@dataclass(frozen=True)
class RowInput:
    """Structured BOM row payload entering Stage 2 inference."""

    order_specs: str
    motor_model: str
    part_name: str
    ref_code: str
    ref_description: str
    candidates: Sequence[Candidate]
    hard_changed: bool = False


@dataclass(frozen=True)
class Exemplar:
    """Part-level few-shot demonstration retrieved from historical training orders."""

    order_specs: str
    part_name: str
    ref_description: str
    pool_summary: str
    output_json: str


def _format_pool(candidates: Sequence[Candidate]) -> str:
    lines = []
    for c in candidates:
        marker = " [REF]" if c.is_ref else ""
        description = c.description.strip() or "(Standard / No Special Description)"
        lines.append(f"  #{c.idx} | {c.code}{marker} | {description}")
    return "\n".join(lines)


def build_p2_messages(
    row: RowInput,
    exemplars: Sequence[Exemplar] = (),
    system_prompt: str = SYSTEM_PROMPT_P2,
) -> list[dict[str, str]]:
    """Construct P2 (zero-shot) or P2-FS (Top-3 part-level few-shot) chat messages.

    By keeping the order specification block shared across all rows of an order,
    vLLM Automatic Prefix Caching reuses the KV-cache prefix across batched rows.
    """
    sections: list[str] = []

    if exemplars:
        ex_lines = ["[Part-Level Few-Shot Exemplars]"]
        for i, ex in enumerate(exemplars, start=1):
            ex_lines.append(
                f"Example {i} | Part: {ex.part_name} | Specs: {ex.order_specs} | "
                f"Ref: {ex.ref_description} | Pool: {ex.pool_summary}\n"
                f"Output: {ex.output_json}"
            )
        sections.append("\n".join(ex_lines))

    hard_tag = "Hard fields changed vs. reference" if row.hard_changed else "Hard fields aligned w/ reference"
    sections.append(
        "[Order Specs]\n"
        f"Motor Model: {row.motor_model}\n"
        f"Technical Requirements: {row.order_specs}"
    )
    sections.append(
        "[Reference Part]\n"
        f"Part Name: {row.part_name}\n"
        f"Ref Code: {row.ref_code} ({hard_tag})\n"
        f"Ref Description: {row.ref_description or '(Standard / No Special Description)'}"
    )
    sections.append(f"[Candidate Pool (K={len(row.candidates)})]\n{_format_pool(row.candidates)}")
    sections.append("[Output JSON]")

    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": "\n\n".join(sections)},
    ]


def parse_decision_json(raw_text: str, pool_size: int) -> dict[str, Any]:
    """Safely parse the first JSON decision object using raw_decode.

    Handles trailing text blocks or markdown fences without failing on suffix noise.
    """
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()

    start = cleaned.find("{")
    if start < 0:
        raise ValueError(f"No JSON object found in model output: {raw_text[:120]!r}")

    decoder = json.JSONDecoder()
    obj, _ = decoder.raw_decode(cleaned[start:])
    if not isinstance(obj, dict):
        raise ValueError("Decoded JSON root is not an object")

    action = str(obj.get("action", "")).strip().upper()
    if action not in ("SELECT", "MISSING"):
        raise ValueError(f"Invalid action {action!r}; expected SELECT or MISSING")

    pick = obj.get("pick")
    suggest = obj.get("suggest_pick")
    if action == "SELECT":
        if not isinstance(pick, int) or not (1 <= pick <= pool_size):
            raise ValueError(f"SELECT pick={pick!r} out of range 1..{pool_size}")
        suggest = None
    else:
        pick = None
        if suggest is not None and (not isinstance(suggest, int) or not (1 <= suggest <= pool_size)):
            suggest = 1 if pool_size >= 1 else None

    return {
        "action": action,
        "pick": pick,
        "suggest_pick": suggest,
        "reason": str(obj.get("reason", "")).strip(),
    }


def compute_action_posterior(
    action_token_logprobs: Mapping[str, float],
    pick_token_logprob: float | None = None,
) -> tuple[float, float, float]:
    """Extract exact token-level OOD risk (p_miss) and selection uncertainty (1 - p_pick).

    Given top-k logprobs at the first token after the fixed prefix '{"action": "':
        p_miss = exp(l_MISS) / (exp(l_MISS) + exp(l_SELECT))
    """
    l_miss = None
    l_sel = None
    for tok, lp in action_token_logprobs.items():
        norm = tok.strip().strip('"').upper()
        if norm.startswith("MISS") and (l_miss is None or lp > l_miss):
            l_miss = float(lp)
        elif norm.startswith("SEL") and (l_sel is None or lp > l_sel):
            l_sel = float(lp)

    if l_miss is not None and l_sel is not None:
        m = max(l_miss, l_sel)
        e_m = math.exp(l_miss - m)
        e_s = math.exp(l_sel - m)
        p_miss = e_m / (e_m + e_s)
    elif l_miss is not None:
        p_miss = min(1.0, math.exp(l_miss))
    elif l_sel is not None:
        p_miss = max(0.0, 1.0 - math.exp(l_sel))
    else:
        p_miss = 0.5

    p_pick = min(1.0, max(0.0, math.exp(pick_token_logprob))) if pick_token_logprob is not None else 1.0
    u_sel = max(0.0, 1.0 - p_pick)
    return p_miss, p_pick, u_sel
