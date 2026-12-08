"""Local web UI (production build). Standard library only; binds to 127.0.0.1.

Security model
- Reachable only on the loopback interface; operators use their SSH tunnel.
- Every state-changing request must carry the per-process token embedded in the page (X-Agent-Token).
- Identity is the OS login that started the UI; each approver runs their own UI. Same Runtime and
  policy as the CLI; the UI adds no shortcut.
- --readonly serves the page without action buttons and rejects every POST (auditors, change managers).

Behaviour
- Runs execute in a background worker; the page polls status and tails the step's log.
- Irreversible actions (run, fail, reset, policy) ask for confirmation in the page.
- Console-mode installer steps show the CLI command (a terminal is needed to answer prompts).
"""
from __future__ import annotations

import getpass
import json
import os
import secrets
import socket
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from agent.runtime import Runtime  # noqa: E402
from agent.policy import PolicyError  # noqa: E402
from agent import dispatch, executors  # noqa: E402

HTML = Path(__file__).with_name("ui.html").read_text(encoding="utf-8")


class Jobs:
    """One background job at a time per workdir."""

    def __init__(self):
        self.current: Optional[Dict[str, Any]] = None
        self.lock = threading.Lock()

    def start(self, rt: Runtime, step: str, by: str, dry_run: bool, terminal: bool = False):
        with self.lock:
            if self.current and self.current["state"] == "running":
                raise PolicyError(f"Step {self.current['step']} is still running. One step at a time.")
            self.current = {"step": step, "by": by, "dry_run": dry_run, "state": "running", "started": time.time(), "result": None, "error": None, "terminal": terminal}
            self.bridge = executors.PtyBridge() if terminal else None
        cur = self.current; bridge = self.bridge

        def work():
            try:
                r = rt.auto(by) if step == "__auto__" else rt.run(step, by, dry_run=dry_run, args={"_bridge": bridge} if bridge else None)
                cur.update(state="done", result=r)
            except Exception as e:  # noqa: BLE001
                cur.update(state="failed", error=str(e))
            finally:
                cur["ended"] = time.time()
        threading.Thread(target=work, daemon=True).start()

    def view(self) -> Optional[Dict[str, Any]]:
        return dict(self.current) if self.current else None

    bridge = None


