"""Normalise and validate an inventory before planning.

The collectors produce well-formed JSON, but inventories are also edited by hand.
Planning on a malformed inventory must fail with a clear message, never a traceback.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

VERSION_RE = re.compile(r"^\d+(\.\d+){1,3}$")
KNOWN_DB = {"oracle", "sqlserver", "db2", "mariadb", "postgresql", "onedb", ""}
KNOWN_APP = {"tomcat", "jboss", "websphere", "weblogic", ""}
KNOWN_OS = {"rhel", "sles", "aix", "windows", "linux", ""}
LIST_KEYS = ("products", "features_in_use", "integrations", "partitions", "jdbc_driver_jars")
DICT_KEYS = ("os", "app_server", "db", "paths", "gates")
STR_KEYS = ("customer_ref", "environment", "target_version", "source_version", "deployment_target", "journey_version")


def normalize(inv: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(inv or {})
    for k in STR_KEYS:
        v = out.get(k)
        out[k] = "" if v is None else str(v).strip()
    for k in LIST_KEYS:
        v = out.get(k)
        if v is None or v == "":
            out[k] = []
        elif isinstance(v, str):
            out[k] = [x.strip() for x in v.split(",") if x.strip()]
        else:
            out[k] = [str(x).strip() for x in v if str(x).strip()]
    for k in DICT_KEYS:
        v = out.get(k)
        out[k] = dict(v) if isinstance(v, dict) else {}
    for sub, key in (("os", "family"), ("app_server", "type"), ("db", "type")):
        out[sub][key] = str(out[sub].get(key) or "").strip().lower()
        out[sub]["version"] = str(out[sub].get("version") or "").strip()
    out["paths"] = {k: ("" if v is None else str(v)) for k, v in out["paths"].items()}
    out["deployment_target"] = out["deployment_target"] or "on_prem"
    out["target_version"] = out["target_version"] or "26.1.0"
    out["automation"] = (out.get("automation") or "guided").strip().lower()
    out["upgrade_method"] = (out.get("upgrade_method") or "ask").strip().lower().replace("-", "_").replace(" ", "_")
    out["install_mode"] = (out.get("install_mode") or ("silent" if out["automation"] == "full" else "console")).strip().lower()
    for k in ("host", "port", "name", "user", "schema"):
        out["db"][k] = str(out["db"].get(k) or "").strip()
    out["app_server"]["port"] = str(out["app_server"].get("port") or "").strip()
    # de-duplicate products, keep order
    seen, prods = set(), []
    for p in out["products"]:
        if p not in seen:
            seen.add(p); prods.append(p)
    out["products"] = prods
    return out


def validate(inv: Dict[str, Any]) -> List[str]:
    """Return a list of problems. Empty list means the inventory is usable."""
    e: List[str] = []
    if not inv["source_version"]:
        e.append("source_version is required (for example 12.1.4).")
    elif not VERSION_RE.match(inv["source_version"]):
        e.append(f"source_version '{inv['source_version']}' is not a version number.")
    if not VERSION_RE.match(inv["target_version"]):
        e.append(f"target_version '{inv['target_version']}' is not a version number.")
    if not inv["products"]:
        e.append("products is empty. List the installed Unica products.")
    if inv["upgrade_method"] not in ("ask", "in_place", "fast_upgrade"):
        e.append("upgrade_method must be ask, in_place or fast_upgrade.")
    if inv["install_mode"] not in ("console", "silent"):
        e.append("install_mode must be 'console' or 'silent'.")
    if inv["automation"] == "full" and inv["install_mode"] != "silent":
        e.append("automation=full requires install_mode=silent (the agent cannot answer console prompts).")
    if inv["automation"] not in ("guided", "full"):
        e.append("automation must be 'guided' or 'full'.")
    if inv["automation"] == "full":
        for k in ("host", "name", "user"):
            if not inv["db"].get(k):
                e.append(f"automation=full needs db.{k} (host, name/SID, user) for backups and SQL. Passwords are prompted, never stored.")
        if not (inv["paths"].get("APP_SERVER_HOME")):
            e.append("automation=full needs paths.APP_SERVER_HOME to stop, undeploy, deploy and start the app server.")
        if inv["app_server"]["type"] in ("websphere", "weblogic"):
            e.append("automation=full is not available for WebSphere/WebLogic (not in the 26.1 matrix); use guided mode for the app-server migration.")
    if inv["deployment_target"] not in ("on_prem", "cloud_native"):
        e.append("deployment_target must be on_prem or cloud_native.")
    if inv["db"]["type"] not in KNOWN_DB:
        e.append(f"db.type '{inv['db']['type']}' is not a known database (oracle, sqlserver, db2, mariadb, postgresql, onedb).")
    if inv["app_server"]["type"] not in KNOWN_APP:
        e.append(f"app_server.type '{inv['app_server']['type']}' is not known (tomcat, jboss, websphere, weblogic).")
    if inv["os"]["family"] not in KNOWN_OS:
        e.append(f"os.family '{inv['os']['family']}' is not known (rhel, sles, aix, windows).")
    if "Journey" in inv["products"] and inv["journey_version"] and not VERSION_RE.match(inv["journey_version"]):
        e.append(f"journey_version '{inv['journey_version']}' is not a version number.")
    for k, v in inv.items():
        if any(s in k.lower() for s in ("password", "passwd", "secret", "token")) and v:
            e.append(f"inventory contains a credential-like key '{k}'. Remove it; the agent never needs credentials.")
    return e
