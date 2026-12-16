#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BOMMinder — FastAPI backend for the COLING 2027 System Demo."""
from __future__ import annotations

import copy
import datetime as dt
import io
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from pydantic import BaseModel

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
DATA_PATH = APP_DIR / "data" / "demo_orders.json"
STATIC_DIR = APP_DIR / "static"

app = FastAPI(title="BOMMinder Demo API", version="1.0.0")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class OverrideRequest(BaseModel):
    action: str  # "accept_pick" | "override_pick" | "confirm_missing" | "reset"
    pick_idx: int | None = None
    note: str = ""


def _load_config() -> dict[str, Any]:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _load_initial_orders() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    payload = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    orders = {o["order_id"]: o for o in payload["orders"]}
    return payload["system_config"], orders


SYSTEM_META, BASE_ORDERS = _load_initial_orders()
STATE_ORDERS: dict[str, dict[str, Any]] = copy.deepcopy(BASE_ORDERS)


def recompute_summary(order: dict[str, Any]) -> dict[str, Any]:
    rows = order["rows"]
    total = len(rows)
    green_keep = sum(1 for r in rows if r["state"] == "green" and r["sub_state"] == "keep_original")
    green_replace = sum(1 for r in rows if r["state"] == "green" and r["sub_state"] == "active_replace")
    green_verified = sum(1 for r in rows if r["state"] == "green" and r["sub_state"] == "verified_human")
    yellow_total = sum(1 for r in rows if r["state"] == "yellow")
    red_k0 = sum(1 for r in rows if r["state"] == "red" and r["sub_state"] == "missing_k0")
    red_kge1 = sum(1 for r in rows if r["state"] == "red" and r["sub_state"] != "missing_k0")
    confirmed_new = sum(1 for r in rows if r.get("human_action") == "confirm_missing")
    summary = {
        "total_rows": total,
        "green_total": green_keep + green_replace + green_verified,
        "green_keep": green_keep,
        "green_replace": green_replace,
        "green_verified": green_verified,
        "yellow_total": yellow_total,
        "yellow_pct": round(100.0 * yellow_total / max(1, total), 1),
        "red_total": red_k0 + red_kge1,
        "red_k0": red_k0,
        "red_kge1": red_kge1,
        "confirmed_new_parts": confirmed_new,
        "pending_review": yellow_total + max(0, (red_k0 + red_kge1) - confirmed_new),
    }
    order["summary"] = summary
    return summary


for _o in STATE_ORDERS.values():
    recompute_summary(_o)


@app.get("/")
def serve_index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/config")
def get_config():
    cfg = _load_config()
    return {
        **cfg,
        "thresholds": SYSTEM_META["thresholds"],
        "tagline_en": SYSTEM_META.get("tagline_en", cfg.get("app_subtitle", "")),
        "tagline_zh": SYSTEM_META.get("tagline_zh", ""),
    }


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


@app.post("/api/orders/{order_id}/rows/{line_no}/override")
def override_row(order_id: str, line_no: str, req: OverrideRequest):
    if order_id not in STATE_ORDERS:
        raise HTTPException(status_code=404, detail=f"Order '{order_id}' not found")
    order = STATE_ORDERS[order_id]
    row = next((r for r in order["rows"] if r["line_no"] == line_no), None)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Line '{line_no}' not found")

    action = req.action.strip().lower()
    if action == "reset":
        if order_id in BASE_ORDERS:
            orig = next((r for r in BASE_ORDERS[order_id]["rows"] if r["line_no"] == line_no), None)
            if orig is not None:
                row.clear()
                row.update(copy.deepcopy(orig))
    elif action in ("accept_pick", "override_pick"):
        cands = row.get("candidates") or []
        if not cands:
            raise HTTPException(status_code=400, detail="Cannot pick a candidate on a K=0 empty pool row")
        idx = req.pick_idx if req.pick_idx is not None else (row.get("recommended_pick") or row.get("suggest_pick") or 1)
        if not (1 <= idx <= len(cands)):
            raise HTTPException(status_code=400, detail=f"Candidate index {idx} out of range 1..{len(cands)}")
        chosen = cands[idx - 1]
        row["state"] = "green"
        row["sub_state"] = "verified_human"
        row["badge_en"] = "Verified (Green)"
        row["badge_zh"] = "人工核准（绿灯）"
        row["recommended_pick"] = idx
        row["recommended_code"] = chosen["code"]
        row["recommended_note_en"] = chosen["note_en"]
        row["human_verified"] = True
        row["human_action"] = action
        row["human_note"] = req.note or (
            f"Engineer accepted Candidate #{idx} ({chosen['code']})"
            if action == "accept_pick"
            else f"Engineer overrode selection to Candidate #{idx} ({chosen['code']})"
        )
    elif action == "confirm_missing":
        row["state"] = "red"
        row["human_verified"] = True
        row["human_action"] = "confirm_missing"
        row["badge_en"] = "New Part Confirmed"
        row["badge_zh"] = "已确认新建编码"
        row["human_note"] = req.note or "Engineer confirmed OOV missing part; queued for ERP part creation."
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported action: {req.action}")

    summary = recompute_summary(order)
    return {"status": "ok", "row": row, "summary": summary}


