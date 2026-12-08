"""Split a plan per host and merge the results.

split: each host gets the steps of its products plus every Suite, Rollback-free step. Steps on other
hosts that this host's steps need are left as needs; they are satisfied by `import-status` from the
other host's session.json (or by the merge). The session id and signing key are shared.
merge: verify each host's audit chain, write one merged audit and a merged status.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List

from agent.core import Audit
from agent.model import Session, Step
from agent.signer import KEY_FILE

GENERIC = {"Suite", "Gate", "App server", "Route", "Matrix", "JDK", "Database", "Rollback"}


def split(workdir: str, hosts: Dict[str, List[str]], out_root: str) -> Dict[str, str]:
    sess = Session.from_dict(json.loads(Path(os.path.join(workdir, "session.json")).read_text()))
    assigned = {p for ps in hosts.values() for p in ps}
    planned = {s.product for s in sess.steps if s.product not in GENERIC}
    missing = sorted(p for p in planned if p not in assigned and p in sess.inventory.get("products", []))
    if missing:
        raise ValueError("Products not assigned to any host: " + ", ".join(missing))
    out: Dict[str, str] = {}
    manifest = {"session_id": sess.session_id, "hosts": hosts, "knowledge_version": sess.knowledge_version}
    key = os.path.join(workdir, KEY_FILE)
    for host, prods in hosts.items():
        hd = os.path.join(out_root, host); os.makedirs(hd, exist_ok=True)
        steps = [Step.from_dict(s.to_dict()) for s in sess.steps if s.product in prods or s.product in GENERIC]
        for st in steps:
            st.host = host
        sub = Session(session_id=sess.session_id, created=sess.created, inventory=dict(sess.inventory, host=host, host_products=prods), routes=sess.routes,
                      steps=steps, knowledge_version=sess.knowledge_version, policy=dict(sess.policy), external_done=list(sess.external_done))
        Path(os.path.join(hd, "session.json")).write_text(json.dumps(sub.to_dict(), indent=2))
        Path(os.path.join(hd, "manifest.json")).write_text(json.dumps(manifest, indent=2))
        if os.path.exists(key):
            shutil.copy2(key, os.path.join(hd, KEY_FILE)); os.chmod(os.path.join(hd, KEY_FILE), 0o600)
        Audit(os.path.join(hd, "audit.jsonl")).write("session.split", session_id=sess.session_id, host=host, products=prods, steps=len(steps))
        if os.path.isdir(os.path.join(workdir, "reports")):
            shutil.copytree(os.path.join(workdir, "reports"), os.path.join(hd, "reports"), dirs_exist_ok=True)
        out[host] = hd
    Path(os.path.join(workdir, "manifest.json")).write_text(json.dumps(manifest, indent=2))
    return out


def merge(host_dirs: List[str], out_dir: str) -> Dict[str, Any]:
    os.makedirs(out_dir, exist_ok=True)
    summary: Dict[str, Any] = {"hosts": {}, "session_id": None, "steps": {}}
    rank = {"done": 5, "skipped": 4, "failed": 3, "interrupted": 3, "running": 3, "approved": 1, "pending": 0, "blocked": 0}
    with open(os.path.join(out_dir, "audit.merged.jsonl"), "w") as mf:
        for hd in host_dirs:
            host = os.path.basename(hd.rstrip("/\\"))
            ok, msg = Audit(os.path.join(hd, "audit.jsonl")).verify()
            sess = Session.from_dict(json.loads(Path(os.path.join(hd, "session.json")).read_text()))
            if summary["session_id"] and sess.session_id != summary["session_id"]:
                raise ValueError(f"{host}: session id differs; these are not parts of one upgrade.")
            summary["session_id"] = sess.session_id
            summary["hosts"][host] = {"audit": msg, "audit_ok": ok, "steps": len(sess.steps)}
            for line in open(os.path.join(hd, "audit.jsonl")):
                if line.strip():
                    rec = json.loads(line); rec["host_dir"] = host; mf.write(json.dumps(rec, sort_keys=True) + "\n")
            for st in sess.steps:
                cur = summary["steps"].get(st.id)
                if cur is None or rank[st.status] > rank[cur["status"]]:
                    summary["steps"][st.id] = {"product": st.product, "kind": st.kind, "status": st.status, "host": host}
    counts: Dict[str, int] = {}
    for v in summary["steps"].values():
        counts[v["status"]] = counts.get(v["status"], 0) + 1
    summary["counts"] = counts
    Path(os.path.join(out_dir, "merged_status.json")).write_text(json.dumps(summary, indent=2))
    return summary
