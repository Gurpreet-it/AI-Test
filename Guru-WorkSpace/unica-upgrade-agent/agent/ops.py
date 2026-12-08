"""Operations the agent performs itself in full-automation mode.

Guardrails that apply to every operation here:
- Credentials are prompted with getpass at the moment of need, held in the process only, and
  passed to tools through environment variables or a 0600 parameter file that is deleted
  afterwards. They never appear in argv, logs, session.json or the audit.
- Every operation has a dry-run that prints what it would do.
- Backups are verified (file exists, size > 0, archive listing succeeds, checksum recorded)
  before the gate they satisfy is marked done. A backup manifest is written to the workdir.
- SQL comes only from knowledge/sql/<id>/<db>.sql. The agent cannot run free-form SQL, and
  it refuses when the documented statement does not exist for the customer's database.
- A STOP file in the workdir halts every operation before it starts.
- Every tool invocation has a timeout.
"""
from __future__ import annotations

import getpass
import glob
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
SQL_DIR = ROOT / "knowledge" / "sql"
TEMPLATES = ROOT / "knowledge" / "response_templates"


class OpError(Exception):
    pass


class Credentials:
    """In-memory credential store for one agent process."""

    def __init__(self, interactive: bool = True):
        self._store: Dict[str, str] = {}
        self.interactive = interactive

    def get(self, key: str, prompt: str) -> str:
        if key not in self._store:
            env_key = "UAGENT_PW_" + re.sub(r"[^A-Za-z0-9]", "_", key).upper()
            if os.environ.get(env_key):
                self._store[key] = os.environ[env_key]   # unattended QA runs only; set for one process, never in a profile
            elif not self.interactive:
                raise OpError(f"Credential '{key}' needed and no interactive terminal. Run from a terminal, or for unattended QA set {env_key} for this one process.")
            else:
                self._store[key] = getpass.getpass(prompt)
        return self._store[key]

    def set(self, key: str, value: str):   # used by tests and by vault plug-ins
        self._store[key] = value


def _db(inv) -> Dict[str, str]:
    d = inv.get("db") or {}
    return {"type": (d.get("type") or "").lower(), "host": d.get("host", ""), "port": str(d.get("port", "")),
            "name": d.get("name", ""), "user": d.get("user", ""), "schema": d.get("schema", "") or d.get("user", "")}


def _check_stop(workdir: str):
    if os.path.exists(os.path.join(workdir, "STOP")):
        raise OpError("STOP file present in workdir. Remove it to continue.")


def _run(argv: List[str], env: Optional[Dict[str, str]] = None, stdin: Optional[str] = None, timeout: int = 3600, cwd: Optional[str] = None) -> subprocess.CompletedProcess:
    e = dict(os.environ)
    if env:
        e.update(env)
    return subprocess.run(argv, env=e, input=stdin, capture_output=True, text=True, timeout=timeout, cwd=cwd)


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _free_bytes(path: str) -> int:
    st = os.statvfs(path if os.path.isdir(path) else os.path.dirname(path) or ".")
    return st.f_bavail * st.f_frsize


def _dir_size(path: str) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


# --------------------------------------------------------------------------- manifest
class Manifest:
    def __init__(self, workdir: str):
        self.path = os.path.join(workdir, "backups", "manifest.json")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.data = json.loads(Path(self.path).read_text()) if os.path.exists(self.path) else {"items": []}

    def add(self, kind: str, product: str, path: str, extra: Optional[Dict[str, Any]] = None):
        item = {"kind": kind, "product": product, "path": path, "size": os.path.getsize(path), "sha256": _sha256(path),
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **(extra or {})}
        self.data["items"].append(item)
        Path(self.path).write_text(json.dumps(self.data, indent=2))
        return item

    def latest(self, kind: str, product: str) -> Optional[Dict[str, Any]]:
        for it in reversed(self.data["items"]):
            if it["kind"] == kind and it["product"] == product:
                return it
        return None

    def verify(self, item: Dict[str, Any]) -> bool:
        return os.path.exists(item["path"]) and os.path.getsize(item["path"]) == item["size"] and _sha256(item["path"]) == item["sha256"]