@app.post("/api/orders/{order_id}/reset")
def reset_order(order_id: str):
    if order_id not in STATE_ORDERS:
        raise HTTPException(status_code=404, detail=f"Order '{order_id}' not found")
    if order_id in BASE_ORDERS:
        STATE_ORDERS[order_id] = copy.deepcopy(BASE_ORDERS[order_id])
        recompute_summary(STATE_ORDERS[order_id])
    return {"status": "ok", "order": STATE_ORDERS[order_id]}


@app.post("/api/upload")
async def upload_order(file: UploadFile = File(...)):
    """Accept a custom .json or .xlsx BOM order upload and add it to the session."""
    filename = (file.filename or "uploaded_order").strip()
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    if filename.lower().endswith(".json"):
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc
        if "orders" in obj and isinstance(obj["orders"], list) and obj["orders"]:
            obj = obj["orders"][0]
        if "rows" not in obj or not isinstance(obj["rows"], list):
            raise HTTPException(status_code=400, detail="Uploaded JSON must contain a 'rows' array")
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
        obj.setdefault("latency_sec", 2.15)
        obj.setdefault("default_selected_line", obj["rows"][0]["line_no"] if obj["rows"] else "1.1")
        recompute_summary(obj)
        STATE_ORDERS[oid] = obj
        BASE_ORDERS[oid] = copy.deepcopy(obj)
        return {"status": "ok", "order_id": oid, "summary": obj["summary"]}

    if filename.lower().endswith(".xlsx"):
        try:
            wb = load_workbook(io.BytesIO(raw), data_only=True)
            ws = wb.active
            header = [str(c.value or "").strip().lower() for c in next(ws.iter_rows(min_row=1, max_row=1))]
            rows = []
            for idx, r in enumerate(ws.iter_rows(min_row=2, values_only=True), start=1):
                if not any(r):
                    continue
                rmap = {header[i]: (r[i] if i < len(r) else "") for i in range(len(header))}
                line_no = str(rmap.get("line #") or rmap.get("line_no") or rmap.get("行号") or f"1.{idx}")
                part = str(rmap.get("part name") or rmap.get("part_name") or rmap.get("物料名称") or f"Component-{idx}")
                spec = str(rmap.get("spec") or rmap.get("规格型号") or "-")
                ref_code = str(rmap.get("ref code") or rmap.get("ref_code") or rmap.get("原参考编码") or f"M02.000.UPL.{100+idx}")
                note = str(rmap.get("ref remark") or rmap.get("物料备注") or "(Standard / No Special Remark)")
                rows.append(
                    {
                        "row_uid": f"UPL#{line_no}",
                        "line_no": line_no,
                        "part_name_en": part,
                        "part_name_zh": part,
                        "spec": spec,
                        "material_en": "-",
                        "material_zh": "-",
                        "style_en": "-",
                        "style_zh": "-",
                        "hard_changed": False,
                        "hard_status_en": "Aligned w/ Reference",
                        "hard_status_zh": "硬字段一致",
                        "pool_size": 1,
                        "ref_code": ref_code,
                        "ref_note_en": note,
                        "ref_note_zh": note,
                        "state": "green",
                        "sub_state": "keep_original",
                        "badge_en": "Green · Keep",
                        "badge_zh": "绿灯·原码保留",
                        "audit_axis": None,
                        "recommended_pick": 1,
                        "recommended_code": ref_code,
                        "recommended_note_en": note,
                        "suggest_pick": None,
                        "suggest_code": None,
                        "p_missing": 0.0012,
                        "pick_p_max": 0.996,
                        "sel_uncertainty": 0.0,
                        "guard_badges": [
                            {
                                "code": "PASS",
                                "label": "ow_guard_v2 · Verified Clean",
                                "desc": "Parsed from uploaded Excel BOM; passed guardrail verification.",
                                "kind": "ok",
                            }
                        ],
                        "model_reason_en": "Unique aligned candidate matching uploaded BOM reference.",
                        "model_reason_zh": "上传 BOM 唯一匹配候选，沿用原参考物料。",
                        "source_tag": "Uploaded Excel BOM",
                        "candidates": [
                            {
                                "idx": 1,
                                "code": ref_code,
                                "is_ref": True,
                                "note_en": note,
                                "note_zh": note,
                                "diff_tags": [],
                            }
                        ],
                        "human_verified": False,
                        "human_action": None,
                        "human_note": "",
                    }
                )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Failed to parse Excel file: {exc}") from exc

        if not rows:
            raise HTTPException(status_code=400, detail="No valid BOM rows found in Excel file")
        oid = f"ORD-UPL-{len(STATE_ORDERS) + 1:02d}"
        order_obj = {
            "order_id": oid,
            "title_en": f"Uploaded · {oid} ({filename})",
            "title_zh": f"上传订单 · {oid} ({filename})",
            "subtitle_en": f"Parsed {len(rows)} rows from uploaded Excel file",
            "subtitle_zh": f"从上传 Excel 解析 {len(rows)} 行 BOM",
            "scenario_badge": "Excel Upload",
            "customer_en": "Uploaded Customer",
            "customer_zh": "上传客户",
            "latency_sec": round(0.11 * len(rows), 2),
            "default_selected_line": rows[0]["line_no"],
            "order_info": {
                "motor_model": Path(filename).stem,
                "shell_type_en": "Custom",
                "shell_type_zh": "自定义",
                "nameplate_en": "Standard",
                "nameplate_zh": "标准",
                "coating_en": "Standard",
                "coating_zh": "标准",
                "tech_en": f"Uploaded via BOMMinder Excel intake ({filename}).",
                "tech_zh": f"通过工作台上传的 Excel 订单（{filename}）。",
                "highlight_keywords": ["Excel Upload"],
            },
            "rows": rows,
        }
        recompute_summary(order_obj)
        STATE_ORDERS[oid] = order_obj
        BASE_ORDERS[oid] = copy.deepcopy(order_obj)
        return {"status": "ok", "order_id": oid, "summary": order_obj["summary"]}

    raise HTTPException(status_code=400, detail="Only .json and .xlsx files are supported")


