"""Operation registry. One place maps an Operation.name to code.

Every operation has the signature  fn(ctx, args, dry_run) -> dict  where ctx carries
workdir, inventory, policy and credentials. Nothing else in the agent calls executors or ops
directly, so the allow-list is this file plus executors.ALLOWED_BASENAMES.
"""
from __future__ import annotations

import getpass
import glob
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict

from agent import executors, ops, checks
from engine import uua


@dataclass
class Ctx:
    workdir: str
    inv: Dict[str, Any]
    policy: Dict[str, Any]
    creds: ops.Credentials


class DispatchError(Exception):
    pass


class PreflightError(DispatchError):
    """Raised before anything is executed. The step is not failed and no rollback is proposed."""


def _paths(inv):
    p = dict(inv.get("paths") or {})
    p.setdefault("UNICA_HOME", os.path.dirname(p.get("PLATFORM_HOME", "") or ""))
    return p


def _fill(v, inv):
    p = _paths(inv)
    if isinstance(v, str):
        return re.sub(r"\{\{(\w+)\}\}", lambda m: p.get(m.group(1), m.group(0)), v)
    if isinstance(v, list):
        return [_fill(x, inv) for x in v]
    if isinstance(v, dict):
        return {k: _fill(x, inv) for k, x in v.items()}
    return v


