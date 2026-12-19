# BOMMinder: Keep, Replace, or Create? On-Premises Human-in-the-Loop BOM Adaptation

[![License: MIT](https://img.shields.io/badge/License-MIT-059669.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-334155.svg)](#quickstart)

BOMMinder helps engineers decide whether to keep a motor part, replace it with another catalog item, or request a new one. An uncertain choice goes to review. If no candidate meets the order requirements, the engineer can open a new-part request. The system never issues a production part code. **Try all three anonymized orders offline without a GPU, model weights or an API key.**

## Quickstart

From the repository root, preferably in a fresh Python 3.10+ environment:

```bash
python -m pip install -r requirements.txt
python -m uvicorn demo_app.app:app --host 127.0.0.1 --port 8088
```

Open [the local workbench](http://127.0.0.1:8088/). Use **Offline Sandbox** and a **10% Audit Budget** for the walkthrough. The sandbox replays recorded predictions and runs the router locally. The displayed demo times (2.31, 2.36 and 2.68 seconds) are preset examples, not live measurements.

1. **Select Order.** Choose Case 1 (`ORD-2026-0801`) and run the adaptation. Of 18 reference rows, 13 pass automatically (11 keep their codes and two change), three require review and two are flagged as missing. Of the three rows for review, two have uncertain predictions and Line 1.11 has no recorded prediction.
2. **AI Review & Edit.** Use `Yellow Audit` to inspect the fan cover on Line 1.4. Candidates #2 and #5 match RAL7030, but only #5 also lists the reference four-hole mount. Scroll to #5 and click `Accept Pick`. Confirm #1 for the rotor on Line 1.12. Both checks retain the original codes. Review the wound stator core on Line 1.11 manually: its target was outside the evaluation catalog. The single listed part is the reference, not an AI pick. Check the winding and thermal protection before choosing a part or requesting a new one. `Red Missing` initially shows two simulated missing parts: we removed matching parts from the motor frame (Line 1.9) and terminal box hardware kit (Line 1.16) pools.
3. **Final BOM & Commit.** In the video, the engineer requests a new stator on unscored Line 1.11 and confirms both simulated alerts. The final BOM lists 13 retained codes, two replacements and three new-part requests. `Commit to ERP Database` writes a **local SQLite receipt**, not a production ERP transaction. `View Commit History` lists recent receipts, including past sessions. A reset or server restart restores fresh decisions, not a previously committed BOM. Export the workbook to keep `Final_BOM`, `Override_Log` and `New_Part_Requests`.

![Case 1: fan cover review](assets/ui_preview_case1.png)

- **Case 2** (`ORD-2026-0802`, 20 rows) uses a July 31 ERP master database snapshot. Line 1.1 has three incompatible rotor assemblies. Line 1.9 has no candidates and bypasses the model.
- **Case 3** (`ORD-2026-0803`, 35 rows) requires five PT100 temperature sensors for the motor windings and bearings. On Line 1.5 the remaining endshield lacks the required sensor port, so the demo flags a missing part.
- **Try an override:** choose `Pick / Replace`, `Search ERP Master DB`, a custom code or `Flag as Missing`. Use `Undo Override` to return to the baseline. Change the budget to 5% to see how the review queue changes.

<details>
<summary>Case 2: non-empty and empty candidate pools</summary>

![Case 2: ERP master database snapshot](assets/ui_preview_case3_k0.png)
</details>

## Architecture

![BOMMinder architecture](assets/fig1_architecture.png)

The dashboard shows 18 rows in Case 1, including the unscored stator on Line 1.11. The audit figures below it are for **145 benchmark orders**, not this one case. The rework-free rate assumes engineers correctly resolve the rows sent for review.

- **Stage 1 — Candidate retrieval.** The factory system matches part names and structured attributes in an ERP master database with over 280,000 items. The public workbench reads supplied pools. The Empty-Pool Rule flags `K=0` without an LLM call.
- **Stage 2 — On-premises prediction, rule checks and audit routing.** The model selects a numbered candidate (`SELECT`) or flags a missing part (`MISSING`) and suggests a reference. The Domain Rule Guardrail checks the decision. The Confidence-Based Audit Router assigns Green (Auto-Pass), Yellow (Human Audit) or Red (Missing Alert). The target budget is not a hard cap. The two presets in [router.py](bomminder/router.py) are calibrated for the reference model, not arbitrary endpoints.

## Inputs and live inference

The two [sample workbooks](demo_app/sample_uploads/) contain `Order_Specs` and `Ref_BOM`. An uploaded workbook supplies its own `Candidate_Pool_JSON`. A non-empty pool without recorded predictions is **Unscored**, not a model recommendation. For JSON, use the order structure in [demo_orders.json](demo_app/data/demo_orders.json). Upload one order at a time. If a file contains an `orders` array, the first order is used.

**Live Endpoint** sends order text, references and candidate descriptions to the selected OpenAI-compatible service. Use an approved local endpoint for private information. Supply the base URL, model name and optional key on the first page. The endpoint must provide token log-probabilities for routing; a text-only response is insufficient. The interface reports elapsed time for live calls.

The public [prompt builder](bomminder/prompts.py) accepts exemplars. The interactive and optional [vLLM](bomminder/vllm_runner.py) runners default to zero-shot prompts. The public guardrail uses direct checks for explicit feature conflicts. The experimental pipeline instead re-evaluates affected rows with additional requirement hints before thresholding and reverse checks. This demo is **not** a reproduction package for the factory training and evaluation pipeline.

## Verification

```bash
python demo_app/self_test.py
```

The self-test uses a temporary database and a local mock endpoint. It checks routing, uploads, edits, receipts, Excel export and mode switching. On Windows it also captures previews when Chrome or Edge is available. It does not evaluate a real model.

## Evaluation scope

The main comparison uses 145 August orders with target structured attributes supplied: 3,524 existing-part rows and 174 simulated missing parts. We calibrate cutoffs separately on 37 July orders. Both rows below use few-shot prompts and a 10% target review budget.

| Model | Missing F1 | False alarms | Select F1 | Order EM | Audit | Auto error | Rework-free |
|---|---:|---:|---:|---:|---:|---:|---:|
| DeepSeek-V4.1-Flash | 83.04% | 26 | 69.03% | 66.9% | 10.2% | 0.57% | 75.2% |
| Qwen3.5-9B (SFT + GRPO) | 89.10% | 4 | 72.13% | 75.9% | 11.1% | 0.51% | 89.7% |

- **Missing F1** balances precision and recall for missing parts. False alarms count existing parts incorrectly flagged as missing. **Select F1** measures active changes on rows with at least two candidates. **Order EM** counts orders with all existing-part decisions correct before review, allowing equivalent descriptions. Order EM excludes simulated missing parts.
- **Audit** is the share of rows sent for review: 412 of 3,698 for BOMMinder and 377 for DeepSeek. **Auto error** covers automatic selections of existing parts. **Rework-free** assumes every reviewed row is resolved correctly: 130 of 145 orders for BOMMinder versus 109 for DeepSeek.
- **What changed?** Of 174 simulated missing parts, the local system detected 143 and DeepSeek detected 142. On 3,524 existing-part rows the systems raised four and 26 false alarms, respectively. For the same 9B model, adding the checks reduced false alarms from 19 to four. With 2,000 paired order-level bootstrap samples, the differences between systems in Missing F1 (p = 0.009) and Order EM (p = 0.006) were significant; Select F1 was not (p = 0.307).
- **Historical ERP snapshots**: the few-shot supervised variant flagged or referred 336 of 358 genuinely new parts (93.9%). Of these, 264 had no candidates; 72 of the other 94 were flagged or referred.
- **Enterprise evaluation**: on the same 150 orders (3,784 rows) without guardrails, the local 9B model and DeepSeek raised 13 and 30 false alarms, respectively, with row accuracies of 91.78% and 92.07%. On 957 orders, filtering candidates by stable reference attributes corrected 19 decisions without introducing errors. The guardrail then cut false alarms from 59 to 51 but reduced row accuracy and missing-part F1. Table 5 in the paper reports all configurations.
- In a **separate timing study**, the calibrated 9B row adapter with batching and prefix caching averaged 2.45 seconds per order on one RTX A6000 versus 6.34 seconds for concurrent DeepSeek API calls, excluding model loading and human review. This is not the runtime of the offline demo or a timing of the main GRPO checkpoint.

## Privacy and license

This is a single-user local demonstration. Edits are in memory. Receipts, review records and new-part requests persist in `demo_app/data/erp_commits.db` (excluded from Git). Only anonymized examples and synthetic ERP codes are distributed. The factory archive, full ERP master database, drawings and tuned weights are private. Manufacturing release requires process-engineer sign-off.

Code and anonymized examples are available under the [MIT License](LICENSE).

## Citation

Please cite the project repository until publication details are available:

```bibtex
@misc{bomminder,
  author = {Gong, Jiawei and Wang, Ting and Zhang, Zhifan and Ao, Shuang and Cao, Bin and Fan, Jing},
  title = {{BOMMinder}: Keep, Replace, or Create? On-Premises Human-in-the-Loop {BOM} Adaptation},
  url = {https://github.com/shuimoop/BOMMinder}
}
```
