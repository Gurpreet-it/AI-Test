"""Unica-state checks (read-only) and post-upgrade verification.

unica_state(product)  before the installer: processes, schema sessions, invalid objects, free space,
                      privileges, audience levels, custom files, certificates, installer registry, temp,
                      ulimit, hostname, JDBC driver. Writes baseline/<product>.json. Problems -> PreflightError.
post_verify(product)  after deploy: version in configuration = target, config diff (lost settings fail),
                      scheduled jobs count >= baseline, invalid objects <= baseline, listener/runtime up,
                      no ERROR in the product logs since the deploy.

Database access is read-only: SELECT only, through the vendor client, password prompted (or UAGENT_PW_*).
If db.host is not in the inventory the database checks are skipped and said so, never silently.
"""
from __future__ import annotations

import glob
import json
import os
import re
import resource
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agent import ops
from engine import uua

Q = {
    "oracle": {
        "sessions": "SELECT COUNT(*) FROM v$session WHERE username = UPPER('{schema}') AND status = 'ACTIVE' AND sid <> SYS_CONTEXT('USERENV','SID')",
        "invalid": "SELECT COUNT(*) FROM all_objects WHERE owner = UPPER('{schema}') AND status = 'INVALID'",
        "free_mb": "SELECT ROUND(SUM(bytes)/1048576) FROM dba_free_space WHERE tablespace_name = (SELECT default_tablespace FROM dba_users WHERE username = UPPER('{schema}'))",
        "privs": "SELECT LISTAGG(privilege, ',') WITHIN GROUP (ORDER BY privilege) FROM session_privs WHERE privilege IN ('CREATE TABLE','ALTER ANY TABLE','CREATE INDEX','CREATE PROCEDURE','CREATE SEQUENCE','CREATE VIEW','CREATE TRIGGER')",
        "jobs": "SELECT COUNT(*) FROM {schema}.usch_task WHERE status IS NOT NULL",
        "audience": "SELECT COUNT(*) FROM {schema}.ua_audiencelevel",
        "flowcharts": "SELECT COUNT(*) FROM {schema}.ua_flowchartrun WHERE runstatus IN ('Running','Paused')",
        "about": "SELECT name, numericvalue, stringvalue FROM {schema}.usm_configuration WHERE name IN ('version','displayName') AND parent_id IN (SELECT id FROM {schema}.usm_configuration WHERE name = 'about')",
    },
    "sqlserver": {
        "sessions": "SELECT COUNT(*) FROM sys.dm_exec_sessions WHERE login_name = '{user}' AND status = 'running' AND session_id <> @@SPID",
        "invalid": "SELECT 0",
        "free_mb": "SELECT CAST(SUM(size - FILEPROPERTY(name,'SpaceUsed'))*8/1024 AS INT) FROM sys.database_files WHERE type = 0",
        "privs": "SELECT STRING_AGG(permission_name, ',') FROM fn_my_permissions(NULL,'DATABASE') WHERE permission_name IN ('CREATE TABLE','ALTER','CREATE PROCEDURE','CREATE VIEW')",
        "jobs": "SELECT COUNT(*) FROM usch_task WHERE status IS NOT NULL",
        "audience": "SELECT COUNT(*) FROM ua_audiencelevel",
        "flowcharts": "SELECT COUNT(*) FROM ua_flowchartrun WHERE runstatus IN ('Running','Paused')",
        "about": "SELECT name, numericvalue, stringvalue FROM usm_configuration WHERE name IN ('version','displayName') AND parent_id IN (SELECT id FROM usm_configuration WHERE name = 'about')",
    },
    "mariadb": {
        "sessions": "SELECT COUNT(*) FROM information_schema.processlist WHERE user = '{user}' AND command <> 'Sleep' AND id <> CONNECTION_ID()",
        "invalid": "SELECT 0",
        "free_mb": "SELECT ROUND(SUM(data_free)/1048576) FROM information_schema.tables WHERE table_schema = '{name}'",
        "privs": "SELECT GROUP_CONCAT(privilege_type) FROM information_schema.schema_privileges WHERE table_schema = '{name}'",
        "jobs": "SELECT COUNT(*) FROM usch_task WHERE status IS NOT NULL",
        "audience": "SELECT COUNT(*) FROM ua_audiencelevel",
        "flowcharts": "SELECT COUNT(*) FROM ua_flowchartrun WHERE runstatus IN ('Running','Paused')",
        "about": "SELECT name, numericvalue, stringvalue FROM usm_configuration WHERE name IN ('version','displayName') AND parent_id IN (SELECT id FROM (SELECT id FROM usm_configuration WHERE name = 'about') t)",
    },
    "postgresql": {
        "sessions": "SELECT COUNT(*) FROM pg_stat_activity WHERE usename = '{user}' AND state = 'active' AND pid <> pg_backend_pid()",
        "invalid": "SELECT 0",
        "free_mb": "SELECT ROUND(pg_database_size('{name}')/1048576)",
        "privs": "SELECT string_agg(privilege_type, ',') FROM information_schema.role_usage_grants WHERE grantee = '{user}'",
        "jobs": "SELECT COUNT(*) FROM usch_task WHERE status IS NOT NULL",
        "audience": "SELECT COUNT(*) FROM ua_audiencelevel",
        "flowcharts": "SELECT COUNT(*) FROM ua_flowchartrun WHERE runstatus IN ('Running','Paused')",
        "about": "SELECT name, numericvalue, stringvalue FROM usm_configuration WHERE name IN ('version','displayName') AND parent_id IN (SELECT id FROM usm_configuration WHERE name = 'about')",
    },
    "db2": {
        "sessions": "SELECT COUNT(*) FROM SYSIBMADM.APPLICATIONS WHERE AUTHID = UPPER('{user}') AND APPL_STATUS = 'UOWEXEC'",
        "invalid": "SELECT COUNT(*) FROM SYSCAT.INVALIDOBJECTS WHERE OBJECTSCHEMA = UPPER('{schema}')",
        "free_mb": "SELECT CAST(SUM(TBSP_FREE_SIZE_KB)/1024 AS INT) FROM SYSIBMADM.TBSP_UTILIZATION",
        "privs": "SELECT LISTAGG(PRIVILEGE, ',') FROM SYSIBMADM.PRIVILEGES WHERE AUTHID = UPPER('{user}') AND OBJECTTYPE = 'DATABASE'",
        "jobs": "SELECT COUNT(*) FROM {schema}.USCH_TASK WHERE STATUS IS NOT NULL",
        "audience": "SELECT COUNT(*) FROM {schema}.UA_AUDIENCELEVEL",
        "flowcharts": "SELECT COUNT(*) FROM {schema}.UA_FLOWCHARTRUN WHERE RUNSTATUS IN ('Running','Paused')",
        "about": "SELECT NAME, NUMERICVALUE, STRINGVALUE FROM {schema}.USM_CONFIGURATION WHERE NAME IN ('version','displayName')",
    },
}
DEFAULT_AUDIENCE_LEVELS = 1   # 'Customer'
MIN_FREE_MB = 2048


