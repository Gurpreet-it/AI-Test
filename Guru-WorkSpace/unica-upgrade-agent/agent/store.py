"""Persistence for one session: atomic session writes, lock, audit log, heartbeat.

<workdir>/session.json   plan and state (written atomically: temp file + rename)
<workdir>/audit.jsonl    append-only hash chain (see core.Audit)
<workdir>/session.key    signing key for the default signer, mode 600
<workdir>/.lock          pid of the agent working here
<workdir>/STOP           presence halts every operation
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Optional

from agent.core import Audit
from agent.model import Session, now, DEFAULT_POLICY


class StoreError(Exception):
    pass


class Lock:
    def __init__(self, workdir: str):
        self.path = os.path.join(workdir, ".lock")
        os.makedirs(workdir, exist_ok=True)
        if os.path.exists(self.path):
            try:
                pid = int(Path(self.path).read_text().split()[0])
            except ValueError:
                pid = None
            if pid and pid != os.getpid():
                alive = True
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    alive = False
                except PermissionError:
                    alive = True          # exists, owned by another user: still a live agent
                if alive:
                    raise StoreError(f"Another agent (pid {pid}) is working in {workdir}. One agent per workdir. If that process is gone, delete {self.path}.")
        Path(self.path).write_text(f"{os.getpid()} {now()}")

    def release(self):
        try:
            os.remove(self.path)
        except OSError:
            pass


class Store:
    def __init__(self, workdir: str):
        self.workdir = workdir
        os.makedirs(workdir, exist_ok=True)
        self.session_path = os.path.join(workdir, "session.json")
        self.audit = Audit(os.path.join(workdir, "audit.jsonl"))

    def exists(self) -> bool:
        return os.path.exists(self.session_path)

    def load(self) -> Optional[Session]:
        if not self.exists():
            return None
        d = json.loads(Path(self.session_path).read_text())
        if d.get("schema_version") != 2:
            raise StoreError("This workdir holds a plan from an older agent version. Start a new workdir.")
        sess = Session.from_dict(d)
        for k, v in DEFAULT_POLICY.items():      # new policy keys get their defaults; existing values are kept
            sess.policy.setdefault(k, v)
        return sess

    def save(self, s: Session):
        fd, tmp = tempfile.mkstemp(dir=self.workdir, prefix=".session-", suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(s.to_dict(), f, indent=2)
        os.replace(tmp, self.session_path)

    def stopped(self) -> bool:
        return os.path.exists(os.path.join(self.workdir, "STOP"))

    def heartbeat(self, s: Session, step_id: str):
        st = s.step(step_id)
        st.heartbeat = {"pid": os.getpid(), "at": now()}
        self.save(s)

    def resume(self, s: Session) -> list:
        """Mark steps left 'running' by a dead process as interrupted. Returns their ids."""
        out = []
        for st in s.steps:
            if st.status == "running":
                pid = (st.heartbeat or {}).get("pid")
                alive = False
                if pid:
                    try:
                        os.kill(int(pid), 0); alive = int(pid) != os.getpid()
                    except (ProcessLookupError, PermissionError, ValueError):
                        alive = False
                if not alive:
                    st.status = "interrupted"
                    st.notes.append(f"interrupted: process {pid} is gone; verify the system state, then 'done' (completed), 'fail' (needs rollback) or 'reset' (safe to rerun).")
                    out.append(st.id)
        if out:
            self.save(s)
            self.audit.write("session.resume", interrupted=out)
        return out