class Handler(BaseHTTPRequestHandler):
    rt: Runtime = None
    token: str = ""
    readonly: bool = False
    jobs: Jobs = None
    lock = threading.Lock()

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj, default=str).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def _page(self):
        b = HTML.replace("__TOKEN__", self.token).replace("__READONLY__", "true" if self.readonly else "false").encode()
        self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src data:")
        self.send_header("X-Frame-Options", "DENY"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def _tail(self, step_id: str, n: int = 80):
        logs = Path(self.rt.workdir) / "logs"
        if not logs.is_dir():
            return []
        cands = sorted(logs.glob("*.log"), key=os.path.getmtime)
        try:
            op = self.rt.session.step(step_id).operation
            key = op.name.split(":")[-1] if op else step_id
        except KeyError:
            key = step_id
        match = [c for c in cands if key in c.name or step_id in c.name] or cands[-1:]
        try:
            return match[-1].read_text(errors="replace").splitlines()[-n:] if match else []
        except OSError:
            return []

    def do_GET(self):
        p = urlparse(self.path).path
        if p == "/":
            return self._page()
        try:
            with self.lock:
                rt = self.rt; s = rt.session
                if p == "/api/session":
                    st = rt.status(); prods: Dict[str, Dict[str, int]] = {}
                    for x in s.steps:
                        d = prods.setdefault(x.product, {"total": 0, "done": 0, "blocked": 0, "failed": 0})
                        d["total"] += 1; d["done"] += x.status in ("done", "skipped"); d["blocked"] += x.status == "blocked"; d["failed"] += x.status in ("failed", "interrupted")
                    rep = os.path.join(rt.workdir, "reports")
                    return self._json(200, {"session_id": s.session_id, "inventory": s.inventory, "knowledge_version": s.knowledge_version, "policy": s.policy, "counts": st["counts"],
                                            "warnings": rt.warnings, "ready": [r.id for r in s.ready()], "steps": [x.to_dict() for x in s.steps], "products": prods,
                                            "os_user": getpass.getuser(), "host": socket.gethostname(), "readonly": self.readonly, "job": self.jobs.view(),
                                            "reports": sorted(f for f in os.listdir(rep) if f.endswith(".md")) if os.path.isdir(rep) else []})
                if p.startswith("/api/step/"):
                    sid = p.split("/", 3)[3]; d = rt.show(sid)
                    d["dependants"] = [x.id for x in s.steps if sid in x.needs]
                    return self._json(200, d)
                if p.startswith("/api/term/"):
                    off = int(p.rsplit("/", 1)[1] or 0); b = self.jobs.bridge
                    if not b:
                        return self._json(200, {"text": "", "offset": 0, "done": True})
                    data, n = b.read(off)
                    return self._json(200, {"text": data.decode(errors="replace"), "offset": n, "done": b.done, "exit": b.exit_code})
                if p == "/api/job":
                    j = self.jobs.view()
                    if j:
                        j["log"] = self._tail(j["step"])
                    return self._json(200, j or {})
                if p == "/api/audit":
                    ok, msg = rt.verify_all(); return self._json(200, {"ok": ok, "message": msg})
                if p == "/api/auditlog":
                    out = []
                    for l in Path(rt.audit.path).read_text().splitlines()[-60:]:
                        r = json.loads(l); d = r["data"]
                        out.append({"ts": r["ts"], "event": r["event"], "step": d.get("step", ""), "by": d.get("by", ""), "os_user": d.get("os_user", ""),
                                    "note": (d.get("note") or d.get("choice") or d.get("reason") or d.get("error") or "")})
                    return self._json(200, {"records": out})
                if p.startswith("/api/report/"):
                    name = os.path.basename(p.split("/", 3)[3])
                    return self._json(200, {"text": Path(os.path.join(rt.workdir, "reports", name)).read_text()})
            self._json(404, {"error": "not found"})
        except (PolicyError, KeyError, FileNotFoundError) as e:
            self._json(400, {"error": str(e)})

    def do_POST(self):
        if urlparse(self.path).path != "/api/action":
            return self._json(404, {"error": "not found"})
        if self.readonly:
            return self._json(403, {"error": "This UI is read-only."})
        if self.headers.get("X-Agent-Token") != self.token:
            return self._json(403, {"error": "Missing or invalid token. Reload the page."})
        n = int(self.headers.get("Content-Length", 0)); body = json.loads(self.rfile.read(n) or b"{}")
        a, step, by, note = body.get("action"), body.get("step"), (body.get("by") or "").strip(), body.get("note") or ""
        try:
            with self.lock:
                rt = self.rt
                if a == "approve": r = rt.approve(step, by, note).to_dict()
                elif a == "run":
                    st = rt.session.step(step)
                    term = bool(st.operation and st.operation.name == "tool:unica_installer" and rt.session.inventory.get("install_mode") == "console" and not body.get("dry_run"))
                    self.jobs.start(rt, step, by, bool(body.get("dry_run")), terminal=term); r = {"started": step, "dry_run": bool(body.get("dry_run")), "terminal": term}
                elif a == "term":
                    if not self.jobs.bridge or self.jobs.bridge.done:
                        raise PolicyError("No interactive tool is running.")
                    self.jobs.bridge.write(body.get("text", "")); r = {"ok": True}
                elif a == "preapprove":
                    r = {"approved": rt.preapprove(by, body.get("product"), None, note)}
                elif a == "auto":
                    self.jobs.start(rt, "__auto__", by, False); r = {"started": "auto"}
                elif a == "done": r = rt.done(step, by, note).to_dict()
                elif a == "ack": r = rt.ack(step, by, note).to_dict()
                elif a == "skip": r = rt.skip(step, by, note).to_dict()
                elif a == "decide": r = rt.decide(step, by, note)
                elif a == "fail": r = rt.fail(step, by, note).to_dict()
                elif a == "reset": r = rt.reset(step, by, note).to_dict()
                elif a == "policy": r = rt.set_policy(body.get("key"), body.get("value"), by, note)
                else: return self._json(400, {"error": f"unknown action {a}"})
            self._json(200, r)
        except (PolicyError, KeyError, dispatch.DispatchError, ValueError) as e:
            self._json(400, {"error": str(e)})


def serve(workdir: str, port: int = 8765, open_browser: bool = False, readonly: bool = False):
    rt = Runtime(workdir)
    if not rt.session:
        raise PolicyError("No session in this workdir. Run 'new' first.")
    Handler.rt = rt; Handler.token = secrets.token_urlsafe(24); Handler.readonly = readonly; Handler.jobs = Jobs()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Unica Upgrade Agent UI: http://127.0.0.1:{port}/  (loopback only; tunnel: ssh -L {port}:127.0.0.1:{port} <host>)")
    print(f"Mode: {'READ-ONLY' if readonly else 'operator'} | actions recorded as OS user '{getpass.getuser()}' on {socket.gethostname()} | Ctrl-C to stop")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(f"http://127.0.0.1:{port}/")).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        rt.lock.release()
