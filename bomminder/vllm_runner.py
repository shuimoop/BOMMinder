"""Single-GPU vLLM Automatic Prefix Caching batched row-level runner for BOMMinder.

Reference deployment script demonstrating how an entire order's L1 BOM rows
(20-50 rows) share the order-level KV-cache prefix and decode in one batch
(~2.45s/order on a single 48 GB RTX A6000 with vLLM >= 0.28).

Example:
    python -m bomminder.vllm_runner \
        --model-path /path/to/qwen3.5-9b-bomminder-merged \
        --orders-jsonl sample_orders.jsonl \
        --out-jsonl predictions.jsonl \
        --budget val_10pct
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from .guardrail import GuardrailConfig, apply_ow_guard_v2
from .prompts import (
    DEFAULT_PREFIX,
    Candidate,
    RowInput,
    build_p2_messages,
    compute_action_posterior,
    parse_decision_json,
)
from .router import ROUTER_PRESETS, route_row


def _extract_token_logprobs(output_obj: Any, pool_size: int) -> tuple[float, float, float]:
    """Extract exact (p_miss, p_pick, u_sel) from a vLLM CompletionOutput with logprobs."""
    lp_seq = getattr(output_obj, "logprobs", None) or []
    action_lps: dict[str, float] = {}
    if lp_seq:
        for tok_info in lp_seq[0].values():
            decoded = getattr(tok_info, "decoded_token", "") or ""
            action_lps[decoded] = float(tok_info.logprob)

    # Locate the first integer candidate index token in 1..K after "pick"
    pick_lp: float | None = None
    tokens = [getattr(next(iter(step.values())), "decoded_token", "") for step in lp_seq if step]
    for idx, step in enumerate(lp_seq):
        if not step:
            continue
        top = next(iter(step.values()))
        tok = (getattr(top, "decoded_token", "") or "").strip()
        if tok.isdigit() and 1 <= int(tok) <= pool_size:
            prev_ctx = "".join(tokens[max(0, idx - 4) : idx])
            if "pick" in prev_ctx and "suggest" not in prev_ctx:
                pick_lp = float(top.logprob)
                break

    return compute_action_posterior(action_lps, pick_lp)


def run_batched_inference(
    model_path: str,
    orders: list[dict[str, Any]],
    budget: str = "val_10pct",
    max_model_len: int = 8192,
    gpu_memory_utilization: float = 0.90,
) -> list[dict[str, Any]]:
    """Run single-GPU vLLM prefix-cached batch inference over a list of orders."""
    try:
        from vllm import LLM, SamplingParams
    except ImportError as exc:
        raise RuntimeError(
            "vLLM is required only for live local GPU inference (pip install vllm>=0.28). "
            "The interactive workbench demo runs offline without vLLM."
        ) from exc

    router_cfg = ROUTER_PRESETS[budget]
    guard_cfg = GuardrailConfig(tau_miss=router_cfg.tau_miss)

    llm = LLM(
        model=model_path,
        enable_prefix_caching=True,
        max_model_len=max_model_len,
        gpu_memory_utilization=gpu_memory_utilization,
        trust_remote_code=True,
    )
    tokenizer = llm.get_tokenizer()
    sampling = SamplingParams(
        temperature=0.0,
        max_tokens=96,
        logprobs=10,
    )

    results: list[dict[str, Any]] = []
    for order in orders:
        t0 = time.perf_counter()
        order_rows = order.get("rows", [])
        kge1_indices: list[int] = []
        prompts: list[str] = []
        row_objs: list[RowInput] = []

        for idx, r in enumerate(order_rows):
            cands = [
                Candidate(
                    idx=i + 1,
                    code=str(c["code"]),
                    remark=str(c.get("remark", "")),
                    is_ref=bool(c.get("is_ref", False)),
                )
                for i, c in enumerate(r.get("candidates", []))
            ]
            row_in = RowInput(
                order_specs=str(order.get("order_specs", "")),
                motor_model=str(order.get("motor_model", "")),
                part_name=str(r.get("part_name", "")),
                ref_code=str(r.get("ref_code", "")),
                ref_remark=str(r.get("ref_remark", "")),
                candidates=cands,
                hard_changed=bool(r.get("hard_changed", False)),
            )
            row_objs.append(row_in)
            if cands:
                msgs = build_p2_messages(row_in)
                rendered = tokenizer.apply_chat_template(
                    msgs,
                    tokenize=False,
                    add_generation_prompt=True,
                    enable_thinking=False,
                )
                prompts.append(rendered + DEFAULT_PREFIX)
                kge1_indices.append(idx)

        outputs = llm.generate(prompts, sampling) if prompts else []
        out_map = {row_i: out.outputs[0] for row_i, out in zip(kge1_indices, outputs)}

        row_decisions: list[dict[str, Any]] = []
        for idx, row_in in enumerate(row_objs):
            if not row_in.candidates:
                rd = route_row(pool_size=0, guarded_action="MISSING", p_missing=1.0, p_pick=0.0, config=router_cfg)
                row_decisions.append(
                    {
                        "line_no": order_rows[idx].get("line_no", f"1.{idx+1}"),
                        "action": "MISSING",
                        "state": rd.state,
                        "sub_state": rd.sub_state,
                        "p_missing": 1.0,
                        "p_pick": 0.0,
                        "flags": ["K0_HARD_STOP"],
                    }
                )
                continue

            comp = out_map[idx]
            full_json = DEFAULT_PREFIX + comp.text
            parsed = parse_decision_json(full_json, len(row_in.candidates))
            p_miss, p_pick, _ = _extract_token_logprobs(comp, len(row_in.candidates))
            guarded = apply_ow_guard_v2(
                part_name=row_in.part_name,
                order_specs=row_in.order_specs,
                candidates=row_in.candidates,
                raw_action=parsed["action"],
                raw_pick=parsed["pick"],
                raw_suggest_pick=parsed["suggest_pick"],
                p_missing=p_miss,
                config=guard_cfg,
            )
            is_ref = bool(
                guarded.pick is not None
                and row_in.candidates[guarded.pick - 1].is_ref
            )
            rd = route_row(
                pool_size=len(row_in.candidates),
                guarded_action=guarded.action,
                p_missing=guarded.p_missing,
                p_pick=p_pick,
                is_ref_pick=is_ref,
                config=router_cfg,
            )
            row_decisions.append(
                {
                    "line_no": order_rows[idx].get("line_no", f"1.{idx+1}"),
                    "action": guarded.action,
                    "pick": guarded.pick,
                    "suggest_pick": guarded.suggest_pick,
                    "state": rd.state,
                    "sub_state": rd.sub_state,
                    "audit_axis": rd.audit_axis,
                    "p_missing": round(rd.p_missing, 4),
                    "p_pick": round(rd.p_pick, 4),
                    "flags": guarded.flags,
                    "reason": parsed["reason"],
                }
            )

        elapsed = round(time.perf_counter() - t0, 3)
        results.append(
            {
                "order_id": order.get("order_id", "ORD-UNKNOWN"),
                "latency_sec": elapsed,
                "rows": row_decisions,
            }
        )
    return results


def main() -> int:
    ap = argparse.ArgumentParser(description="BOMMinder single-GPU vLLM batched order runner")
    ap.add_argument("--model-path", required=True, help="Local path or HuggingFace repo ID for fine-tuned Qwen3.5-9B")
    ap.add_argument("--orders-jsonl", required=True, help="Input orders JSONL file")
    ap.add_argument("--out-jsonl", required=True, help="Output predictions JSONL file")
    ap.add_argument("--budget", choices=list(ROUTER_PRESETS.keys()), default="val_10pct")
    ap.add_argument("--max-model-len", type=int, default=8192)
    args = ap.parse_args()

    orders = [
        json.loads(line)
        for line in Path(args.orders_jsonl).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    preds = run_batched_inference(
        model_path=args.model_path,
        orders=orders,
        budget=args.budget,
        max_model_len=args.max_model_len,
    )
    out_path = Path(args.out_jsonl)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        for rec in preds:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"Wrote {len(preds)} order predictions to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
