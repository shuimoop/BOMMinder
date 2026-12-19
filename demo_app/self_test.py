#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end self-test for pure-local honest dual-mode BOMMinder Workbench."""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = ""
CHROME_PATHS = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]

# Sensitive patterns: internal LAN IPs, local private machine paths, raw un-anonymized K3 codes, API keys
_SENSITIVE_TOKENS = ["materials" + "_reallib", "dbo." + "documents", "Moba" + "SSH", "10." + "100.0.5"]
SENSITIVE_PATTERNS = [
    (r"(?<![0-9.])(10\.100\.\d+\.\d+|10\.12\.\d+\.\d+)(?![0-9.])", "internal LAN IP"),
    (r"(?<![0-9.])192\.168\.\d+\.\d+(?![0-9.])", "private 192.168 IP"),
    (r"(?<![0-9.])172\.(1[6-9]|2\d|3[01])\.\d+\.\d+(?![0-9.])", "private 172.16-31 IP"),
    (r"D:[\\/]Desktop|C:[\\/]Users[\\/]admin", "local personal path"),
    (r"(?<![A-Za-z0-9.])(01|02|05)\.\d{2,3}\.\d{2,4}", "raw un-anonymized K3 code"),
    (r"sk-[A-Za-z0-9]{16,}", "hardcoded API key"),
    (r"|".join(_SENSITIVE_TOKENS), "internal dataset or tunnel reference"),
]


def http_req(method: str, path: str, body: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(BASE_URL + path, data=body, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status, resp.read(), dict(resp.headers)


def post_json(path: str, payload: dict):
    return http_req(
        "POST",
        path,
        body=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )


def upload_multipart(path: str, filename: str, raw: bytes):
    boundary = "----BOMMinderSelfTestBoundary"
    ctype = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if filename.endswith(".xlsx")
        else "application/json"
    )
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode("utf-8") + raw + f"\r\n--{boundary}--\r\n".encode("utf-8")
    return http_req(
        "POST",
        path,
        body=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )


def wait_server(timeout: float = 15.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            code, _, _ = http_req("GET", "/api/config")
            if code == 200:
                return
        except Exception:
            threading.Event().wait(0.25)
    raise RuntimeError("BOMMinder server did not start within timeout")


def start_server(db_path: Path):
    global BASE_URL
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    BASE_URL = f"http://127.0.0.1:{port}"
    env = {k: v for k, v in os.environ.items() if not k.startswith("BOMMINDER_LLM_")}
    env["BOMMINDER_DEMO_DB"] = str(db_path)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "demo_app.app:app", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
        cwd=str(ROOT),
        # Inherit stderr for diagnostics; do not block the server on unread log pipes.
        stdout=subprocess.DEVNULL,
    )
    wait_server()
    return proc


def stop_server(proc):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()


class _MockLLMHandler(BaseHTTPRequestHandler):
    calls: list[dict] = []

    def log_message(self, format, *args):  # noqa: A002
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        _MockLLMHandler.calls.append({"path": self.path, "model": body.get("model"), "messages": body.get("messages")})
        resp = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": '{"action": "SELECT", "pick": 1, "suggest_pick": null, "reason": "mock llm select"}',
                    },
                    "logprobs": {
                        "content": [
                            {
                                "token": "SELECT",
                                "logprob": -0.05,
                                "top_logprobs": [
                                    {"token": "SELECT", "logprob": -0.05},
                                    {"token": "MISSING", "logprob": -5.0},
                                ],
                            },
                            {
                                "token": '", "pick": "',
                                "logprob": -0.01,
                                "top_logprobs": [{"token": '", "pick": "', "logprob": -0.01}],
                            },
                            {
                                "token": "1",
                                "logprob": -0.02,
                                "top_logprobs": [{"token": "1", "logprob": -0.02}],
                            },
                        ]
                    },
                }
            ]
        }
        if body.get("model") == "mock-text-only":
            resp["choices"][0].pop("logprobs")
        raw = json.dumps(resp).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def run_sensitive_sleep_scan() -> tuple[int, int]:
    app_src = (ROOT / "demo_app/app.py").read_text(encoding="utf-8")
    html_src = (ROOT / "demo_app/static/index.html").read_text(encoding="utf-8")
    test_src = (ROOT / "demo_app/self_test.py").read_text(encoding="utf-8")
    assert "sleep(" not in app_src, "Fabricated sleep() found in demo_app/app.py"
    assert "setTimeout" not in html_src, "setTimeout found in demo_app/static/index.html"
    assert "setInterval" not in html_src, "setInterval found in demo_app/static/index.html"
    assert "wait(" not in html_src, "wait() pacing helper found in demo_app/static/index.html"
    assert re.search(r"\btime\.sleep\b|\basyncio\.sleep\b", test_src) is None, "sleep() call found in self_test.py"

    # Sensitive scan across text files + sample upload workbook cell contents
    text_files = [
        ROOT / "demo_app/app.py",
        ROOT / "demo_app/config.json",
        ROOT / "demo_app/static/index.html",
        ROOT / "demo_app/data/demo_orders.json",
        ROOT / "demo_app/self_test.py",
    ]
    leaks: list[str] = []
    for fp in text_files:
        txt = fp.read_text(encoding="utf-8")
        for pat, label in SENSITIVE_PATTERNS:
            for m in re.finditer(pat, txt, flags=re.IGNORECASE):
                leaks.append(f"{fp.name}: {label} -> {m.group(0)!r}")
    # Also scan sample xlsx cell contents (excluding our own self_test patterns)
    for fname in ["sample_case1_YE4_112M_4_4.xlsx", "sample_case2_132S_4P_snapshot.xlsx"]:
        sp = ROOT / "demo_app/sample_uploads" / fname
        assert sp.is_file(), f"Missing sample upload file: {sp}"
        wb = load_workbook(sp, data_only=True)
        assert wb.sheetnames == ["Order_Specs", "Ref_BOM"], wb.sheetnames
        for ws in wb.worksheets:
            for row in ws.iter_rows(values_only=True):
                for cell in row:
                    if cell is None:
                        continue
                    s = str(cell)
                    # Allow anonymized codes beginning with ERP-; scan others for raw K3 or leaks; scan others for raw K3 or leaks
                    for pat, label in SENSITIVE_PATTERNS[:5]:
                        for m in re.finditer(pat, s, flags=re.IGNORECASE):
                            leaks.append(f"{fname}: {label} -> {m.group(0)!r}")
    assert not leaks, f"Sensitive leak scan failed: {leaks[:5]}"
    return len(leaks), 0