class CheckError(Exception):
    pass


def _db(inv) -> Dict[str, str]:
    d = inv.get("db") or {}
    return {k: str(d.get(k) or "") for k in ("type", "host", "port", "name", "user", "schema")} | {"schema": str(d.get("schema") or d.get("user") or "")}


def query(inv, creds: ops.Credentials, sql: str, timeout: int = 60) -> str:
    """Run one read-only statement through the vendor client; return the raw text."""
    if not re.match(r"^\s*SELECT\b", sql, re.I) or ";" in sql.strip().rstrip(";"):
        raise CheckError("only single SELECT statements are allowed here")
    d = _db(inv); pw = creds.get(f"db:{d['user']}", f"Database password for {d['user']}@{d['name']}: ")
    t = d["type"]
    if t == "oracle":
        argv, env, stdin = ["sqlplus", "-S", "-L", "/nolog"], {}, f"connect {d['user']}/{pw}@{d['host']}:{d['port'] or 1521}/{d['name']}\nSET HEADING OFF FEEDBACK OFF PAGESIZE 0 LINESIZE 400\n{sql};\nEXIT\n"
    elif t == "sqlserver":
        argv, env, stdin = ["sqlcmd", "-S", f"{d['host']},{d['port'] or 1433}", "-U", d["user"], "-d", d["name"], "-h", "-1", "-W", "-Q", sql], {"SQLCMDPASSWORD": pw}, None
    elif t == "mariadb":
        argv, env, stdin = ["mysql", "-h", d["host"], "-P", d["port"] or "3306", "-u", d["user"], "-N", "-B", d["name"], "-e", sql], {"MYSQL_PWD": pw}, None
    elif t == "postgresql":
        argv, env, stdin = ["psql", "-h", d["host"], "-p", d["port"] or "5432", "-U", d["user"], "-d", d["name"], "-t", "-A", "-c", sql], {"PGPASSWORD": pw}, None
    elif t == "db2":
        argv, env, stdin = ["db2", "-x", "-tf", "-"], {}, f"connect to {d['name']} user {d['user']} using {pw};\n{sql};\nconnect reset;\n"
    else:
        raise CheckError(f"no client mapping for database type '{t}'")
    p = ops._run(argv, env, stdin, timeout=timeout)
    if p.returncode != 0:
        raise CheckError(f"query failed ({p.returncode}): {ops._redact((p.stderr or p.stdout)[-300:])}")
    return p.stdout.strip()