# --------------------------------------------------------------------------- file backup / restore
def backup_files(workdir: str, product: str, paths: List[str], dry_run: bool) -> Dict[str, Any]:
    _check_stop(workdir)
    paths = [p for p in paths if p and os.path.exists(p)]
    if not paths:
        raise OpError("No existing paths to back up.")
    need = sum(_dir_size(p) if os.path.isdir(p) else os.path.getsize(p) for p in paths)
    dest_dir = os.path.join(workdir, "backups")
    os.makedirs(dest_dir, exist_ok=True)
    free = _free_bytes(dest_dir)
    if free < need * 1.2:
        raise OpError(f"Not enough free space for the file backup: need about {need // 2**20} MB plus margin, have {free // 2**20} MB under {dest_dir}.")
    dest = os.path.join(dest_dir, f"files-{product}-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz")
    if dry_run:
        return {"dry_run": True, "action": "tar.gz", "paths": paths, "dest": dest, "bytes": need}
    with tarfile.open(dest, "w:gz") as tar:
        for p in paths:
            tar.add(p, arcname=p.lstrip("/"))
    with tarfile.open(dest, "r:gz") as tar:   # verification: listing must succeed
        members = len(tar.getmembers())
    if members == 0 or os.path.getsize(dest) == 0:
        raise OpError("File backup produced an empty archive.")
    item = Manifest(workdir).add("files", product, dest, {"paths": paths, "members": members})
    return {"dry_run": False, "dest": dest, "members": members, "sha256": item["sha256"]}


def restore_files(workdir: str, product: str, dry_run: bool) -> Dict[str, Any]:
    _check_stop(workdir)
    m = Manifest(workdir)
    item = m.latest("files", product)
    if not item:
        raise OpError(f"No file backup recorded for {product}.")
    if not m.verify(item):
        raise OpError(f"File backup {item['path']} failed verification (size or checksum changed). Refusing to restore from it.")
    if dry_run:
        return {"dry_run": True, "action": "restore", "archive": item["path"], "paths": item["paths"]}
    allowed = [os.path.realpath(p) for p in item["paths"]]
    with tarfile.open(item["path"], "r:gz") as tar:
        for mem in tar.getmembers():
            dest = os.path.realpath(os.path.join("/", mem.name))
            if mem.issym() or mem.islnk() or not any(dest == a or dest.startswith(a + os.sep) for a in allowed):
                raise OpError(f"Archive member outside the restore paths or a link: {mem.name}. Refusing to restore.")
    for p in item["paths"]:
        if os.path.isdir(p):
            shutil.rmtree(p)
        elif os.path.exists(p):
            os.remove(p)
    with tarfile.open(item["path"], "r:gz") as tar:
        tar.extractall("/")
    return {"dry_run": False, "restored": item["paths"], "archive": item["path"]}


