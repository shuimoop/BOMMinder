#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Standalone end-to-end health, zero-leakage, and API self-test for BOMMinder."""
from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]


def http_req(
    base_url: str,
    method: str,
    path: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
):
    req = urllib.request.Request(base_url + path, data=body, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, resp.read(), dict(resp.headers)


def wait_server(base_url: str, timeout: float = 15.0) -> None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            code, _, _ = http_req(base_url, "GET", "/api/config")
            if code == 200:
                return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"BOMMinder server at {base_url} did not start within timeout")


def verify_demo_data() -> None:
    data_path = ROOT / "demo_app" / "data" / "demo_orders.json"
    data = json.loads(data_path.read_text(encoding="utf-8"))
    stray, bad_sp = [], []

    def _walk(obj, p=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k.endswith("_zh"):
                    continue
                if isinstance(v, str) and re.search(r"[\u4e00-\u9fff]", v):
                    stray.append((p + "." + k, v))
                elif k == "style_en" and isinstance(v, str) and re.search(
                    r"[A-Za-z0-9](Top|Shaft|Drive-End|Non-Drive-End)|(Drive-End|Non-Drive-End)[0-9]",
                    v,
                ):
                    bad_sp.append((p + "." + k, v))
                else:
                    _walk(v, p + "." + k)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                _walk(v, f"{p}[{i}]")

    _walk(data)
    assert not stray, f"Stray CJK in English/neutral fields: {stray[:5]}"
    assert not bad_sp, f"Missing spaces in style_en: {bad_sp[:5]}"
    print("[PASS] demo_orders.json clean: 0 stray CJK in English fields & 0 spacing glitches")


def verify_bomminder_core() -> None:
    sys.path.insert(0, str(ROOT))
    from bomminder import (
        ROUTER_PRESETS,
        Candidate,
        RowInput,
        apply_ow_guard_v2,
        build_p2_messages,
        compute_action_posterior,
        parse_decision_json,
        route_row,
    )

    cands = [
        Candidate(1, "M02.034.112.A001", "RAL7031 Powder Coating", is_ref=True),
        Candidate(2, "M02.034.112.A002", "RAL9006 Powder Coating", is_ref=False),
    ]
    row = RowInput(
        order_specs="RAL7030 Powder Coating; 3PTC-150; IP55",
        motor_model="YE4-112M-4-4",
        part_name="Motor Frame",
        ref_code="M02.034.112.A001",
        ref_remark="RAL7031 Powder Coating",
        candidates=cands,
    )
    msgs = build_p2_messages(row)
    assert len(msgs) == 2 and "[Candidate Pool (K=2)]" in msgs[1]["content"]

    parsed = parse_decision_json('{"action": "SELECT", "pick": 1, "suggest_pick": null, "reason": "keep ref"}', 2)
    assert parsed["action"] == "SELECT" and parsed["pick"] == 1

    p_miss, p_pick, u_sel = compute_action_posterior({"MISS": -0.05, "SELECT": -4.0}, pick_token_logprob=-0.02)
    assert p_miss > 0.95 and p_pick > 0.95 and u_sel < 0.05

    guarded = apply_ow_guard_v2(
        part_name=row.part_name,
        order_specs=row.order_specs,
        candidates=cands,
        raw_action="SELECT",
        raw_pick=1,
        raw_suggest_pick=None,
        p_missing=0.10,
    )
    assert guarded.action == "MISSING" and any("PAINT_GAP" in f for f in guarded.flags)

    rd_red = route_row(pool_size=2, guarded_action=guarded.action, p_missing=guarded.p_missing, p_pick=0.95)
    assert rd_red.state == "red" and rd_red.sub_state == "missing_kge1"
    rd_k0 = route_row(pool_size=0, guarded_action="MISSING", p_missing=1.0, p_pick=0.0)
    assert rd_k0.state == "red" and rd_k0.sub_state == "missing_k0"
    rd_yel = route_row(
        pool_size=4,
        guarded_action="SELECT",
        p_missing=0.002,
        p_pick=0.80,
        config=ROUTER_PRESETS["val_10pct"],
    )
    assert rd_yel.state == "yellow" and rd_yel.audit_axis == "axis2_pick"
    print("[PASS] bomminder core modules (prompts, ow_guard_v2, dual-axis router) verified")


def verify_api(base_url: str) -> None:
    # 1. HTML + Config + 3 Orders
    c, html, _ = http_req(base_url, "GET", "/")
    assert c == 200 and b"BOMMinder" in html
    c, cfg_b, _ = http_req(base_url, "GET", "/api/config")
    assert c == 200 and json.loads(cfg_b)["app_name"] == "BOMMinder"
    c, ords_b, _ = http_req(base_url, "GET", "/api/orders")
    ords = json.loads(ords_b)["orders"]
    assert c == 200 and len(ords) == 3
    for o in ords:
        c2, ob, _ = http_req(base_url, "GET", f"/api/orders/{o['order_id']}")
        assert c2 == 200 and len(json.loads(ob)["rows"]) == o["summary"]["total_rows"]
    print("[PASS] Index, /api/config, and all 3 preset orders loaded (200 OK)")

    # 2. Human Override (Yellow 1.4 -> Verified Green) & Confirm Missing (Red 1.16)
    payload = json.dumps({"action": "accept_pick", "pick_idx": 5}).encode("utf-8")
    c, rb, _ = http_req(
        base_url,
        "POST",
        "/api/orders/ORD-2026-0801/rows/1.4/override",
        body=payload,
        headers={"Content-Type": "application/json"},
    )
    rj = json.loads(rb)
    assert c == 200 and rj["row"]["state"] == "green" and rj["row"]["human_verified"] is True
    assert rj["summary"]["yellow_total"] == 1 and rj["summary"]["green_total"] == 14

    payload2 = json.dumps({"action": "confirm_missing"}).encode("utf-8")
    c, rb2, _ = http_req(
        base_url,
        "POST",
        "/api/orders/ORD-2026-0801/rows/1.16/override",
        body=payload2,
        headers={"Content-Type": "application/json"},
    )
    rj2 = json.loads(rb2)
    assert c == 200 and rj2["row"]["human_action"] == "confirm_missing"
    assert rj2["summary"]["confirmed_new_parts"] == 1
    print("[PASS] Human override (Yellow -> Green) & Confirm New Part verified (200 OK)")

    # 3. 3-Sheet Excel Export (.xlsx)
    c, xlsx_bytes, _ = http_req(base_url, "GET", "/api/orders/ORD-2026-0801/export")
    assert c == 200 and len(xlsx_bytes) > 5000
    wb = load_workbook(io.BytesIO(xlsx_bytes))
    assert wb.sheetnames == ["Verified_BOM", "New_Part_Requests", "Order_Metadata"], wb.sheetnames
    assert wb["Verified_BOM"].max_row == 18
    assert wb["New_Part_Requests"].max_row == 3
    print(f"[PASS] 3-sheet Excel export verified: {len(xlsx_bytes):,} bytes, sheets={wb.sheetnames}")

    # 4. Reset Order
    c, rsb, _ = http_req(base_url, "POST", "/api/orders/ORD-2026-0801/reset")
    assert c == 200 and json.loads(rsb)["order"]["summary"]["yellow_total"] == 2
    print("[PASS] Reset order restored initial tri-state counts (200 OK)")


def main() -> int:
    ap = argparse.ArgumentParser(description="BOMMinder standalone self-test")
    ap.add_argument("--base-url", default="", help="Test an already-running server (e.g. http://127.0.0.1:8089)")
    ap.add_argument("--port", type=int, default=8088, help="Port when auto-spawning uvicorn")
    args = ap.parse_args()

    verify_demo_data()
    verify_bomminder_core()

    if args.base_url:
        base_url = args.base_url.rstrip("/")
        wait_server(base_url)
        verify_api(base_url)
        return 0

    base_url = f"http://127.0.0.1:{args.port}"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "demo_app.app:app", "--host", "127.0.0.1", "--port", str(args.port)],
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        wait_server(base_url)
        verify_api(base_url)
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