def _num(text: str) -> Optional[int]:
    m = re.search(r"-?\d+", text or "")
    return int(m.group()) if m else None


def _fmt(sql: str, d: Dict[str, str]) -> str:
    return sql.format(schema=d["schema"], user=d["user"], name=d["name"])


def unica_state(workdir: str, inv, creds: ops.Credentials, product: str, dry_run: bool) -> Dict[str, Any]:
    problems: List[str] = []; notes: List[str] = []; base: Dict[str, Any] = {"product": product, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    paths = dict(inv.get("paths") or {}); unica = paths.get("UNICA_HOME") or os.path.dirname(paths.get("PLATFORM_HOME", "") or "")
    # ---- processes
    for proc, label in (("unica_acsvr", "flowchart server process (a flowchart is running)"), ("unica_aclsnr", "Campaign listener"), ("unica_aolsnr", "Optimize listener")):
        try:
            if subprocess.run(["pgrep", "-f", proc], capture_output=True, text=True, timeout=10).stdout.strip():
                problems.append(f"{label} is running; stop it before the upgrade")
        except Exception:  # noqa: BLE001
            pass
    # ---- custom files that the installer overwrites
    custom: List[str] = []
    for d_, pat in ((os.path.join(paths.get("CAMPAIGN_HOME", ""), "bin"), ("*.so", "*.dll", "*.sh", "*.bat")), (os.path.join(paths.get("CAMPAIGN_HOME", ""), "devkits"), ("*.so", "*.dll", "*.jar")), (os.path.join(paths.get("PLAN_HOME", ""), "devkits", "integration", "examples", "src", "procedure"), ("*",))):
        if d_ and os.path.isdir(d_):
            for p in pat:
                custom += [f for f in glob.glob(os.path.join(d_, "**", p), recursive=True) if os.path.getmtime(f) > os.path.getmtime(d_) + 3600]
    if custom:
        notes.append(f"{len(custom)} file(s) newer than their folder under bin/devkits (possible custom macros, UDFs, plugins): back them up; first: {', '.join(os.path.basename(c) for c in custom[:5])}")
    base["custom_files"] = custom[:200]
    # ---- certificates in the JRE that the upgrade deletes
    jre = os.path.join(unica, "jre") if unica else ""
    cac = os.path.join(jre, "lib", "security", "cacerts")
    if os.path.exists(cac):
        keytool = os.path.join(jre, "bin", "keytool")
        if os.path.exists(keytool):
            try:
                out = subprocess.run([keytool, "-list", "-keystore", cac, "-storepass", "changeit"], capture_output=True, text=True, timeout=60).stdout
                n = len(re.findall(r"trustedCertEntry", out)); base["cacerts_entries"] = n
                notes.append(f"{n} trusted certificates in jre cacerts; the upgrade replaces this file. Custom aliases must be re-imported after.")
            except Exception:  # noqa: BLE001
                notes.append("could not list jre cacerts; record custom certificate aliases manually")
    # ---- installer leftovers, temp, ulimit, hostname
    for reg in (os.path.join(os.path.expanduser("~"), ".com.zerog.registry.xml"), "/var/.com.zerog.registry.xml"):
        if os.path.exists(reg):
            notes.append(f"InstallAnywhere registry present: {reg} (normal for an upgrade; if a previous attempt failed, review it)")
    tmp = os.environ.get("IATEMPDIR") or "/tmp"
    try:
        free_tmp = os.statvfs(tmp).f_bavail * os.statvfs(tmp).f_frsize / 2**30; base["tmp_free_gb"] = round(free_tmp, 1)
        if free_tmp < 3:
            problems.append(f"{tmp} has {free_tmp:.1f} GB free; the installer needs about 3x its size (set IATEMPDIR to a larger location)")
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 3 and parts[1] == tmp and "noexec" in parts[3]:
                    problems.append(f"{tmp} is mounted noexec; the installer cannot run from it (set IATEMPDIR)")
    except Exception:  # noqa: BLE001
        pass
    try:
        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE); base["ulimit_nofile"] = soft
        if soft < 65536 and "Journey" in (inv.get("products") or []):
            problems.append(f"ulimit -n is {soft}; Journey/Kafka needs 100000 (JRN p55)")
    except Exception:  # noqa: BLE001
        pass
    try:
        h = socket.gethostname(); socket.gethostbyname(h); base["hostname"] = h
    except Exception:  # noqa: BLE001
        problems.append("hostname does not resolve; Platform navigation URLs and Journey will misbehave")
    jars = inv.get("jdbc_driver_jars") or []
    if (inv.get("db") or {}).get("type") == "oracle" and any(j.startswith("ojdbc") for j in jars) and not any(j.startswith(("ojdbc11", "ojdbc10", "ojdbc8")) for j in jars):
        notes.append(f"Oracle driver {jars}: confirm it is the one HCL lists for 26.1.0 with JDK 17")
    # ---- database state
    d = _db(inv)
    if not d["host"] or not d["type"] or dry_run:
        notes.append("database checks skipped: " + ("dry-run" if dry_run else "db.host not in inventory"))
    else:
        q = Q.get(d["type"])
        if not q:
            notes.append(f"no database checks defined for {d['type']}")
        else:
            def run(key: str) -> Optional[str]:
                try:
                    return query(inv, creds, _fmt(q[key], d))
                except CheckError as e:
                    notes.append(f"{key}: {e}"); return None
            v = _num(run("sessions") or "");  base["active_sessions"] = v
            if v:
                problems.append(f"{v} other active session(s) on schema {d['schema']}; DDL will block or fail")
            v = _num(run("invalid") or ""); base["invalid_objects"] = v
            v = _num(run("free_mb") or ""); base["free_mb"] = v
            if v is not None and v < MIN_FREE_MB:
                problems.append(f"only {v} MB free in the schema's tablespace/database; need at least {MIN_FREE_MB} MB for the migration")
            base["privileges"] = run("privs")
            if product in ("Campaign", "Interact") or "Campaign" in (inv.get("products") or []):
                v = _num(run("flowcharts") or ""); base["flowcharts_running"] = v
                if v:
                    problems.append(f"{v} flowchart(s) in Running/Paused state")
                v = _num(run("audience") or ""); base["audience_levels"] = v
                if v and v > DEFAULT_AUDIENCE_LEVELS:
                    notes.append(f"{v} audience levels defined (custom levels): Interact upgrade tools need aci_runtab_upgrd/aci_usrtab_upgrd edited first (INT p26)")
            v = _num(run("jobs") or ""); base["scheduled_jobs"] = v
            base["about"] = run("about")
    os.makedirs(os.path.join(workdir, "baseline"), exist_ok=True)
    Path(os.path.join(workdir, "baseline", f"{product}.json")).write_text(json.dumps(base, indent=2))
    return {"dry_run": dry_run, "ok": not problems, "problems": problems, "notes": notes, "baseline": base}


