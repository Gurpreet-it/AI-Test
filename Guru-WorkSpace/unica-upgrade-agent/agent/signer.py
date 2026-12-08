"""Approval signing.

Every approval, decision, acknowledgement and completion is signed. The default signer uses a
random per-session key (HMAC-SHA256) and proves the record was written through the agent on
this workdir. It does not authenticate the person beyond the OS login that is recorded.

For customers who need identity, configure an external signer in the session policy:

  "signer": {"type": "external",
             "sign_cmd":   ["/opt/pam/sign",   "--user", "{os_user}"],
             "verify_cmd": ["/opt/pam/verify", "--user", "{os_user}"]}

sign_cmd receives the canonical payload on stdin and must print the signature; verify_cmd
receives payload then a newline then the signature on stdin and must exit 0 if valid. The
payload is JSON with session, step, action, by, os_user, host and at.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import subprocess
from typing import Any, Dict, List

KEY_FILE = "session.key"


def payload(**fields: Any) -> str:
    return json.dumps(fields, sort_keys=True)


class Signer:
    def sign(self, fields: Dict[str, Any]) -> str:
        raise NotImplementedError

    def verify(self, sig: str, fields: Dict[str, Any]) -> bool:
        raise NotImplementedError

    def describe(self) -> str:
        raise NotImplementedError


class SessionKeySigner(Signer):
    def __init__(self, workdir: str):
        p = os.path.join(workdir, KEY_FILE)
        if not os.path.exists(p):
            os.makedirs(workdir, exist_ok=True)
            with open(p, "wb") as f:
                f.write(secrets.token_bytes(32))
            os.chmod(p, 0o600)
        self.key = open(p, "rb").read()

    def sign(self, fields: Dict[str, Any]) -> str:
        return hmac.new(self.key, payload(**fields).encode(), hashlib.sha256).hexdigest()

    def verify(self, sig: str, fields: Dict[str, Any]) -> bool:
        return hmac.compare_digest(self.sign(fields), sig or "")

    def describe(self) -> str:
        return "session key (HMAC-SHA256); proves provenance through the agent, identity rests on the OS login"


class ExternalSigner(Signer):
    def __init__(self, sign_cmd: List[str], verify_cmd: List[str]):
        self.sign_cmd, self.verify_cmd = sign_cmd, verify_cmd

    def _fmt(self, cmd: List[str], fields: Dict[str, Any]) -> List[str]:
        return [c.format(**{k: str(v) for k, v in fields.items()}) for c in cmd]

    def sign(self, fields: Dict[str, Any]) -> str:
        p = subprocess.run(self._fmt(self.sign_cmd, fields), input=payload(**fields), capture_output=True, text=True, timeout=60)
        if p.returncode != 0 or not p.stdout.strip():
            raise RuntimeError(f"external signer failed: {p.stderr.strip()[:200]}")
        return p.stdout.strip()

    def verify(self, sig: str, fields: Dict[str, Any]) -> bool:
        p = subprocess.run(self._fmt(self.verify_cmd, fields), input=payload(**fields) + "\n" + (sig or ""), capture_output=True, text=True, timeout=60)
        return p.returncode == 0

    def describe(self) -> str:
        return "external signer: " + " ".join(self.sign_cmd[:1])


def load(workdir: str, policy: Dict[str, Any]) -> Signer:
    cfg = (policy or {}).get("signer") or {"type": "session_key"}
    if cfg.get("type") == "external":
        return ExternalSigner(cfg["sign_cmd"], cfg["verify_cmd"])
    return SessionKeySigner(workdir)
