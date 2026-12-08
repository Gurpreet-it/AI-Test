"""Executor adapters.

Each adapter builds a command from the inventory, supports dry-run, and runs the
tool attached to the operator's terminal (stdin inherited) so interactive tools
prompt the operator directly. The agent never supplies passwords.

Rules:
- Only binaries in the allow-list below are ever executed.
- Paths come from the inventory; the agent does not search the filesystem.
- Response files for silent installs are the operator's responsibility; the agent
  refuses to run a silent install if the response file is world-readable.
- Every run writes stdout/stderr to the session's logs directory and the audit log.
"""
from __future__ import annotations

import os
import shlex
import stat
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional


@dataclass
class Command:
    argv: List[str]
    cwd: Optional[str] = None
    interactive: bool = True
    checkpoint: str = ""          # what to back up / verify before running
    rollback: str = ""            # how to go back if it fails
    needs: List[str] = None       # inventory keys required
    env: Optional[Dict[str, str]] = None  # extra environment for the tool (never credentials)
    post_logs: List[str] = None   # glob patterns of the tool's own logs to scan after a run

    def text(self) -> str:
        return " ".join(shlex.quote(a) for a in self.argv)


class ExecutorError(Exception):
    pass


def _home(inv: Dict[str, Any], key: str) -> str:
    paths = inv.get("paths") or {}
    v = paths.get(key) or inv.get(key) or inv.get(key.lower())
    if not v:
        raise ExecutorError(f"Inventory does not provide {key}. Set it in inventory.conf.")
    return v


def _script(base: str, rel: str) -> str:
    return os.path.join(base, rel + (".bat" if os.name == "nt" else ".sh"))


def validate_response_file(path: str, inv: Dict[str, Any]) -> List[str]:
    """Checks a silent-install response file WITHOUT echoing it. Returns problems."""
    problems: List[str] = []
    try:
        lines = open(path, errors="replace").read().splitlines()
    except OSError as e:
        return [f"cannot read: {e}"]
    kv = {}
    for ln in lines:
        if "=" in ln and not ln.lstrip().startswith("#"):
            k, v = ln.split("=", 1); kv[k.strip()] = v.strip()
    install_dir = kv.get("USER_INSTALL_DIR", "")
    if not install_dir:
        problems.append("USER_INSTALL_DIR is missing; the installer would prompt or default, which is not acceptable in silent mode.")
    paths = inv.get("paths") or {}
    homes = [v for v in paths.values() if v]
    if install_dir and homes and not any(install_dir.rstrip("/\\") == h.rstrip("/\\") or h.startswith(install_dir.rstrip("/\\")) for h in homes):
        problems.append(f"USER_INSTALL_DIR '{install_dir}' does not match any inventory path; an upgrade must target the existing install directory.")
    empties = [k for k, v in kv.items() if "PASSWORD" in k.upper() and not v]
    if empties:
        problems.append("password keys are empty: " + ", ".join(empties) + ". The installer will fail or prompt. Fill them and chmod 600; delete the file after the run.")
    return problems


def unica_installer(inv: Dict[str, Any], args: Dict[str, Any]) -> Command:
    installer_dir = args.get("installer_dir") or _home(inv, "INSTALLER_DIR")
    mode = args.get("mode") or inv.get("install_mode") or "console"
    files = sorted(f for f in os.listdir(installer_dir) if f.lower().startswith("hcl_unica_installer"))
    if not files:
        raise ExecutorError(f"No HCL_Unica_Installer* file in {installer_dir}.")
    pref = [".exe"] if os.name == "nt" else [".bin", ".sh"]
    ranked = sorted(files, key=lambda f: next((i for i, e in enumerate(pref) if f.lower().endswith(e)), len(pref)))
    exe = os.path.join(installer_dir, ranked[0])
    argv = [exe]
    if mode == "silent":
        rf = args.get("response_file") or os.path.join(inv.get("_response_dir", installer_dir), "installer.properties")
        if not os.path.exists(rf):
            raise ExecutorError(f"Silent mode requires a response file: {rf}")
        if os.name != "nt" and (os.stat(rf).st_mode & (stat.S_IROTH | stat.S_IWOTH)):
            raise ExecutorError(f"Response file {rf} is world-readable. It contains credentials. chmod 600 it first.")
        for problem in validate_response_file(rf, inv):
            raise ExecutorError(f"Response file {rf}: {problem}")
        argv += ["-i", "silent", "-f", rf]
    else:
        argv += ["-i", "console"]
        rec = args.get("record_to")
        if rec:
            argv += ["-r", rec]     # InstallAnywhere records the answers of this run as a response file
    unica_home = os.path.dirname((inv.get("paths") or {}).get("PLATFORM_HOME", "") or "")
    return Command(argv, cwd=installer_dir, interactive=True, post_logs=[os.path.join(unica_home, "HCL_Unica_Installer_Install*.log"), os.path.join(unica_home, "*", "*_Install*.log")] if unica_home else [],
                   checkpoint="Full backup of UNICA_HOME, system table databases and configTool export; all services stopped; WARs undeployed.",
                   rollback="Restore UNICA_HOME and databases from the backup. The installer has no undo.",
                   needs=["INSTALLER_DIR"])