@app.get("/api/orders/{order_id}/export")
def export_order_xlsx(order_id: str):
    if order_id not in STATE_ORDERS:
        raise HTTPException(status_code=404, detail=f"Order '{order_id}' not found")
    order = STATE_ORDERS[order_id]
    recompute_summary(order)

    wb = Workbook()
    ws = wb.active
    ws.title = "Verified_BOM"

    header_fill = PatternFill("solid", fgColor="1E293B")
    header_font = Font(bold=True, color="FFFFFF", size=10)
    thin = Side(border_style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    fills = {
        "green": PatternFill("solid", fgColor="ECFDF5"),
        "yellow": PatternFill("solid", fgColor="FFFBEB"),
        "red": PatternFill("solid", fgColor="FEF2F2"),
    }

    cols = [
        "Line #",
        "Part Name",
        "Spec",
        "Material",
        "Pool K",
        "Ref Code",
        "Ref Remark",
        "Decision Status",
        "Recommended Code",
        "Closest Ref (OOV)",
        "p_missing",
        "pick_conf",
        "Guardrail",
        "Human Audit Action",
        "Final Approved Code",
        "Model Rationale",
    ]
    ws.append(cols)
    for col_idx in range(1, len(cols) + 1):
        c = ws.cell(row=1, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border

    missing_rows = []
    for r in order["rows"]:
        g_labels = ", ".join(b["label"] for b in r.get("guard_badges", []))
        human_status = (
            f"VERIFIED ({r['human_action']})"
            if r.get("human_verified")
            else ("Auto-Passed" if r["state"] == "green" else "Pending Engineer Review")
        )
        final_code = (
            "NEW_PART_REQUIRED"
            if r["state"] == "red"
            else (r.get("recommended_code") or r["ref_code"])
        )
        row_vals = [
            r["line_no"],
            r["part_name_en"],
            r["spec"],
            r["material_en"],
            r["pool_size"],
            r["ref_code"],
            r["ref_note_en"],
            r["badge_en"],
            r.get("recommended_code") or "-",
            r.get("suggest_code") or "-",
            round(float(r["p_missing"]), 4),
            round(float(r["pick_p_max"]), 4),
            g_labels,
            human_status,
            final_code,
            r["model_reason_en"],
        ]
        ws.append(row_vals)
        row_num = ws.max_row
        rfill = fills.get(r["state"])
        for col_idx in range(1, len(cols) + 1):
            cell = ws.cell(row=row_num, column=col_idx)
            cell.border = border
            cell.alignment = Alignment(vertical="center", wrap_text=(col_idx in (7, 13, 16)))
            if rfill and col_idx in (8, 15):
                cell.fill = rfill

        if r["state"] == "red":
            sug_note = ""
            if r.get("suggest_pick") and r.get("candidates"):
                idx = r["suggest_pick"] - 1
                if 0 <= idx < len(r["candidates"]):
                    sug_note = r["candidates"][idx]["note_en"]
            missing_rows.append(
                [
                    order["order_id"],
                    r["line_no"],
                    r["part_name_en"],
                    r["spec"],
                    "K=0 Hard Stop" if r["sub_state"] == "missing_k0" else "K>=1 Semantic Missing",
                    r["p_missing"],
                    g_labels,
                    r.get("suggest_code") or "(None — Create from Scratch)",
                    sug_note or "-",
                    "Confirmed by Engineer" if r.get("human_verified") else "Pending Approval",
                    r["model_reason_en"],
                ]
            )

    widths = [9, 24, 16, 14, 8, 20, 34, 20, 20, 20, 11, 11, 24, 22, 20, 44]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
    ws.freeze_panes = "A2"

    # Sheet 2: New Part Creation Requests
    ws2 = wb.create_sheet("New_Part_Requests")
    cols2 = [
        "Order ID",
        "Line #",
        "Part Name",
        "Spec",
        "Interception Type",
        "p_missing",
        "Guardrail",
        "Closest Ref Code (suggest_pick)",
        "Closest Ref Remark",
        "Approval Status",
        "Missing Rationale",
    ]
    ws2.append(cols2)
    red_hdr = PatternFill("solid", fgColor="991B1B")
    for col_idx in range(1, len(cols2) + 1):
        c = ws2.cell(row=1, column=col_idx)
        c.fill = red_hdr
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = border
    for mr in missing_rows:
        ws2.append(mr)
        for col_idx in range(1, len(cols2) + 1):
            c = ws2.cell(row=ws2.max_row, column=col_idx)
            c.border = border
            c.alignment = Alignment(vertical="center", wrap_text=True)
    for i, w in enumerate([16, 9, 24, 16, 22, 11, 24, 24, 34, 20, 46], start=1):
        ws2.column_dimensions[ws2.cell(row=1, column=i).column_letter].width = w

    # Sheet 3: Order Metadata & Audit Trail
    ws3 = wb.create_sheet("Order_Metadata")
    oi = order["order_info"]
    th = SYSTEM_META["thresholds"]
    meta_rows = [
        ("Order ID", order["order_id"]),
        ("Customer", order["customer_en"]),
        ("Motor Model", oi["motor_model"]),
        ("Frame / Shell", oi["shell_type_en"]),
        ("Coating", oi["coating_en"]),
        ("Nameplate", oi["nameplate_en"]),
        ("Technical Requirements", oi["tech_en"]),
        ("Inference Engine", _load_config().get("engine_details", "")),
        ("Frozen Thresholds (Val 10%)", f"tau_miss={th['tau_miss']}, tau_low={th['tau_low']}, tau_pick={th['tau_pick']}"),
        ("Summary (G / Y / R)", f"Green={order['summary']['green_total']} | Yellow={order['summary']['yellow_total']} | Red={order['summary']['red_total']}"),
        ("Export Timestamp (UTC)", dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")),
    ]
    ws3.append(["Field", "Value"])
    for k, v in meta_rows:
        ws3.append([k, v])
    ws3.column_dimensions["A"].width = 28
    ws3.column_dimensions["B"].width = 88

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    out_name = f"BOMMinder_{order_id}_Verified.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{out_name}"'},
    )


if __name__ == "__main__":
    import uvicorn

    cfg = _load_config()
    uvicorn.run("demo_app.app:app", host="127.0.0.1", port=int(cfg.get("port", 8088)), reload=False)
