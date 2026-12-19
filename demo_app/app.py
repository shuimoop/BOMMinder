#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BOMMinder — FastAPI backend for the COLING 2027 System Demo."""
from __future__ import annotations

import copy
import datetime as dt
import io
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from pydantic import BaseModel

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
DATA_PATH = APP_DIR / "data" / "demo_orders.json"
STATIC_DIR = APP_DIR / "static"
SAMPLE_UPLOADS_DIR = APP_DIR / "sample_uploads"
DB_PATH = Path(os.environ.get("BOMMINDER_DEMO_DB") or APP_DIR / "data" / "erp_commits.db")

app = FastAPI(title="BOMMinder Demo API", version="1.4.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _db_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def _init_db() -> None:
    with _db_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS commits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                receipt_id TEXT UNIQUE NOT NULL,
                order_id TEXT NOT NULL,
                motor_model TEXT,
                committed_at TEXT NOT NULL,
                operator TEXT,
                comment TEXT,
                run_mode TEXT,
                latency_sec REAL,
                overrides_count INTEGER,
                new_parts_count INTEGER,
                payload_json TEXT NOT NULL
            )
            """
        )
        conn.commit()


_init_db()


def _save_commit_to_db(receipt: dict[str, Any]) -> None:
    payload = json.dumps(receipt, ensure_ascii=False)
    with _db_conn() as conn:
        conn.execute(
            """
            INSERT INTO commits (
                receipt_id, order_id, motor_model, committed_at, operator, comment,
                run_mode, latency_sec, overrides_count, new_parts_count, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt["receipt_id"],
                receipt["order_id"],
                receipt.get("motor_model", ""),
                receipt["committed_at"],
                receipt.get("operator", ""),
                receipt.get("comment", ""),
                receipt.get("run_mode", "sandbox"),
                float(receipt.get("latency_sec") or 0.0),
                len(receipt.get("manual_overrides") or []),
                len(receipt.get("new_part_requests") or []),
                payload,
            ),
        )
        conn.commit()


