#!/usr/bin/env python3
"""Runnable lending service wrapper around src.penny_drop.verify_penny_drop.

Starts directly from the developer's checkout (Stage 2 branch or main) so Stage 4 QA
exercises the actual code generated in Stage 2 rather than a separate stand-in app.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys

from src.penny_drop import MAX_RETRIES, verify_penny_drop

HTML_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Airtel Money Lending — Penny-Drop Verification (Local Checkout)</title>
<style>
  body{font-family:system-ui,-apple-system,Arial,sans-serif;background:#f8f9fa;color:#202124;margin:0;padding:24px;}
  .card{max-width:460px;margin:24px auto;background:#fff;border:1px solid #dadce0;border-top:4px solid #1a73e8;border-radius:12px;padding:24px;}
  h1{font-size:20px;margin:0 0 6px;}
  .meta{font-size:13px;color:#5f6368;margin-bottom:16px;}
  label{display:block;font-size:13px;font-weight:600;margin:12px 0 6px;}
  input,select{width:100%;box-sizing:border-box;padding:10px;border:1px solid #dadce0;border-radius:6px;font-size:15px;background:#fff;}
  button{margin-top:16px;width:100%;padding:11px;background:#1a73e8;color:#fff;border:0;border-radius:6px;font-size:15px;font-weight:600;cursor:pointer;}
  .status{margin-top:14px;padding:12px;border-radius:6px;font-size:13px;white-space:pre-wrap;font-family:ui-monospace,monospace;}
  .ok{background:#e6f4ea;color:#137333;border:1px solid #ceead6;}
  .err{background:#fce8e6;color:#c5221f;border:1px solid #fad2cf;}
  .info{background:#e8f0fe;color:#1967d2;border:1px solid #d2e3fc;}
</style></head><body>
  <div class="card">
    <h1>Pre-Disbursal Penny-Drop Check</h1>
    <div class="meta">Running live from local checkout (<code>src/penny_drop.py</code> · MAX_RETRIES=3)</div>
    <label for="loanId">Loan ID</label>
    <input id="loanId" value="LN-1002" />
    <label for="timeouts">Simulated Gateway Timeouts Before Success</label>
    <select id="timeouts">
      <option value="0">0 timeouts (immediate success)</option>
      <option value="2" selected>2 timeouts then success (tests bounded retry)</option>
      <option value="4">4 timeouts (exceeds MAX_RETRIES = 3)</option>
    </select>
    <button id="submitBtn" type="button">Verify Bank Account</button>
    <div id="status" class="status info">Ready. Calls POST /api/v1/penny-drop -> src.penny_drop.verify_penny_drop()</div>
  </div>
  <script>
    const btn = document.getElementById("submitBtn");
    const box = document.getElementById("status");
    btn.addEventListener("click", async () => {
      box.className = "status info";
      box.textContent = "Calling /api/v1/penny-drop ...";
      try {
        const res = await fetch("/api/v1/penny-drop", {
          method: "POST",
          headers: {"Content-Type": "application/json"},
          body: JSON.stringify({
            loanId: document.getElementById("loanId").value.trim() || "LN-1002",
            simulateTimeouts: Number(document.getElementById("timeouts").value)
          })
        });
        const data = await res.json();
        box.className = "status " + (res.ok ? "ok" : "err");
        box.textContent = "HTTP " + res.status + "\\n" + JSON.stringify(data, null, 2);
      } catch (e) {
        box.className = "status err";
        box.textContent = "Network error: " + String(e);
      }
    });
  </script>
</body></html>"""


class SimulatedGatewayClient:
    """Fails the first `fail_count` calls with TimeoutError, then returns VERIFIED."""

    def __init__(self, fail_count: int = 0) -> None:
        self.fail_count = max(0, int(fail_count))
        self.calls = 0

    def check(self, loan_id: str, **kwargs) -> dict:
        self.calls += 1
        if self.calls <= self.fail_count:
            raise TimeoutError(f"gateway timeout on attempt {self.calls}")
        return {
            "loanId": loan_id,
            "status": "VERIFIED",
            "attempts": self.calls,
            "event": "disbursal.penny_drop.verified",
        }


def init_db(db_path: Path) -> None:
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS penny_drop_runs ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, loan_id TEXT, attempts INTEGER, status TEXT)"
        )


def make_handler(db_path: Path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def _json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                body = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/healthz":
                return self._json(200, {"status": "ok", "max_retries": MAX_RETRIES})
            if self.path == "/api/v1/runs":
                with sqlite3.connect(str(db_path)) as conn:
                    rows = conn.execute(
                        "SELECT id, loan_id, attempts, status FROM penny_drop_runs ORDER BY id DESC LIMIT 20"
                    ).fetchall()
                return self._json(
                    200,
                    {"runs": [{"id": r[0], "loanId": r[1], "attempts": r[2], "status": r[3]} for r in rows]},
                )
            return self._json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            if self.path != "/api/v1/penny-drop":
                return self._json(404, {"error": "not_found"})
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}") if length else {}
            loan_id = str(body.get("loanId", "LN-1002"))
            sim_timeouts = int(body.get("simulateTimeouts", 0))
            gw = SimulatedGatewayClient(fail_count=sim_timeouts)
            try:
                result = verify_penny_drop(loan_id, gw)
                status = str(result.get("status", "VERIFIED")) if isinstance(result, dict) else "VERIFIED"
                with sqlite3.connect(str(db_path)) as conn:
                    conn.execute(
                        "INSERT INTO penny_drop_runs (loan_id, attempts, status) VALUES (?, ?, ?)",
                        (loan_id, gw.calls, status),
                    )
                out = dict(result) if isinstance(result, dict) else {"result": result}
                out.setdefault("attempts", gw.calls)
                return self._json(200, out)
            except TimeoutError as exc:
                with sqlite3.connect(str(db_path)) as conn:
                    conn.execute(
                        "INSERT INTO penny_drop_runs (loan_id, attempts, status) VALUES (?, ?, ?)",
                        (loan_id, gw.calls, "TIMEOUT_NO_RETRY"),
                    )
                return self._json(502, {"error": "gateway_timeout", "detail": str(exc), "attempts": gw.calls})
            except Exception as exc:
                with sqlite3.connect(str(db_path)) as conn:
                    conn.execute(
                        "INSERT INTO penny_drop_runs (loan_id, attempts, status) VALUES (?, ?, ?)",
                        (loan_id, gw.calls, "RETRY_EXHAUSTED"),
                    )
                return self._json(503, {"error": "retry_exhausted", "detail": str(exc), "attempts": gw.calls})

    return Handler


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", "8088"))
    db_path = Path(os.environ.get("PENNY_DROP_DB", "/tmp/sandbox-penny-drop.db"))
    init_db(db_path)
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(db_path))
    print(f"sandbox penny-drop service listening on http://127.0.0.1:{port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
