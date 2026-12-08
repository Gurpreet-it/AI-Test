"""Core data model and audit log for the Unica Upgrade Agent.

Design rules (see docs/SECURITY.md):
- Every step carries its source (guide id + page) so the operator can check it.
- Nothing executes without a recorded approval by a named person.
- Steps of type 'destructive' are never executed by the agent; they are shown.
- The audit log is append-only and hash-chained; 'audit verify' detects edits.
- No credentials are stored. Executors never receive passwords; interactive
  tools prompt the operator directly on the terminal.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional

STEP_TYPES = ("gate", "decision", "manual", "execute", "destructive", "verify", "conflict", "info", "auto")
STATUSES = ("pending", "approved", "running", "done", "skipped", "failed", "blocked")


def now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Step:
    id: str
    product: str
    type: str
    text: str
    source: str = ""                 # e.g. "JRN p8"
    executor: Optional[str] = None   # key in executors.REGISTRY
    status: str = "pending"
    approvals: List[Dict[str, str]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    requires_backup_before: bool = False
    hop: str = ""                    # which route hop this belongs to

    def cite(self) -> str:
        return f"[{self.source}]" if self.source else ""


@dataclass
class Session:
    session_id: str
    created: str
    inventory: Dict[str, Any]
    route: Dict[str, Any]
    steps: List[Step]
    knowledge_version: str
    policy: Dict[str, Any] = field(default_factory=lambda: {
        "require_named_approver": True,
        "min_approvals_for_execute": 1,
        "min_approvals_for_schema_change": 2,
        "allow_destructive_execution": False,   # never flipped by the agent
        "enforce_order": True,                   # an execute step waits for every earlier gate/execute/decision
        "distinct_os_users_for_schema_change": True,
        "allow_schema_execution": False,         # customer decision: agent may run documented DDL (two approvals, backup verified)
        "auto_rollback_on_failure": True,        # insert the rollback plan when an install/schema step fails  # two approvers must come from two OS logins, not two names in one shell
    })

    def to_json(self) -> Dict[str, Any]:
        d = asdict(self)
        return d

    @staticmethod
    def from_json(d: Dict[str, Any]) -> "Session":
        steps = [Step(**s) for s in d.pop("steps")]
        return Session(steps=steps, **d)

    def step(self, step_id: str) -> Step:
        for s in self.steps:
            if s.id == step_id:
                return s
        raise KeyError(f"No step '{step_id}'")

    def next_pending(self) -> Optional[Step]:
        for s in self.steps:
            if s.status in ("pending", "approved", "blocked"):
                return s
        return None


class Audit:
    """Append-only, hash-chained JSON Lines log."""

    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        if not os.path.exists(path):
            open(path, "a").close()

    def _last_hash(self) -> str:
        last = "0" * 64
        with open(self.path) as f:
            for line in f:
                if line.strip():
                    last = json.loads(line)["hash"]
        return last

    def write(self, event: str, **data: Any) -> Dict[str, Any]:
        rec = {"ts": now(), "event": event, "data": data, "prev": self._last_hash()}
        payload = json.dumps({k: rec[k] for k in ("ts", "event", "data", "prev")}, sort_keys=True)
        rec["hash"] = hashlib.sha256(payload.encode()).hexdigest()
        with open(self.path, "a") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
        return rec

    def verify(self) -> (bool, str):
        prev = "0" * 64
        n = 0
        with open(self.path) as f:
            for i, line in enumerate(f, 1):
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec["prev"] != prev:
                    return False, f"chain broken at line {i}"
                payload = json.dumps({k: rec[k] for k in ("ts", "event", "data", "prev")}, sort_keys=True)
                if hashlib.sha256(payload.encode()).hexdigest() != rec["hash"]:
                    return False, f"hash mismatch at line {i}"
                prev = rec["hash"]
                n += 1
        return True, f"{n} records, chain intact"


SECRET_KEYS = ("password", "passwd", "secret", "token", "apikey", "api_key")


def scrub(obj: Any) -> Any:
    """Mask anything that looks like a credential before it reaches logs or disk."""
    if isinstance(obj, dict):
        return {k: ("***" if any(s in k.lower() for s in SECRET_KEYS) else scrub(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(v) for v in obj]
    return obj