def _load_commits_from_db(limit: int = 20) -> list[dict[str, Any]]:
    _init_db()
    with _db_conn() as conn:
        rows = conn.execute(
            "SELECT payload_json FROM commits ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            out.append(json.loads(row["payload_json"]))
        except Exception:
            continue
    return out


# Resolve the bundled bomminder core library from the current workspace
for _cand in (APP_DIR.parent, APP_DIR.parent / "release_bomguard_github"):
    if (_cand / "bomminder").is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

from bomminder import (  # noqa: E402
    Candidate,
    GuardrailConfig,
    ROUTER_PRESETS,
    RowInput,
    apply_ow_guard_v2,
    build_p2_messages,
    compute_action_posterior,
    parse_decision_json,
    route_row,
)


def _router_preset(budget_key: str):
    return ROUTER_PRESETS["val_5pct"] if budget_key == "5pct" else ROUTER_PRESETS["val_10pct"]


BUDGET_THRESHOLDS: dict[str, dict[str, Any]] = {
    k: {
        "tau_miss": _router_preset(k).tau_miss,
        "tau_low": _router_preset(k).tau_low,
        "tau_pick": _router_preset(k).tau_pick,
        "label": "10% Audit Budget" if k == "10pct" else "5% Audit Budget",
        "calibration_split": f"Validation (37 Jul orders, {k}), driven by bomminder.router.route_row",
    }
    for k in ("10pct", "5pct")
}

# Curated supplemental anonymized motor ERP entries so cross-pool search always
# returns rich, realistic alternatives for common queries (RAL7030, Endshield,
# Fan Cover, Rotor, Motor Frame, Stator, ERP-112, etc.).
SUPPLEMENTAL_ERP_CATALOG: list[dict[str, str]] = [
    {
        "code": "ERP-112-MF-06",
        "part_name_en": "Motor Frame",
        "part_name_zh": "机座",
        "spec": "112M-4P",
        "material_en": "Aluminum Alloy",
        "style_en": "B3 Top Terminal Box",
        "note_en": "RAL7030 Powder Coating / IP55 sealing groove / IE4 fin profile",
        "note_zh": "RAL7030喷塑 / IP55密封槽 / IE4散热筋",
    },
    {
        "code": "ERP-112-MF-07",
        "part_name_en": "Motor Frame",
        "part_name_zh": "机座",
        "spec": "112M-4P",
        "material_en": "Aluminum Alloy",
        "style_en": "B3 Top Terminal Box",
        "note_en": "RAL7030 Powder Coating / 72h Salt Spray primer",
        "note_zh": "RAL7030喷塑 / 72h盐雾底漆",
    },
    {
        "code": "ERP-112-ES-05",
        "part_name_en": "Endshield",
        "part_name_zh": "端盖",
        "spec": "112M-4P",
        "material_en": "Aluminum Alloy",
        "style_en": "B3 Drive-End",
        "note_en": "RAL7030 Powder Coating / IP55 oil-seal seat / water slinger fit",
        "note_zh": "RAL7030喷塑 / IP55油封座 / 甩水环配合",
    },
    {
        "code": "ERP-112-ES-06",
        "part_name_en": "Endshield",
        "part_name_zh": "端盖",
        "spec": "112M-4P",
        "material_en": "Aluminum Alloy",
        "style_en": "B3 Non-Drive-End",
        "note_en": "RAL7030 Powder Coating / 72-120h Salt Spray clearcoat",
        "note_zh": "RAL7030喷塑 / 72-120h盐雾清漆",
    },
    {
        "code": "ERP-112-FC-08",
        "part_name_en": "Fan Cover",
        "part_name_zh": "风罩",
        "spec": "112M-4P",
        "material_en": "Cold-Rolled Steel",
        "style_en": "4-Hole Mount",
        "note_en": "4-hole mount / RAL7030 Powder Coating / IC411 barcode window",
        "note_zh": "四孔安装 / RAL7030喷塑 / IC411条码位",
    },
    {
        "code": "ERP-112-FC-09",
        "part_name_en": "Fan Cover",
        "part_name_zh": "风罩",
        "spec": "112M-4P",
        "material_en": "Cold-Rolled Steel",
        "style_en": "Rev-B Clip Mount",
        "note_en": "New, Rev-B / RAL7030 Powder Coating / rain-hood ready",
        "note_zh": "新改型B / RAL7030喷塑 / 预留防雨罩孔",
    },
    {
        "code": "ERP-132-RT-05",
        "part_name_en": "Rotor Assembly",
        "part_name_zh": "成品转子",
        "spec": "132S-4P",
        "material_en": "NdFeB / Silicon Steel",
        "style_en": "OEM-Host-B Shaft",
        "note_en": "OEM-Host-B / IF-C1-B custom flange interface / balanced G2.5",
        "note_zh": "OEM-Host-B / IF-C1-B 定制法兰接口 / G2.5动平衡",
    },
    {
        "code": "ERP-132-RT-06",
        "part_name_en": "Rotor Assembly",
        "part_name_zh": "成品转子",
        "spec": "132S-4P",
        "material_en": "NdFeB / Silicon Steel",
        "style_en": "Standard Keyed Shaft",
        "note_en": "Standard shaft extension / IP55 labyrinth seal shoulder",
        "note_zh": "标准轴伸 / IP55迷宫密封轴肩",
    },
    {
        "code": "ERP-132-WSC-02",
        "part_name_en": "Wound Stator Core",
        "part_name_zh": "有绕组定子铁心",
        "spec": "132S-4P",
        "material_en": "50W470 Silicon Steel",
        "style_en": "380V 50Hz Class-F",
        "note_en": "Class-F VPI impregnation / 3PTC-150 embedded thermistor",
        "note_zh": "F级VPI浸漆 / 预埋3PTC-150热敏电阻",
    },
    {
        "code": "ERP-112-TBH-03",
        "part_name_en": "Terminal Box Hardware Kit",
        "part_name_zh": "接线盒标准件包",
        "spec": "112M-4P",
        "material_en": "SS304 / PA66",
        "style_en": "UL94-V0 + PTC",
        "note_en": "3PTC-150 terminal block + UL94-V0 black flame-retardant glands + 72h Salt Spray",
        "note_zh": "3PTC-150接线端子 + UL94-V0黑色阻燃格兰头 + 72h盐雾",
    },
    {
        "code": "ERP-132-CPF-14",
        "part_name_en": "Coupling Flange",
        "part_name_zh": "连接盘",
        "spec": "132S-4P",
        "material_en": "QT450 Ductile Iron",
        "style_en": "IF-C1-B Precision",
        "note_en": "IF-C1-B machined pilot / RAL7030 anti-corrosion finish",
        "note_zh": "IF-C1-B精车止口 / RAL7030防腐涂装",
    },
    {
        "code": "ERP-112-CF-02",
        "part_name_en": "Cooling Fan",
        "part_name_zh": "风扇",
        "spec": "112M-4P Fan",
        "material_en": "Glass-Filled PA66",
        "style_en": "Bi-directional Low-Noise",
        "note_en": "IC411 VFD duty / UL94-V0 flame-retardant / anti-static",
        "note_zh": "IC411变频专用 / UL94-V0阻燃 / 防静电",
    },
    {
        "code": "ERP-355-BIC-05",
        "part_name_en": "Bearing Inner Cap",
        "part_name_zh": "轴承内盖",
        "spec": "355L-4/6/8/10P",
        "material_en": "HT200 Cast Iron",
        "style_en": "IP55 Grease-Relief",
        "note_en": "IP55 sealing lip / PT100 bearing sensor bore / RAL7030 primer",
        "note_zh": "IP55密封唇 / PT100轴承测温孔 / RAL7030底漆",
    },
    {
        "code": "ERP-132-ES-01",
        "part_name_en": "Endshield",
        "part_name_zh": "端盖",
        "spec": "132S-4P",
        "material_en": "Cast Iron",
        "style_en": "B5 Flange Drive-End",
        "note_en": "RAL5010 Powder Coating / IP55 oil seal / drain plug",
        "note_zh": "RAL5010喷塑 / IP55油封 / 排水孔",
    },
]


class OverrideRequest(BaseModel):
    action: str  # "accept_pick" | "override_pick" | "replace_erp" | "flag_missing" | "confirm_missing" | "reset"
    pick_idx: int | None = None
    source: str = "pool"  # "pool" | "erp_search" | "manual_input"
    part_code: str | None = None
    part_note_en: str | None = None
    part_note_zh: str | None = None
    reason: str = ""
    note: str = ""  # backward-compatible alias


class DirectOverrideRequest(OverrideRequest):
    order_id: str
    line_no: str


class ConfigureOrderRequest(BaseModel):
    engine_mode: str = "local_9b"  # "local_9b" | "openai_api"
    audit_budget: str = "10pct"  # "10pct" | "5pct"


class RunRequest(BaseModel):
    mode: str = "sandbox"  # "sandbox" | "live"
    audit_budget: str = "10pct"  # "10pct" | "5pct"
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_api_key: str | None = None


class CommitRequest(BaseModel):
    order_id: str | None = None
    operator: str = "Process Engineer"
    comment: str = ""


def _load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _load_initial_orders() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    payload = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    orders: dict[str, dict[str, Any]] = {}
    for o in payload["orders"]:
        o.setdefault("engine_mode", "local_9b")
        o.setdefault("audit_budget", "10pct")
        o.setdefault("commit_receipt", None)
        o.setdefault("run_mode", "sandbox")
        o.setdefault("is_uploaded", False)
        o["recorded_a6000_latency_sec"] = o["latency_sec"]
        o.setdefault("live_elapsed_sec", None)
        o.setdefault("live_model", None)
        o.setdefault("live_base_url", None)
        for r in o["rows"]:
            r.setdefault("orig_state", r["state"])
            r.setdefault("orig_sub_state", r["sub_state"])
            r.setdefault("orig_badge_en", r["badge_en"])
            r.setdefault("orig_recommended_code", r.get("recommended_code"))
            r.setdefault("override_source", None)
            r.setdefault("override_reason", "")
            r.setdefault("override_timestamp", None)
            r.setdefault("manual_erp_part", None)
            r.setdefault("is_uploaded_row", False)
        orders[o["order_id"]] = o
    return payload["system_config"], orders


SYSTEM_META, BASE_ORDERS = _load_initial_orders()
STATE_ORDERS: dict[str, dict[str, Any]] = copy.deepcopy(BASE_ORDERS)
# Preserve both the replay baseline and the user's sandbox edits across live runs.
SANDBOX_ORDERS = {}


def _build_erp_catalog() -> list[dict[str, str]]:
    """Build a deduplicated local anonymized ERP master database from preset orders + curated motor variants."""
    seen: dict[str, dict[str, str]] = {}
    for item in SUPPLEMENTAL_ERP_CATALOG:
        seen[item["code"]] = dict(item)
    for o in BASE_ORDERS.values():
        for r in o["rows"]:
            rc = (r.get("ref_code") or "").strip()
            if rc and rc not in seen:
                seen[rc] = {
                    "code": rc,
                    "part_name_en": r.get("part_name_en", ""),
                    "part_name_zh": r.get("part_name_zh", ""),
                    "spec": r.get("spec", "-"),
                    "material_en": r.get("material_en", "-"),
                    "style_en": r.get("style_en", "-"),
                    "note_en": r.get("ref_note_en", ""),
                    "note_zh": r.get("ref_note_zh", ""),
                }
            for c in r.get("candidates") or []:
                cc = (c.get("code") or "").strip()
                if cc and cc not in seen:
                    seen[cc] = {
                        "code": cc,
                        "part_name_en": r.get("part_name_en", ""),
                        "part_name_zh": r.get("part_name_zh", ""),
                        "spec": r.get("spec", "-"),
                        "material_en": r.get("material_en", "-"),
                        "style_en": r.get("style_en", "-"),
                        "note_en": c.get("note_en", ""),
                        "note_zh": c.get("note_zh", ""),
                    }
    return list(seen.values())


ERP_CATALOG: list[dict[str, str]] = _build_erp_catalog()


def recompute_summary(order: dict[str, Any]) -> dict[str, Any]:
    rows = order["rows"]
    total = len(rows)
    # Review counts approvals separately. The final BOM compares the chosen code with the reference.
    for r in rows:
        if r["state"] != "green":
            r["final_change"] = r["state"]
        elif not r.get("recommended_code") or r["recommended_code"] == r.get("ref_code"):
            r["final_change"] = "keep"
        elif r.get("human_verified") and r.get("human_action") in ("override_pick", "replace_erp"):
            r["final_change"] = "manual"
        else:
            r["final_change"] = "ai"
        if r["state"] == "green" and r.get("human_verified"):
            r["sub_state"] = "verified_manual_replace" if r["final_change"] == "manual" else "verified_human"
            r["badge_en"], r["badge_zh"] = {
                "keep": ("Verified · Keep", "原码保留（已核准）"),
                "ai": ("Verified · AI Replace", "AI 换料（已核准）"),
                "manual": ("Verified · Manual Replace", "人工换料（已核准）"),
            }[r["final_change"]]
    final = Counter(r["final_change"] for r in rows)
    green_keep = sum(1 for r in rows if r["final_change"] == "keep" and not r.get("human_verified"))
    green_replace = sum(1 for r in rows if r["final_change"] == "ai" and not r.get("human_verified"))
    green_verified = sum(1 for r in rows if r["state"] == "green" and r.get("human_verified"))
    yellow_total = sum(1 for r in rows if r["state"] == "yellow")
    red_k0 = sum(1 for r in rows if r["state"] == "red" and r["sub_state"] == "missing_k0")
    red_manual = sum(1 for r in rows if r["state"] == "red" and r["sub_state"] == "missing_manual")
    red_kge1 = sum(1 for r in rows if r["state"] == "red" and r["sub_state"] not in ("missing_k0", "missing_manual"))
    confirmed_new = sum(1 for r in rows if r.get("human_action") in ("confirm_missing", "flag_missing"))
    summary = {
        "total_rows": total,
        "green_total": green_keep + green_replace + green_verified,
        "green_keep": green_keep,
        "kept_unchanged": final["keep"],
        "green_replace": green_replace,
        "ai_replaced": final["ai"],
        "green_verified": green_verified,
        "manual_replacements": final["manual"],
        "manual_replaced": final["manual"],
        "yellow_total": yellow_total,
        "yellow_pct": round(100.0 * yellow_total / max(1, total), 1),
        "red_total": red_k0 + red_kge1 + red_manual,
        "red_k0": red_k0,
        "red_kge1": red_kge1 + red_manual,
        "red_manual": red_manual,
        "confirmed_new_parts": confirmed_new,
        "pending_review": yellow_total + max(0, (red_k0 + red_kge1 + red_manual) - confirmed_new),
    }
    order["summary"] = summary
    return summary


for _o in STATE_ORDERS.values():
    recompute_summary(_o)


def _badge_for_router_state(state: str, sub_state: str, is_uploaded_row: bool = False) -> tuple[str, str]:
    if state == "red":
        if sub_state == "missing_k0":
            return "Red · K=0 Hard Stop", "红灯·K=0空池拦截"
        return "Red · Missing", "红灯·语义缺料"
    if state == "yellow":
        if is_uploaded_row or sub_state == "sandbox_unscored":
            return "Yellow · Unscored (Live Mode Required)", "黄灯·未评分（需实时推理）"
        return "Yellow · Audit", "黄灯·人工复核"
    if sub_state == "active_replace":
        return "Green · Replace", "绿灯·精准换料"
    return "Green · Keep", "绿灯·原码保留"


def _audit_axis_label(audit_axis: str | None) -> str | None:
    if audit_axis == "axis1_ood":
        return "Missing-Part Probability (p_miss)"
    if audit_axis == "axis2_pick":
        return "Selection Uncertainty (u_sel = 1 - p_pick)"
    if audit_axis == "both":
        return "Missing + Selection Uncertainty"
    return None


def _reroute_order_with_router(order: dict[str, Any], budget_key: str) -> None:
    """Re-route an order with the real bomminder.router.route_row() using recorded or live scores.

    Zero simulated latency: this function is pure deterministic logic and returns in milliseconds.
    """
    rcfg = _router_preset(budget_key)
    if order.get("audit_budget") != budget_key:
        order["commit_receipt"] = None
    order["audit_budget"] = budget_key
    base_order = BASE_ORDERS.get(order["order_id"])
    for idx, r in enumerate(order["rows"]):
        if r.get("human_verified"):
            continue
        if base_order and idx < len(base_order["rows"]):
            orig = base_order["rows"][idx]
            for k in (
                "state", "sub_state", "badge_en", "badge_zh", "audit_axis",
                "recommended_pick", "recommended_code", "recommended_note_en",
                "suggest_pick", "suggest_code", "p_miss", "p_pick",
                "sel_uncertainty", "guard_badges", "model_reason_en", "model_reason_zh",
                "override_source", "override_reason", "override_timestamp", "manual_erp_part",
                "human_verified", "human_action", "human_note",
            ):
                if k in orig:
                    if isinstance(orig[k], (dict, list)):
                        r[k] = copy.deepcopy(orig[k])
                    else:
                        r[k] = orig[k]
            r.pop("orig_state", None)

        pool_size = int(r.get("pool_size", len(r.get("candidates") or [])))
        if pool_size > 0 and r.get("sub_state") == "sandbox_unscored":
            continue
        if pool_size <= 0:
            guarded_action = "MISSING"
            is_ref_pick = False
        elif r.get("state") == "red":
            guarded_action = "MISSING"
            is_ref_pick = False
        else:
            guarded_action = "SELECT"
            rec_code = r.get("recommended_code")
            rec_idx = r.get("recommended_pick")
            cand = next(
                (
                    c for c in (r.get("candidates") or [])
                    if (rec_code and c.get("code") == rec_code) or (rec_idx and c.get("idx") == rec_idx)
                ),
                None,
            )
            is_ref_pick = bool(cand and cand.get("is_ref")) or (r.get("sub_state") == "keep_original")

        rd = route_row(
            pool_size=pool_size,
            guarded_action=guarded_action,
            p_miss=float(r.get("p_miss") or 0.0),
            p_pick=float(r["p_pick"]) if r.get("p_pick") is not None else 1.0,
            is_ref_pick=is_ref_pick,
            config=rcfg,
        )
        r["state"] = rd.state
        r["sub_state"] = rd.sub_state
        r["p_miss"] = round(rd.p_miss, 4)
        if pool_size == 0 or r.get("p_pick") is not None:
            r["p_pick"] = round(rd.p_pick, 4)
            r["sel_uncertainty"] = round(rd.u_sel, 4)
        r["audit_axis"] = _audit_axis_label(rd.audit_axis)
        r["badge_en"], r["badge_zh"] = _badge_for_router_state(rd.state, rd.sub_state)
    order["route_engine"] = "bomminder.router.route_row"


def _apply_budget_routing(order: dict[str, Any], budget_key: str) -> None:
    _reroute_order_with_router(order, budget_key)


def _call_llm_chat_completions(
    base_url: str,
    model: str,
    api_key: str,
    messages: list[dict[str, str]],
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Blocking OpenAI-compatible /chat/completions call (vLLM, OpenAI API, etc.)."""
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = url + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": 96,
        "logprobs": True,
        "top_logprobs": 5,
    }
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body_msg = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"LLM HTTP {exc.code} (token logprobs required): {body_msg}") from exc
    except Exception as exc:
        raise RuntimeError(f"LLM request failed ({url}): {exc}") from exc


def _extract_live_probabilities(chat_resp: dict[str, Any], action: str, pool_size: int) -> tuple[float, float | None]:
    choice = (chat_resp.get("choices") or [{}])[0]
    content_items = (choice.get("logprobs") or {}).get("content") or []
    action_lps: dict[str, float] = {}
    pick_lp: float | None = None
    prev_tokens: list[str] = []
    prefix = "MISS" if action == "MISSING" else "SEL"
    for item in content_items:
        tok = str(item.get("token", ""))
        if not action_lps and tok.strip().strip('"').upper().startswith(prefix):
            for cand in [*(item.get("top_logprobs") or []), item]:
                ctok = str(cand.get("token", "")).strip().strip('"').upper()
                lp = cand.get("logprob")
                if ctok.startswith(("MISS", "SEL")) and type(lp) in (int, float) and -9999 < lp <= 0:
                    action_lps[ctok] = lp
        if action == "SELECT" and tok.strip().isdigit() and 1 <= int(tok.strip()) <= pool_size:
            ctx = "".join(prev_tokens[-6:]).lower()
            if "pick" in ctx and "suggest" not in ctx and pick_lp is None:
                lp = item.get("logprob")
                if type(lp) in (int, float) and -9999 < lp <= 0:
                    pick_lp = lp
        prev_tokens.append(tok)
    if not any(t.startswith(prefix) for t in action_lps) or (action == "SELECT" and pick_lp is None):
        raise ValueError("Use a Live endpoint that returns token logprobs for the action and SELECT pick.")
    p_miss, p_pick, _ = compute_action_posterior(action_lps, pick_lp)
    return p_miss, p_pick if pick_lp is not None else None


def _run_live_inference(
    order: dict[str, Any],
    budget_key: str,
    base_url: str,
    model: str,
    api_key: str,
) -> dict[str, Any]:
    """Run real concurrent OpenAI-compatible LLM inference per BOM row via bomminder core."""
    rcfg = _router_preset(budget_key)
    guard_cfg = GuardrailConfig(tau_miss=rcfg.tau_miss)
    oi = order.get("order_info") or {}
    order_specs = str(oi.get("tech_en") or "")
    motor_model = str(oi.get("motor_model") or "")

    t0 = time.perf_counter()
    tasks: list[tuple[int, dict[str, Any], list[Candidate], list[dict[str, str]]]] = []
    rows_k0 = 0
    for idx, r in enumerate(order["rows"]):
        raw_cands = r.get("candidates") or []
        if not raw_cands or int(r.get("pool_size", len(raw_cands))) <= 0:
            rows_k0 += 1
            continue
        cands = [
            Candidate(
                idx=int(c.get("idx", i + 1)),
                code=str(c.get("code", "")),
                description=str(c.get("note_en", "")),
                is_ref=bool(c.get("is_ref", False)),
            )
            for i, c in enumerate(raw_cands)
        ]
        row_in = RowInput(
            order_specs=order_specs,
            motor_model=motor_model,
            part_name=str(r.get("part_name_en") or ""),
            ref_code=str(r.get("ref_code") or ""),
            ref_description=str(r.get("ref_note_en") or ""),
            candidates=cands,
            hard_changed=bool(r.get("hard_changed", False)),
        )
        msgs = build_p2_messages(row_in)
        tasks.append((idx, r, cands, msgs))

    responses: list[tuple[int, dict[str, Any], list[Candidate], dict[str, Any]]] = []
    errors: list[str] = []
    if tasks:
        max_workers = min(8, len(tasks))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            fut_map = {
                pool.submit(_call_llm_chat_completions, base_url, model, api_key, msgs): (idx, r, cands)
                for idx, r, cands, msgs in tasks
            }
            for fut in fut_map:
                idx, r, cands = fut_map[fut]
                try:
                    resp = fut.result()
                    responses.append((idx, r, cands, resp))
                except Exception as exc:
                    errors.append(f"Line {r.get('line_no')}: {exc}")
    if errors:
        raise RuntimeError("; ".join(errors[:3]))

    for idx, r, cands, chat_resp in responses:
        choice = (chat_resp.get("choices") or [{}])[0]
        content = str((choice.get("message") or {}).get("content") or "")
        parsed = parse_decision_json(content, len(cands))
        p_miss, p_pick = _extract_live_probabilities(chat_resp, parsed["action"], len(cands))
        guarded = apply_ow_guard_v2(
            part_name=str(r.get("part_name_en") or ""),
            order_specs=order_specs,
            candidates=cands,
            raw_action=parsed["action"],
            raw_pick=parsed["pick"],
            raw_suggest_pick=parsed["suggest_pick"],
            p_miss=p_miss,
            config=guard_cfg,
        )
        is_ref_pick = bool(
            guarded.action == "SELECT"
            and guarded.pick is not None
            and 1 <= guarded.pick <= len(cands)
            and cands[guarded.pick - 1].is_ref
        )
        rd = route_row(
            pool_size=len(cands),
            guarded_action=guarded.action,
            p_miss=guarded.p_miss,
            p_pick=p_pick if p_pick is not None else 1.0,  # No selection axis for a raw MISSING action.
            is_ref_pick=is_ref_pick,
            config=rcfg,
        )
        r["state"] = rd.state
        r["sub_state"] = rd.sub_state
        r["audit_axis"] = _audit_axis_label(rd.audit_axis)
        r["p_miss"] = round(rd.p_miss, 4)
        r["p_pick"] = round(rd.p_pick, 4) if p_pick is not None else None
        r["sel_uncertainty"] = round(rd.u_sel, 4) if p_pick is not None else None
        badge_en, badge_zh = _badge_for_router_state(rd.state, rd.sub_state)
        r["badge_en"] = badge_en
        r["badge_zh"] = badge_zh
        if guarded.action == "SELECT" and guarded.pick:
            chosen = cands[guarded.pick - 1]
            r["recommended_pick"] = guarded.pick
            r["recommended_code"] = chosen.code
            r["recommended_note_en"] = chosen.description
            r["suggest_pick"] = None
            r["suggest_code"] = None
        else:
            r["recommended_pick"] = None
            r["recommended_code"] = None
            r["recommended_note_en"] = None
            sug = guarded.suggest_pick
            r["suggest_pick"] = sug
            r["suggest_code"] = cands[sug - 1].code if (sug and 1 <= sug <= len(cands)) else None
        flags = [flag for flag in guarded.flags if flag != "GUARD_PASS"]
        if flags:
            flag = flags[-1].removeprefix("FWD_VERIFIER_")
            guard_label = {
                "FORWARD_COATING_GAP": "Domain Rule Guardrail · Forward Check (Required Coating Missing)",
                "FORWARD_PTC_THERMAL_GAP": "Domain Rule Guardrail · Forward Check (Required Sensor Missing)",
                "FORWARD_PT100_THERMAL_GAP": "Domain Rule Guardrail · Forward Check (Required Sensor Missing)",
            }.get(flag, "Domain Rule Guardrail · Reverse Firewall" if flag.startswith("REV_FW_")
                  else "Domain Rule Guardrail · Missing-Part Threshold")
            r["guard_badges"] = [
                {
                    "code": flag,
                    "label": guard_label,
                    "desc": guarded.model_reason or "Triggered by Domain Rule Guardrail.",
                    "kind": "alert" if guarded.action == "MISSING" else "shield",
                }
            ]
        else:
            r["guard_badges"] = [
                {
                    "code": "PASS",
                    "label": "Domain Rule Guardrail · Verified Clean",
                    "desc": "Passed forward check and 4-rule reverse firewall.",
                    "kind": "ok",
                }
            ]
        reason_txt = parsed.get("reason") or guarded.model_reason or "Live LLM decision."
        r["model_reason_en"] = reason_txt
        r["model_reason_zh"] = reason_txt
        r["source_tag"] = f"Live Inference · {model}"
        r["is_uploaded_row"] = False
        # Reset engineer overrides so Undo restores the fresh live prediction
        r["human_verified"] = False
        r["human_action"] = None
        r["human_note"] = ""
        r["override_source"] = None
        r["override_reason"] = ""
        r["override_timestamp"] = None
        r["manual_erp_part"] = None
        r["orig_state"] = r["state"]
        r["orig_sub_state"] = r["sub_state"]
        r["orig_badge_en"] = r["badge_en"]
        r["orig_recommended_code"] = r.get("recommended_code")

    # Deterministic K=0 rows
    for r in order["rows"]:
        if int(r.get("pool_size", len(r.get("candidates") or []))) <= 0 or not (r.get("candidates") or []):
            rd = route_row(pool_size=0, guarded_action="MISSING", p_miss=1.0, p_pick=0.0, is_ref_pick=False, config=rcfg)
            r["state"] = rd.state
            r["sub_state"] = rd.sub_state
            r["audit_axis"] = None
            r["p_miss"] = 1.0
            r["p_pick"] = 0.0
            r["sel_uncertainty"] = 1.0
            r["badge_en"] = "Red · K=0 Hard Stop"
            r["badge_zh"] = "红灯·K=0空池拦截"
            r["recommended_pick"] = None
            r["recommended_code"] = None
            r["suggest_pick"] = None
            r["suggest_code"] = None
            r["guard_badges"] = [
                {
                    "code": "K0_HARD_STOP",
                    "label": "Empty-Pool Rule (K=0) · Hard Stop",
                    "desc": "Structured attribute matching found 0 ERP master database matches.",
                    "kind": "alert",
                }
            ]
            r["model_reason_en"] = "Stage 1 empty candidate pool (K=0); deterministic stop before LLM."
            r["model_reason_zh"] = "阶段1空候选池(K=0)，确定性拦截未调用模型。"
            r["source_tag"] = f"Live Inference · {model}"
            r["human_verified"] = False
            r["human_action"] = None
            r["human_note"] = ""
            r["orig_state"] = r["state"]
            r["orig_sub_state"] = r["sub_state"]
            r["orig_badge_en"] = r["badge_en"]
            r["orig_recommended_code"] = None

    elapsed = time.perf_counter() - t0
    order["audit_budget"] = budget_key
    order["run_mode"] = "live"
    order["latency_sec"] = round(elapsed, 3)
    order["recorded_a6000_latency_sec"] = None
    order["live_elapsed_sec"] = round(elapsed, 3)
    order["live_model"] = model
    order["live_base_url"] = base_url
    order["route_engine"] = "bomminder.router.route_row"
    recompute_summary(order)
    return {
        "rows_llm_called": len(tasks),
        "rows_k0": rows_k0,
        "elapsed_sec": round(elapsed, 3),
    }


def _reported_score(value: float | None) -> float | None:
    return round(float(value), 4) if value is not None else None


def _collect_override_records(order: dict[str, Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for r in order["rows"]:
        if not r.get("human_verified"):
            continue
        act = r.get("human_action") or ""
        if act not in ("accept_pick", "override_pick", "replace_erp", "flag_missing"):
            continue
        orig_code = r.get("orig_recommended_code")
        if not orig_code:
            orig_code = "NEW_PART" if r.get("orig_state") == "red" else r.get("ref_code", "-")
        final_code = "NEW_PART_REQUIRED" if r["state"] == "red" else (r.get("recommended_code") or r["ref_code"])
        records.append(
            {
                "line_no": r["line_no"],
                "part_name_en": r["part_name_en"],
                "spec": r["spec"],
                "description": r.get("recommended_note_en") or r.get("ref_note_en") or "-",
                "p_miss": _reported_score(r.get("p_miss")),
                "p_pick": _reported_score(r.get("p_pick")),
                "orig_code": orig_code,
                "final_code": final_code,
                "action": act,
                "source": r.get("override_source") or "pool",
                "model_reason": r.get("model_reason_en") or "",
                "reason": r.get("override_reason") or r.get("human_note") or "",
                "timestamp": r.get("override_timestamp") or "",
            }
        )
    return records


def _collect_new_part_requests(order: dict[str, Any]) -> list[dict[str, Any]]:
    reqs: list[dict[str, Any]] = []
    for r in order["rows"]:
        if r["state"] != "red":
            continue
        if r["sub_state"] == "missing_k0":
            itype = "K=0 Hard Stop"
        elif r["sub_state"] == "missing_manual":
            itype = "Manual Flag (Engineer)"
        else:
            itype = "K>=1 Semantic Missing"
        sug_note = ""
        if r.get("suggest_pick") and r.get("candidates"):
            cidx = r["suggest_pick"] - 1
            if 0 <= cidx < len(r["candidates"]):
                sug_note = r["candidates"][cidx]["note_en"]
        reqs.append(
            {
                "line_no": r["line_no"],
                "part_name_en": r["part_name_en"],
                "spec": r["spec"],
                "missing_part_type": itype,
                "p_miss": _reported_score(r["p_miss"]),
                "p_pick": _reported_score(r.get("p_pick")),
                "suggest_code": r.get("suggest_code") or "(None — Create from Scratch)",
                "suggest_note_en": sug_note or "-",
                "confirmed": bool(r.get("human_action") in ("confirm_missing", "flag_missing")),
                "model_reason": r.get("model_reason_en", ""),
            }
        )
    return reqs


def _perform_override(order_id: str, line_no: str, req: OverrideRequest) -> dict[str, Any]:
    if order_id not in STATE_ORDERS:
        raise HTTPException(status_code=404, detail=f"Order '{order_id}' not found")
    order = STATE_ORDERS[order_id]
    row = next((r for r in order["rows"] if r["line_no"] == line_no), None)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Line '{line_no}' not found")

    # Preserve baseline model decision once before mutating
    if "orig_state" not in row:
        row["orig_state"] = row["state"]
        row["orig_sub_state"] = row["sub_state"]
        row["orig_badge_en"] = row["badge_en"]
        row["orig_recommended_code"] = row.get("recommended_code")

    action = req.action.strip().lower()
    if action == "confirm_missing" and row["state"] != "red":
        action = "flag_missing"
    if action == "confirm_missing" and row.get("human_action") == "flag_missing":
        return {"status": "ok", "row": row, "summary": order["summary"]}
    source = (req.source or "pool").strip().lower()
    reason = (req.reason or req.note or "").strip()
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    if action == "reset":
        if order_id in BASE_ORDERS:
            orig = next((r for r in BASE_ORDERS[order_id]["rows"] if r["line_no"] == line_no), None)
            if orig is not None:
                row.clear()
                row.update(copy.deepcopy(orig))
        if order.get("audit_budget") == "5pct":
            _apply_budget_routing(order, "5pct")
    elif action == "accept_pick":
        cands = row.get("candidates") or []
        if not cands:
            raise HTTPException(status_code=400, detail="Cannot accept a candidate on a K=0 empty pool row")
        idx = req.pick_idx if req.pick_idx is not None else (row.get("recommended_pick") or row.get("suggest_pick") or 1)
        if not (1 <= idx <= len(cands)):
            raise HTTPException(status_code=400, detail=f"Candidate index {idx} out of range 1..{len(cands)}")
        chosen = cands[idx - 1]
        row["state"] = "green"
        row["recommended_pick"] = idx
        row["recommended_code"] = chosen["code"]
        row["recommended_note_en"] = chosen["note_en"]
        row["manual_erp_part"] = None
        row["human_verified"] = True
        row["human_action"] = "accept_pick"
        row["override_source"] = "pool"
        row["override_reason"] = reason or f"Engineer accepted Candidate #{idx} ({chosen['code']})"
        row["override_timestamp"] = now_iso
        row["human_note"] = row["override_reason"]
    elif action == "override_pick" and source == "pool":
        cands = row.get("candidates") or []
        if not cands:
            raise HTTPException(status_code=400, detail="Cannot pick a pool candidate on a K=0 empty pool row; use ERP search")
        idx = req.pick_idx if req.pick_idx is not None else (row.get("recommended_pick") or row.get("suggest_pick") or 1)
        if not (1 <= idx <= len(cands)):
            raise HTTPException(status_code=400, detail=f"Candidate index {idx} out of range 1..{len(cands)}")
        chosen = cands[idx - 1]
        row["state"] = "green"
        row["recommended_pick"] = idx
        row["recommended_code"] = chosen["code"]
        row["recommended_note_en"] = chosen["note_en"]
        row["manual_erp_part"] = None
        row["human_verified"] = True
        row["human_action"] = "override_pick"
        row["override_source"] = "pool"
        row["override_reason"] = reason or f"Engineer selected pool Candidate #{idx} ({chosen['code']})"
        row["override_timestamp"] = now_iso
        row["human_note"] = row["override_reason"]
    elif action == "replace_erp" or (action == "override_pick" and source in ("erp_search", "manual_input")):
        code = (req.part_code or "").strip()
        if not code:
            raise HTTPException(status_code=400, detail="part_code is required for ERP search or manual input replacement")
        norm_src = source if source in ("erp_search", "manual_input") else "erp_search"
        cat_match = next((c for c in ERP_CATALOG if c["code"].lower() == code.lower()), None)
        note_en = (req.part_note_en or "").strip() or (cat_match["note_en"] if cat_match else "(Custom ERP part specification)")
        note_zh = (req.part_note_zh or "").strip() or (cat_match["note_zh"] if cat_match else note_en)
        src_label = "ERP Master DB Search" if norm_src == "erp_search" else "Custom Manual Input"
        row["state"] = "green"
        row["recommended_pick"] = None
        row["recommended_code"] = code
        row["recommended_note_en"] = note_en
        row["manual_erp_part"] = {
            "code": code,
            "note_en": note_en,
            "note_zh": note_zh,
            "source": norm_src,
            "reason": reason,
        }
        row["human_verified"] = True
        row["human_action"] = "replace_erp"
        row["override_source"] = norm_src
        row["override_reason"] = reason or f"Engineer selected via {src_label}: {code}"
        row["override_timestamp"] = now_iso
        row["human_note"] = row["override_reason"]
    elif action == "flag_missing":
        prev_code = row.get("recommended_code") or row.get("ref_code")
        prev_pick = row.get("recommended_pick")
        row["state"] = "red"
        row["sub_state"] = "missing_manual"
        row["badge_en"] = "Red · Missing (Manual)"
        row["badge_zh"] = "红灯·人工改判缺料"
        row["suggest_code"] = prev_code
        row["suggest_pick"] = prev_pick
        row["recommended_code"] = None
        row["recommended_pick"] = None
        row["manual_erp_part"] = None
        row["human_verified"] = True
        row["human_action"] = "flag_missing"
        row["override_source"] = "flag_missing"
        row["override_reason"] = reason or "Engineer flagged candidate pool as non-compliant; added to New-Part Requests."
        row["override_timestamp"] = now_iso
        row["human_note"] = row["override_reason"]
    elif action == "confirm_missing":
        row["state"] = "red"
        row["human_verified"] = True
        row["human_action"] = "confirm_missing"
        row["override_source"] = "confirm_missing"
        row["override_reason"] = reason or "Engineer confirmed missing part; queued for ERP part creation."
        row["override_timestamp"] = now_iso
        row["badge_en"] = "New Part Confirmed"
        row["badge_zh"] = "已确认新建编码"
        row["human_note"] = row["override_reason"]
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported action: {req.action}")

    order["commit_receipt"] = None
    summary = recompute_summary(order)
    return {"status": "ok", "row": row, "summary": summary}


@app.get("/")
def serve_index():
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/api/config")
def get_config():
    cfg = _load_config()
    env_base = os.environ.get("BOMMINDER_LLM_BASE_URL", "").strip()
    env_model = os.environ.get("BOMMINDER_LLM_MODEL", "Qwen/Qwen3.5-9B").strip()
    return {
        **cfg,
        "thresholds": SYSTEM_META["thresholds"],
        "budget_thresholds": BUDGET_THRESHOLDS,
        "storage": {
            "erp_commits_db": "demo_app/data/erp_commits.db",
            "sample_uploads": [
                "sample_case1_YE4_112M_4_4.xlsx",
                "sample_case2_132S_4P_snapshot.xlsx",
            ],
        },
        "llm": {
            "env_base_url": env_base,
            "env_model": env_model,
            "default_mode": "live" if env_base else "sandbox",
            "sandbox_badge": "Offline Sandbox · Recorded Predictions",
        },
        "tagline_en": SYSTEM_META.get("tagline_en", cfg.get("app_subtitle", "")),
        "tagline_zh": SYSTEM_META.get("tagline_zh", ""),
    }


@app.get("/api/erp/search")
def search_erp_catalog(
    q: str = Query(default="", description="Keyword query matching code, part name, spec, or description"),
    part: str = Query(default="", description="Optional part name bias when query is empty"),
    limit: int = Query(default=30, ge=1, le=100),
):
    query = q.strip().lower()
    part_bias = part.strip().lower()
    tokens = [t for t in query.split() if t]

    scored: list[tuple[int, dict[str, str]]] = []
    for item in ERP_CATALOG:
        hay = " ".join(
            [
                item.get("code", ""),
                item.get("part_name_en", ""),
                item.get("part_name_zh", ""),
                item.get("spec", ""),
                item.get("material_en", ""),
                item.get("style_en", ""),
                item.get("note_en", ""),
                item.get("note_zh", ""),
            ]
        ).lower()
        if tokens and not all(t in hay for t in tokens):
            continue
        score = 0
        if tokens:
            if item["code"].lower().startswith(tokens[0]):
                score += 6
            if any(t in item["part_name_en"].lower() for t in tokens):
                score += 4
            if any(t in item["note_en"].lower() for t in tokens):
                score += 3
        if part_bias and part_bias in item["part_name_en"].lower():
            score += 5
        scored.append((score, item))

    scored.sort(key=lambda x: (-x[0], x[1]["part_name_en"], x[1]["code"]))
    return {"total": len(scored), "items": [x[1] for x in scored[:limit]]}


@app.get("/api/orders")
def list_orders():
    items = []
    for oid, o in STATE_ORDERS.items():
        recompute_summary(o)
        items.append(
            {
                "order_id": oid,
                "title_en": o["title_en"],
                "title_zh": o["title_zh"],
                "subtitle_en": o["subtitle_en"],
                "subtitle_zh": o["subtitle_zh"],
                "scenario_badge": o.get("scenario_badge", "Custom Upload"),
                "customer_en": o["customer_en"],
                "customer_zh": o["customer_zh"],
                "latency_sec": o["latency_sec"],
                "engine_mode": o.get("engine_mode", "local_9b"),
                "audit_budget": o.get("audit_budget", "10pct"),
                "summary": o["summary"],
            }
        )
    return {"orders": items}


@app.get("/api/orders/{order_id}")
def get_order(order_id: str):
    if order_id not in STATE_ORDERS:
        raise HTTPException(status_code=404, detail=f"Order '{order_id}' not found")
    order = STATE_ORDERS[order_id]
    recompute_summary(order)
    return order


@app.get("/api/sample_uploads/{filename}")
def download_sample_upload(filename: str):
    allowed = {
        "sample_case1_YE4_112M_4_4.xlsx",
        "sample_case2_132S_4P_snapshot.xlsx",
    }
    if filename not in allowed:
        raise HTTPException(status_code=404, detail="Sample upload not found")
    path = SAMPLE_UPLOADS_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"Sample file '{filename}' missing on server")
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/orders/{order_id}/configure")
def configure_order(order_id: str, req: ConfigureOrderRequest):
    if order_id not in STATE_ORDERS:
        raise HTTPException(status_code=404, detail=f"Order '{order_id}' not found")
    order = STATE_ORDERS[order_id]
    budget_key = req.audit_budget if req.audit_budget in BUDGET_THRESHOLDS else "10pct"
    engine_mode = req.engine_mode if req.engine_mode in ("local_9b", "openai_api") else "local_9b"
    order["engine_mode"] = engine_mode
    _reroute_order_with_router(order, budget_key)
    recompute_summary(order)
    return {"status": "ok", "order": order}


@app.post("/api/orders/{order_id}/run")
def run_order(order_id: str, req: RunRequest):
    """Honest Dual-Mode execution:
    - mode='sandbox': instant replay of recorded predictions + live bomminder.router.route_row() re-routing (0 sleep).
    - mode='live': real concurrent OpenAI-compatible LLM calls via bomminder prompts/guardrail/router.
    """
    if order_id not in STATE_ORDERS:
        raise HTTPException(status_code=404, detail=f"Order '{order_id}' not found")
    order = STATE_ORDERS[order_id]
    mode = (req.mode or "sandbox").strip().lower()
    budget_key = req.audit_budget if req.audit_budget in BUDGET_THRESHOLDS else "10pct"

    if mode == "sandbox":
        if order_id in SANDBOX_ORDERS:
            BASE_ORDERS[order_id], order = SANDBOX_ORDERS.pop(order_id)
            STATE_ORDERS[order_id] = order
        _reroute_order_with_router(order, budget_key)
        order["run_mode"] = "sandbox"
        order["live_elapsed_sec"] = None
        order["live_model"] = None
        order["live_base_url"] = None
        base_lat = BASE_ORDERS.get(order_id, {}).get("recorded_a6000_latency_sec")
        if base_lat is not None:
            order["recorded_a6000_latency_sec"] = base_lat
            order["latency_sec"] = base_lat
        elif order.get("recorded_a6000_latency_sec") is not None:
            order["latency_sec"] = order["recorded_a6000_latency_sec"]
        recompute_summary(order)
        return {
            "status": "ok",
            "mode": "sandbox",
            "recorded_latency_sec": order.get("recorded_a6000_latency_sec"),
            "route_engine": "bomminder.router.route_row",
            "order": order,
        }

    if mode == "live":
        base_url = (req.llm_base_url or os.environ.get("BOMMINDER_LLM_BASE_URL") or "").strip()
        model = (req.llm_model or os.environ.get("BOMMINDER_LLM_MODEL") or "").strip()
        api_key = (req.llm_api_key or os.environ.get("BOMMINDER_LLM_API_KEY") or "").strip()
        if not (base_url.startswith("http://") or base_url.startswith("https://")):
            raise HTTPException(status_code=400, detail="Live mode requires a valid http(s) LLM Base URL (e.g., http://127.0.0.1:8001/v1).")
        if not model:
            raise HTTPException(status_code=400, detail="Live mode requires a Model Name.")
        # A malformed response on any line must leave the entire previous order intact.
        order = copy.deepcopy(BASE_ORDERS[order_id])
        order["commit_receipt"] = None
        try:
            run_info = _run_live_inference(order, budget_key, base_url, model, api_key)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Live LLM inference failed: {exc}") from exc
        SANDBOX_ORDERS.setdefault(order_id, (BASE_ORDERS[order_id], STATE_ORDERS[order_id]))
        STATE_ORDERS[order_id] = order
        BASE_ORDERS[order_id] = copy.deepcopy(order)
        return {"status": "ok", "mode": "live", **run_info, "order": order}

    raise HTTPException(status_code=400, detail=f"Unsupported mode '{req.mode}'. Use 'sandbox' or 'live'.")


@app.post("/api/orders/{order_id}/rows/{line_no}/override")
def override_row(order_id: str, line_no: str, req: OverrideRequest):
    return _perform_override(order_id, line_no, req)


@app.post("/api/override")
def override_row_direct(req: DirectOverrideRequest):
    return _perform_override(req.order_id, req.line_no, req)


@app.post("/api/orders/{order_id}/reset")
def reset_order(order_id: str):
    if order_id not in STATE_ORDERS:
        raise HTTPException(status_code=404, detail=f"Order '{order_id}' not found")
    # Past receipts stay in history, not on a reset manifest.
    if order_id in BASE_ORDERS:
        STATE_ORDERS[order_id] = copy.deepcopy(BASE_ORDERS[order_id])
        recompute_summary(STATE_ORDERS[order_id])
    return {"status": "ok", "order": STATE_ORDERS[order_id]}


@app.post("/api/orders/{order_id}/commit")
def commit_order_to_erp(order_id: str, req: CommitRequest | None = None):
    if order_id not in STATE_ORDERS:
        raise HTTPException(status_code=404, detail=f"Order '{order_id}' not found")
    order = STATE_ORDERS[order_id]
    recompute_summary(order)
    now = dt.datetime.now(dt.timezone.utc)
    day_str = now.strftime("%Y%m%d")
    with _db_conn() as conn:
        seen = {
            r[0]
            for r in conn.execute(
                "SELECT receipt_id FROM commits WHERE receipt_id LIKE ?",
                (f"ERP-COMMIT-{day_str}-%",),
            ).fetchall()
        }
    seq = len(seen) + 1
    while f"ERP-COMMIT-{day_str}-{seq:02d}" in seen:
        seq += 1
    receipt_id = f"ERP-COMMIT-{day_str}-{seq:02d}"
    overrides = _collect_override_records(order)
    new_parts = _collect_new_part_requests(order)
    receipt = {
        "status": "ok",
        "receipt_id": receipt_id,
        "order_id": order_id,
        "motor_model": order["order_info"]["motor_model"],
        "committed_at": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "operator": (req.operator if req else "Process Engineer"),
        "comment": (req.comment if req else ""),
        "run_mode": order.get("run_mode", "sandbox"),
        "latency_sec": order.get("latency_sec"),
        "persisted_db": "demo_app/data/erp_commits.db",
        "summary": order["summary"],
        "manual_overrides": overrides,
        "new_part_requests": new_parts,
    }
    _save_commit_to_db(receipt)
    order["commit_receipt"] = receipt
    return receipt


@app.get("/api/commits")
def list_commits():
    return {"commits": _load_commits_from_db(20), "db_path": "demo_app/data/erp_commits.db"}


@app.post("/api/commit")
def commit_order_direct(req: CommitRequest):
    if not req.order_id:
        raise HTTPException(status_code=400, detail="order_id is required")
    return commit_order_to_erp(req.order_id, req)


def _extract_highlight_keywords(tech_text: str) -> list[str]:
    text = tech_text or ""
    kws: list[str] = []
    patterns = [
        r"RAL\s*\d{4}(?:\s+[A-Za-z]+){0,2}",
        r"\d*PTC-\d+",
        r"PT100",
        r"IP\d{2}",
        r"UL94[- ]?V0(?:\s+[A-Za-z-]+)?",
        r"RoHS",
        r"\d+\s*[-–]\s*\d+\s*h\s*(?:Salt\s*Spray)?",
        r"IC411",
        r"IE[1-4]",
    ]
    for pat in patterns:
        for m in re.finditer(pat, text, flags=re.IGNORECASE):
            val = " ".join(m.group(0).strip().split())
            if val and val.lower() not in [k.lower() for k in kws]:
                kws.append(val)
    return kws[:8]


def _make_unscored_row(
    *,
    line_no: str,
    part: str,
    spec: str,
    material: str,
    style: str,
    ref_code: str,
    note: str,
    hard_changed: bool,
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    for i, c in enumerate(candidates, start=1):
        c["idx"] = i
    pool_size = len(candidates)
    if pool_size == 0:
        return {
            "row_uid": f"UPL#{line_no}",
            "line_no": line_no,
            "part_name_en": part,
            "part_name_zh": part,
            "spec": spec,
            "material_en": material,
            "material_zh": material,
            "style_en": style,
            "style_zh": style,
            "hard_changed": hard_changed,
            "hard_status_en": "Hard Fields Updated" if hard_changed else "Aligned w/ Reference",
            "hard_status_zh": "硬字段已按新单更新" if hard_changed else "硬字段一致",
            "pool_size": 0,
            "ref_code": ref_code,
            "ref_note_en": note,
            "ref_note_zh": note,
            "state": "red",
            "sub_state": "missing_k0",
            "badge_en": "Red · K=0 Hard Stop",
            "badge_zh": "红灯·K=0空池拦截",
            "orig_state": "red",
            "orig_sub_state": "missing_k0",
            "orig_badge_en": "Red · K=0 Hard Stop",
            "orig_recommended_code": None,
            "audit_axis": None,
            "recommended_pick": None,
            "recommended_code": None,
            "recommended_note_en": None,
            "suggest_pick": None,
            "suggest_code": None,
            "p_miss": 1.0,
            "p_pick": 0.0,
            "sel_uncertainty": 1.0,
            "guard_badges": [
                {
                    "code": "K0_HARD_STOP",
                    "label": "Empty-Pool Rule (K=0) · Hard Stop",
                    "desc": "Structured attribute matching found 0 ERP master database matches.",
                    "kind": "alert",
                }
            ],
            "model_reason_en": "Stage 1 empty candidate pool (K=0); deterministic hard stop before LLM.",
            "model_reason_zh": "阶段1空候选池(K=0)，确定性拦截未调用模型。",
            "source_tag": "Uploaded BOM · Stage 1 K=0 Hard Stop",
            "candidates": [],
            "human_verified": False,
            "human_action": None,
            "human_note": "",
            "override_source": None,
            "override_reason": "",
            "override_timestamp": None,
            "manual_erp_part": None,
            "is_uploaded_row": True,
        }
    rec_pick = next((c["idx"] for c in candidates if c.get("code") == ref_code or c.get("is_ref")), 1)
    rec_cand = candidates[rec_pick - 1]
    return {
        "row_uid": f"UPL#{line_no}",
        "line_no": line_no,
        "part_name_en": part,
        "part_name_zh": part,
        "spec": spec,
        "material_en": material,
        "material_zh": material,
        "style_en": style,
        "style_zh": style,
        "hard_changed": hard_changed,
        "hard_status_en": "Hard Fields Updated" if hard_changed else "Aligned w/ Reference",
        "hard_status_zh": "硬字段已按新单更新" if hard_changed else "硬字段一致",
        "pool_size": pool_size,
        "ref_code": ref_code,
        "ref_note_en": note,
        "ref_note_zh": note,
        "state": "yellow",
        "sub_state": "sandbox_unscored",
        "badge_en": "Yellow · Unscored (Live Mode Required)",
        "badge_zh": "黄灯·未评分（需实时推理）",
        "orig_state": "yellow",
        "orig_sub_state": "sandbox_unscored",
        "orig_badge_en": "Yellow · Unscored (Live Mode Required)",
        "orig_recommended_code": rec_cand["code"],
        "audit_axis": None,
        "recommended_pick": rec_pick,
        "recommended_code": rec_cand["code"],
        "recommended_note_en": rec_cand["note_en"],
        "suggest_pick": None,
        "suggest_code": None,
        "p_miss": None,
        "p_pick": None,
        "sel_uncertainty": None,
        "guard_badges": [
            {
                "code": "UNSCORED",
                "label": "No Recorded Trace",
                "desc": "Custom uploaded BOM has no recorded trace. Switch to Live Endpoint mode to run the model.",
                "kind": "shield",
            }
        ],
        "model_reason_en": "Uploaded BOM row awaiting live model inference (Offline Sandbox has no recorded trace).",
        "model_reason_zh": "上传 BOM 行尚未评分，请在 Live 模式下真实调用模型。",
        "source_tag": "Uploaded BOM · Unscored",
        "candidates": candidates,
        "human_verified": False,
        "human_action": None,
        "human_note": "",
        "override_source": None,
        "override_reason": "",
        "override_timestamp": None,
        "manual_erp_part": None,
        "is_uploaded_row": True,
    }


def _parse_ref_bom_sheet(ws) -> list[dict[str, Any]]:
    header_cells = next(ws.iter_rows(min_row=1, max_row=1), None)
    if not header_cells:
        return []
    header = [str(c.value or "").strip().lower() for c in header_cells]
    rows: list[dict[str, Any]] = []
    for idx, r in enumerate(ws.iter_rows(min_row=2, values_only=True), start=1):
        if not any(r):
            continue
        rmap = {header[i]: (r[i] if i < len(r) else "") for i in range(len(header))}

        def gv(*keys: str) -> str:
            for kk in keys:
                v = rmap.get(kk)
                if v is not None and str(v).strip() != "":
                    return str(v).strip()
            return ""

        line_no = gv("line", "line #", "line_no", "行号") or f"1.{idx}"
        part = gv("part_name", "part name", "part_name_en", "物料名称") or f"Component-{idx}"
        spec = gv("spec", "规格型号") or "-"
        material = gv("material", "material_en", "材质") or "-"
        style = gv("style", "style_en", "式样") or "-"
        ref_code = gv("ref_code", "ref code", "原参考编码") or f"ERP-000-UPL-{100 + idx:02d}"
        note = (
            gv("description", "description_en", "ref_description", "ref_description_en", "ref description", "ref_note", "ref_note_en", "物料备注")
            or "(Standard / No Special Description)"
        )
        hard_changed = gv("hard_changed", "hard_changed?").lower() in ("1", "true", "yes", "y", "是")
        pool_json = gv("candidate_pool_json", "pool_json", "candidates")
        pool_declared = "candidate_pool_json" in rmap or "pool_json" in rmap or "candidates" in rmap
        cands: list[dict[str, Any]] = []
        if pool_json:
            try:
                parsed = json.loads(pool_json)
                if isinstance(parsed, list):
                    for i, item in enumerate(parsed, start=1):
                        if not isinstance(item, dict):
                            continue
                        code = str(item.get("code") or "").strip()
                        if not code:
                            continue
                        note_i = str(
                            item.get("note_en") or item.get("note") or item.get("description") or "(Standard / No Special Description)"
                        )
                        cands.append(
                            {
                                "idx": i,
                                "code": code,
                                "is_ref": bool(item.get("is_ref", False)),
                                "note_en": note_i,
                                "note_zh": str(item.get("note_zh") or note_i),
                                "diff_tags": item.get("diff_tags") or [],
                            }
                        )
            except Exception:
                cands = []
        elif pool_declared:
            cands = []
        if not cands and not (pool_declared and pool_json == "[]"):
            cands = [
                {
                    "idx": 1,
                    "code": ref_code,
                    "is_ref": True,
                    "note_en": note,
                    "note_zh": note,
                    "diff_tags": [],
                }
            ]
        rows.append(
            _make_unscored_row(
                line_no=line_no,
                part=part,
                spec=spec,
                material=material,
                style=style,
                ref_code=ref_code,
                note=note,
                hard_changed=hard_changed,
                candidates=cands,
            )
        )
    return rows


def _parse_upload_xlsx(raw: bytes, filename: str) -> dict[str, Any]:
    wb = load_workbook(io.BytesIO(raw), data_only=True)
    sheet_map = {str(n).strip().lower(): n for n in wb.sheetnames}
    specs_name = next((orig for low, orig in sheet_map.items() if low == "order_specs" or "order_spec" in low), None)
    ref_name = next(
        (
            orig
            for low, orig in sheet_map.items()
            if low in ("ref_bom", "ref bom", "reference_bom", "reference bom") or "ref_bom" in low
        ),
        None,
    )

    specs: dict[str, str] = {}
    if specs_name:
        for r in wb[specs_name].iter_rows(values_only=True):
            if not r or len(r) < 2:
                continue
            k = str(r[0] or "").strip()
            v = r[1]
            if not k or v is None:
                continue
            if k.lower() in ("field", "key", "parameter", "属性", "字段", "item"):
                continue
            specs[k] = str(v).strip()

    def pick(*keys: str) -> str:
        for kk in keys:
            for sk, sv in specs.items():
                if sk.lower() == kk.lower():
                    return sv
        return ""

    if ref_name is None:
        ref_name = wb.sheetnames[0]
    rows = _parse_ref_bom_sheet(wb[ref_name])
    if not rows:
        raise HTTPException(status_code=400, detail="No valid BOM rows found in Ref_BOM sheet")

    motor_model = pick("motor_model", "Motor Model") or Path(filename).stem
    tech_en = pick("Tech_Requirement_EN", "tech_en", "requirements", "Technical Requirements", "tech_requirement")
    tech_zh = pick("Tech_Requirement_ZH", "tech_zh")
    if not tech_en and tech_zh:
        tech_en = tech_zh
    kw_raw = pick("highlight_keywords", "keywords")
    kws = [x.strip() for x in re.split(r"[;,|]", kw_raw) if x.strip()] if kw_raw else _extract_highlight_keywords(tech_en)
    order_info = {
        "motor_model": motor_model,
        "shell_type_en": pick("shell_type_en", "shell", "Shell") or "Custom",
        "shell_type_zh": pick("shell_type_zh") or "自定义",
        "nameplate_en": pick("nameplate_en", "nameplate") or "Standard",
        "nameplate_zh": pick("nameplate_zh") or "标准",
        "coating_en": pick("coating_en", "coating", "Coating") or "Standard",
        "coating_zh": pick("coating_zh") or "标准",
        "tech_en": tech_en or f"Uploaded via BOMMinder Excel intake ({filename}).",
        "tech_zh": tech_zh or f"通过工作台上传的 Excel 订单（{filename}）。",
        "highlight_keywords": kws or ["Excel Upload"],
    }
    customer_en = pick("customer_id", "customer_en", "Customer") or "Uploaded Customer"
    customer_zh = pick("customer_zh") or "上传客户"
    budget_raw = pick("audit_budget", "Audit Budget").lower()
    budget = "5pct" if ("5" in budget_raw and "10" not in budget_raw) else "10pct"
    oid = f"ORD-UPL-{len(STATE_ORDERS) + 1:02d}"
    return {
        "order_id": oid,
        "title_en": f"Uploaded · {oid} ({filename})",
        "title_zh": f"上传订单 · {oid} ({filename})",
        "subtitle_en": f"Parsed Order_Specs + Ref_BOM ({len(rows)} L1 rows) from {filename}",
        "subtitle_zh": f"从 {filename} 解析 Order_Specs 与 Ref_BOM（{len(rows)} 行一级物料）",
        "scenario_badge": "Excel Upload",
        "customer_en": customer_en,
        "customer_zh": customer_zh,
        "latency_sec": 0.0,
        "recorded_a6000_latency_sec": None,
        "engine_mode": "local_9b",
        "audit_budget": budget,
        "run_mode": "sandbox",
        "is_uploaded": True,
        "live_elapsed_sec": None,
        "live_model": None,
        "live_base_url": None,
        "commit_receipt": None,
        "default_selected_line": rows[0]["line_no"],
        "order_info": order_info,
        "rows": rows,
    }


@app.post("/api/upload_order")
@app.post("/api/upload")
async def upload_order(file: UploadFile = File(...)):
    """Accept a real .json order or .xlsx workbook (Order_Specs + Ref_BOM) and add it to the session."""
    filename = (file.filename or "uploaded_order").strip()
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    if filename.lower().endswith(".json"):
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc
        if isinstance(obj, dict) and isinstance(obj.get("orders"), list) and obj["orders"]:
            obj = obj["orders"][0]
        if not isinstance(obj, dict) or not isinstance(obj.get("rows"), list) or not obj["rows"]:
            raise HTTPException(status_code=400, detail="Uploaded JSON must contain a non-empty 'rows' array")
        if not isinstance(obj.get("order_info"), dict) or not obj["order_info"].get("motor_model"):
            raise HTTPException(status_code=400, detail="Uploaded JSON requires order_info.motor_model")
        if any(not isinstance(r, dict) or not r.get("line_no") or not isinstance(r.get("candidates"), list) for r in obj["rows"]):
            raise HTTPException(status_code=400, detail="Each row requires line_no and candidates")
        oid = str(obj.get("order_id") or f"ORD-UPL-{len(STATE_ORDERS) + 1:02d}")
        if oid in STATE_ORDERS:
            oid = f"{oid}-U{len(STATE_ORDERS) + 1}"
        obj["order_id"] = oid
        obj.setdefault("title_en", f"Uploaded · {oid} ({filename})")
        obj.setdefault("title_zh", f"上传订单 · {oid} ({filename})")
        obj.setdefault("subtitle_en", "Custom uploaded BOM order")
        obj.setdefault("subtitle_zh", "自定义上传 BOM 订单")
        obj.setdefault("customer_en", "Uploaded Customer")
        obj.setdefault("customer_zh", "上传客户")
        obj.setdefault("latency_sec", 0.0)
        raw_rec_lat = float(obj.get("latency_sec") or 0.0)
        obj["recorded_a6000_latency_sec"] = raw_rec_lat if raw_rec_lat > 0 else None
        obj.setdefault("engine_mode", "local_9b")
        obj.setdefault("audit_budget", "10pct")
        obj["run_mode"] = "sandbox"
        obj["is_uploaded"] = True
        obj.setdefault("live_elapsed_sec", None)
        obj.setdefault("live_model", None)
        obj.setdefault("live_base_url", None)
        obj["commit_receipt"] = None
        obj.setdefault("default_selected_line", obj["rows"][0]["line_no"] if obj["rows"] else "1.1")
        had_unscored = False
        for r in obj["rows"]:
            r["pool_size"] = len(r["candidates"])
            if not r["pool_size"]:
                r.update(_make_unscored_row(
                    line_no=r["line_no"], part=r.get("part_name_en", ""), spec=r.get("spec", ""),
                    material=r.get("material_en", ""), style=r.get("style_en", ""), ref_code=r.get("ref_code", ""),
                    note=r.get("ref_note_en", ""), hard_changed=r.get("hard_changed", False), candidates=[],
                ))
                continue
            unscored = r.get("p_miss") is None or (r.get("state") != "red" and r.get("p_pick") is None)
            if unscored:
                had_unscored = True
                r["p_miss"] = r["p_pick"] = r["sel_uncertainty"] = None
                r["audit_axis"] = None
                r["state"] = "yellow"
                r["sub_state"] = "sandbox_unscored"
                r["badge_en"] = "Yellow · Unscored (Live Mode Required)"
                r["badge_zh"] = "黄灯·未评分（需实时推理）"
                r["model_reason_en"] = "Uploaded JSON row has no recorded trace; switch to Live Endpoint mode for real inference."
                r["model_reason_zh"] = "上传 JSON 行无实测记录，需切换 Live 模式实时推理。"
                r.setdefault(
                    "guard_badges",
                    [
                        {
                            "code": "UNSCORED",
                            "label": "No Recorded Trace",
                            "desc": "Switch to Live Endpoint mode to run real model inference.",
                            "kind": "shield",
                        }
                    ],
                )
            r["is_uploaded_row"] = unscored
            r.setdefault("orig_state", r["state"])
            r.setdefault("orig_sub_state", r["sub_state"])
            r.setdefault("orig_badge_en", r["badge_en"])
            r.setdefault("orig_recommended_code", r.get("recommended_code"))
            r.setdefault("override_source", None)
            r.setdefault("override_reason", "")
            r.setdefault("override_timestamp", None)
            r.setdefault("manual_erp_part", None)
        if had_unscored:
            obj["recorded_a6000_latency_sec"] = None
            obj["latency_sec"] = 0.0
        recompute_summary(obj)
        STATE_ORDERS[oid] = obj
        BASE_ORDERS[oid] = copy.deepcopy(obj)
        return {"status": "ok", "order_id": oid, "summary": obj["summary"], "order": obj}

    if filename.lower().endswith(".xlsx"):
        try:
            order_obj = _parse_upload_xlsx(raw, filename)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Failed to parse Excel file: {exc}") from exc
        oid = order_obj["order_id"]
        if oid in STATE_ORDERS:
            oid = f"ORD-UPL-{len(STATE_ORDERS) + 1:02d}"
            order_obj["order_id"] = oid
            order_obj["title_en"] = f"Uploaded · {oid} ({filename})"
            order_obj["title_zh"] = f"上传订单 · {oid} ({filename})"
        recompute_summary(order_obj)
        STATE_ORDERS[oid] = order_obj
        BASE_ORDERS[oid] = copy.deepcopy(order_obj)
        return {"status": "ok", "order_id": oid, "summary": order_obj["summary"], "order": order_obj}

    raise HTTPException(status_code=400, detail="Only .json and .xlsx files are supported")


@app.get("/api/orders/{order_id}/export")
def export_order_xlsx(order_id: str):
    if order_id not in STATE_ORDERS:
        raise HTTPException(status_code=404, detail=f"Order '{order_id}' not found")
    order = STATE_ORDERS[order_id]
    recompute_summary(order)

    wb = Workbook()
    header_fill = PatternFill("solid", fgColor="1E293B")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    thin = Side(border_style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    fills = {
        "keep": PatternFill("solid", fgColor="ECFDF5"),
        "ai": PatternFill("solid", fgColor="D1FAE5"),
        "manual": PatternFill("solid", fgColor="DBEAFE"),
        "yellow": PatternFill("solid", fgColor="FFFBEB"),
        "red": PatternFill("solid", fgColor="FEF2F2"),
    }

    # Sheet 1: Final_BOM
    ws = wb.active
    ws.title = "Final_BOM"
    oi = order["order_info"]
    s = order["summary"]
    bkey = order.get("audit_budget", "10pct")
    th = BUDGET_THRESHOLDS.get(bkey, BUDGET_THRESHOLDS["10pct"])
    receipt = order.get("commit_receipt") or {}
    run_mode = order.get("run_mode", "sandbox")
    if run_mode == "live":
        run_label = f"Live Inference ({order.get('live_model') or 'LLM'}) · measured {float(order.get('latency_sec') or 0):.2f}s"
    else:
        rec_lat = order.get("recorded_a6000_latency_sec")
        run_label = f"Offline Sandbox · Recorded Predictions · Demo time: {float(rec_lat):.2f}s" if rec_lat else "Offline Sandbox · No Recorded Trace"
    meta_pairs = [
        ("Order ID", order["order_id"]),
        ("Customer", order["customer_en"]),
        ("Motor Model", oi["motor_model"]),
        ("Execution Mode & Time", run_label),
        ("Final Summary", f"Total={s['total_rows']} | Kept={s['kept_unchanged']} | AI Replace={s['ai_replaced']} | Manual Replace={s['manual_replaced']} | Yellow={s['yellow_total']} | Red={s['red_total']}"),
        ("Policy / Receipt", f"{th['label']} (tau_miss={th['tau_miss']}, tau_low={th['tau_low']}, tau_pick={th['tau_pick']}) | ERP Receipt: {receipt.get('receipt_id', 'Not Yet Committed')}"),
        ("Export Timestamp (UTC)", dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")),
    ]
    for k, v in meta_pairs:
        ws.append([k, v])
    ws.append([])
    header_row_idx = ws.max_row + 1
    cols = [
        "Line #",
        "Part Name",
        "Spec",
        "Ref ERP Code",
        "ERP Code",
        "Description",
        "Change Source",
        "Audit Status",
        "Decision",
        "Override Source",
        "p_miss",
        "p_pick",
        "Model Reason",
    ]
    ws.append(cols)
    for col_idx in range(1, len(cols) + 1):
        c = ws.cell(row=header_row_idx, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border

    for r in order["rows"]:
        human_status = (
            f"VERIFIED ({r['human_action']})"
            if r.get("human_verified")
            else ("Auto-Passed" if r["state"] == "green" else ("Pending Audit" if r["state"] == "yellow" else "New-Part Request"))
        )
        final_code = (
            "NEW_PART_REQUIRED"
            if r["state"] == "red"
            else (r.get("recommended_code") or r["ref_code"])
        )
        if r["state"] == "red":
            final_desc = r.get("override_reason") if r["sub_state"] == "missing_manual" else r.get("model_reason_en", "-")
        else:
            final_desc = r.get("recommended_note_en") or r.get("ref_note_en", "-")
        fill_key = r["final_change"]
        if fill_key == "manual":
            source = {"erp_search": "ERP", "manual_input": "Custom"}.get(r.get("override_source"), "Pool")
            chg_src = f"Manual Replace ({source})"
        elif fill_key == "red":
            chg_src = "New-Part Alert (Manual)" if r["sub_state"] == "missing_manual" else "New-Part Alert"
        else:
            chg_src = {"yellow": "Pending Audit", "ai": "AI Replace", "keep": "Keep"}[fill_key]
        model_reason_txt = r["model_reason_en"]
        if r.get("human_verified") and r.get("override_reason"):
            model_reason_txt = f"{model_reason_txt} | [Engineer] {r['override_reason']}"
        ws.append(
            [
                r["line_no"],
                r["part_name_en"],
                r["spec"],
                r["ref_code"],
                final_code,
                final_desc,
                chg_src,
                human_status,
                r["badge_en"],
                r.get("override_source") or "-",
                _reported_score(r["p_miss"]),
                _reported_score(r["p_pick"]),
                model_reason_txt,
            ]
        )
        row_num = ws.max_row
        rfill = fills.get(fill_key)
        for col_idx in range(1, len(cols) + 1):
            cell = ws.cell(row=row_num, column=col_idx)
            cell.border = border
            cell.alignment = Alignment(vertical="center", wrap_text=(col_idx in (6, 13)))
            if rfill and col_idx in (7, 8):
                cell.fill = rfill

    widths = [9, 24, 16, 21, 22, 38, 22, 22, 22, 16, 11, 11, 44]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=header_row_idx, column=i).column_letter].width = w
    ws.freeze_panes = f"A{header_row_idx + 1}"

    # Sheet 2: Override_Log
    ws2 = wb.create_sheet("Override_Log")
    cols2 = [
        "Order ID",
        "Line #",
        "Part Name",
        "Spec",
        "ERP Code",
        "Description",
        "Decision",
        "Override Source",
        "p_miss",
        "p_pick",
        "Model Reason",
        "Original ERP Code",
        "Timestamp (UTC)",
        "Engineer Reason",
    ]
    ws2.append(cols2)
    blue_hdr = PatternFill("solid", fgColor="1E40AF")
    for col_idx in range(1, len(cols2) + 1):
        c = ws2.cell(row=1, column=col_idx)
        c.fill = blue_hdr
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border
    for rec in _collect_override_records(order):
        ws2.append(
            [
                order["order_id"],
                rec["line_no"],
                rec["part_name_en"],
                rec["spec"],
                rec["final_code"],
                rec["description"],
                rec["action"],
                rec["source"],
                rec["p_miss"],
                rec["p_pick"],
                rec["model_reason"],
                rec["orig_code"],
                rec["timestamp"],
                rec["reason"],
            ]
        )
        for col_idx in range(1, len(cols2) + 1):
            c = ws2.cell(row=ws2.max_row, column=col_idx)
            c.border = border
            c.alignment = Alignment(vertical="center", wrap_text=True)
    for i, w in enumerate([16, 9, 24, 16, 24, 34, 18, 16, 11, 11, 46, 24, 22, 46], start=1):
        ws2.column_dimensions[ws2.cell(row=1, column=i).column_letter].width = w

    # Sheet 3: New_Part_Requests
    ws3 = wb.create_sheet("New_Part_Requests")
    cols3 = [
        "Order ID",
        "Line #",
        "Part Name",
        "Spec",
        "ERP Code",
        "Description",
        "Decision",
        "p_miss",
        "p_pick",
        "Model Reason",
        "Approval Status",
    ]
    ws3.append(cols3)
    red_hdr = PatternFill("solid", fgColor="991B1B")
    for col_idx in range(1, len(cols3) + 1):
        c = ws3.cell(row=1, column=col_idx)
        c.fill = red_hdr
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border
    for mr in _collect_new_part_requests(order):
        ws3.append(
            [
                order["order_id"],
                mr["line_no"],
                mr["part_name_en"],
                mr["spec"],
                mr["suggest_code"],
                mr["suggest_note_en"],
                mr["missing_part_type"],
                mr["p_miss"],
                mr["p_pick"],
                mr["model_reason"],
                "Confirmed by Engineer" if mr["confirmed"] else "Pending Approval",
            ]
        )
        for col_idx in range(1, len(cols3) + 1):
            c = ws3.cell(row=ws3.max_row, column=col_idx)
            c.border = border
            c.alignment = Alignment(vertical="center", wrap_text=True)
    for i, w in enumerate([16, 9, 24, 16, 24, 34, 24, 11, 11, 46, 20], start=1):
        ws3.column_dimensions[ws3.cell(row=1, column=i).column_letter].width = w

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    out_name = f"BOMMinder_{order_id}_FinalBOM.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{out_name}"'},
    )


if __name__ == "__main__":
    import uvicorn

    cfg = _load_config()
    uvicorn.run("demo_app.app:app", host="127.0.0.1", port=int(cfg.get("port", 8088)), reload=False)
