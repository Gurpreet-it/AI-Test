"""Data model.

A Step is one unit of the upgrade. It has:
  kind       what it is for a human: gate, decision, manual, execute, destructive, verify, conflict, info
  operation  what the agent can do about it (None for human-only steps): name, args and a risk class
  mode       guided (human does it, records it) or auto (agent does it after approval)
  needs      ids of steps that must be done or skipped before this one may run
  status     pending, approved, running, done, skipped, failed, blocked, interrupted

The plan is a directed acyclic graph of steps. Readiness is computed from `needs`, not from
position, so hosts, Fast Upgrade branches and rollbacks compose without special cases.
"""
from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional

KINDS = ("gate", "decision", "manual", "execute", "destructive", "verify", "conflict", "info")
STATUSES = ("pending", "approved", "running", "done", "skipped", "failed", "blocked", "interrupted")
CLASSES = ("check", "backup", "control", "install", "schema")
CLASS_APPROVALS = {"check": 0, "backup": 1, "control": 1, "install": 2, "schema": 2}
TERMINAL_OK = ("done", "skipped")


def now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Operation:
    name: str                       # key in dispatch.OPERATIONS
    cls: str                        # risk class, see CLASSES
    args: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Step:
    id: str
    product: str
    kind: str
    text: str
    source: str = ""
    mode: str = "guided"            # guided | auto
    operation: Optional[Operation] = None
    needs: List[str] = field(default_factory=list)
    status: str = "pending"
    approvals: List[Dict[str, Any]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    hop: str = ""                   # in_place | fast_upgrade | "" (both)
    host: str = ""                  # assigned host in a split plan
    heartbeat: Dict[str, Any] = field(default_factory=dict)

    @property
    def runnable(self) -> bool:
        return self.operation is not None and self.mode == "auto" or (self.kind == "execute" and self.operation is not None)

    def approvals_needed(self) -> int:
        if self.operation is None:
            return 0
        return CLASS_APPROVALS[self.operation.cls]

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        return d

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "Step":
        d = dict(d)
        op = d.pop("operation", None)
        st = Step(**d)
        st.operation = Operation(**op) if op else None
        return st


DEFAULT_POLICY: Dict[str, Any] = {
    "require_named_approver": True,
    "distinct_os_users_for_class": ["install", "schema"],
    "allow_schema_execution": False,       # customer decision; needs a note naming the security owner to change
    "allow_destructive_execution": False,  # not changeable
    "auto_rollback_on_failure": True,
    "allow_preapproval": False,            # approve a product's steps in one signed action (change-board style); needs a note to enable
    "conflicts_block_classes": ["install", "schema"],
    "signer": {"type": "session_key"},     # or {"type": "external", "sign_cmd": [...], "verify_cmd": [...]}
    "postcheck_retries": 5,
    "postcheck_interval_s": 10,
    "appserver_wait_s": 600,                # seconds to wait for the app server port after start/stop
    "step_timeout_s": 6 * 3600,
}


@dataclass
class Session:
    session_id: str
    created: str
    inventory: Dict[str, Any]
    routes: Dict[str, Any]
    steps: List[Step]
    knowledge_version: str
    policy: Dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_POLICY))
    external_done: List[str] = field(default_factory=list)   # step ids completed on other hosts (imported)
    schema_version: int = 2

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["steps"] = [s.to_dict() for s in self.steps]
        return d

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> "Session":
        d = dict(d)
        steps = [Step.from_dict(s) for s in d.pop("steps")]
        return Session(steps=steps, **d)

    def step(self, step_id: str) -> Step:
        for s in self.steps:
            if s.id == step_id:
                return s
        raise KeyError(f"No step '{step_id}'")

    def by_id(self) -> Dict[str, Step]:
        return {s.id: s for s in self.steps}

    def satisfied(self, step_id: str) -> bool:
        if step_id in self.external_done:
            return True
        try:
            return self.step(step_id).status in TERMINAL_OK
        except KeyError:
            return False   # a need that is not in this plan and not imported is unsatisfied

    def unmet(self, st: Step) -> List[str]:
        return [n for n in st.needs if not self.satisfied(n)]

    def ready(self) -> List[Step]:
        return [s for s in self.steps if s.status in ("pending", "approved") and not self.unmet(s)]

    def next_pending(self) -> Optional[Step]:
        r = self.ready()
        if r:
            return r[0]
        for s in self.steps:
            if s.status in ("pending", "approved", "blocked"):
                return s
        return None

    def validate_graph(self) -> List[str]:
        """Return problems: unknown needs, cycles, duplicate ids."""
        ids = [s.id for s in self.steps]
        problems = []
        if len(ids) != len(set(ids)):
            problems.append("duplicate step ids: " + ", ".join(sorted({i for i in ids if ids.count(i) > 1})))
        idset = set(ids)
        for s in self.steps:
            for n in s.needs:
                if n not in idset and n not in self.external_done:
                    problems.append(f"{s.id} needs unknown step {n}")
        # cycle check (Kahn)
        indeg = {s.id: 0 for s in self.steps}
        out: Dict[str, List[str]] = {s.id: [] for s in self.steps}
        for s in self.steps:
            for n in s.needs:
                if n in indeg:
                    indeg[s.id] += 1; out[n].append(s.id)
        q = [i for i, d in indeg.items() if d == 0]; seen = 0
        while q:
            i = q.pop(); seen += 1
            for j in out[i]:
                indeg[j] -= 1
                if indeg[j] == 0:
                    q.append(j)
        if seen != len(self.steps):
            problems.append("dependency cycle detected")
        return problems