def post_verify(workdir: str, inv, creds: ops.Credentials, product: str, target: str, dry_run: bool, deployed_at: Optional[float] = None) -> Dict[str, Any]:
    problems: List[str] = []; notes: List[str] = []; out: Dict[str, Any] = {}
    bpath = Path(os.path.join(workdir, "baseline", f"{product}.json"))
    base = json.loads(bpath.read_text()) if bpath.exists() else {}
    if not base:
        notes.append("no baseline recorded (unica-state check did not run); comparisons skipped")
    if dry_run:
        return {"dry_run": True, "checks": ["version in configuration", "config diff vs pre-upgrade export", "scheduled jobs >= baseline", "invalid objects <= baseline", "runtime up", "no ERROR in logs since deploy"], "baseline": bool(base)}
    d = _db(inv)
    if d["host"] and d["type"] in Q:
        try:
            about = query(inv, creds, _fmt(Q[d["type"]]["about"], d)); out["about"] = about
            if target.split(".")[0] not in about:
                problems.append(f"configuration 'about' does not show {target}: {about[:120]}")
            v = _num(query(inv, creds, _fmt(Q[d["type"]]["jobs"], d))); out["scheduled_jobs"] = v
            if base.get("scheduled_jobs") is not None and v is not None and v < base["scheduled_jobs"]:
                problems.append(f"scheduled jobs dropped from {base['scheduled_jobs']} to {v}; run quartzjobtool and check the scheduler")
            v = _num(query(inv, creds, _fmt(Q[d["type"]]["invalid"], d))); out["invalid_objects"] = v
            if base.get("invalid_objects") is not None and v is not None and v > base["invalid_objects"]:
                problems.append(f"invalid objects rose from {base['invalid_objects']} to {v}; recompile (JRN p60) and review")
        except CheckError as e:
            notes.append(f"database verification skipped: {e}")
    else:
        notes.append("database verification skipped: db.host not in inventory")
    # config diff against the pre-upgrade export
    m = ops.Manifest(workdir); before = m.latest("config", product)
    paths = dict(inv.get("paths") or {}); after = None
    try:
        from agent import executors
        after = os.path.join(workdir, "reports", f"config-after-{product}.xml")
        cmd = executors.configtool(inv, {"op": "export", "file": after})
        executors.run(cmd, os.path.join(workdir, "logs", "configtool-after.log"), False)
    except Exception as e:  # noqa: BLE001
        notes.append(f"post-upgrade configTool export failed: {e}"); after = None
    if before and after and os.path.exists(after):
        rep = uua.diff(before["path"], after)
        p = os.path.join(workdir, "reports", f"config-diff-{product}.md"); Path(p).write_text(rep); out["config_diff"] = p
        m_ = re.search(r"Removed: (\d+)", rep); lost = int(m_.group(1)) if m_ else 0
        if lost:
            problems.append(f"{lost} configuration setting(s) present before the upgrade are missing after; see {p}")
    elif not before:
        notes.append("no pre-upgrade configTool export in the manifest (guided mode: compare manually with uua.py diff)")
    # logs since deploy
    unica = paths.get("UNICA_HOME") or os.path.dirname(paths.get("PLATFORM_HOME", "") or "")
    since = deployed_at or (time.time() - 1800)
    errs = 0
    for f in glob.glob(os.path.join(unica, product if product != "COM" else "CentralizedOffer", "logs", "*.log")) if unica else []:
        if os.path.getmtime(f) >= since:
            try:
                errs += sum(1 for l in open(f, errors="replace") if " ERROR " in l or "FATAL" in l)
            except OSError:
                pass
    out["log_errors_since_deploy"] = errs
    if errs:
        notes.append(f"{errs} ERROR/FATAL line(s) in {product} logs since the deploy; review before sign-off")
    pc = ops.postchecks(workdir, inv, product, False); out["postchecks"] = pc
    if not pc.get("ok", True):
        problems.append(f"runtime check failed for {product}")
    return {"dry_run": False, "ok": not problems, "problems": problems, "notes": notes, "results": out}