# --------------------------------------------------------------------------- database backup / restore
def _db_tool(db: str, action: str, inv, workdir: str, creds: Credentials, dest: str) -> (List[str], Dict[str, str], Optional[str], List[str]):
    """Returns argv, env, stdin, cleanup_files. Passwords go via env or a 0600 parfile, never argv."""
    d = _db(inv)
    cleanup: List[str] = []
    if db == "oracle":
        pw = creds.get(f"db:{d['user']}", f"Oracle password for {d['user']}@{d['name']}: ")
        conn = f"{d['user']}/{pw}@{d['host']}:{d['port'] or 1521}/{d['name']}"
        fd, par = tempfile.mkstemp(prefix="uagent-", suffix=".par", dir=workdir)
        os.chmod(par, 0o600); cleanup.append(par)
        dump = os.path.basename(dest)
        if action == "backup":
            body = f"userid={conn}\nschemas={d['schema']}\ndirectory=DATA_PUMP_DIR\ndumpfile={dump}\nlogfile={dump}.log\nreuse_dumpfiles=yes\n"
            tool = "expdp"
        else:
            body = f"userid={conn}\nschemas={d['schema']}\ndirectory=DATA_PUMP_DIR\ndumpfile={dump}\nlogfile={dump}.imp.log\ntable_exists_action=replace\n"
            tool = "impdp"
        os.write(fd, body.encode()); os.close(fd)
        return [tool, f"parfile={par}"], {}, None, cleanup
    if db == "sqlserver":
        pw = creds.get(f"db:{d['user']}", f"SQL Server password for {d['user']}: ")
        if action == "backup":
            q = f"BACKUP DATABASE [{d['name']}] TO DISK = N'{dest}' WITH INIT, CHECKSUM, STATS = 10"
        else:
            q = f"ALTER DATABASE [{d['name']}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; RESTORE DATABASE [{d['name']}] FROM DISK = N'{dest}' WITH REPLACE, CHECKSUM; ALTER DATABASE [{d['name']}] SET MULTI_USER"
        return ["sqlcmd", "-S", f"{d['host']},{d['port'] or 1433}", "-U", d["user"], "-b", "-Q", q], {"SQLCMDPASSWORD": pw}, None, cleanup
    if db == "mariadb":
        pw = creds.get(f"db:{d['user']}", f"MariaDB password for {d['user']}: ")
        if action == "backup":
            return ["mysqldump", "-h", d["host"], "-P", d["port"] or "3306", "-u", d["user"], "--single-transaction", "--routines", "--triggers", "--events", f"--result-file={dest}", d["name"]], {"MYSQL_PWD": pw}, None, cleanup
        return ["mysql", "-h", d["host"], "-P", d["port"] or "3306", "-u", d["user"], d["name"]], {"MYSQL_PWD": pw}, open(dest).read(), cleanup
    if db == "postgresql":
        pw = creds.get(f"db:{d['user']}", f"PostgreSQL password for {d['user']}: ")
        if action == "backup":
            return ["pg_dump", "-h", d["host"], "-p", d["port"] or "5432", "-U", d["user"], "-F", "c", "-f", dest, d["name"]], {"PGPASSWORD": pw}, None, cleanup
        return ["pg_restore", "-h", d["host"], "-p", d["port"] or "5432", "-U", d["user"], "-d", d["name"], "--clean", "--if-exists", dest], {"PGPASSWORD": pw}, None, cleanup
    if db == "db2":
        pw = creds.get(f"db:{d['user']}", f"DB2 password for {d['user']}: ")
        if action == "backup":
            script = f"connect to {d['name']} user {d['user']} using {pw}\nquiesce database immediate force connections\nconnect reset\nbackup database {d['name']} to {os.path.dirname(dest)} compress\nconnect to {d['name']} user {d['user']} using {pw}\nunquiesce database\nconnect reset\n"
        else:
            script = f"restore database {d['name']} from {os.path.dirname(dest)} replace existing\n"
        return ["db2", "-tvf", "-"], {}, script, cleanup
    raise OpError(f"Database backup is not implemented for '{db}'.")


def backup_db(workdir: str, product: str, inv, creds: Credentials, dry_run: bool) -> Dict[str, Any]:
    _check_stop(workdir)
    d = _db(inv)
    if not d["type"]:
        raise OpError("db.type missing in inventory.")
    dest_dir = os.path.join(workdir, "backups")
    os.makedirs(dest_dir, exist_ok=True)
    ext = {"oracle": "dmp", "sqlserver": "bak", "mariadb": "sql", "postgresql": "dump", "db2": "db2"}[d["type"]] if d["type"] in ("oracle", "sqlserver", "mariadb", "postgresql", "db2") else "bak"
    dest = os.path.join(dest_dir, f"db-{product}-{time.strftime('%Y%m%d-%H%M%S')}.{ext}")
    if dry_run:
        return {"dry_run": True, "tool": {"oracle": "expdp (parfile, DATA_PUMP_DIR)", "sqlserver": "sqlcmd BACKUP DATABASE ... WITH CHECKSUM", "mariadb": "mysqldump --single-transaction", "postgresql": "pg_dump -F c", "db2": "db2 backup database"}.get(d["type"]), "dest": dest,
                "note": "Oracle and SQL Server write the file on the DATABASE server; the agent records the path and verifies through the tool's exit status and log."}
    argv, env, stdin, cleanup = _db_tool(d["type"], "backup", inv, workdir, creds, dest)
    try:
        proc = _run(argv, env, stdin, timeout=6 * 3600)
    finally:
        for f in cleanup:
            try:
                os.remove(f)
            except OSError:
                pass
    log = os.path.join(dest_dir, os.path.basename(dest) + ".tool.log")
    Path(log).write_text(_redact(proc.stdout + proc.stderr))
    if proc.returncode != 0:
        raise OpError(f"Database backup tool exited {proc.returncode}. See {log}.")
    remote = d["type"] in ("oracle", "sqlserver") and not os.path.exists(dest)
    if remote:
        marker = dest + ".remote"
        Path(marker).write_text(json.dumps({"remote_path": dest, "server": d["host"], "exit": 0}))
        item = Manifest(workdir).add("db", product, marker, {"remote": True, "db": d["type"]})
    else:
        if not os.path.exists(dest) or os.path.getsize(dest) == 0:
            raise OpError("Database backup file missing or empty after the tool reported success.")
        item = Manifest(workdir).add("db", product, dest, {"remote": False, "db": d["type"]})
    return {"dry_run": False, "dest": dest, "remote": remote, "sha256": item["sha256"], "log": log}