# ---------------------------------------------------------------- tool executors
def _exec(name: str) -> Callable:
    def run(ctx: Ctx, args, dry_run):
        args = dict(args)
        rec = None
        if name == "unica_installer" and (args.get("mode") or ctx.inv.get("install_mode")) != "silent" and not dry_run:
            os.makedirs(os.path.join(ctx.workdir, "run"), exist_ok=True)
            rec = os.path.join(ctx.workdir, "run", "recorded-installer.properties"); args["record_to"] = rec
        bridge = args.pop("_bridge", None)
        cmd = executors.REGISTRY[name](ctx.inv, args)
        log = os.path.join(ctx.workdir, "logs", f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.log")
        res = executors.run(cmd, log, dry_run, bridge)
        if rec:
            res["response_template"] = ops.templatise_recorded(ctx.workdir, ctx.inv, args.get("product") or "Platform", rec)
        if not dry_run and cmd.post_logs:
            files = []
            for pat in cmd.post_logs:
                files += sorted(glob.glob(pat), key=os.path.getmtime)[-3:]
            if files:
                rep = uua.logscan(files)
                p = os.path.join(ctx.workdir, "reports", f"logscan-{name}-{time.strftime('%Y%m%d-%H%M%S')}.md")
                os.makedirs(os.path.dirname(p), exist_ok=True); Path(p).write_text(rep)
                hits = rep.count("| HIGH") + rep.count("| CRITICAL")
                res["logscan_high_hits"] = hits; res["logscan_report"] = p
                if hits:
                    raise DispatchError(f"{name} finished but its log matched {hits} known failure(s). See {p}.")
        if not dry_run and res.get("exit_code", 0) != 0:
            raise DispatchError(f"{name} exited {res.get('exit_code')}. See {res.get('log')}.")
        return res
    return run


# ---------------------------------------------------------------- operations
def backup_files(ctx: Ctx, a, dry_run):
    return ops.backup_files(ctx.workdir, a["product"], _fill(a["paths"], ctx.inv), dry_run)


def backup_full(ctx: Ctx, a, dry_run):
    out = {"db": ops.backup_db(ctx.workdir, a["product"], ctx.inv, ctx.creds, dry_run),
           "files": ops.backup_files(ctx.workdir, a["product"], _fill(a["paths"], ctx.inv), dry_run)}
    if a.get("configtool_export"):
        f = os.path.join(ctx.workdir, "backups", f"config-{a['product']}-{time.strftime('%Y%m%d-%H%M%S')}.xml")
        cmd = executors.configtool(ctx.inv, {"op": "export", "file": f})
        out["configtool"] = executors.run(cmd, os.path.join(ctx.workdir, "logs", "configtool-export.log"), dry_run)
        if not dry_run:
            if not os.path.exists(f) or os.path.getsize(f) == 0:
                raise DispatchError("configTool export file missing or empty.")
            ops.Manifest(ctx.workdir).add("config", a["product"], f)
    return out


def clean_response_files(ctx: Ctx, a, dry_run):
    removed = []
    for d in [_paths(ctx.inv).get("INSTALLER_DIR", ""), os.path.expanduser("~")]:
        for f in (glob.glob(os.path.join(d, "installer*.properties")) if d else []):
            removed.append(f)
            if not dry_run:
                os.remove(f)
    return {"dry_run": dry_run, "removed": removed}


def appserver(ctx: Ctx, a, dry_run):
    return ops.appserver(ctx.workdir, ctx.inv, a["action"], a.get("contexts", []), dry_run, timeout=int(ctx.policy.get("appserver_wait_s", 600)))


def silent_install(ctx: Ctx, a, dry_run):
    rf = ops.build_response_files(ctx.workdir, ctx.inv, a["product"], ctx.creds, dry_run)
    try:
        if dry_run:
            cmd = executors.unica_installer(ctx.inv, {"mode": "console"})
            return {"dry_run": True, "command": " ".join([cmd.argv[0], "-i", "silent", "-f", rf["files"][0]]), "response_files": rf["files"], "checkpoint": cmd.checkpoint, "rollback": cmd.rollback}
        cmd = executors.unica_installer(ctx.inv, {"mode": "silent", "response_file": rf["files"][0]})
        res = executors.run(cmd, os.path.join(ctx.workdir, "logs", f"installer-{a['product']}.log"), False)
        res["response_files"] = "rendered (mode 600) and deleted"
        if res.get("exit_code", 1) != 0:
            raise DispatchError(f"Installer exited {res['exit_code']}. See {res['log']}.")
        return res
    finally:
        ops.cleanup_response_files(ctx.workdir)


def _probe_with_retries(ctx: Ctx, product: str):
    retries = int(ctx.policy.get("postcheck_retries", 5)); interval = int(ctx.policy.get("postcheck_interval_s", 10))
    last = None
    for i in range(retries):
        last = ops.postchecks(ctx.workdir, ctx.inv, product, False)
        if last["ok"]:
            return last
        time.sleep(interval if i < retries - 1 else 0)
    return last


REQUIRED_KEYS = {"installer.properties": ["USER_INSTALL_DIR"], "product": ["USER_INSTALL_DIR"]}


def validate_response_files(ctx: Ctx, a, dry_run):
    """Gate before an installer step. Console mode: nothing to validate. Silent mode: the response files
    must exist, be mode 600, point at the existing install directory, have no empty password keys, and
    (full mode) render from the templates. Fails the step on any problem, so the installer step never runs blind."""
    mode = ctx.inv.get("install_mode", "console")
    product = a["product"]
    if mode == "console":
        return {"dry_run": dry_run, "mode": "console", "ok": True, "note": "Console mode: the installer prompts on the terminal; no response file is used. Set install_mode=silent in the inventory to use response files."}
    if ctx.inv.get("automation") == "full":
        r = ops.build_response_files(ctx.workdir, ctx.inv, product, ctx.creds, True)   # render check only, no password
        files = r["files"]; note = "Full mode: files render from knowledge/response_templates at run time (mode 600, deleted after)."
        probs = []
        for name in ("installer.properties", f"{product}.properties"):
            tpl = ops.find_template(ctx.inv, name)
            if tpl is None or "PLACEHOLDER" in tpl.read_text():
                probs.append(f"no recorded template for {name} ({ops.template_variant(ctx.inv)}); run the installer once in console mode through the agent to record it.")
    else:
        d = _paths(ctx.inv).get("INSTALLER_DIR", "")
        files = [a.get("response_file") or os.path.join(d, "installer.properties"), os.path.join(d, f"installer_{product}.properties")]
        note = "Guided silent mode: response files are the operator's; checked, never echoed."
        probs = []
        for f in files:
            if not os.path.exists(f):
                probs.append(f"missing: {f}"); continue
            import stat as _st
            if os.name != "nt" and (os.stat(f).st_mode & (_st.S_IROTH | _st.S_IWOTH)):
                probs.append(f"{os.path.basename(f)} is world-readable; chmod 600")
            probs += [f"{os.path.basename(f)}: {x}" for x in executors.validate_response_file(f, ctx.inv)]
    if probs:
        raise PreflightError("Response-file validation failed: " + " | ".join(probs))
    return {"dry_run": dry_run, "mode": "silent", "ok": True, "files": [os.path.basename(f) for f in files], "note": note}


def preflight(ctx: Ctx, a, dry_run):
    """Read-only environment check before an installer step. Fails the plan here with a plain list.
    Checks: install user owns UNICA_HOME; installer present and executable; free disk under UNICA_HOME and the
    workdir; JAVA_HOME is a JDK 17; app server port closed and WAR undeployed; no listener process; database
    host:port reachable (TCP connect only, no login)."""
    import shutil as _sh, socket as _so, subprocess as _sp
    inv = ctx.inv; paths = _paths(inv); product = a.get("product", "Platform")
    problems, info = [], {}
    unica = paths.get("UNICA_HOME") or os.path.dirname(paths.get("PLATFORM_HOME", "") or "")
    home = paths.get(f"{product.upper()}_HOME") or paths.get("PLATFORM_HOME", "")
    me = getpass.getuser(); info["user"] = me
    for d in (unica, home):
        if d and os.path.isdir(d):
            st = os.stat(d)
            try:
                import pwd; owner = pwd.getpwuid(st.st_uid).pw_name
            except Exception:  # noqa: BLE001
                owner = str(st.st_uid)
            info[f"owner:{os.path.basename(d)}"] = owner
            if owner != me:
                problems.append(f"{d} is owned by {owner}; the installer must run as the user that installed Unica ({owner}), you are {me}.")
        elif d:
            problems.append(f"directory missing: {d}")
    idir = paths.get("INSTALLER_DIR", "")
    files = sorted(f for f in (os.listdir(idir) if idir and os.path.isdir(idir) else []) if f.lower().startswith("hcl_unica_installer"))
    if not files:
        problems.append(f"no HCL_Unica_Installer* in INSTALLER_DIR {idir or '(unset)'}")
    else:
        f = os.path.join(idir, files[0]); info["installer"] = files[0]
        if not os.access(f, os.X_OK):
            problems.append(f"installer is not executable: {f} (chmod +x)")
        if len(files) > 1:
            problems.append(f"more than one installer in {idir}: {', '.join(files)}; keep only the 26.1.0 one")
    for label, d, need_gb in (("UNICA_HOME", unica, 5), ("workdir", ctx.workdir, 2)):
        if d and os.path.isdir(d):
            free = _sh.disk_usage(d).free / 2**30; info[f"free_gb:{label}"] = round(free, 1)
            if free < need_gb:
                problems.append(f"only {free:.1f} GB free under {d}; need at least {need_gb} GB")
    jh = (inv.get("paths") or {}).get("JAVA_HOME") or os.environ.get("JAVA_HOME", "")
    java = os.path.join(jh, "bin", "java") if jh else _sh.which("java")
    if not java or not os.path.exists(java):
        problems.append("JAVA_HOME is not set to a JDK (java binary not found)")
    else:
        try:
            v = _sp.run([java, "-version"], capture_output=True, text=True, timeout=20).stderr.splitlines()[0]
            info["java"] = v.strip()
            if '"17' not in v and " 17" not in v:
                problems.append(f"JAVA_HOME java is not 17: {v.strip()}. 26.1.0 requires JDK 17.")
            if jh and not os.path.exists(os.path.join(jh, "bin", "javac")):
                problems.append(f"{jh} looks like a JRE, not a JDK (no javac)")
        except Exception as e:  # noqa: BLE001
            problems.append(f"could not run java -version: {e}")
    a_s = inv.get("app_server") or {}; port = a_s.get("port")
    if port:
        sck = _so.socket(); sck.settimeout(2)
        try:
            sck.connect(("127.0.0.1", int(port))); problems.append(f"app server port {port} is still open; stop the application server before the installer")
        except OSError:
            info[f"port_{port}"] = "closed (good)"
        finally:
            sck.close()
    ash = paths.get("APP_SERVER_HOME", "")
    if ash and a_s.get("type") == "tomcat":
        ctxs = {"Platform": ["unica"], "Campaign": ["Campaign"], "Interact": ["interactRT", "InteractDT"], "Plan": ["plan"], "Journey": ["journey"], "COM": ["Offer"]}.get(product, [])
        for c in ctxs:
            if os.path.exists(os.path.join(ash, "conf", "Catalina", "localhost", f"{c}.xml")):
                problems.append(f"{c}.xml is still deployed under {ash}/conf/Catalina/localhost; undeploy first")
    if product in ("Campaign", "Optimize"):
        try:
            out = _sp.run(["pgrep", "-f", "unica_aclsnr"], capture_output=True, text=True, timeout=10).stdout.strip()
            if out:
                problems.append("Campaign listener (unica_aclsnr) is running; stop it first")
        except Exception:  # noqa: BLE001
            pass
    db = inv.get("db") or {}
    if db.get("host"):
        dport = int(db.get("port") or {"oracle": 1521, "sqlserver": 1433, "mariadb": 3306, "postgresql": 5432, "db2": 50000}.get(db.get("type"), 0) or 0)
        sck = _so.socket(); sck.settimeout(4)
        try:
            sck.connect((db["host"], dport)); info["db"] = f"{db['host']}:{dport} reachable"
        except OSError as e:
            problems.append(f"database {db['host']}:{dport} not reachable from this host ({e})")
        finally:
            sck.close()
    res = {"dry_run": dry_run, "ok": not problems, "checks": info, "problems": problems}
    if problems and not dry_run:
        raise PreflightError("Environment not ready for the installer: " + " | ".join(problems))
    return res


def unica_state(ctx: Ctx, a, dry_run):
    r = checks.unica_state(ctx.workdir, ctx.inv, ctx.creds, a["product"], dry_run)
    if r["problems"] and not dry_run:
        raise PreflightError("Unica is not ready for the upgrade: " + " | ".join(r["problems"]) + ((" Notes: " + " | ".join(r["notes"])) if r["notes"] else ""))
    return r


def post_verify(ctx: Ctx, a, dry_run):
    r = checks.post_verify(ctx.workdir, ctx.inv, ctx.creds, a["product"], ctx.inv.get("target_version", "26.1.0"), dry_run)
    if r.get("problems") and not dry_run:
        raise DispatchError("Post-upgrade verification failed for " + a["product"] + ": " + " | ".join(r["problems"]))
    return r


def deploy_and_check(ctx: Ctx, a, dry_run):
    t = int(ctx.policy.get("appserver_wait_s", 600))
    out = {"deploy": ops.appserver(ctx.workdir, ctx.inv, "deploy", a.get("contexts", []), dry_run, timeout=t),
           "start": ops.appserver(ctx.workdir, ctx.inv, "start", [], dry_run, timeout=t)}
    out["postchecks"] = ops.postchecks(ctx.workdir, ctx.inv, a["product"], True) if dry_run else _probe_with_retries(ctx, a["product"])
    if not dry_run and not out["postchecks"]["ok"]:
        raise DispatchError(f"Post-checks failed for {a['product']}: {json.dumps(out['postchecks'])[:400]}")
    return out


def postchecks(ctx: Ctx, a, dry_run):
    if dry_run:
        return ops.postchecks(ctx.workdir, ctx.inv, a["product"], True)
    r = _probe_with_retries(ctx, a["product"])
    if not r["ok"]:
        raise DispatchError(f"Post-checks failed for {a['product']}.")
    return r


def postchecks_all(ctx: Ctx, a, dry_run):
    prods = [p for p in ctx.inv.get("products", []) if p in ("Platform", "Campaign", "Interact", "Journey", "Plan", "COM")]
    res = {p: (ops.postchecks(ctx.workdir, ctx.inv, p, True) if dry_run else _probe_with_retries(ctx, p)) for p in prods}
    if not dry_run and not all(r["ok"] for r in res.values()):
        raise DispatchError("Final post-checks failed for: " + ", ".join(p for p, r in res.items() if not r["ok"]))
    return res


def sql(ctx: Ctx, a, dry_run):
    db = ctx.inv.get("db") or {}
    params = {"SCHEMA": db.get("schema") or db.get("user") or ""}
    params.update({k: v for k, v in a.items() if k.isupper()})
    res = ops.run_sql(ctx.workdir, ctx.inv, a["sql_id"], ctx.creds, dry_run, params)
    if not dry_run and a["sql_id"] == "plan-duplicate-requests":
        body = Path(res["log"]).read_text()
        if re.search(r"^\s*\d+\s*\|?\s*\d+", body, re.M) or ("rows selected" in body and "0 rows" not in body):
            raise DispatchError("Duplicate project requests exist in uap_projects. A human must decide which rows to delete before the Plan upgrade (Plan guide p13).")
    return res


def restore_files(ctx: Ctx, a, dry_run):
    return {p: ops.restore_files(ctx.workdir, p, dry_run) for p in a.get("products", [])}


def restore_db(ctx: Ctx, a, dry_run):
    return {p: ops.restore_db(ctx.workdir, p, ctx.inv, ctx.creds, dry_run) for p in a.get("products", [])}


def incident_report(ctx: Ctx, a, dry_run):
    p = os.path.join(ctx.workdir, "reports", "incident.md")
    if dry_run:
        return {"dry_run": True, "report": p}
    lines = [f"# Upgrade incident: step {a.get('failed_step', '?')} failed", "", "## Timeline (from audit)"]
    for line in open(os.path.join(ctx.workdir, "audit.jsonl")):
        if line.strip():
            rec = json.loads(line)
            if rec["event"].startswith("step."):
                lines.append(f"- {rec['ts']} {rec['event']} {rec['data'].get('step', '')} {rec['data'].get('by', '')}")
    lines += ["", "## Tool logs"] + [f"- {f}" for f in sorted(glob.glob(os.path.join(ctx.workdir, "logs", "*.log")))]
    lines += ["", "## Backups"] + [f"- {i['kind']} {i['product']} {i['path']} sha256 {i['sha256'][:12]}" for i in ops.Manifest(ctx.workdir).data["items"]]
    os.makedirs(os.path.dirname(p), exist_ok=True); Path(p).write_text("\n".join(lines) + "\n")
    return {"dry_run": False, "report": p}


def verify_backups(ctx: Ctx, products) -> None:
    """Install and schema operations call this: every target product must have re-verifiable backups."""
    m = ops.Manifest(ctx.workdir)
    for prod in products:
        db = m.latest("db", prod); files = m.latest("files", prod)
        if not db or not files:
            raise PreflightError(f"No verified database and file backup for {prod} in the manifest. Run the backup step first.")
        for item in (db, files):
            if not m.verify(item):
                raise PreflightError(f"Backup {item['path']} failed re-verification (changed since it was taken). Take a fresh backup.")


OPERATIONS: Dict[str, Callable[[Ctx, Dict[str, Any], bool], Dict[str, Any]]] = {
    "backup_files": backup_files, "backup_full": backup_full, "clean_response_files": clean_response_files,
    "appserver": appserver, "silent_install": silent_install, "deploy_and_check": deploy_and_check,
    "postchecks": postchecks, "postchecks_all": postchecks_all, "sql": sql, "validate_response_files": validate_response_files, "preflight": preflight, "unica_state": unica_state, "post_verify": post_verify,
    "restore_files": restore_files, "restore_db": restore_db, "incident_report": incident_report,
    **{f"tool:{k}": _exec(k) for k in executors.REGISTRY},
}


def run(ctx: Ctx, name: str, cls: str, args: Dict[str, Any], product: str, dry_run: bool) -> Dict[str, Any]:
    if os.path.exists(os.path.join(ctx.workdir, "STOP")):
        raise PreflightError("STOP file present in the workdir.")
    if name not in OPERATIONS:
        raise PreflightError(f"Unknown operation '{name}'. It is not in the registry and will not run.")
    # Backup evidence: in full mode the agent took the backups and must re-verify them in the manifest.
    # In guided mode the backup is a human gate that the step depends on; the recorded gate is the evidence.
    if cls in ("install", "schema") and not dry_run and ctx.inv.get("automation") == "full":
        verify_backups(ctx, args.get("products") or [product if product not in ("Suite", "Rollback") else "Platform"])
    if name in ("restore_files", "restore_db") and not dry_run:
        verify_backups(ctx, args.get("products") or [product])   # restores always need the manifest, whatever the mode
    return OPERATIONS[name](ctx, args, dry_run)
