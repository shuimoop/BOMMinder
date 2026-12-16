# BOMMinder: An On-Premise Human-in-the-Loop System for Industrial BOM Part Selection and Missing-Part Detection

[![Venue](https://img.shields.io/badge/COLING%202027-System%20Demonstrations-1d4ed8.svg)](#citation)
[![License: MIT](https://img.shields.io/badge/License-MIT-059669.svg)](LICENSE)
[![Deployment](https://img.shields.io/badge/Deployment-On--Premise%20Single--GPU-4338ca.svg)](#architecture)
[![Python](https://img.shields.io/badge/Python-3.10%2B-334155.svg)](#quickstart-1-minute)

**BOMMinder** is an on-premise human-in-the-loop system for industrial electric-motor Bill of Materials (BOM) adaptation. Given free-text customer technical requirements, a reference BOM, and an Enterprise Resource Planning (ERP) master database of **280,447 ERP master items spanning 24 structured attributes**, BOMMinder frames every first-level BOM row as a two-step decision—checking for missing catalog parts (**`MISSING`**) before selecting the exact ERP part code (**`SELECT`**)—and routes each row into an **interactive three-state review dashboard** (**Green / Yellow / Red**) running locally on a single GPU.

---

## Architecture

![BOMMinder Architecture](assets/fig1_architecture.png)

- **Stage 1 — Deterministic Hard-Field Retrieval & `K=0` Fast Bypass**: Queries the ERP master database on 10 structured attributes, deduplicates exact-remark collisions into equivalence classes $C_i$, and immediately flags empty candidate sets ($K=0$) as missing parts without calling the LLM.
- **Stage 2 — Single-GPU Verification & Routing Pipeline**: Combines part-level **two-step few-shot prompting**, a fine-tuned local **`Qwen3.5-9B` (LoRA SFT + verifiable-reward GRPO)** model accelerated by `vLLM 0.28` Automatic Prefix Caching (`2.45 s/order`), a **bidirectional domain rule guardrail** (4-rule reverse firewall + forward verifier + frozen missing-part gate $\tau^* = 0.8176$), and a decoupled **Dual-Axis Tri-State Router** separating missing-part risk ($p_{\text{miss}}$) from selection uncertainty ($1 - p_{\text{pick}}$).

## Interactive Three-State Review Dashboard

![BOMMinder Interactive Three-State Review Dashboard](assets/ui_preview_case1.png)

<details>
<summary>View Case 3 Deterministic K=0 Hard-Stop & Real Frozen-Catalog Interception UI</summary>

![BOMMinder Case 3 K=0 View](assets/ui_preview_case3_k0.png)

</details>

---

## Quickstart (1 Minute)

The FastAPI service backend and integrated interactive review interface have zero external network dependencies (no cloud API keys, no external CDN requests, and no GPU required to inspect the anonymized sandbox orders):

```bash
pip install -r requirements.txt
python -m uvicorn demo_app.app:app --host 127.0.0.1 --port 8088
```

Open **`http://127.0.0.1:8088`** to explore the three built-in anonymized demonstration orders:
- **Case 1 (`ORD-2026-0801` · All-in-One Case)**: 17 L1 rows featuring Green Keep/Active Replace, Yellow dual-axis audit (`Line 1.4` selection uncertainty & `Line 1.12` missing-part risk), and Red semantic missing-part alerts (`Line 1.9` RAL7030 coating gap & `Line 1.16` 3PTC-150 gap).
- **Case 2 (`ORD-2026-0802` · Multi-Customization High-Protection Order)**: 35 L1 rows with consecutive active replacements (including semantic PT100 swaps) and live missing-part interception.
- **Case 3 (`ORD-2026-0803` · Real Frozen-Catalog Interception)**: 20 L1 rows evaluated against a real July-31 frozen catalog snapshot, demonstrating deterministic `K=0` hard stop (`Line 1.9`) alongside `K≥1` semantic missing-part interception with closest engineering reference `suggest_pick` (`Line 1.1`).
- **Interactive Controls**: Click any KPI card to filter rows, inspect dual-axis uncertainty gauges against validation-frozen thresholds $(\tau_{\text{low}}, \tau^*, \tau_{\text{pick}})$, click **Accept / Override Pick** to turn Yellow rows into **Verified Green**, toggle **`EN / EN+ZH`** bilingual remarks, upload custom `.xlsx`/`.json` BOMs, and commit the finalized BOM, engineer override log, and new-part requests directly to the ERP/BOM database via API (with optional **3-sheet `.xlsx` audit export** — `Verified_BOM`, `New_Part_Requests`, `Order_Metadata` — in the standalone demo sandbox).

Run the automated end-to-end health check:
```bash
python demo_app/self_test.py
```

---

## Core Evaluation Results

All numbers below align strictly with our COLING 2027 evaluation on **145 real August production orders** (3,524 in-library L1 rows + 174 controlled missing-part rows; zero format errors across all fine-tuned row models; 2,000 order-level paired bootstrap resamples):

| System / Configuration | Missing F1 | In-Lib FM ↓ | $K{\ge}2$ F1 | Order EM | AUPRC | Audit% | Auto-Pass Err ↓ | Rework-Free | Latency (s/order) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `DeepSeek-V4.1-Flash` (8-Acc., Row Few-Shot) | 83.04% | 26 | 69.03% | 66.9% | 0.9285 | 13.7% | 0.57% | 75.2% | 6.34$^\dagger$ |
| **`BOMMinder` (`Qwen3.5-9B` SFT+GRPO, Row Few-Shot)** | **89.10%**$^{\ast\ast}$ | **4** (-84.6%) | **72.13%** | **75.9%**$^{\ast\ast}$ | **0.9663** | **11.1%** | **0.51%** | **89.7%** (130/145) | **2.45** (9.6×) |

- **Audit%** denotes the share of all BOM rows routed to the Yellow queue for human verification.
- $^{\ast\ast}$ Statistically significant vs. `DeepSeek-V4.1-Flash` under 2,000 paired order-level bootstrap resamples: Missing F1 **+6.06 pp** ($p=0.009$), Exact Order Match **+9.0 pp** ($p=0.006$).
- $^\dagger$ 32-way concurrent API calls on an 8-accelerator server; **BOMMinder** runs on **1× RTX A6000 (48 GB)** with `vLLM 0.28` + Automatic Prefix Caching (**9.6×** speedup over serial row decoding at 23.64 s/order, **11.0×** over 9B single-pass decoding at 26.83 s/order).
- **Cross-Month Frozen-Catalog Generalization (358 Real New Parts across Jul + Aug)**: **93.9%** end-to-end interception (**336/358**: **264** `K=0` parts caught deterministically without LLM calls + **72/94** `K≥1` semantic new parts caught under the 10% audit budget).
- **Aug–Sep Factory Pilot (957 Orders / 25,706 Rows)**: Downstream **high-stability attribute inheritance** lifts local `Qwen3.5-9B` row accuracy to **92.49%** (**+19 / -0** net rescued rows) with a **0.25%** in-library false-missing rate.

---

## Repository Structure

```text
.
├── assets/                   # High-resolution architecture diagram & anonymized UI previews
├── bomminder/                 # Modular core inference, guardrail, and routing library
│   ├── prompts.py            # Two-step few-shot prompt builder, JSON parser & logprobs extractor
│   ├── guardrail.py          # Bidirectional domain rule guardrail (4-rule reverse FW + forward verifier + tau*)
│   ├── router.py             # Decoupled dual-axis tri-state router (frozen 5% & 10% audit-budget presets)
│   └── vllm_runner.py        # Single-GPU vLLM Automatic Prefix Caching batched order inference runner
├── demo_app/                 # Integrated FastAPI backend & interactive three-state review dashboard
│   ├── app.py                # REST API (orders, live override, .xlsx/.json upload, DB commit / 3-sheet .xlsx export)
│   ├── config.json           # System title, engine badge, and port configuration
│   ├── data/demo_orders.json # 3 strictly anonymized demonstration orders
│   ├── static/index.html     # Zero-CDN industrial light single-page interface
│   └── self_test.py          # Automated zero-leakage, core module, API & audit export verification
├── LICENSE                   # MIT License
└── requirements.txt          # Minimal Python dependencies
```

---

## Data Privacy & Commercial Confidentiality

This repository releases the complete **BOMMinder** framework (`bomminder/`), the integrated FastAPI service and interactive three-state review dashboard (`demo_app/`), and three strictly anonymized demonstration orders (`ORD-2026-0801` through `ORD-2026-0803`) with format-preserving synthetic ERP codes (`M02.xxx.xxx.XXXX`) and placeholder customer identifiers (`Customer-A/B/C`).

Raw enterprise ERP master tables, proprietary customer technical agreements, mechanical drawings, and production model weights are withheld under commercial confidentiality agreements. BOMMinder is designed strictly as a human-in-the-loop engineering decision aid requiring final process-engineer sign-off prior to manufacturing release.

---

## Citation

If you find **BOMMinder** useful in your research or industrial deployment, please cite our COLING 2027 System Demonstration paper:

```bibtex
@inproceedings{bomminder2027coling,
  title     = {{BOMMinder}: An On-Premise Human-in-the-Loop System for Industrial {BOM} Part Selection and Missing-Part Detection},
  author    = {BOMMinder Authors},
  booktitle = {Proceedings of the 32nd International Conference on Computational Linguistics (COLING 2027): System Demonstrations},
  year      = {2027}
}
```

## License

Released under the [MIT License](LICENSE).
