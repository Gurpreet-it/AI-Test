"""Policy checks. Pure functions over the session; no side effects.

Each check raises PolicyError with a message a person can act on. The runtime calls
`check_run(session, step, dry_run)` before dispatching anything.
"""
from __future__ import annotations

from typing import Any, Dict, List

from agent.model import Session, Step
from agent import signer as signer_mod

FORBIDDEN_APPROVERS = ("", "agent", "auto", "system", "claude", "bot")


class PolicyError(Exception):
    pass


def check_approver_name(by: str):
    if not by or by.strip().lower() in FORBIDDEN_APPROVERS:
        raise PolicyError("A named human approver is required.")


def check_approvals(s: Session, st: Step, sg: signer_mod.Signer):
    need = st.approvals_needed()
    if need == 0:
        return
    bad = [a for a in st.approvals if not sg.verify(a.get("sig", ""), {"session": s.session_id, "step": st.id, "action": "approve",
                                                                     "by": a.get("by"), "os_user": a.get("os_user"), "host": a.get("host"), "at": a.get("at")})]
    if bad:
        raise PolicyError(f"Step {st.id} has {len(bad)} approval(s) with an invalid signature. session.json was edited outside the agent.")
    names = {a["by"] for a in st.approvals}
    if len(names) < need:
        raise PolicyError(f"Step {st.id} needs {need} approval(s) from distinct named people; has {len(names)}.")
    if need >= 2 and st.operation and st.operation.cls in s.policy.get("distinct_os_users_for_class", []):
        if len({(a.get("os_user"), a.get("host")) for a in st.approvals}) < need:
            raise PolicyError(f"Step {st.id} needs approvals from {need} different OS logins. Each approver must run 'approve' from their own login.")


def check_dependencies(s: Session, st: Step):
    unmet = s.unmet(st)
    if unmet:
        raise PolicyError(f"Step {st.id} is waiting on: {', '.join(unmet[:6])}{' ...' if len(unmet) > 6 else ''}.")


def check_conflicts(s: Session, st: Step):
    if not st.operation or st.operation.cls not in s.policy.get("conflicts_block_classes", []):
        return
    open_conf = [c for c in s.steps if c.kind == "conflict" and c.status == "blocked" and c.product in (st.product, "Suite")]
    if open_conf:
        raise PolicyError("Unacknowledged DOC CONFLICT for this product: " + ", ".join(c.id for c in open_conf) + ". Record them with 'ack' and the answer from product or support.")


def check_rollback_pending(s: Session, st: Step):
    if st.product == "Rollback":
        return
    if any(e.product == "Rollback" and e.status in ("pending", "approved", "interrupted") for e in s.steps):
        raise PolicyError("A rollback is pending. Complete it, or 'skip' each rollback step with a reason after a manual recovery, before continuing.")


def check_interrupted(s: Session):
    bad = [e.id for e in s.steps if e.status == "interrupted"]
    if bad:
        raise PolicyError("Interrupted steps need a decision first (done, fail or reset): " + ", ".join(bad))


def check_kind(s: Session, st: Step):
    if st.kind == "destructive" and not (st.operation and st.operation.cls == "schema"):
        raise PolicyError("DESTRUCTIVE steps are never executed by the agent. Perform it manually and record with 'done'.")
    if st.operation and st.operation.cls == "schema" and not s.policy.get("allow_schema_execution", False):
        raise PolicyError("Schema execution is disabled in this session's policy (allow_schema_execution=false). The DBA runs this step; record it with 'done'.")
    if st.operation is None:
        raise PolicyError(f"Step {st.id} is {st.kind} with no operation; record it with 'done'.")


def check_run(s: Session, st: Step, sg: signer_mod.Signer, dry_run: bool):
    check_kind(s, st) if not dry_run else None
    if dry_run:
        return
    check_interrupted(s)
    check_rollback_pending(s, st)
    check_approvals(s, st, sg)
    check_dependencies(s, st)
    check_conflicts(s, st)


def check_policy_change(key: str, note: str):
    if key == "allow_destructive_execution":
        raise PolicyError("allow_destructive_execution cannot be changed.")
    if key in ("allow_schema_execution", "distinct_os_users_for_class", "conflicts_block_classes", "signer", "allow_preapproval") and len((note or "").strip()) < 10:
        raise PolicyError("Changing this policy needs a note naming who approved it (customer security owner).")