def restore_db(workdir: str, product: str, inv, creds: Credentials, dry_run: bool) -> Dict[str, Any]:
    _check_stop(workdir)
    m = Manifest(workdir)
    item = m.latest("db", product)
    if not item:
        raise OpError(f"No database backup recorded for {product}.")
    if not m.verify(item):
        raise OpError("Backup record failed verification. Refusing to restore from it.")
    dest = json.loads(Path(item["path"]).read_text())["remote_path"] if item.get("remote") else item["path"]
    d = _db(inv)
    if dry_run:
        return {"dry_run": True, "action": "restore", "db": d["type"], "from": dest}
    argv, env, stdin, cleanup = _db_tool(d["type"], "restore", inv, workdir, creds, dest)
    try:
        proc = _run(argv, env, stdin, timeout=6 * 3600)
    finally:
        for f in cleanup:
            try:
                os.remove(f)
            except OSError:
                pass
    log = os.path.join(workdir, "backups", os.path.basename(dest) + ".restore.log")
    Path(log).write_text(_redact(proc.stdout + proc.stderr))
    if proc.returncode != 0:
        raise OpError(f"Restore tool exited {proc.returncode}. See {log}.")
    return {"dry_run": False, "restored_from": dest, "log": log}


def _redact(text: str) -> str:
    return re.sub(r"(?i)(password|passwd|pwd|using)\s*[=:]?\s*\S+", r"\1=***", text)


# --------------------------------------------------------------------------- app server
def appserver(workdir: str, inv, action: str, contexts: List[str], dry_run: bool, timeout: int = 600) -> Dict[str, Any]:
    """action: stop | start | undeploy | deploy. Tomcat: contexts are names like 'unica', 'Campaign'.
    Undeploy moves the context XML aside (keeps it under workdir/backups/contexts); deploy puts it back."""
    _check_stop(workdir)
    a = inv.get("app_server") or {}
    typ = (a.get("type") or "").lower()
    home = (inv.get("paths") or {}).get("APP_SERVER_HOME") or a.get("home") or ""
    if not home:
        raise OpError("APP_SERVER_HOME missing in inventory paths.")
    if typ == "tomcat":
        ctl = os.path.join(home, "bin", "shutdown.sh" if action == "stop" else "startup.sh")
        if os.name == "nt":
            ctl = ctl.replace(".sh", ".bat")
        cdir = os.path.join(home, "conf", "Catalina", "localhost")
        aside = os.path.join(workdir, "backups", "contexts")
        if action in ("stop", "start"):
            if dry_run:
                return {"dry_run": True, "command": ctl}
            proc = _run([ctl], timeout=timeout)
            if action == "stop":
                _wait_port(a.get("port") or 8080, open_expected=False, timeout=timeout)
            else:
                _wait_port(a.get("port") or 8080, open_expected=True, timeout=timeout)
            return {"dry_run": False, "exit": proc.returncode}
        if action == "undeploy":
            moves = [(os.path.join(cdir, f"{c}.xml"), os.path.join(aside, f"{c}.xml")) for c in contexts if os.path.exists(os.path.join(cdir, f"{c}.xml"))]
            if dry_run:
                return {"dry_run": True, "move": moves}
            os.makedirs(aside, exist_ok=True)
            for src, dst in moves:
                shutil.copy2(src, dst); os.remove(src)
            for c in contexts:   # also clear exploded webapp and work dir so the new WAR is used
                for p in (os.path.join(home, "webapps", c), os.path.join(home, "work", "Catalina", "localhost", c)):
                    if os.path.isdir(p):
                        shutil.rmtree(p)
            return {"dry_run": False, "moved": moves}
        if action == "deploy":
            moves = [(os.path.join(aside, f"{c}.xml"), os.path.join(cdir, f"{c}.xml")) for c in contexts if os.path.exists(os.path.join(aside, f"{c}.xml"))]
            if dry_run:
                return {"dry_run": True, "move": moves}
            for src, dst in moves:
                shutil.copy2(src, dst)
            return {"dry_run": False, "restored": moves}
    if typ == "jboss":
        cli = os.path.join(home, "bin", "jboss-cli.sh")
        if action == "stop":
            cmd = [cli, "--connect", "command=:shutdown"]
        elif action == "start":
            cmd = [os.path.join(home, "bin", "standalone.sh")]
        elif action == "undeploy":
            cmd = [cli, "--connect", "--commands=" + ",".join(f"undeploy {c}.war --keep-content" for c in contexts)]
        else:
            cmd = [cli, "--connect", "--commands=" + ",".join(f"deploy --name={c}.war" for c in contexts)]
        if dry_run:
            return {"dry_run": True, "command": cmd}
        proc = _run(cmd, timeout=timeout)
        return {"dry_run": False, "exit": proc.returncode, "out": _redact(proc.stdout[-2000:])}
    raise OpError(f"App server '{typ}' is not supported for automation (WebSphere/WebLogic are not in the 26.1 matrix).")


