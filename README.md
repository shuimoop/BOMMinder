# BOMGuard: An On-Premise Neuro-Symbolic Workbench for Open-World Industrial BOM Part Selection and Out-of-Vocabulary Interception

[![Venue](https://img.shields.io/badge/COLING%202027-System%20Demonstrations-1d4ed8.svg)](#citation)
[![License: MIT](https://img.shields.io/badge/License-MIT-059669.svg)](LICENSE)
[![Deployment](https://img.shields.io/badge/Deployment-On--Premise%20Single--GPU-4338ca.svg)](#architecture)
[![Python](https://img.shields.io/badge/Python-3.10%2B-334155.svg)](#quickstart-1-minute)

**BOMGuard** is an on-premise neuro-symbolic workbench for industrial electric-motor Bill of Materials (BOM) adaptation. Given free-text customer technical requirements, a reference skeleton BOM, and a structured ERP catalog, BOMGuard frames every first-level BOM row as a two-step decision—checking for out-of-vocabulary (**OOV / `MISSING`**) catalog gaps before selecting the exact ERP part code (**`SELECT`**)—and routes each row into an interactive **Green / Yellow / Red** audit workbench running completely offline on a single GPU.

---

## Architecture

![BOMGuard Architecture](assets/fig1_architecture.png)

- **Stage 1 — Deterministic Hard-Field Retrieval & `K=0` Fast Bypass**: Queries the ERP catalog on 10 structured hard attributes, deduplicates exact-remark collisions into equivalence classes $C_i$, and blocks structural `K=0` gaps deterministically at 100% precision before invoking the LLM.
- **Stage 2 — Single-GPU Neuro-Symbolic Engine**: Combines part-level zero-leakage few-shot (`P2-FS`) prompting, a fine-tuned local **`Qwen3.5-9B` (LoRA SFT + verifiable-reward GRPO)** model accelerated by `vLLM 0.28` Automatic Prefix Caching (`2.45 s/order`), a bidirectional symbolic guardrail (`ow_guard_v2`: 4-rule reverse firewall + forward verifier + frozen gate $\tau^* = 0.8176$), and a decoupled **Dual-Axis Tri-State Router** separating OOD risk ($p_{\text{miss}}$) from selection uncertainty ($1 - p_{\text{pick}}$).

## Interactive Audit Workbench

![BOMGuard Interactive Workbench](assets/ui_preview_case1.png)

<details>
<summary>View Case 3 Deterministic K=0 Hard-Stop & Real Temporal-Freeze Interception UI</summary>

![BOMGuard Case 3 K=0 View](assets/ui_preview_case3_k0.png)

</details>

---

## Quickstart (1 Minute)

The interactive web workbench is **100% self-contained and offline-capable** (no external API keys, no CDN requests, and no GPU required to explore the anonymized demo orders):

```bash
pip install -r requirements.txt
python -m uvicorn demo_app.app:app --host 127.0.0.1 --port 8088
```

Open **`http://127.0.0.1:8088`** in your browser to explore:
- **Case 1 (`ORD-2026-0801` · All-in-One Walkthrough)**: 17 L1 rows featuring Green Keep/Active Replace, Yellow dual-axis audit (`Line 1.4` Axis-2 & `Line 1.12` Axis-1), and Red semantic OOV gaps (`Line 1.9` RAL7030 coating gap & `Line 1.16` 3PTC-150 gap).
- **Case 2 (`ORD-2026-0802` · Multi-Customization High-Protection Order)**: 35 L1 rows with consecutive active replacements (including semantic PT100 swaps) and live OOV interception.
- **Case 3 (`ORD-2026-0803` · Real Temporal-Freeze Anti-Leakage)**: 20 L1 rows evaluated against a real frozen catalog snapshot, demonstrating deterministic `K=0` hard stop (`Line 1.9`) alongside `K≥1` semantic missing interception with closest reference `suggest_pick` (`Line 1.1`).
- **Interactive Controls**: Click any KPI card to filter rows, inspect dual-axis uncertainty gauges against frozen thresholds $(\tau_{\text{low}}, \tau^*, \tau_{\text{pick}})$, click **Accept / Override Pick** to turn Yellow rows into **Verified Green**, toggle **`EN / EN+ZH`** bilingual mode, upload custom `.xlsx`/`.json` BOMs, and export a styled **3-sheet verified `.xlsx` BOM** (`Verified_BOM`, `New_Part_Requests`, `Order_Metadata`).

Run the automated end-to-end health check:
```bash
python demo_app/self_test.py
```

---

## Core Evaluation Results

All figures below align strictly with our COLING 2027 evaluation on **145 real August production orders** (3,524 in-library rows + 174 Balanced-FGLO OOV rows; `bad=0` across all fine-tuned row models, 2,000 order-level paired bootstrap resamples):

| System / Configuration | OOV Miss-F1 | In-Lib FM ↓ | $K{\ge}2$ F1 | Order EM | AUPRC | Val 10% Rwk-Free | Auto-Pass Err ↓ | Latency (s/order) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `DeepSeek-V4.1-Flash` (8-Acc., Row `P2-FS`) | 83.04% | 26 | 69.03% | 66.9% | 0.9285 | 75.2% | 0.57% | 6.34$^\dagger$ |
| **`BOMGuard` (`Qwen3.5-9B` SFT+GRPO, `P2-FS`)** | **89.10%**$^{\ast\ast}$ | **4** (-84.6%) | **72.13%** | **75.9%**$^{\ast\ast}$ | **0.9663** | **89.7%** (130/145) | **0.51%** | **2.45** (9.6×) |

- $^{\ast\ast}$ Statistically significant vs. `DeepSeek-V4.1-Flash (P2-FS)` under 2,000 paired order-level bootstrap resamples: Miss-F1 **+6.06 pp** ($p=0.009$), Exact Order Match **+8.97 pp** ($p=0.006$).
- $^\dagger$ 32-way concurrent API calls on an 8-accelerator server; **BOMGuard** runs on **1× RTX A6000 (48 GB)** with `vLLM 0.28` + Automatic Prefix Caching (**9.6×** speedup over serial row decoding at 23.64 s/order, **11.0×** over 9B oneshot at 26.83 s/order).
- **Cross-Month Temporal-Freeze Generalization (358 Real New Parts across Jul + Aug)**: **93.9%** end-to-end interception (**264** `K=0` parts caught deterministically at 100% precision + **72/94** `K≥1` semantic new parts caught under Val 10%).
- **Live Factory Pilot Integration (957 Orders / 25,706 Rows)**: Downstream **`G1+`** whitelist retrieval lifts local `Qwen3.5-9B` row accuracy to **92.49%** (**+19 / -0** net rescued rows, 0.25% in-library FM).

---

## Repository Structure

```text
.
├── assets/                   # High-resolution architecture diagram & anonymized UI previews
├── bomguard/                 # Reference neuro-symbolic engine modules
│   ├── prompts.py            # P2 / P2-FS five-section prompt builder, raw_decode parser & logprobs extractor
│   ├── guardrail.py          # ow_guard_v2 bidirectional symbolic guardrail (4-rule reverse FW + forward verifier + tau*)
│   ├── router.py             # Decoupled dual-axis tri-state router (frozen Val 5% & Val 10% presets)
│   └── vllm_runner.py        # Single-GPU vLLM Automatic Prefix Caching batched order inference runner
├── demo_app/                 # Offline-capable FastAPI + single-page interactive audit workbench
│   ├── app.py                # REST API (orders, live override, .xlsx/.json upload, 3-sheet Excel export)
│   ├── config.json           # Workbench title, engine badge, and port configuration
│   ├── data/demo_orders.json # 3 strictly anonymized walkthrough orders
│   ├── static/index.html     # Zero-CDN industrial light single-page frontend
│   └── self_test.py          # Automated zero-leakage, core module, API & Excel export verification
├── LICENSE                   # MIT License
└── requirements.txt          # Minimal Python dependencies
```

---

## Data Privacy & Commercial Confidentiality

This repository releases the complete **BOMGuard** neuro-symbolic framework (`bomguard/`), the interactive FastAPI audit workbench (`demo_app/`), and three strictly anonymized walkthrough orders (`ORD-2026-0801` through `ORD-2026-0803`) with format-preserving synthetic ERP codes (`M02.xxx.xxx.XXXX`) and placeholder customer identifiers (`Customer-A/B/C`).

Raw factory ERP catalogs, proprietary customer technical agreements, mechanical drawings, and production model weights are withheld under commercial confidentiality agreements. BOMGuard is designed strictly as a human-in-the-loop engineering decision aid requiring final process-engineer sign-off prior to manufacturing release.

---

## Citation

If you find **BOMGuard** useful in your research or industrial deployment, please cite our COLING 2027 System Demonstration paper:

```bibtex
@inproceedings{bomguard2027coling,
  title     = {{BOMGuard}: An On-Premise Neuro-Symbolic Workbench for Open-World Industrial {BOM} Part Selection and Out-of-Vocabulary Interception},
  author    = {BOMGuard Authors},
  booktitle = {Proceedings of the 32nd International Conference on Computational Linguistics (COLING 2027): System Demonstrations},
  year      = {2027}
}
```

## License

Released under the [MIT License](LICENSE).
