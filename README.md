# BOMMinder: An On-Premise Human-in-the-Loop System for Industrial BOM Part Selection and Missing-Part Detection

[![Venue](https://img.shields.io/badge/COLING%202027-System%20Demonstrations-1d4ed8.svg)](#citation)
[![License: MIT](https://img.shields.io/badge/License-MIT-059669.svg)](LICENSE)
[![Deployment](https://img.shields.io/badge/Deployment-On--Premise%20Single--GPU-4338ca.svg)](#architecture)
[![Python](https://img.shields.io/badge/Python-3.10%2B-334155.svg)](#quickstart-1-minute)

**BOMMinder** is an on-premise human-in-the-loop system for industrial electric-motor Bill of Materials (BOM) adaptation. Given free-text customer technical requirements, a reference BOM, and an Enterprise Resource Planning (ERP) master database of **280,447 ERP items spanning 24 structured attributes**, BOMMinder frames every first-level BOM row as a two-step decision—checking for missing ERP parts (**`MISSING`**) before selecting the exact ERP part code (**`SELECT`**)—and routes each row into an **interactive three-state review dashboard** (**Green / Yellow / Red**) running locally on a single GPU.

---

## Architecture

![BOMMinder Architecture](assets/fig1_architecture.png)

- **Stage 1 — Structured Candidate Retrieval and Empty-Pool Rule.** The factory system queries the ERP master database by structured attributes and groups identical descriptions in each candidate pool $C_i$. The public workbench reads supplied candidate pools. Empty pools ($K=0$) trigger an immediate missing-part alert without an LLM call.
- **Stage 2 — Part selection and review.** The benchmark combines part-level **two-step few-shot prompting**, a fine-tuned local **`Qwen3.5-9B` (LoRA SFT + verifiable-reward GRPO)** model, a **domain rule guardrail** (4-rule reverse firewall + forward verifier + frozen missing-part gate $\tau^* = 0.8176$), and a decoupled **Confidence-Based Audit Router** separating missing-part probability ($p_{\text{miss}}$) from selection uncertainty ($u_{\text{sel}} = 1 - p_{\text{pick}}$).

## Interactive Three-State Review Dashboard

![BOMMinder Interactive Three-State Review Dashboard](assets/ui_preview_case1.png)

<details>
<summary>View Case 2 Pure-LLM Semantic Missing-Part Detection (Line 1.1) & K=0 Hard-Stop (Line 1.9) UI</summary>

![BOMMinder Case 2 ERP Master DB Snapshot View](assets/ui_preview_case3_k0.png)

</details>

---

## Quickstart (1 Minute)

The FastAPI service backend and integrated interactive review interface have zero external network dependencies (no cloud API keys, no external CDN requests, and no GPU required to inspect the anonymized sandbox orders):

```bash
pip install -r requirements.txt
python -m uvicorn demo_app.app:app --host 127.0.0.1 --port 8088
```

Open **`http://127.0.0.1:8088`** to explore the three-page industrial workflow (`1. Select Order` → `2. AI Review & Edit` → `3. Final BOM & Commit`):
- **Case 1 (`ORD-2026-0801` · All-in-One Case)**: 17 L1 rows. At the 10% budget, 11 retain their codes, 2 get new codes, 2 require review and 2 lack a suitable part. Confirm #5 on `Line 1.4` and #1 on `Line 1.12` with `Accept Pick`. The final BOM has 13 unchanged codes, two replacements and two new-part requests. The shortages on `Line 1.9` (RAL7030) and `Line 1.16` (3PTC-150) were simulated by removing matching candidates, including the reference codes.
- **Case 2 (`ORD-2026-0802` · ERP Master DB Snapshot Missing-Part Detection)**: 20 L1 rows evaluated against the July-31 ERP master database snapshot, demonstrating deterministic `K=0` Empty-Pool Rule hard stop (`Line 1.9`) alongside `K≥1` semantic missing-part detection with closest engineering reference `suggest_pick` (`Line 1.1`).
- **Case 3 (`ORD-2026-0803` · High-Protection Motor Order with Temperature Sensors)**: 35 L1 rows with PT100 replacements and a simulated shortage on `Line 1.5` where the matching PT100 option was removed.
- **Three-Page Interactive Controls**: Page 1 supports built-in case selection, real `.xlsx` (`Order_Specs` + `Ref_BOM`) / `.json` drag-and-drop upload via `/api/upload_order`, sanitized downloadable sample workbooks in **`demo_app/sample_uploads/`** (`sample_case1_YE4_112M_4_4.xlsx`, `sample_case2_132S_4P_snapshot.xlsx`), dual-mode (`Offline Sandbox` / `Live Endpoint`) and `5% / 10%` audit-budget switches; Page 2 keeps the Figure 3 & 4 review dashboard and full three-tier manual replacement (in-pool `Pick / Replace`, cross-pool `Search ERP Master DB` + `Custom ERP Code`, `Flag as Missing`, and `Undo Override`); Page 3 presents the Final BOM manifest, `Engineer Override Log`, `New-Part Creation Requests`, `Commit to ERP Database` (persists to local SQLite **`demo_app/data/erp_commits.db`** returning an `ERP-COMMIT-YYYYMMDD-NN` receipt that survives refresh/restart, plus session commit history), and **3-sheet `.xlsx` export** (`Final_BOM`, `Override_Log`, `New_Part_Requests`).

Run the automated end-to-end health check (includes zero-sleep honesty audit, 5%/10% real `route_row()` re-routing, three-tier overrides, ERP commit, 3-sheet export, and live inference against a local mock OpenAI-compatible endpoint):
```bash
python demo_app/self_test.py
```

---

## Dual-Mode Execution: Offline Sandbox vs. Live Inference

The workbench is strictly honest about whether a model is actually running—there is **no simulated `sleep` or fabricated 2-second inference animation** anywhere in the backend or frontend. The top navigation badge always states the active mode:

1. **Offline Sandbox (default)**
   - **No GPU or external LLM required.** Choose a built-in order to reproduce the paper walkthrough. The sandbox replays recorded predictions and applies the router on each run. The displayed times (2.31, 2.36 and 2.68 seconds) are preset case values. Live inference reports elapsed time.
   - **Real routing, Stage 1 empty-pool detection & SQLite persistence run live:** on every run and when switching between `10%` and `5%` audit budgets, the backend executes the real `bomminder.router.route_row()` with frozen validation thresholds (`val_10pct`: $\tau_{\text{low}}=0.0097, \tau_{\text{pick}}=0.0873$; `val_5pct`: $\tau_{\text{low}}=\tau_{\text{pick}}=0.1645$), genuinely re-routing Yellow/Green states (e.g., Case 1 `Line 1.12` and Case 3 `Line 1.45` move from Yellow to Green at 5%). Uploaded `Ref_BOM` rows with empty `Candidate_Pool_JSON = []` trigger the deterministic Stage 1 `K=0` hard stop immediately; Page 3 `Commit to ERP Database` writes real records into local SQLite (`demo_app/data/erp_commits.db`, excluded from Git via `.gitignore`), so commit receipts and history survive page refresh and server restarts.
   - **Uploaded custom BOMs stay honest:** in Offline Sandbox mode, custom `.xlsx`/`.json` rows without a recorded trace are marked `Yellow · Unscored (Live Mode Required)` rather than falsely auto-passed.
   - Factory weights, the historical example archive and the ERP master database are private. The public runners use zero-shot prompts by default. Integrations can supply part-level examples to `build_p2_messages(row, exemplars=...)`. The sandbox keeps a local receipt, summary, review history and new-part requests in SQLite. Use the Excel export to retain the full final BOM.

2. **Live Inference Mode (vLLM / OpenAI API)** — badge: **`Live Inference · <model>`**
   - Configure via environment variables or directly in Page 1 (`Live Endpoint (vLLM / OpenAI API)` expands `Base URL`, `Model Name`, and optional `API Key` inputs):
     ```bash
     # 1) Serve your model with an OpenAI-compatible endpoint supporting token log-probabilities
     vllm serve /path/to/Qwen3.5-9B-BOMMinder --served-model-name Qwen3.5-9B-BOMMinder --port 8001 --enable-prefix-caching
     # 2) Point BOMMinder to the endpoint
     export BOMMINDER_LLM_BASE_URL=http://127.0.0.1:8001/v1
     export BOMMINDER_LLM_MODEL=Qwen3.5-9B-BOMMinder
     # Optional: export BOMMINDER_LLM_API_KEY=your_token
     python -m uvicorn demo_app.app:app --host 127.0.0.1 --port 8088
     ```
   - During Page 1 run, the backend sends rows with nonempty pools concurrently to `/chat/completions` using `bomminder.prompts.build_p2_messages`, parses JSON and action/pick log-probabilities (`compute_action_posterior`), applies `bomminder.guardrail.apply_ow_guard_v2`, and routes via `bomminder.router.route_row()`. End-to-end latency is measured with `time.perf_counter()` and displayed verbatim; the UI shows an honest waiting state (`Running live LLM inference...`) until the real response arrives.
   - Invalid or missing `Base URL` / `Model Name` returns HTTP 400; service failures or missing token evidence for the required confidence scores return HTTP 502. Use an approved on-premise endpoint for private orders. The separate text-only evaluation in the paper used a reverse firewall without confidence routing.

---

## Core Evaluation Results

All numbers below align strictly with our COLING 2027 evaluation on **145 real August production orders** (3,524 existing-part L1 rows + 174 simulated missing-part rows; zero format errors across all fine-tuned row models; 2,000 order-level paired bootstrap resamples):

| System / Configuration | Missing F1 | False Alarms ↓ | $K{\ge}2$ F1 | Order EM | AUPRC | Audit% | Auto-Pass Err ↓ | Rework-Free | Latency (s/order) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `DeepSeek-V4.1-Flash` (8-Acc., Row Few-Shot) | 83.04% | 26 | 69.03% | 66.9% | 0.9285 | 10.2% | 0.57% | 75.2% | 6.34$^\dagger$ |
| **`BOMMinder` (`Qwen3.5-9B` SFT+GRPO, Row Few-Shot)** | **89.10%**$^{\ast\ast}$ | **4** (-84.6%) | **72.13%** | **75.9%**$^{\ast\ast}$ | **0.9663** | **11.1%** | **0.51%** | **89.7%** (130/145) | **2.45** (9.6×) |

- **Audit%** is the share of all test rows sent to Yellow. **Auto-Pass Err** measures errors on automatically selected existing parts. **Rework-Free** is the share of orders with no incorrect automatic decisions, assuming engineers resolve reviewed rows. Each configuration calibrates its own cutoffs on 37 July orders.
- $^{\ast\ast}$ Statistically significant vs. `DeepSeek-V4.1-Flash` under 2,000 paired order-level bootstrap resamples: Missing F1 **+6.06 pp** ($p=0.009$), Exact Order Match **+9.0 pp** ($p=0.006$).
- $^\dagger$ Separate timing study on the same 145 orders, excluding model loading. The API client issues up to 32 concurrent requests to an 8-accelerator server. Local runs use calibrated row adapters and a dedicated whole-order adapter on **1× RTX A6000 (48 GB)** with `vLLM 0.28` and Automatic Prefix Caching (**9.6×** speedup over serial row decoding at 23.64 s/order, **11.0×** over 9B single-pass decoding at 26.83 s/order).
- **Cross-Month ERP Master DB Snapshot Generalization (358 Real New Parts across Jul + Aug)**: The few-shot SFT configuration flagged or routed **93.9%** of new parts for review (**336/358**: **264** `K=0` parts detected deterministically without LLM calls + **72/94** `K≥1` semantic new parts detected under the 10% audit budget).
- **Aug–Sep On-Site Enterprise Testing (957 Orders / 25,706 Rows)**: Retrospective testing used four RTX A6000 GPUs and cached predictions for unchanged pools. Before guardrails, **attribute inheritance** increased `Qwen3.5-9B` row accuracy to **92.49%** (**+19 / -0** net rescued rows) with a **0.25%** existing-part false-missing rate.

---

## Repository Structure

```text
.
├── assets/                   # High-resolution architecture diagram & anonymized UI previews
├── bomminder/                 # Modular core inference, guardrail, and routing library
│   ├── prompts.py            # Two-step few-shot prompt builder, JSON parser & logprobs extractor
│   ├── guardrail.py          # Domain rule guardrail (4-rule reverse firewall + forward verifier + tau*)
│   ├── router.py             # Decoupled confidence-based audit tri-state router (frozen 5% & 10% audit-budget presets)
│   └── vllm_runner.py        # Single-GPU vLLM Automatic Prefix Caching batched order inference runner
├── demo_app/                 # Integrated FastAPI backend & three-page interactive review workbench
│   ├── app.py                # Dual-mode REST API (Sandbox replay/route_row + Live LLM, /api/upload_order, SQLite commit, 3-sheet export)
│   ├── config.json           # System title, engine badge, and port configuration
│   ├── data/demo_orders.json # 3 anonymized demonstration orders with recorded predictions
│   ├── data/erp_commits.db   # Local SQLite commit store (generated at runtime; gitignored)
│   ├── sample_uploads/       # 2 sanitized drag-to-upload .xlsx workbooks (Order_Specs + Ref_BOM)
│   ├── static/index.html     # Zero-CDN industrial light 3-page SPA (no simulated sleep)
│   └── self_test.py          # End-to-end verification (honesty, upload, Sandbox/Live, SQLite, overrides, commit, export)
├── LICENSE                   # MIT License
└── requirements.txt          # Minimal Python dependencies
```

---

## Data Privacy & Commercial Confidentiality

This repository includes the **BOMMinder** inference and routing library (`bomminder/`), the integrated FastAPI service and interactive three-page review dashboard (`demo_app/`), three strictly anonymized demonstration orders (`ORD-2026-0801` through `ORD-2026-0803`) with pure synthetic ERP codes (`ERP-<frame>-<part>-<nn>`, e.g., `ERP-112-ES-01`), placeholder customer identifiers (`Customer-A/B/C`), and two strictly anonymized sample upload workbooks (`demo_app/sample_uploads/*.xlsx`) built only from `demo_orders.json`. Runtime commit history is stored locally in `demo_app/data/erp_commits.db` and never leaves the local machine.

Raw enterprise ERP master tables, proprietary customer technical agreements, mechanical drawings, and production model weights are withheld under commercial confidentiality agreements. BOMMinder is designed strictly as a human-in-the-loop engineering decision aid requiring final process-engineer sign-off prior to manufacturing release.

---

## Citation

If you find **BOMMinder** useful in your research or industrial deployment, please cite our COLING 2027 System Demonstration paper:

```bibtex
@inproceedings{bomminder2027coling,
  title     = {{BOMMinder}: An On-Premise Human-in-the-Loop System for Industrial {BOM} Part Selection and Missing-Part Detection},
  author    = {Gong, Jiawei and Wang, Ting and Zhang, Zhifan and Ao, Shuang and Cao, Bin and Fan, Jing},
  booktitle = {Proceedings of the 32nd International Conference on Computational Linguistics (COLING 2027): System Demonstrations},
  year      = {2027}
}
```

## License

Released under the [MIT License](LICENSE).