def _wait_port(port, open_expected: bool, timeout: int):
    end = time.time() + timeout
    while time.time() < end:
        s = socket.socket(); s.settimeout(2)
        try:
            s.connect(("127.0.0.1", int(port))); ok = True
        except OSError:
            ok = False
        finally:
            s.close()
        if ok == open_expected:
            return
        time.sleep(3)
    raise OpError(f"Port {port} did not become {'open' if open_expected else 'closed'} within {timeout}s.")


# --------------------------------------------------------------------------- silent install
def template_variant(inv) -> str:
    return f"{_db(inv)['type'] or 'db'}.{((inv.get('app_server') or {}).get('type') or 'app').lower()}"


def find_template(inv, name: str) -> Optional[Path]:
    """<name>.<db>.<appserver>.properties first, then <name>.properties."""
    stem = name[:-len(".properties")]
    for cand in (TEMPLATES / f"{stem}.{template_variant(inv)}.properties", TEMPLATES / name):
        if cand.exists():
            return cand
    return None


def build_response_files(workdir: str, inv, product: str, creds: Credentials, dry_run: bool) -> Dict[str, Any]:
    """Render response files from knowledge/response_templates, keyed by product, database and app server
    (<Product>.<db>.<appserver>.properties) with a fallback to <Product>.properties."""
    _check_stop(workdir)
    tpl_suite = find_template(inv, "installer.properties")
    tpl_prod = find_template(inv, f"{product}.properties")
    if not tpl_suite or not tpl_prod:
        raise OpError(f"No response-file template for {product} ({template_variant(inv)}). Run the installer once in console mode through the agent; it records the template automatically.")
    d = _db(inv)
    vals = {"UNICA_HOME": os.path.dirname((inv.get("paths") or {}).get("PLATFORM_HOME", "")), "PRODUCT_HOME": (inv.get("paths") or {}).get(f"{product.upper()}_HOME", ""),
            "DB_TYPE": d["type"], "DB_HOST": d["host"], "DB_PORT": d["port"], "DB_NAME": d["name"], "DB_USER": d["user"],
            "APP_SERVER": (inv.get("app_server") or {}).get("type", ""), "DOMAIN": inv.get("domain", ""), "HOST": socket.gethostname(), "HTTP_PORT": str((inv.get("app_server") or {}).get("port", "")),}
    out_dir = os.path.join(workdir, "run", "response"); os.makedirs(out_dir, exist_ok=True)
    rendered = []
    for tpl, outname in ((tpl_suite, "installer.properties"), (tpl_prod, f"installer_{product}.properties")):
        text = tpl.read_text()
        missing = [m for m in re.findall(r"\{\{(\w+)\}\}", text) if m not in vals and m != "DB_PASSWORD"]
        if missing:
            raise OpError(f"Template {tpl.name} needs inventory values: {', '.join(sorted(set(missing)))}")
        for k, v in vals.items():
            text = text.replace("{{" + k + "}}", v)
        if "{{DB_PASSWORD}}" in text:
            if dry_run:
                text = text.replace("{{DB_PASSWORD}}", "***")
            else:
                text = text.replace("{{DB_PASSWORD}}", creds.get(f"db:{d['user']}", f"Database password for {d['user']}: "))
        dest = os.path.join(out_dir, outname)
        if not dry_run:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600); os.write(fd, text.encode()); os.close(fd)
        rendered.append(dest)
    return {"dry_run": dry_run, "files": rendered, "note": "Files are mode 600 and deleted after the installer run."}