def main() -> int:
    parser = argparse.ArgumentParser(description="BOMMinder honest dual-mode self-test")
    parser.add_argument("--shot-dir", type=str, default="", help="Optional directory to save 2880-pixel-wide preview PNGs")
    args = parser.parse_args()

    # 1. Static honesty + sensitive scan
    n_leaks, _ = run_sensitive_sleep_scan()
    print("[PASS] Zero-sleep honesty + sensitive word/IP/raw-K3/key scan passed (0 leaks, 0 fake timers)")

    # 2. Verify zero stray Chinese in non-_zh fields and zero missing spaces in style_en
    data = json.loads((ROOT / "demo_app/data/demo_orders.json").read_text(encoding="utf-8"))
    stray, bad_sp = [], []

    def _walk(obj, p=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k.endswith("_zh"):
                    continue
                if isinstance(v, str) and re.search(r"[\u4e00-\u9fff]", v):
                    stray.append((p + "." + k, v))
                elif k == "style_en" and isinstance(v, str) and re.search(
                    r"[A-Za-z0-9](Top|Shaft|Drive-End|Non-Drive-End)|(Drive-End|Non-Drive-End)[0-9]", v
                ):
                    bad_sp.append((p + "." + k, v))
                else:
                    _walk(v, p + "." + k)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                _walk(v, f"{p}[{i}]")

    _walk(data)
    assert not stray, f"Stray Chinese in non-_zh fields: {stray[:5]}"
    assert not bad_sp, f"Missing spaces in style_en: {bad_sp[:5]}"
    print("[PASS] 0 stray Chinese in all English/neutral fields & 0 missing spaces in style_en")

    with tempfile.TemporaryDirectory(prefix="bomminder-test-") as tmp:
        return run_server_checks(args, data, Path(tmp) / "erp_commits.db")


def run_server_checks(args, data, db_path: Path) -> int:
    proc = start_server(db_path)
    try:
        # 3. Verify HTML + Config + 3 Orders + sample downloads
        c, html, _ = http_req("GET", "/")
        for marker in [
            b"1</span> Select Order",
            b"2</span> AI Review &amp; Edit",
            b"3</span> Final BOM &amp; Commit",
            b"Offline Sandbox \xc2\xb7 Recorded Predictions",
            b"Demo time: 2.31s",
            b"Live Endpoint (vLLM / OpenAI API)",
            b"Run BOMMinder Adaptation",
            b"Proceed to Final BOM",
            b"Commit to ERP Database",
            b"Apply Replacement",
            b"/api/sample_uploads/sample_case1_YE4_112M_4_4.xlsx",
        ]:
            assert c == 200 and marker in html, f"Missing marker in HTML: {marker!r}"
        c, cfg_b, _ = http_req("GET", "/api/config")
        cfg = json.loads(cfg_b)
        assert c == 200 and cfg["app_name"] == "BOMMinder"
        assert cfg["storage"]["erp_commits_db"] == "demo_app/data/erp_commits.db"
        assert abs(cfg["budget_thresholds"]["10pct"]["tau_low"] - 0.0097) < 1e-6
        assert abs(cfg["budget_thresholds"]["5pct"]["tau_low"] - 0.1645) < 1e-6
        c, ords_b, _ = http_req("GET", "/api/orders")
        ords = json.loads(ords_b)["orders"]
        assert c == 200 and len(ords) == 3

        for fname in ["sample_case1_YE4_112M_4_4.xlsx", "sample_case2_132S_4P_snapshot.xlsx"]:
            c, fbytes, _ = http_req("GET", f"/api/sample_uploads/{fname}")
            assert c == 200 and len(fbytes) > 3000, fname
        print("[PASS] 3-step Dual-Mode HTML, /api/config, 3 preset orders, and sample .xlsx downloads verified (200 OK)")

        # 4. Headless Chrome 3-page render verification
        browser = next((p for p in CHROME_PATHS if os.path.exists(p)), None)
        if browser:
            shot_dir = Path(args.shot_dir) if args.shot_dir else Path(tempfile.gettempdir()) / "bomminder_selftest"
            shot_dir.mkdir(parents=True, exist_ok=True)
            for fname, url_path in [
                ("ui_step1_select.png", "/"),
                ("ui_step2_review_case1.png", "/?step=2&order=ORD-2026-0801&line=1.4"),
                ("ui_step2_review_case2.png", "/?step=2&order=ORD-2026-0802&line=1.1"),
                ("ui_step3_final.png", "/?step=3&order=ORD-2026-0801"),
            ]:
                out_png = shot_dir / fname
                cmd = [
                    browser,
                    "--headless=new",
                    "--disable-gpu",
                    "--hide-scrollbars",
                    # Case 2 also needs room for the new-part confirmation button.
                    "--window-size=1536,1088" if fname == "ui_step2_review_case2.png" else "--window-size=1440,960",
                    "--force-device-scale-factor=1.875" if fname == "ui_step2_review_case2.png" else "--force-device-scale-factor=2",
                    "--virtual-time-budget=4000",
                    f"--screenshot={out_png}",
                    f"{BASE_URL}{url_path}",
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                assert res.returncode == 0 and out_png.exists() and out_png.stat().st_size > 20_000, (
                    f"Screenshot failed ({out_png.name}): rc={res.returncode} stderr={res.stderr[:300]}"
                )
            print(f"[PASS] Headless Chrome 3-page renders verified in {shot_dir}")
        else:
            print("[WARN] No headless Chrome/Edge binary found; skipped render check")

        # 5. Sandbox Mode: instant (<1s, zero fake sleep) + real route_row() 10% vs 5% re-routing
        t0 = time.perf_counter()
        c, r10, _ = post_json("/api/orders/ORD-2026-0801/run", {"mode": "sandbox", "audit_budget": "10pct"})
        wall_10 = time.perf_counter() - t0
        j10 = json.loads(r10)
        assert c == 200 and j10["mode"] == "sandbox" and wall_10 < 1.0, f"Sandbox took {wall_10:.2f}s"
        assert j10["route_engine"] == "bomminder.router.route_row"
        assert abs(float(j10["recorded_latency_sec"]) - 2.31) < 0.05
        assert j10["order"]["summary"]["green_total"] == 13
        assert j10["order"]["summary"]["green_keep"] == 11 and j10["order"]["summary"]["green_replace"] == 2
        assert j10["order"]["summary"]["yellow_total"] == 3
        lines = [f"1.{n}" for n in range(1, 19)]
        assert [r["line_no"] for r in j10["order"]["rows"]] == lines
        stator = j10["order"]["rows"][10]
        assert stator["part_name_en"] == "Wound Stator Core" and stator["state"] == "yellow"
        assert stator["sub_state"] == "sandbox_unscored" and stator["recommended_pick"] is None
        assert stator["p_miss"] is None and stator["p_pick"] is None
        assert j10["order"]["summary"]["red_total"] == 2

        t1 = time.perf_counter()
        c, r5, _ = post_json("/api/orders/ORD-2026-0801/run", {"mode": "sandbox", "audit_budget": "5pct"})
        wall_5 = time.perf_counter() - t1
        j5 = json.loads(r5)
        assert c == 200 and wall_5 < 1.0
        assert j5["order"]["summary"]["green_total"] == 14
        assert j5["order"]["summary"]["yellow_total"] == 2
        assert j5["order"]["rows"][10]["sub_state"] == "sandbox_unscored"
        line_112 = next(r for r in j5["order"]["rows"] if r["line_no"] == "1.12")
        assert line_112["state"] == "green"
        c, r10b, _ = post_json("/api/orders/ORD-2026-0801/run", {"mode": "sandbox", "audit_budget": "10pct"})
        assert c == 200 and json.loads(r10b)["order"]["summary"]["yellow_total"] == 3
        print(
            f"[PASS] Sandbox run instant ({wall_10*1000:.1f}ms / {wall_5*1000:.1f}ms) & real route_row() 10%->5% re-routing verified (Yellow 3->2)"
        )

        # Verification and material changes are independent.
        case1 = "/api/orders/ORD-2026-0801"
        for line, idx in [("1.4", 5), ("1.12", 1)]:
            _, rb, _ = post_json(f"{case1}/rows/{line}/override", {"action": "accept_pick", "pick_idx": idx})
            verified = json.loads(rb)
            assert verified["row"]["badge_en"] == "Verified · Keep"
        s = verified["summary"]
        assert (s["green_keep"], s["green_replace"], s["green_verified"]) == (11, 2, 2)
        assert (s["kept_unchanged"], s["ai_replaced"], s["manual_replaced"], s["red_total"]) == (13, 2, 0, 2)
        _, raw, _ = http_req("GET", f"{case1}/export")
        approved = load_workbook(io.BytesIO(raw))
        manifest = approved["Final_BOM"]
        assert "Demo time: 2.31s" in manifest["B4"].value
        assert "Kept=13 | AI Replace=2 | Manual Replace=0" in manifest["B5"].value
        assert [r[6:8] for r in manifest.values if r[0] in ("1.4", "1.12")] == [("Keep", "VERIFIED (accept_pick)")] * 2
        stator_export = next(r for r in manifest.values if r[0] == "1.11")
        assert stator_export[1] == stator["part_name_en"] and stator_export[6] == "Pending Audit"
        assert stator_export[10:12] == (None, None)
        _, chosen, _ = post_json(f"{case1}/rows/1.11/override", {"action": "override_pick", "pick_idx": 1, "source": "pool"})
        assert json.loads(chosen)["row"]["final_change"] == "keep"
        assert approved["Override_Log"].max_row == 3 and approved["New_Part_Requests"].max_row == 3
        _, rb, _ = post_json(f"{case1}/rows/1.4/override", {"action": "override_pick", "pick_idx": 5})
        assert json.loads(rb)["summary"]["manual_replaced"] == 0
        http_req("POST", f"{case1}/reset")

        _, manual, _ = post_json(f"{case1}/rows/1.4/override", {"action": "confirm_missing"})
        row = json.loads(manual)["row"]
        assert (row["sub_state"], row["human_action"], row["suggest_pick"]) == ("missing_manual", "flag_missing", 5)
        http_req("POST", f"{case1}/reset")

        # 6. Real .xlsx upload via /api/upload_order: Order_Specs + Ref_BOM parsing (Case 1 & Case 2 K=0)
        sample1 = (ROOT / "demo_app/sample_uploads/sample_case1_YE4_112M_4_4.xlsx").read_bytes()
        c, up1b, _ = upload_multipart("/api/upload_order", "sample_case1_YE4_112M_4_4.xlsx", sample1)
        up1 = json.loads(up1b)
        assert c == 200 and "YE4-112M-4-4" in up1["order"]["order_info"]["motor_model"]
        assert "3PTC-150" in up1["order"]["order_info"]["tech_en"]
        assert "RAL7030" in up1["order"]["order_info"]["highlight_keywords"]
        assert "RoHS" in up1["order"]["order_info"]["highlight_keywords"]
        assert "IE4 / IC411" in up1["order"]["order_info"]["highlight_keywords"]
        assert [r["line_no"] for r in up1["order"]["rows"]] == lines
        assert up1["order"]["rows"][10]["ref_code"] == stator["ref_code"]
        assert all(r["state"] == "yellow" and r["sub_state"] == "sandbox_unscored" for r in up1["order"]["rows"])
        assert up1["order"]["recorded_a6000_latency_sec"] is None
        assert all(r["p_miss"] is None and r["p_pick"] is None for r in up1["order"]["rows"])

        sample2 = (ROOT / "demo_app/sample_uploads/sample_case2_132S_4P_snapshot.xlsx").read_bytes()
        c, up2b, _ = upload_multipart("/api/upload_order", "sample_case2_132S_4P_snapshot.xlsx", sample2)
        up2 = json.loads(up2b)
        assert c == 200 and len(up2["order"]["rows"]) == 20
        k0_rows = [r for r in up2["order"]["rows"] if r["state"] == "red" and r["sub_state"] == "missing_k0"]
        assert len(k0_rows) == 1 and k0_rows[0]["line_no"] == "1.9", k0_rows

        # Also test .json upload via /api/upload_order
        json_order = json.loads(json.dumps(data["orders"][0]))
        json_order["order_id"] = "ORD-JSON-UPL-TEST"
        json_order["rows"][0].update(candidates=[], p_pick=None, p_miss=None)
        json_order["rows"][1].update(p_pick=None, p_miss=None)
        c, upjb, _ = upload_multipart("/api/upload_order", "sample_order.json", json.dumps(json_order).encode("utf-8"))
        upj = json.loads(upjb)
        assert c == 200 and upj["order_id"] == "ORD-JSON-UPL-TEST" and len(upj["order"]["rows"]) == 18
        k0, unscored, recorded = upj["order"]["rows"][:3]
        assert k0["sub_state"] == "missing_k0" and k0["pool_size"] == 0
        assert unscored["sub_state"] == "sandbox_unscored" and not recorded["is_uploaded_row"]
        print("[PASS] Real /api/upload_order verified: Order_Specs + Ref_BOM parsed (18 rows), Stage 1 K=0 (Line 1.9), JSON upload (200 OK)")

        # 7. Test Page 2 ERP master database search + three-tier manual replacement + undo
        for kw in ["RAL7030", "Endshield", "Fan Cover", "Rotor", "ERP-"]:
            c, sb, _ = http_req("GET", f"/api/erp/search?q={urllib.parse.quote(kw)}")
            sj = json.loads(sb)
            assert c == 200 and sj["total"] >= 1 and len(sj["items"]) >= 1

        c, rb, _ = post_json(
            "/api/orders/ORD-2026-0801/rows/1.4/override",
            {"action": "override_pick", "pick_idx": 2, "source": "pool", "reason": "Selected Rev-B RAL7030 fan cover"},
        )
        rj = json.loads(rb)
        assert c == 200 and rj["row"]["state"] == "green" and rj["row"]["badge_en"] == "Verified · Manual Replace"

        c, rb2, _ = post_json(
            "/api/orders/ORD-2026-0801/rows/1.9/override",
            {
                "action": "replace_erp",
                "source": "erp_search",
                "part_code": "ERP-112-MF-06",
                "reason": "Cross-pool RAL7030 frame from ERP master database",
            },
        )
        rj2 = json.loads(rb2)
        assert c == 200 and rj2["row"]["recommended_code"] == "ERP-112-MF-06"

        c, rbf, _ = post_json(
            "/api/orders/ORD-2026-0801/rows/1.3/override",
            {"action": "flag_missing", "reason": "Requires VFD-compatible fan"},
        )
        rjf = json.loads(rbf)
        assert c == 200 and rjf["row"]["state"] == "red" and rjf["row"]["badge_en"] == "Red · Missing (Manual)"

        c, rbc, _ = post_json("/api/orders/ORD-2026-0801/rows/1.16/override", {"action": "confirm_missing"})
        assert c == 200 and json.loads(rbc)["row"]["human_action"] == "confirm_missing"
        print("[PASS] ERP search & three-tier manual replacement (pool / ERP search / flag missing) verified (200 OK)")

        # 8. Test Commit to ERP -> real SQLite persistence (demo_app/data/erp_commits.db) + 3-sheet Excel export
        c, cmb, _ = post_json("/api/commit", {"order_id": "ORD-2026-0801", "operator": "Lead Engineer"})
        cm = json.loads(cmb)
        assert c == 200 and cm["receipt_id"].startswith("ERP-COMMIT-")
        assert cm.get("persisted_db") == "demo_app/data/erp_commits.db"
        assert db_path.is_file() and db_path.stat().st_size > 0, f"SQLite DB missing: {db_path}"
        with closing(sqlite3.connect(str(db_path))) as conn:
            row = conn.execute(
                "SELECT receipt_id, order_id, overrides_count, new_parts_count FROM commits WHERE receipt_id = ?",
                (cm["receipt_id"],),
            ).fetchone()
        assert row and row[0] == cm["receipt_id"] and row[1] == "ORD-2026-0801", row
        assert row[2] == 3 and row[3] == 2, row

        c, hist_b, _ = http_req("GET", "/api/commits")
        hist = json.loads(hist_b)
        assert c == 200 and hist["commits"][0]["receipt_id"] == cm["receipt_id"]
        assert hist["db_path"] == "demo_app/data/erp_commits.db"

        c, xlsx_bytes, _ = http_req("GET", "/api/orders/ORD-2026-0801/export")
        assert c == 200 and len(xlsx_bytes) > 5000
        wb = load_workbook(io.BytesIO(xlsx_bytes))
        assert wb.sheetnames == ["Final_BOM", "Override_Log", "New_Part_Requests"], wb.sheetnames
        assert [r[0] for r in list(wb["Final_BOM"].values)[9:]] == lines
        assert wb["Override_Log"].max_row == 4
        hdr_final = {c.value for c in wb["Final_BOM"][9]}
        hdr_override = {c.value for c in wb["Override_Log"][1]}
        hdr_newpart = {c.value for c in wb["New_Part_Requests"][1]}
        required_headers = {"ERP Code", "Description", "Decision", "p_miss", "p_pick", "Model Reason"}
        assert required_headers <= hdr_final, hdr_final
        assert required_headers | {"Engineer Reason"} <= hdr_override, hdr_override
        log = list(wb["Override_Log"].values)
        flagged = next(dict(zip(log[0], row)) for row in log[1:] if row[1] == "1.3")
        assert flagged["Engineer Reason"] == "Requires VFD-compatible fan"
        assert flagged["Model Reason"] == rjf["row"]["model_reason_en"]
        assert required_headers <= hdr_newpart, hdr_newpart
        log_sources = {wb["Override_Log"].cell(row=r, column=8).value for r in range(2, 5)}
        assert {"pool", "erp_search", "flag_missing"} == log_sources, log_sources
        assert wb["New_Part_Requests"].max_row == 3
        print(f"[PASS] Commit to ERP ({cm['receipt_id']}) persisted to SQLite ({db_path.stat().st_size} bytes) & 3-sheet Excel export verified")

        _, reset, _ = http_req("POST", f"{case1}/reset")
        assert not json.loads(reset)["order"].get("commit_receipt")
        _, reset_export, _ = http_req("GET", f"{case1}/export")
        assert "Not Yet Committed" in load_workbook(io.BytesIO(reset_export))["Final_BOM"]["B6"].value
        # 9. History survives restart, but a fresh order must not inherit the receipt.
        stop_server(proc)
        proc = start_server(db_path)
        c, hist_b2, _ = http_req("GET", "/api/commits")
        hist2 = json.loads(hist_b2)
        assert c == 200 and any(h["receipt_id"] == cm["receipt_id"] for h in hist2["commits"])
        c, ord_after, _ = http_req("GET", "/api/orders/ORD-2026-0801")
        assert c == 200 and not json.loads(ord_after).get("commit_receipt")
        print("[PASS] SQLite commit receipt & history survived server restart (persistent across refresh, 200 OK)")

        # 10. Test Row Undo Override & full reset
        c, rbu, _ = post_json("/api/orders/ORD-2026-0801/rows/1.3/override", {"action": "reset"})
        assert c == 200 and json.loads(rbu)["row"]["state"] == "green"
        c, rsb, _ = http_req("POST", "/api/orders/ORD-2026-0801/reset")
        assert c == 200 and json.loads(rsb)["order"]["summary"]["yellow_total"] == 3
        print("[PASS] Row Undo Override and Order Reset verified (200 OK)")

        # 11. Live Mode endpoint validation (missing/invalid URL or model -> HTTP 400)
        for bad_payload in [
            {"mode": "live", "audit_budget": "10pct", "llm_base_url": "", "llm_model": "mock"},
            {"mode": "live", "audit_budget": "10pct", "llm_base_url": "ftp://127.0.0.1/v1", "llm_model": "mock"},
            {"mode": "live", "audit_budget": "10pct", "llm_base_url": "http://127.0.0.1:8001/v1", "llm_model": ""},
        ]:
            try:
                post_json("/api/orders/ORD-2026-0801/run", bad_payload)
                raise AssertionError(f"Expected HTTP 400 for invalid live payload {bad_payload}")
            except urllib.error.HTTPError as herr:
                assert herr.code == 400, herr.code
        print("[PASS] Live Mode endpoint parameter validation verified (HTTP 400 on missing/invalid URL or model)")

        # 12. Live Mode end-to-end against local mock OpenAI-compatible /v1/chat/completions
        mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockLLMHandler)
        mock_port = mock_srv.server_address[1]
        t_mock = threading.Thread(target=mock_srv.serve_forever, daemon=True)
        t_mock.start()
        try:
            try:
                post_json(f"{case1}/run", {"mode": "live", "llm_base_url": f"http://127.0.0.1:{mock_port}/v1", "llm_model": "mock-text-only"})
                raise AssertionError("Expected HTTP 502 for missing logprobs")
            except urllib.error.HTTPError as err:
                assert err.code == 502 and b"logprobs" in err.read()
            _MockLLMHandler.calls.clear()
            c, rlive, _ = post_json(
                "/api/orders/ORD-2026-0801/run",
                {
                    "mode": "live",
                    "audit_budget": "10pct",
                    "llm_base_url": f"http://127.0.0.1:{mock_port}/v1",
                    "llm_model": "mock-qwen-3.5-9b",
                },
            )
            jlive = json.loads(rlive)
            assert c == 200 and jlive["mode"] == "live", jlive
            assert jlive["rows_llm_called"] == 18, jlive["rows_llm_called"]
            assert jlive["rows_k0"] == 0
            assert jlive["elapsed_sec"] > 0
            assert len(_MockLLMHandler.calls) == 18
            assert _MockLLMHandler.calls[0]["path"].endswith("/chat/completions")
            assert _MockLLMHandler.calls[0]["model"] == "mock-qwen-3.5-9b"
            assert jlive["order"]["run_mode"] == "live"
            assert jlive["order"]["recorded_a6000_latency_sec"] is None
            assert jlive["order"]["live_model"] == "mock-qwen-3.5-9b"
            assert jlive["order"]["summary"]["total_rows"] == 18
            assert all(r["p_pick"] == 0.9802 for r in jlive["order"]["rows"])
            _, replay, _ = post_json(f"{case1}/run", {"mode": "sandbox", "audit_budget": "10pct"})
            restored = json.loads(replay)["order"]
            assert restored["recorded_a6000_latency_sec"] == 2.31
            assert restored["summary"] == j10["order"]["summary"]
            assert [r["p_pick"] for r in restored["rows"]] == [r["p_pick"] for r in j10["order"]["rows"]]
            print(
                f"[PASS] Live Mode real LLM pipeline verified against local mock endpoint: "
                f"18/18 rows called, measured elapsed={jlive['elapsed_sec']:.3f}s (200 OK)"
            )
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()

        return 0
    finally:
        stop_server(proc)


if __name__ == "__main__":
    raise SystemExit(main())
