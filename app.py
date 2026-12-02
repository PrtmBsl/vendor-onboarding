"""
app.py - web server for the vendor onboarding review desk.
Standard library only. Run:  python3 app.py   then open http://127.0.0.1:8000

API
  GET    /                    UI
  GET    /api/samples         bundled sample submissions
  GET    /api/runs            run history (summary rows)
  GET    /api/runs/<id>       one run with stages, decision, submission
  POST   /api/runs            start a run; body = submission JSON (or {"submission": {...}})
  DELETE /api/runs            clear history
"""
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import engine

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE, "data", "runs.db")
INDEX_HTML = os.path.join(BASE, "static", "index.html")
SAMPLES_DIR = os.path.join(BASE, "samples")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
STAGE_DELAY = float(os.environ.get("STAGE_DELAY", "0.8"))  # seconds per stage so the live view is watchable; 0 = instant
LOCK = threading.Lock()


# ------------------------------------------------------------------ database
def sql(query, params=(), fetch=None):
    with LOCK, closing(sqlite3.connect(DB_PATH, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(query, params)
        conn.commit()
        if fetch == "all":
            return [dict(r) for r in cur.fetchall()]
        if fetch == "one":
            r = cur.fetchone()
            return dict(r) if r else None
        return cur.lastrowid


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    sql("""CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT, vendor TEXT, country TEXT,
            state TEXT, status TEXT, risk INTEGER, issues INTEGER, duration_ms INTEGER,
            submission TEXT, stages TEXT, decision TEXT)""")
    # runs that were in-flight when the server last stopped can never finish
    sql("UPDATE runs SET state='error' WHERE state='running'")


def create_run(sub):
    vendor = engine.g(sub, "company.legal_name") or "(unnamed vendor)"
    country = engine.g(sub, "company.country").upper() or "-"
    return sql("INSERT INTO runs (created_at, vendor, country, state, submission, stages) VALUES (?,?,?,?,?,?)",
               (datetime.now(timezone.utc).isoformat(), vendor, country, "running", json.dumps(sub), "[]"))


def worker(run_id, sub):
    t0 = time.perf_counter()
    try:
        stages, decision = engine.run_pipeline(
            sub, on_update=lambda st: sql("UPDATE runs SET stages=? WHERE id=?", (json.dumps(st), run_id)), delay=STAGE_DELAY)
        c = decision["counts"]
        sql("UPDATE runs SET state='done', status=?, risk=?, issues=?, duration_ms=?, stages=?, decision=? WHERE id=?",
            (decision["status"], decision["risk_score"], c["fix"] + c["review"] + c["block"] + c["warn"],
             int((time.perf_counter() - t0) * 1000), json.dumps(stages), json.dumps(decision), run_id))
    except Exception as e:  # pragma: no cover
        sql("UPDATE runs SET state='error', decision=? WHERE id=?", (json.dumps({"error": str(e)}), run_id))


def row_to_run(r, full=True):
    out = {k: r[k] for k in ("id", "created_at", "vendor", "country", "state", "status", "risk", "issues", "duration_ms")}
    if full:
        out["submission"] = json.loads(r["submission"] or "null")
        out["stages"] = json.loads(r["stages"] or "[]")
        out["decision"] = json.loads(r["decision"]) if r["decision"] else None
    return out


def load_samples():
    with open(os.path.join(SAMPLES_DIR, "index.json"), encoding="utf-8") as f:
        index = json.load(f)
    out = []
    for item in index:
        with open(os.path.join(SAMPLES_DIR, item["file"]), encoding="utf-8") as f:
            out.append({"id": item["file"].replace(".json", ""), "title": item["title"],
                        "expected": item["expected"], "description": item["description"],
                        "submission": json.load(f)})
    return out


# ------------------------------------------------------------------ http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        if "/api/runs/" not in (args[0] if args else ""):  # keep the console quiet during polling
            print("  " + (fmt % args))

    def _send(self, code, payload, ctype="application/json; charset=utf-8"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            with open(INDEX_HTML, "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if path == "/api/samples":
            return self._send(200, load_samples())
        if path == "/api/runs":
            rows = sql("SELECT * FROM runs ORDER BY id DESC LIMIT 500", fetch="all")
            return self._send(200, [row_to_run(r, full=False) for r in rows])
        m = re.fullmatch(r"/api/runs/(\d+)", path)
        if m:
            r = sql("SELECT * FROM runs WHERE id=?", (int(m.group(1)),), fetch="one")
            return self._send(200, row_to_run(r)) if r else self._send(404, {"error": "Run not found"})
        self._send(404, {"error": "Not found"})

    def do_POST(self):
        if self.path.split("?")[0] != "/api/runs":
            return self._send(404, {"error": "Not found"})
        try:
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"null")
        except Exception:
            return self._send(400, {"error": "Request body is not valid JSON."})
        sub = payload["submission"] if isinstance(payload, dict) and set(payload) == {"submission"} else payload
        run_id = create_run(sub)
        threading.Thread(target=worker, args=(run_id, sub), daemon=True).start()
        self._send(202, {"id": run_id})

    def do_DELETE(self):
        if self.path.split("?")[0] != "/api/runs":
            return self._send(404, {"error": "Not found"})
        sql("DELETE FROM runs")
        self._send(200, {"ok": True})


def main():
    init_db()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"\n  Vendor onboarding desk running at http://{HOST}:{PORT}  (stage delay {STAGE_DELAY}s)\n  Ctrl+C to stop.\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Stopped.")


if __name__ == "__main__":
    main()
