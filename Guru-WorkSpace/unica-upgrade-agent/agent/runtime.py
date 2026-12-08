"""Runtime: orchestrates a session. Thin by design.

  new      plan from inventory; write assessment and runbook
  approve  signed approval by a named person (needs class approvals; two OS logins for install/schema)
  run      policy.check_run -> dispatch.run -> record; failure may insert the rollback plan
  decide   record a route choice; skip the other branch (gates never skipped)
  done/ack/skip/fail/reset   human records
  resume   mark steps left running by a dead process
  export   plan as markdown
"""
from __future__ import annotations

import getpass
import json
import os
import socket
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from agent.core import scrub  # noqa: E402
from agent.model import Session, Step, now, DEFAULT_POLICY  # noqa: E402
from agent.store import Store, Lock, StoreError  # noqa: E402
from agent import planner, policy as policy_mod, dispatch, signer as signer_mod, ops, inventory as inventory_mod  # noqa: E402
from agent.policy import PolicyError  # noqa: E402
from engine import uua  # noqa: E402


class Runtime:
    def __init__(self, workdir: str):
        self.workdir = workdir
        try:
            self.lock = Lock(workdir)
        except StoreError as e:
            raise PolicyError(str(e))
        self.store = Store(workdir)
        self.audit = self.store.audit
        self.session: Optional[Session] = self.store.load()
        self.creds = ops.Credentials(interactive=sys.stdin.isatty())
        self.warnings: List[str] = []
        self.signer = signer_mod.load(workdir, self.session.policy if self.session else DEFAULT_POLICY)
        if self.session:
            kv = planner.knowledge_version()
            if kv != self.session.knowledge_version:
                self.warnings.append(f"Knowledge files changed since this plan was built ({self.session.knowledge_version} -> {kv}). Review the plan or start a new session.")
            interrupted = self.store.resume(self.session)
            if interrupted:
                self.warnings.append("Steps interrupted by a previous agent process: " + ", ".join(interrupted) + ". Decide with done/fail/reset before continuing.")

    # ------------------------------------------------------------------ helpers
    def _s(self) -> Session:
        if not self.session:
            raise PolicyError("No session in this workdir. Run 'new' first.")
        return self.session

    def _who(self, by: str, step: str, action: str) -> Dict[str, Any]:
        policy_mod.check_approver_name(by)
        rec = {"by": by, "os_user": getpass.getuser(), "host": socket.gethostname(), "at": now()}
        rec["sig"] = self.signer.sign({"session": self._s().session_id, "step": step, "action": action, **rec})
        return rec

    def _record(self, event: str, step: str, by: str, action: str, **data):
        who = self._who(by, step, action)
        self.audit.write(event, step=step, **data, **who)
        return who

    def _ctx(self) -> dispatch.Ctx:
        s = self._s()
        return dispatch.Ctx(self.workdir, s.inventory, s.policy, self.creds)

    # ------------------------------------------------------------------ lifecycle
    def new(self, inventory: Dict[str, Any]) -> Session:
        if self.session:
            raise PolicyError("Session already exists in this workdir. Use a new workdir.")
        inventory = inventory_mod.normalize(scrub(inventory))
        routes, steps = planner.build_plan(inventory)
        s = Session(session_id=str(uuid.uuid4())[:8], created=now(), inventory=inventory, routes=routes, steps=steps, knowledge_version=planner.knowledge_version())
        problems = s.validate_graph()
        if problems:
            raise PolicyError("Plan graph is invalid: " + "; ".join(problems))
        self.session = s; self.store.save(s)
        self.signer = signer_mod.load(self.workdir, s.policy)
        self.audit.write("session.new", session_id=s.session_id, knowledge_version=s.knowledge_version, source=inventory.get("source_version"),
                         target=inventory.get("target_version"), products=inventory.get("products"), automation=inventory.get("automation"), signer=self.signer.describe())
        for prod, r in routes.items():
            if r.get("decided"):
                self.audit.write("route.decided_from_inventory", product=prod, method=r["decided"], customer_ref=inventory.get("customer_ref"))
        os.makedirs(os.path.join(self.workdir, "reports"), exist_ok=True)
        findings = uua.assess(inventory)
        Path(os.path.join(self.workdir, "reports", "assessment.md")).write_text(uua.render_assess(inventory, findings))
        Path(os.path.join(self.workdir, "reports", "runbook.md")).write_text(uua.plan(inventory, findings))
        return s

    def replan(self, by: str, note: str = "") -> Dict[str, Any]:
        """Rebuild the plan with the current knowledge and planner, carrying over status, approvals and
        notes for steps whose id still exists. New steps start pending; steps that no longer exist are
        listed in the result and in the audit. Refused while a step is running."""
        s = self._s()
        if any(e.status == "running" for e in s.steps):
            raise PolicyError("A step is running; replan after it finishes.")
        old = {e.id: e for e in s.steps}
        routes, steps = planner.build_plan(s.inventory)
        carried, added = [], []
        for st in steps:
            o = old.get(st.id)
            if o:
                st.status, st.approvals, st.notes, st.heartbeat = o.status, o.approvals, o.notes, o.heartbeat
                if o.text != st.text:
                    st.notes.append("text updated by replan; status carried over")
                carried.append(st.id)
            else:
                added.append(st.id)
        removed = [i for i in old if i not in {x.id for x in steps}]
        rb = [old[i] for i in old if old[i].product == "Rollback"]
        if rb:
            fail_idx = next((k for k, x in enumerate(steps) if x.status == "failed"), len(steps) - 1)
            for i, r in enumerate(rb):
                steps.insert(fail_idx + 1 + i, r)
        s.steps = steps; s.routes = routes; s.knowledge_version = planner.knowledge_version()
        problems = s.validate_graph()
        if problems:
            raise PolicyError("Replanned graph is invalid: " + "; ".join(problems))
        self.store.save(s); self.warnings = [w for w in self.warnings if "Knowledge files changed" not in w]
        self._record("session.replan", "session", by, "replan", note=note, added=added, removed=removed, carried=len(carried), knowledge_version=s.knowledge_version)
        return {"added": added, "removed": removed, "carried": len(carried), "knowledge_version": s.knowledge_version}

    def preapprove(self, by: str, product: Optional[str] = None, steps: Optional[List[str]] = None, note: str = "") -> List[str]:
        """Approve, in one signed action, every executable step of a product (or the listed steps) that is not
        yet done. Policy allow_preapproval must be on (needs a note naming who allowed it). The two-login rule
        still applies at run time, so a second person pre-approves from their own login."""
        s = self._s()
        if not s.policy.get("allow_preapproval", False):
            raise PolicyError("Pre-approval is disabled in this session's policy (allow_preapproval=false).")
        if len((note or "").strip()) < 10:
            raise PolicyError("pre-approval needs a note: what change record or meeting authorised it.")
        targets = [st for st in s.steps if st.operation is not None and st.status in ("pending", "approved") and st.kind != "destructive"
                   and ((steps and st.id in steps) or (product and st.product == product and not steps))]
        if not targets:
            raise PolicyError("No approvable steps matched.")
        done = []
        for st in targets:
            if any(a.get("by") == by for a in st.approvals):
                continue
            st.approvals.append({"note": f"pre-approved: {note}", **self._who(by, st.id, "approve")}); done.append(st.id)
            if st.status == "pending":
                st.status = "approved"
        self.store.save(s)
        self._record("session.preapprove", "preapprove", by, "preapprove", product=product, steps=done, note=note)
        return done

    def auto(self, by: str, max_steps: int = 50) -> Dict[str, Any]:
        """Walk the plan: run every ready step that needs no approval, run steps that already have their
        approvals, and stop at the first step that needs a person. Returns what ran and what is waiting."""
        s = self._s(); ran: List[str] = []; waiting: List[Dict[str, str]] = []
        for _ in range(max_steps):
            progressed = False
            for st in s.ready():
                if st.status in ("done", "skipped"):
                    continue
                if st.operation is None or st.kind in ("decision", "conflict", "gate", "manual"):
                    continue   # human
                if st.operation.name == "tool:unica_installer" and s.inventory.get("install_mode") == "console":
                    continue   # needs a terminal
                need = st.approvals_needed()
                if need and len({a["by"] for a in st.approvals}) < need:
                    continue
                try:
                    self.run(st.id, by); ran.append(st.id); progressed = True; break
                except PolicyError as e:
                    waiting.append({"step": st.id, "why": str(e)[:200]}); progressed = False
                    return {"ran": ran, "waiting": waiting, "stopped_at": st.id}
            if not progressed:
                break
        for st in s.ready():
            if st.status in ("done", "skipped"):
                continue
            if st.operation is None or st.kind in ("decision", "conflict", "gate", "manual"):
                waiting.append({"step": st.id, "why": {"gate": "record with done", "manual": "do it, then done", "decision": "decide", "conflict": "ack with the answer"}.get(st.kind, "record")})
            elif st.operation.name == "tool:unica_installer" and s.inventory.get("install_mode") == "console":
                waiting.append({"step": st.id, "why": "console-mode installer: run from the terminal"})
            else:
                need = st.approvals_needed(); have = len({a["by"] for a in st.approvals})
                if need > have:
                    waiting.append({"step": st.id, "why": f"needs {need - have} more approval(s)"})
        self.audit.write("session.auto", by=by, ran=ran, waiting=[w["step"] for w in waiting])
        return {"ran": ran, "waiting": waiting}

    # ------------------------------------------------------------------ queries
    def status(self) -> Dict[str, Any]:
        s = self._s(); counts: Dict[str, int] = {}
        for st in s.steps:
            counts[st.status] = counts.get(st.status, 0) + 1
        ready = s.ready()
        return {"session": s.session_id, "automation": s.inventory.get("automation"), "knowledge_version": s.knowledge_version, "counts": counts,
                "ready": [{"id": r.id, "kind": r.kind, "product": r.product, "mode": r.mode, "text": r.text[:160]} for r in ready[:8]],
                "blocked": [{"id": b.id, "text": b.text[:160]} for b in s.steps if b.status == "blocked"][:8], "warnings": self.warnings}

    def show(self, step_id: str) -> Dict[str, Any]:
        s = self._s(); st = s.step(step_id); d = st.to_dict()
        d["unmet_needs"] = s.unmet(st); d["approvals_needed"] = st.approvals_needed()
        if st.operation:
            try:
                d["dry_run"] = dispatch.run(self._ctx(), st.operation.name, st.operation.cls, dict(st.operation.args), st.product, True)
            except Exception as e:  # noqa: BLE001
                d["dry_run"] = {"error": str(e)}
        return d

    # ------------------------------------------------------------------ actions
    def approve(self, step_id: str, by: str, note: str = "") -> Step:
        s = self._s(); st = s.step(step_id)
        if st.kind == "destructive" and not (st.operation and st.operation.cls == "schema"):
            raise PolicyError("DESTRUCTIVE steps cannot be approved for execution. Perform them manually and record with 'done'.")
        if st.operation is None:
            raise PolicyError(f"Step {step_id} has nothing to execute; record it with 'done'.")
        who = self._who(by, step_id, "approve")
        st.approvals.append({"note": note, **who})
        if st.status in ("pending", "blocked"):
            st.status = "approved"
        self.store.save(s); self.audit.write("step.approve", step=step_id, note=note, **who)
        return st

    def run(self, step_id: str, by: str, dry_run: bool = False, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        s = self._s(); st = s.step(step_id)
        if self.store.stopped():
            raise PolicyError("STOP file present in the workdir. Remove it to continue.")
        policy_mod.check_run(s, st, self.signer, dry_run)
        if st.operation is None:
            raise PolicyError(f"Step {step_id} is {st.kind} with no operation; record it with 'done'.")
        a = dict(st.operation.args); a.update(args or {})
        self.audit.write("step.run.start", step=step_id, by=by, dry_run=dry_run, op=st.operation.name, cls=st.operation.cls, terminal=bool(a.get("_bridge")))
        if not dry_run:
            st.status = "running"; self.store.heartbeat(s, step_id)
        try:
            result = dispatch.run(self._ctx(), st.operation.name, st.operation.cls, a, st.product, dry_run)
        except dispatch.PreflightError as e:
            if not dry_run:
                st.status = "approved" if st.approvals else "pending"; st.heartbeat = {}
                st.notes.append(f"pre-check refused (nothing ran): {str(e)[:300]}")
                self.store.save(s)
            self.audit.write("step.run.refused", step=step_id, reason=str(e)[:500])
            raise PolicyError(f"Step {step_id} not started: {e}") from e
        except Exception as e:  # noqa: BLE001
            if not dry_run:
                st.status = "failed"; st.heartbeat = {}; st.notes.append(f"failed: {str(e)[:300]}")
                self.audit.write("step.run.failed", step=step_id, error=str(e)[:500])
                if s.policy.get("auto_rollback_on_failure", True) and self._needs_rollback(st):
                    self._insert_rollback(st)
                self.store.save(s)
            raise PolicyError(f"Step {step_id} failed: {e}") from e
        if not dry_run:
            st.status = "done"; st.heartbeat = {}; st.notes.append(f"done by agent at {now()} for {by}")
            self.store.save(s)
        self.audit.write("step.run.end", step=step_id, dry_run=dry_run, **scrub({"result": json.loads(json.dumps(result, default=str))}))
        return result

    def _needs_rollback(self, failed: Step) -> bool:
        """A failure needs a rollback if the failed step changes state, or if any install/schema step of
        the same product has already run (the system is no longer at the pre-upgrade state)."""
        s = self._s()
        if failed.product in ("Rollback", "Suite"):
            return False
        if failed.operation and failed.operation.cls in ("install", "schema"):
            return True
        return any(e.product == failed.product and e.operation and e.operation.cls in ("install", "schema") and e.status == "done" for e in s.steps)

    def _insert_rollback(self, failed: Step):
        s = self._s()
        if any(e.product == "Rollback" for e in s.steps):
            return
        rb = planner.rollback_steps(s.steps, failed, planner.load("automation.json"))
        idx = s.steps.index(failed)
        for i, st in enumerate(rb):
            s.steps.insert(idx + 1 + i, st)
        self.audit.write("rollback.proposed", failed=failed.id, steps=[r.id for r in rb])

    def decide(self, step_id: str, by: str, choice: str) -> Dict[str, Any]:
        s = self._s(); st = s.step(step_id)
        if st.kind != "decision":
            raise PolicyError("decide is only for DECISION steps.")
        if not choice.strip():
            raise PolicyError("A choice is required.")
        st.status = "done"; st.notes.append(f"decided: {choice}")
        pruned: List[str] = []
        if step_id.endswith("-route"):
            first_fast = "fast upgrade" in choice.lower().split("->")[0]
            drop = "in_place" if first_fast else "fast_upgrade"
            for e in s.steps:
                if e.product == st.product and e.hop == drop and e.kind != "gate" and e.status in ("pending", "approved"):
                    e.status = "skipped"; e.notes.append(f"skipped: route decision '{choice}'"); pruned.append(e.id)
            if not first_fast and not any(e.hop == "fast_upgrade" and e.product != "Suite" and e.status in ("pending", "approved") for e in s.steps):
                for e in s.steps:
                    if e.product == "Suite" and e.hop == "fast_upgrade" and e.status == "pending":
                        e.status = "skipped"; e.notes.append("skipped: no product uses Fast Upgrade"); pruned.append(e.id)
        self.store.save(s)
        self._record("step.decide", step_id, by, "decide", choice=choice, pruned=pruned)
        return {"step": step_id, "choice": choice, "pruned": pruned}

    def done(self, step_id: str, by: str, note: str = "") -> Step:
        s = self._s(); st = s.step(step_id)
        if st.operation and st.status not in ("done",) and len(note.strip()) < 10:
            raise PolicyError("Recording an executable step as done outside the agent needs a note (what was run, by whom, result).")
        if st.kind == "conflict":
            raise PolicyError("Conflicts are closed with 'ack'.")
        st.status = "done"; st.heartbeat = {}; st.notes.append(f"done by {by}: {note}")
        self.store.save(s); self._record("step.done", step_id, by, "done", note=note)
        return st

    def ack(self, step_id: str, by: str, note: str) -> Step:
        s = self._s(); st = s.step(step_id)
        if st.kind not in ("conflict", "info"):
            raise PolicyError("ack is only for conflict and info steps.")
        if len((note or "").strip()) < 10:
            raise PolicyError("ack needs a note: who in product or support gave the answer and what it was.")
        st.status = "done"; st.notes.append(f"ack by {by}: {note}")
        self.store.save(s); self._record("step.ack", step_id, by, "ack", note=note)
        return st

    def skip(self, step_id: str, by: str, reason: str) -> Step:
        s = self._s(); st = s.step(step_id)
        if st.kind in ("gate", "conflict"):
            raise PolicyError("Gates and conflicts cannot be skipped; record them with 'done' or 'ack' with a reason.")
        if not reason:
            raise PolicyError("skip needs a reason.")
        st.status = "skipped"; st.notes.append(f"skipped by {by}: {reason}")
        self.store.save(s); self._record("step.skip", step_id, by, "skip", reason=reason)
        return st

    def fail(self, step_id: str, by: str, note: str) -> Step:
        """Human declares an interrupted or externally executed step failed; triggers the rollback proposal."""
        s = self._s(); st = s.step(step_id)
        if len((note or "").strip()) < 10:
            raise PolicyError("fail needs a note describing what was observed.")
        st.status = "failed"; st.heartbeat = {}; st.notes.append(f"failed by {by}: {note}")
        if s.policy.get("auto_rollback_on_failure", True) and self._needs_rollback(st):
            self._insert_rollback(st)
        self.store.save(s); self._record("step.fail", step_id, by, "fail", note=note)
        return st

    def reset(self, step_id: str, by: str, note: str) -> Step:
        """Return an interrupted or failed step to pending so it can be rerun (operator has verified it is safe)."""
        s = self._s(); st = s.step(step_id)
        if st.status not in ("interrupted", "failed"):
            raise PolicyError("reset is only for interrupted or failed steps.")
        if len((note or "").strip()) < 10:
            raise PolicyError("reset needs a note saying why a rerun is safe.")
        st.status = "pending"; st.approvals = []; st.heartbeat = {}; st.notes.append(f"reset by {by}: {note}; approvals cleared")
        self.store.save(s); self._record("step.reset", step_id, by, "reset", note=note)
        return st

    def set_policy(self, key: str, value: Any, by: str, note: str) -> Dict[str, Any]:
        s = self._s()
        if key not in s.policy:
            raise PolicyError(f"Unknown policy key {key}.")
        policy_mod.check_policy_change(key, note)
        old = s.policy[key]
        if isinstance(old, bool):
            v = value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes")
        elif isinstance(old, (list, dict)):
            v = value if isinstance(value, (list, dict)) else json.loads(value)
        elif isinstance(old, int):
            v = int(value)
        else:
            v = value
        s.policy[key] = v; self.store.save(s)
        self._record("policy.set", "policy", by, "set", key=key, old=old, new=v, note=note)
        if key == "signer":
            self.signer = signer_mod.load(self.workdir, s.policy)
        return {"key": key, "old": old, "new": v}

    def import_status(self, other_session_path: str) -> List[str]:
        """Import completed step ids from another host's session so cross-host needs are satisfied."""
        s = self._s(); d = json.loads(Path(other_session_path).read_text())
        if d.get("session_id") != s.session_id:
            raise PolicyError("That session belongs to a different upgrade.")
        done = [st["id"] for st in d["steps"] if st["status"] in ("done", "skipped")]
        new = [i for i in done if i not in s.external_done and i not in {x.id for x in s.steps}]
        s.external_done += new; self.store.save(s)
        self.audit.write("session.import", from_host=d.get("inventory", {}).get("host"), imported=len(new))
        return new

    def logscan(self, files: List[str]) -> str:
        self.audit.write("logscan", files=files)
        return uua.logscan(files)

    def verify_all(self):
        ok, msg = self.audit.verify()
        if not ok or not self.session:
            return ok, msg
        bad = total = 0
        for line in open(self.audit.path):
            if not line.strip():
                continue
            rec = json.loads(line); d = rec["data"]
            if "sig" in d:
                total += 1
                fields = {"session": self.session.session_id, "step": d.get("step"), "action": rec["event"].split(".")[-1], "by": d.get("by"), "os_user": d.get("os_user"), "host": d.get("host"), "at": d.get("at")}
                if not self.signer.verify(d["sig"], fields):
                    bad += 1
        return bad == 0, f"{msg}; {total} signed records, {bad} bad signature(s); signer: {self.signer.describe()}"

    def export(self) -> str:
        s = self._s(); inv = s.inventory
        L = [f"# Upgrade plan {s.session_id}", "", f"Source {inv.get('source_version')} -> {inv.get('target_version')} | products: {', '.join(inv.get('products', []))} | mode: {inv.get('automation')} | knowledge {s.knowledge_version} | created {s.created}", "",
             "| # | ID | Product | Kind | Mode | Status | Needs | Step | Source |", "|---|---|---|---|---|---|---|---|---|"]
        for i, st in enumerate(s.steps, 1):
            L.append(f"| {i} | {st.id} | {st.product} | {st.kind.upper()} | {st.mode if st.operation else ''} | {st.status} | {', '.join(st.needs)} | {st.text} | {st.source} |")
        return "\n".join(L) + "\n"