PLACEHOLDER_VALUES = ("UNICA_HOME", "PRODUCT_HOME", "DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "APP_SERVER", "DOMAIN", "HOST", "HTTP_PORT")


def templatise_recorded(workdir: str, inv, product: str, recorded: str) -> Dict[str, Any]:
    """Turn a response file recorded by the installer (-r) into reusable templates: passwords blanked to
    {{DB_PASSWORD}}, environment values replaced with placeholders. Saves installer.properties and
    <Product>.properties under knowledge/response_templates unless real ones already exist. Deletes the recording."""
    if not os.path.exists(recorded):
        return {"recorded": False}
    d = _db(inv); paths = dict(inv.get("paths") or {})
    unica = os.path.dirname(paths.get("PLATFORM_HOME", "") or ""); prod_home = paths.get(f"{product.upper()}_HOME", "")
    repl = [(prod_home, "{{PRODUCT_HOME}}"), (unica, "{{UNICA_HOME}}"), (d["host"], "{{DB_HOST}}"), (d["name"], "{{DB_NAME}}"), (d["user"], "{{DB_USER}}"),
            (socket.gethostname(), "{{HOST}}"), (str((inv.get("app_server") or {}).get("port") or ""), "{{HTTP_PORT}}")]
    lines_out: List[str] = []
    for line in open(recorded, errors="replace").read().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            if "PASSWORD" in k.upper() or "PASSWD" in k.upper():
                v = "{{DB_PASSWORD}}" if v.strip() else ""
            else:
                for old, new in repl:
                    if old and len(old) > 2 and old in v:
                        v = v.replace(old, new)
            line = f"{k}={v}"
        lines_out.append(line)
    text = "# Recorded by the Unica Upgrade Agent from a console-mode run; environment values are placeholders.\n" + "\n".join(lines_out) + "\n"
    TEMPLATES.mkdir(parents=True, exist_ok=True)
    saved = []
    v = template_variant(inv)
    for stem in ("installer", product):
        for name in (f"{stem}.{v}.properties", f"{stem}.properties"):
            dest = TEMPLATES / name
            if not dest.exists() or "PLACEHOLDER" in dest.read_text():
                dest.write_text(text); os.chmod(dest, 0o600); saved.append(str(dest))
    try:
        os.remove(recorded)
    except OSError:
        pass
    return {"recorded": True, "saved": saved, "note": "Silent mode is now available for this product. Review the template once; it contains no passwords."}


def cleanup_response_files(workdir: str):
    d = os.path.join(workdir, "run", "response")
    if os.path.isdir(d):
        shutil.rmtree(d)


# --------------------------------------------------------------------------- SQL runner
def sql_available(sql_id: str, dbtype: str) -> Optional[Path]:
    p = SQL_DIR / sql_id / f"{dbtype}.sql"
    return p if p.exists() else None


def run_sql(workdir: str, inv, sql_id: str, creds: Credentials, dry_run: bool, params: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Run a documented statement set from knowledge/sql. Refuses if not documented for this DB."""
    _check_stop(workdir)
    d = _db(inv)
    path = sql_available(sql_id, d["type"])
    if not path:
        raise OpError(f"HCL documents '{sql_id}' only for: {', '.join(p.stem for p in (SQL_DIR / sql_id).glob('*.sql')) or 'no database'}. Not documented for {d['type'] or 'unknown'}; do not adapt it without product confirmation.")
    sql = path.read_text()
    meta = json.loads((SQL_DIR / sql_id / "meta.json").read_text()) if (SQL_DIR / sql_id / "meta.json").exists() else {}
    for k, v in (params or {}).items():
        sql = sql.replace("{{" + k + "}}", v)
    unresolved = re.findall(r"\{\{(\w+)\}\}", sql)
    if unresolved:
        raise OpError(f"SQL needs parameters: {', '.join(sorted(set(unresolved)))} (pass --arg name=value).")
    if dry_run:
        return {"dry_run": True, "sql_id": sql_id, "db": d["type"], "source": meta.get("source"), "statements": sql}
    pw = creds.get(f"db:{d['user']}", f"Database password for {d['user']}: ")
    if d["type"] == "oracle":
        argv, env, stdin = ["sqlplus", "-S", "-L", "/nolog"], {}, f"connect {d['user']}/{pw}@{d['host']}:{d['port'] or 1521}/{d['name']}\nWHENEVER SQLERROR EXIT SQL.SQLCODE\nSET SQLBLANKLINES ON\n{sql}\nEXIT\n"
    elif d["type"] == "sqlserver":
        argv, env, stdin = ["sqlcmd", "-S", f"{d['host']},{d['port'] or 1433}", "-U", d["user"], "-d", d["name"], "-b", "-i", "/dev/stdin"], {"SQLCMDPASSWORD": pw}, sql
    elif d["type"] == "mariadb":
        argv, env, stdin = ["mysql", "-h", d["host"], "-P", d["port"] or "3306", "-u", d["user"], d["name"]], {"MYSQL_PWD": pw}, sql
    elif d["type"] == "postgresql":
        argv, env, stdin = ["psql", "-h", d["host"], "-p", d["port"] or "5432", "-U", d["user"], "-d", d["name"], "-v", "ON_ERROR_STOP=1"], {"PGPASSWORD": pw}, sql
    elif d["type"] == "db2":
        argv, env, stdin = ["db2", "-tvf", "-"], {}, f"connect to {d['name']} user {d['user']} using {pw}\n{sql}\nconnect reset\n"
    else:
        raise OpError(f"No SQL client mapping for {d['type']}.")
    proc = _run(argv, env, stdin, timeout=3600)
    log = os.path.join(workdir, "logs", f"sql-{sql_id}.log"); os.makedirs(os.path.dirname(log), exist_ok=True)
    Path(log).write_text(_redact(proc.stdout + proc.stderr))
    if proc.returncode != 0:
        raise OpError(f"SQL '{sql_id}' failed (exit {proc.returncode}). See {log}.")
    return {"dry_run": False, "sql_id": sql_id, "log": log}


# --------------------------------------------------------------------------- post-checks
def http_check(url: str, expect: int = 200, timeout: int = 20, must_contain: Optional[str] = None) -> Dict[str, Any]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:   # noqa: S310 (local URLs from inventory)
            body = r.read(200000).decode("utf-8", "replace")
            ok = r.status == expect and (must_contain is None or must_contain in body)
            return {"url": url, "status": r.status, "ok": ok}
    except Exception as e:  # noqa: BLE001
        return {"url": url, "ok": False, "error": str(e)[:200]}


def postchecks(workdir: str, inv, product: str, dry_run: bool) -> Dict[str, Any]:
    """Health checks per product. Any failed check makes the step fail."""
    _check_stop(workdir)
    a = inv.get("app_server") or {}
    base = inv.get("base_url") or f"http://{socket.gethostname()}:{a.get('port') or 8080}"
    checks = {
        "Platform": [(f"{base}/unica/jsp/login.jsp", 200, None)],
        "Campaign": [(f"{base}/Campaign/jsp/campaign_login.jsp", 200, None)],
        "Interact": [(f"{base}/interact/jsp/admin.jsp", 200, None)],
        "Journey": [(f"{base}/journey/", 200, None)],
        "Plan": [(f"{base}/plan/affiniumplan.jsp", 200, None)],
        "COM": [(f"{base}/Offer/", 200, None)],
    }.get(product, [])
    log_patterns = {"Platform": "*/Platform/logs/*.log", "Campaign": "*/Campaign/logs/*.log", "Interact": "*/Interact/logs/*.log", "Journey": "*/Journeys/*/logs/*.log", "Plan": "*/Plan/logs/*.log"}
    if dry_run:
        return {"dry_run": True, "http": [c[0] for c in checks], "logs": log_patterns.get(product)}
    results = [http_check(u, e, must_contain=m) for u, e, m in checks]
    unica_home = os.path.dirname((inv.get("paths") or {}).get("PLATFORM_HOME", "") or "")
    from engine import uua  # local import to keep ops standalone
    files = sorted(glob.glob(os.path.join(unica_home, log_patterns.get(product, "nothing"))), key=os.path.getmtime)[-3:] if unica_home else []
    report = uua.logscan(files) if files else ""
    hits = report.count("| HIGH") + report.count("| CRITICAL")
    ok = all(r["ok"] for r in results) and hits == 0
    out = {"dry_run": False, "http": results, "logscan_high_hits": hits, "ok": ok}
    if report:
        p = os.path.join(workdir, "reports", f"postcheck-{product}.md"); os.makedirs(os.path.dirname(p), exist_ok=True)
        Path(p).write_text(report); out["report"] = p
    return out