def configtool(inv: Dict[str, Any], args: Dict[str, Any]) -> Command:
    """configTool wrapper. ops: export (-x), import-vp (-vp, upgrade-safe), import (-i), version, import-dt."""
    base = _home(inv, "PLATFORM_HOME")
    d = os.path.join(base, "tools", "bin")
    exe = _script(d, "configTool")
    op = args.get("op", "export")
    product = args.get("product", "Platform")
    about = {"Platform": "Affinium|Manager|about", "Campaign": "Affinium|Campaign|about", "Interact": "Affinium|interact|about", "Plan": "Affinium|Plan|about", "Journey": "Affinium|Journey|about", "COM": "Affinium|Offer|about"}
    if op == "export":
        out = args.get("file") or f"config_export_{product}.xml"
        argv = [exe, "-x", "-p", args.get("path", "Affinium"), "-f", out]; rollback = "Read-only export."
    elif op == "import-vp":
        if not args.get("file"):
            raise ExecutorError("import-vp needs --arg file=<xml> (and optionally path=<Affinium|...>). Files and order are in the Fast Upgrade Guide for your base version.")
        argv = [exe, "-vp", "-p", args.get("path", "Affinium"), "-f", args["file"]]; rollback = "Re-import the configTool export taken before the upgrade."
    elif op == "import":
        if not args.get("file"):
            raise ExecutorError("import needs --arg file=<xml>.")
        argv = [exe, "-i", "-p", args.get("path", "Affinium"), "-f", args["file"]] + (["-o"] if args.get("overwrite") else []); rollback = "Re-import the pre-upgrade export."
    elif op == "version":
        path = about.get(product)
        if not path:
            raise ExecutorError(f"No about-path known for {product}.")
        f = args.get("file") or f"{product}_about_26.1.0.xml"
        if args.get("phase", "export") == "export":
            argv = [exe, "-x", "-p", path, "-f", f]; rollback = "Read-only export (run this on the clean environment BEFORE the data import)."
        else:
            argv = [exe, "-i", "-o", "-p", path.rsplit("|", 1)[0], "-f", f]; rollback = "Re-import the pre-upgrade export of the same node."
    elif op == "import-dt":
        dt = _home(inv, "INTERACTDT_HOME")
        argv = [exe, "-i", "-p", "Affinium", "-f", os.path.join(dt, "conf", "interactDT_configuration.xml")]; rollback = "configTool -d the InteractDT node."
    else:
        raise ExecutorError(f"unknown configtool op '{op}'")
    return Command(argv, cwd=d, interactive=True, checkpoint="configTool export of the whole Affinium tree taken (usm_configuration tables backed up).", rollback=rollback, needs=["PLATFORM_HOME"])


def umodbsetup(inv: Dict[str, Any], args: Dict[str, Any]) -> Command:
    base = _home(inv, "PLAN_HOME")
    d = os.path.join(base, "tools", "bin")
    argv = [_script(d, "umodbsetup"), "-t", "upgrade", "-L", args.get("locale", "en_US"), "-l", args.get("loglevel", "medium")]
    if args.get("base"):
        argv += ["-f", "-b", args["base"]]
    if args.get("scripts_only"):
        argv += ["-m"]
    return Command(argv, cwd=d, interactive=True, checkpoint="Plan system tables backed up; umo_jdbc.properties and setenv configured.",
                   rollback="Restore Plan system tables. After a failed run, rerun with --arg base=<version>.", needs=["PLAN_HOME"])


