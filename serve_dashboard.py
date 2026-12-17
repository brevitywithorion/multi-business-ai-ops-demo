#!/usr/bin/env python3
"""Serve the local automation status dashboard.

  python3 serve_dashboard.py            then open http://127.0.0.1:8765

Serves dashboard/index.html plus a small JSON API backed by output/ops_report.json and output/run_trace.json.
The "Run pipeline now" button posts to /api/run, which re-runs the demo pipeline (no keys, synthetic data).
Binds to 127.0.0.1 only and serves nothing outside dashboard/index.html and the output files listed below.
"""
from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import run_demo

ROOT = Path(__file__).resolve().parent
INDEX = ROOT / "dashboard" / "index.html"
SERVED_OUTPUTS = {"ops_report.json", "run_trace.json", "weekly_ops_brief.md", "staged_actions.json", "dashboard_data.js"}


def load_data(out_dir: Path) -> dict:
    return {"report": json.loads((out_dir / "ops_report.json").read_text()),
            "trace": json.loads((out_dir / "run_trace.json").read_text())}


class Handler(BaseHTTPRequestHandler):
    server: "DashboardServer"

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: dict) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        out = self.server.out_dir
        if path in ("/", "/index.html"):
            self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/data":
            if not (out / "run_trace.json").exists():
                self.server.run_pipeline()
            self._json(200, load_data(out))
        elif path == "/api/status":
            self._json(200, {"running": self.server.lock.locked(), "runs": self.server.run_count})
        elif path.startswith("/output/") and path.removeprefix("/output/") in SERVED_OUTPUTS and (out / path.removeprefix("/output/")).exists():
            name = path.removeprefix("/output/")
            ctype = "application/json" if name.endswith(".json") else "text/plain; charset=utf-8"
            self._send(200, (out / name).read_bytes(), ctype)
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] == "/api/run":
            self.server.run_pipeline()
            self._json(200, load_data(self.server.out_dir))
        else:
            self._json(404, {"error": "not found"})

    def log_message(self, fmt: str, *args) -> None:
        if self.server.verbose:
            super().log_message(fmt, *args)


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, port: int, out_dir: Path, verbose: bool = False):
        super().__init__(("127.0.0.1", port), Handler)
        self.out_dir, self.verbose = out_dir, verbose
        self.lock = threading.Lock()
        self.run_count = 0

    def run_pipeline(self) -> None:
        with self.lock:
            run_demo.run("demo", self.out_dir)
            self.run_count += 1


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--out", default=str(ROOT / "output"))
    p.add_argument("--open", action="store_true", help="open the dashboard in your browser")
    a = p.parse_args()
    server = DashboardServer(a.port, Path(a.out), verbose=True)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    if not (Path(a.out) / "run_trace.json").exists():
        server.run_pipeline()
    print(f"Dashboard running at {url} (Ctrl+C to stop)")
    if a.open:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