def quartzjobtool(inv: Dict[str, Any], args: Dict[str, Any]) -> Command:
    base = _home(inv, "PLATFORM_HOME")
    return Command([_script(os.path.join(base, "tools", "bin"), "quartzjobtool")], cwd=os.path.join(base, "tools", "bin"),
                   interactive=True, checkpoint="Platform DB backup taken (same backup as the upgrade).",
                   rollback="Re-runnable; restore Platform DB if scheduler tables are corrupted.", needs=["PLATFORM_HOME"])


def ac_preupgrade(inv: Dict[str, Any], args: Dict[str, Any]) -> Command:
    base = _home(inv, "CAMPAIGN_HOME")
    d = os.path.join(base, "tools", "upgrade")
    return Command([_script(d, "preUpgradeTool")], cwd=d, interactive=True,
                   checkpoint="Campaign DB backup; Campaign undeployed.", rollback="Read-only check; nothing to roll back.", needs=["CAMPAIGN_HOME"])


def ac_upgrade_tool(inv: Dict[str, Any], args: Dict[str, Any]) -> Command:
    base = _home(inv, "CAMPAIGN_HOME")
    d = os.path.join(base, "tools", "upgrade")
    env = None
    if args.get("fast_upgrade"):
        fv = args.get("fast_upgrade_version")
        if not fv:
            raise ExecutorError("Fast Upgrade run of acUpgradeTool needs --arg fast_upgrade_version=<pattern> (10.1.x, 11.0.x, 11.0.1.x, 11.1.x, 12.1.x). No value is documented for 12.0.x.")
        env = {"JAVA_OPTIONS": f"-DFAST_UPGRADE_VERSION={fv}"}
    return Command([_script(d, "acUpgradeTool")], cwd=d, interactive=True, env=env, post_logs=[os.path.join(base, "logs", "ac_upgrade.log")],
                   checkpoint="Campaign system tables backed up; pre-upgrade check clean; logs/ac_upgrade.log location known.",
                   rollback="Restore Campaign system tables from backup. acUpgradeTool is not re-runnable on a half-upgraded schema.", needs=["CAMPAIGN_HOME"])


def segment_upgrade_tool(inv: Dict[str, Any], args: Dict[str, Any]) -> Command:
    base = _home(inv, "CAMPAIGN_HOME")
    d = os.path.join(base, "tools", "upgrade")
    return Command([_script(d, "segmentUpgradeTool")], cwd=d, interactive=True,
                   checkpoint="Campaign DB backup.", rollback="Restore Campaign system tables.", needs=["CAMPAIGN_HOME"])


def aci_upgrade_tool(inv: Dict[str, Any], args: Dict[str, Any]) -> Command:
    base = _home(inv, "INTERACTDT_HOME")
    d = os.path.join(base, "interactDT", "tools", "upgrade")
    if not os.path.isdir(d):
        d = os.path.join(base, "tools", "upgrade")
    return Command([_script(d, "aciUpgradeTool")], cwd=d, interactive=True, post_logs=[os.path.join(d, "logs", "aci_upgrade.log")],
                   checkpoint="Campaign system tables backed up; setenv configured; target app server running; DB client on PATH. Run once per partition.",
                   rollback="Restore Campaign system tables.", needs=["INTERACTDT_HOME"])


def aci_upgrade_tool_rt(inv: Dict[str, Any], args: Dict[str, Any]) -> Command:
    base = _home(inv, "INTERACT_HOME")
    d = os.path.join(base, "tools", "upgrade")
    which = args.get("tool", "aciUpgradeTool_runtab")
    if which not in ("aciUpgradeTool_runtab", "aciUpgradeTool_lrntab", "aciUpgradeTool_crhtab", "aciUpgradeTool_usrtab"):
        raise ExecutorError("tool must be one of runtab, lrntab, crhtab, usrtab")
    return Command([_script(d, which)], cwd=d, interactive=True, post_logs=[os.path.join(d, "logs", "aci_upgrade.log")],
                   checkpoint="Interact runtime tables backed up; interact_old_configuration.xml will be written to tools/upgrade/conf. Run once per server group.",
                   rollback="Restore runtime tables; restore interact_configuration.xml from backup.", needs=["INTERACT_HOME"])


def helm_upgrade(inv: Dict[str, Any], args: Dict[str, Any]) -> Command:
    rel = args.get("release") or _home(inv, "HELM_RELEASE")
    chart = args.get("chart") or _home(inv, "HELM_CHART")
    values = args.get("values") or _home(inv, "HELM_VALUES")
    argv = ["helm", "upgrade", rel, chart, "-f", values, "--atomic", "--timeout", args.get("timeout", "20m")]
    if args.get("namespace"):
        argv += ["-n", args["namespace"]]
    return Command(argv, interactive=False,
                   checkpoint="helm history recorded; DB and volume backup taken (agent recommendation, not in the CDP guide).",
                   rollback=f"helm rollback {rel} <previous-revision> (--atomic auto-rolls back a failed upgrade).", needs=["HELM_RELEASE", "HELM_CHART", "HELM_VALUES"])


REGISTRY: Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], Command]] = {
    "unica_installer": unica_installer,
    "quartzjobtool": quartzjobtool,
    "ac_preupgrade": ac_preupgrade,
    "ac_upgrade_tool": ac_upgrade_tool,
    "segment_upgrade_tool": segment_upgrade_tool,
    "aci_upgrade_tool": aci_upgrade_tool,
    "aci_upgrade_tool_rt": aci_upgrade_tool_rt,
    "helm_upgrade": helm_upgrade,
    "configtool": configtool,
    "umodbsetup": umodbsetup,
}

ALLOWED_BASENAMES = {"quartzjobtool", "configTool", "umodbsetup", "preUpgradeTool", "acUpgradeTool", "segmentUpgradeTool", "aciUpgradeTool",
                     "aciUpgradeTool_runtab", "aciUpgradeTool_lrntab", "aciUpgradeTool_crhtab", "aciUpgradeTool_usrtab", "helm"}


def allowed(cmd: Command) -> bool:
    base = os.path.basename(cmd.argv[0])
    stem = base.split(".")[0]
    return stem in ALLOWED_BASENAMES or base.lower().startswith("hcl_unica_installer")


class PtyBridge:
    """Runs an interactive tool under a pseudo-terminal; the UI reads the output buffer and writes keystrokes."""

    def __init__(self):
        import threading
        self.buf = bytearray(); self.lock = threading.Lock(); self.master = None; self.proc = None; self.done = False; self.exit_code = None

    def write(self, text: str):
        if self.master is not None and not self.done:
            os.write(self.master, text.encode())

    def read(self, offset: int) -> (bytes, int):
        with self.lock:
            return bytes(self.buf[offset:]), len(self.buf)

    def spawn(self, argv, cwd, env, log):
        import pty, select, threading
        self.master, slave = pty.openpty()
        self.proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave, close_fds=True, preexec_fn=os.setsid)
        os.close(slave)

        def pump():
            while True:
                try:
                    r, _, _ = select.select([self.master], [], [], 0.5)
                    if r:
                        data = os.read(self.master, 4096)
                        if not data:
                            break
                        with self.lock:
                            self.buf += data
                        log.write(data.decode(errors="replace")); log.flush()
                except OSError:
                    break
                if self.proc.poll() is not None and not r:
                    break
            self.exit_code = self.proc.wait(); self.done = True
            try:
                os.close(self.master)
            except OSError:
                pass
        t = threading.Thread(target=pump, daemon=True); t.start(); t.join()
        return self.exit_code


def run(cmd: Command, log_path: str, dry_run: bool, bridge: Optional["PtyBridge"] = None) -> Dict[str, Any]:
    if not allowed(cmd):
        raise ExecutorError(f"Refusing to run non-allow-listed binary: {cmd.argv[0]}")
    if dry_run:
        return {"dry_run": True, "command": cmd.text(), "cwd": cmd.cwd, "checkpoint": cmd.checkpoint, "rollback": cmd.rollback}
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "a") as log:
        log.write(f"$ {cmd.text()}\n")
        log.flush()
        env = None
        if cmd.env:
            env = dict(os.environ); env.update(cmd.env)
        if cmd.interactive and bridge is not None:
            rc = bridge.spawn(cmd.argv, cmd.cwd, env, log)   # prompts answered from the UI terminal
        elif cmd.interactive:
            # Operator sees and answers the tool's prompts; output is teed by the tool itself.
            rc = subprocess.call(cmd.argv, cwd=cmd.cwd, env=env)
            log.write(f"[exit {rc}] (interactive run; see the tool's own log for details)\n")
        else:
            proc = subprocess.run(cmd.argv, cwd=cmd.cwd, capture_output=True, text=True, env=env)
            log.write(proc.stdout)
            log.write(proc.stderr)
            rc = proc.returncode
    return {"dry_run": False, "command": cmd.text(), "exit_code": rc, "log": log_path}
