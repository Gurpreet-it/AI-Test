"""Build the plan as a dependency graph from the inventory and the knowledge files.

Deterministic. Routes come from upgrade_paths.json (suite) or products.json (per product);
conflicts from conflicts.json; operations from automation.json. Nothing is inferred.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from engine import uua  # noqa: E402
from agent.model import Step, Operation  # noqa: E402
from agent import inventory as inventory_mod  # noqa: E402

KB = ROOT / "knowledge"


def load(name: str) -> Dict[str, Any]:
    return json.loads((KB / name).read_text(encoding="utf-8"))


def knowledge_version() -> str:
    h = hashlib.sha256()
    for f in sorted(KB.rglob("*")):
        if f.is_file():
            h.update(f.read_bytes())
    return h.hexdigest()[:12]


def sid(prefix: str, text: str) -> str:
    return f"{prefix}-{hashlib.sha1(text.encode()).hexdigest()[:6]}"


def _src(rule: Dict[str, Any], default: str = "") -> str:
    s = rule.get("src", default); p = rule.get("p", "")
    def one(a, b):
        return f"{a} p{b}" if b not in ("", 0, None) else str(a)
    if isinstance(s, list):
        pl = p if isinstance(p, list) else [p] * len(s)
        return ", ".join(one(a, b) for a, b in zip(s, pl))
    return one(s, p)


def _db(inv) -> str:
    return ((inv.get("db") or {}).get("type") or "").lower()


def _when(cond: str, inv: Dict[str, Any], product: str) -> Tuple[bool, Optional[str]]:
    """(applies, note). Unknown feature flags apply, with a note for the operator."""
    if not cond:
        return True, None
    src = inv.get("source_version", "")
    if cond.startswith("db:"):
        return _db(inv) == cond[3:], None
    if cond.startswith("source_in:"):
        wanted = [v.strip() for v in cond[len("source_in:"):].split(",")]
        if product == "Journey" and inv.get("journey_version"):
            src = inv["journey_version"]
        return any(uua.vtuple(src)[: len(uua.vtuple(w))] == uua.vtuple(w) for w in wanted), None
    if cond == "source_before_12.0":
        return uua.vcmp(src, "12.0") < 0, None
    if cond == "manual_db_setup":
        return bool(inv.get("manual_db_setup")), None
    flags = {f.lower() for f in (inv.get("features_in_use") or [])} | {f.lower() for f in (inv.get("integrations") or [])}
    mapping = {"cdm_integration": {"cdm", "maxaicdm", "maxai cdm"}, "campaign_integration": {"campaign"}, "ssl_gskit": {"gskit"},
               "custom_audience_levels": {"custom audience levels", "custom_audience_levels"}, "campaign_pdk_plugins": {"pdk", "validation plugins"}}
    if cond in mapping:
        if not flags:
            return True, "Condition could not be checked from the inventory; skip if not applicable."
        return bool(flags & mapping[cond]), None
    return True, None


def _route_for(product: str, pdef: Dict[str, Any], inv: Dict[str, Any]) -> Dict[str, Any]:
    policy = pdef.get("route_policy", "suite")
    src = inv.get("source_version", "")
    if policy == "none":
        r = pdef["no_path_reason"]
        return {"policy": "none", "text": r["text"], "source": _src(r)}
    if policy == "suite" or pdef.get("routes", {}).get("same_as_suite"):
        rule, source, _ = uua.find_route(inv)
        if rule is None:
            return {"policy": policy, "error": source}
        if rule == "cloud":
            return {"policy": policy, "method": "Fast Upgrade (on-prem to cloud-native)", "options": [{"name": "Cloud", "hops": [{"to": inv.get("target_version"), "method": "Fast Upgrade"}]}], "source": "WEB-PATHS"}
        return {"policy": policy, "label": rule["label"], "options": rule["options"], "source": "WEB-PATHS" if policy == "suite" else _src(pdef["routes"], pdef.get("guide", ""))}
    r = pdef["routes"]
    out = {"policy": "own", "source": _src(r, pdef.get("guide", ""))}
    if "min_base_by_db" in r:
        db = _db(inv); jv = inv.get("journey_version") or src; minv = r["min_base_by_db"].get(db)
        if minv is None:
            out["error"] = f"No minimum base version documented for database '{db or 'unknown'}'."
        elif uua.vcmp(jv, minv) < 0 and not any(uua.vtuple(jv)[:2] == uua.vtuple(a)[:2] for a in r.get("also_allowed", [])):
            out["error"] = f"Journey {jv} is below the documented minimum {minv} for {db}. No in-place route."
        else:
            out["method"] = r["method"]; out["then"] = r.get("then", "")
            out["options"] = [{"name": "In-place", "hops": [{"to": inv.get("target_version"), "method": "In-place upgrade"}]}]
        return out
    if "from" in r:
        matched = None
        for label, opts in r["from"].items():
            lab = label.replace(".x", "")
            if uua.vtuple(src)[: len(uua.vtuple(lab))] == uua.vtuple(lab):
                matched = (label, opts)
        if matched:
            out["label"] = matched[0]
            out["options"] = [{"name": o, "hops": [{"to": inv.get("target_version"), "method": "Fast Upgrade" if "Fast Upgrade" in o.split("then")[0] else "In-place upgrade"}]} for o in matched[1]]
        else:
            out["error"] = f"No documented route from {src} for this product. " + str(r.get("no_row_for") or r.get("below_26.1") or r.get("below_12.1.8") or "")
        return out
    return out


def _operation_for(step_id: str, kind: str, executor: Optional[str], auto_map: Dict[str, Any], tool_classes: Dict[str, str], full: bool, inv, product: str = "") -> Tuple[Optional[Operation], str, Optional[str]]:
    """Return (operation, mode, replacement_text)."""
    a = auto_map.get(step_id)
    if full and a and not (kind == "destructive" and a["class"] != "schema"):
        return Operation(a["op"], a["class"], a.get("args", {})), "auto", a.get("text")
    if executor:
        return Operation(f"tool:{executor}", tool_classes.get(executor, "control"), {"product": product} if executor == "unica_installer" else {}), "guided", None
    return None, "guided", None


def build_plan(inv: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Step]]:
    inv = inventory_mod.normalize(inv)
    problems = inventory_mod.validate(inv)
    if problems:
        raise ValueError("Inventory is not usable:\n- " + "\n- ".join(problems))
    prods = load("products.json"); auto = load("automation.json")
    full = inv.get("automation") == "full"
    tool_classes = auto.get("tool_classes", {})
    products = list(inv.get("products", []))
    if "Platform" not in products:
        products.insert(0, "Platform")
    order = [p for p in prods["install_order"]["order"] if p in products]
    unknown = [p for p in products if p not in prods["products"]]
    steps: List[Step] = []
    routes: Dict[str, Any] = {}

    def add(st: Step) -> Step:
        steps.append(st); return st

    def mk(step_id, product, kind, text, source, hop="", executor=None, needs=None, status="pending"):
        op, mode, txt = _operation_for(step_id, kind, executor, auto["steps"], tool_classes, full, inv, product)
        st = Step(step_id, product, kind, (txt + " [source: " + source + "]") if txt else text, source, mode=mode, operation=op, needs=list(needs or []), hop=hop, status=status)
        if op and kind == "destructive":
            st.notes.append("Schema change. Runs only if allow_schema_execution is on, after two approvals and verified backups.")
        elif kind == "destructive":
            st.notes.append("Shown only. The agent never runs DESTRUCTIVE steps.")
        return add(st)

    # Suite gates
    sw = prods["suite_wide"]
    g_lic = mk("suite-licence", "Suite", "gate", sw["licensing"]["text"], _src(sw["licensing"]))
    g_jre = mk("suite-jre", "Suite", "gate", sw["jre_backup"]["text"], _src(sw["jre_backup"]))
    g_user = mk("suite-user", "Suite", "gate", sw["same_unix_user"]["text"], _src(sw["same_unix_user"]))
    g_resp = mk("suite-respfiles", "Suite", "gate", sw["old_response_files"]["text"], _src(sw["old_response_files"]))
    g_jvm = mk("suite-jvm", "Suite", "gate", sw["maxpermsize"]["text"], _src(sw["maxpermsize"]))
    suite_gates = [g_lic.id, g_jre.id, g_user.id, g_resp.id, g_jvm.id]
    osf = (inv.get("os") or {}).get("family", "")
    if osf == "aix":
        suite_gates.append(mk("suite-aix", "Suite", "manual", sw["aix_slibclean"]["text"], _src(sw["aix_slibclean"])).id)
    if osf == "windows":
        suite_gates.append(mk("suite-win", "Suite", "manual", sw["windows_launch"]["text"], _src(sw["windows_launch"])).id)

    # Engine blockers and conflicts
    blockers = []
    for f in uua.assess(inv):
        if full and ("No confirmed backup" in f["message"] or "Configuration not exported" in f["message"]):
            continue   # the agent performs these as verified backup steps in full mode
        if "licence based" in f["message"]:
            continue   # covered by the suite-licence gate
        if f["severity"] == "BLOCKER":
            blockers.append(mk(sid("blocker", f["message"]), f["area"], "info", "BLOCKER: " + f["message"], "engine assess", status="blocked").id)
        elif f["severity"] in ("HIGH", "MEDIUM") and f["area"].split(" ")[0] in ("JDK", "App", "Database", "OS"):
            # environment findings become gates: the environment must be fixed (or the deviation accepted and recorded) before the route is decided
            blockers.append(mk(sid("env", f["message"]), f["area"], "gate", f"{f['severity']} environment finding: {f['message']} Fix the environment, or record why the deviation is accepted and who accepted it.", "engine assess / WEB-MATRIX").id)
    for c in uua.applicable_conflicts(inv):
        mk(f"conflict-{c['id']}", c.get("applies_if_product", "Suite"), "conflict", f"DOC CONFLICT {c['id']}: {c['summary']} ACTION: {c['action']}", _src(c), status="blocked")

    fu_common_ids: List[str] = []
    last_of: Dict[str, str] = {}

    for p in order:
        pdef = prods["products"][p]; guide = pdef.get("guide", "")
        route = _route_for(p, pdef, inv); routes[p] = route
        dep_needs = suite_gates + blockers + [last_of[d] for d in pdef.get("depends_on", []) if d in last_of]
        if route.get("policy") == "none":
            mk(f"{p.lower()}-nopath", p, "info", f"{pdef['name']}: NO DOCUMENTED UPGRADE PATH. {route['text']}", route["source"], status="blocked")
            for r in pdef.get("risks", []):
                mk(f"{p.lower()}-risk-{r['kind'].lower()}", p, "info", f"{r['kind']}: {r['text']}", _src(r, guide))
            continue
        if route.get("error"):
            mk(f"{p.lower()}-noroute", p, "info", f"{pdef['name']}: {route['error']} Contact Unica support.", route.get("source", guide), status="blocked")
            continue
        opts = route.get("options", [])
        txt = " | ".join(f"{o['name']}: " + " -> ".join(f"{h['method']} to {h['to']}" for h in o["hops"]) for o in opts)
        rkind = "decision" if len(opts) > 1 else "info"
        rt = mk(f"{p.lower()}-route", p, rkind, f"Route for {pdef['name']} from {inv.get('source_version')}" + (f" ({route.get('label')})" if route.get("label") else "") + f": {txt}. " + ("Choose with 'decide'; the other branch is skipped. Gates are never skipped." if rkind == "decision" else ""), route.get("source", ""), needs=dep_needs)
        if rkind == "info":
            rt.status = "done"; rt.notes.append("Single documented route; no decision needed.")
        method = inv.get("upgrade_method", "ask")
        if rkind == "decision" and method in ("in_place", "fast_upgrade"):
            want = "In-place" if method == "in_place" else "Fast Upgrade"
            if any(want in o["hops"][0]["method"] for o in opts):
                rt.status = "done"; rt.notes.append(f"decided from inventory UPGRADE_METHOD={method}: {want} to {inv.get('target_version')} (change with 'reset' then 'decide')")
                rt.text += f" Decided from inventory: {want}."
                route["decided"] = method
            else:
                rt.notes.append(f"inventory UPGRADE_METHOD={method} is not a documented route for this product; decide manually")
        elif rkind == "info" and method in ("in_place", "fast_upgrade"):
            want = "In-place" if method == "in_place" else "Fast Upgrade"
            if not any(want in o["hops"][0]["method"] for o in opts):
                rt.notes.append(f"inventory UPGRADE_METHOD={method} ignored: the only documented route for this product is {txt}")
        prev = rt.id
        if pdef.get("requires_same_release"):
            r = pdef["requires_same_release"]
            prev = mk(f"{p.lower()}-samerelease", p, "gate", r["text"], _src(r, guide), needs=[prev]).id
        chain_head = prev
        fu_possible = any("Fast Upgrade" in h["method"] for o in opts for h in o["hops"])
        ip_possible = any("In-place" in h["method"] for o in opts for h in o["hops"]) or not fu_possible
        ends: List[str] = []
        if pdef.get("in_place") and ip_possible:
            prev = chain_head
            for s in pdef["in_place"]["steps"]:
                ok, note = _when(s.get("when", ""), inv, p)
                if not ok:
                    continue
                if s.get("executor") == "unica_installer":
                    us = add(Step(f"{s['id']}-unica-state", p, "verify", f"Unica state check for {pdef['name']} (read-only): no flowchart or listener running, no other active sessions on the schema, free space in the schema, migration privileges, invalid-object and scheduled-job baseline, custom audience levels, custom files in bin/devkits, certificates in the JRE, installer temp space, ulimit, hostname. Records the baseline the post-upgrade verification compares against. Needs the database password (prompted); skips database checks if db.host is not in the inventory and says so.", "agent", mode="auto", operation=Operation("unica_state", "check", {"product": p}), needs=[prev], hop="in_place"))
                    prev = us.id
                    pf = add(Step(f"{s['id']}-preflight", p, "verify", f"Pre-flight for the {pdef['name']} installer (read-only): install user owns the directories, installer present and executable, free disk, JAVA_HOME is a JDK 17, app server stopped and WAR undeployed, listener stopped, database host reachable. No approval needed; fails the plan here with a plain list of what to fix.", "agent", mode="auto", operation=Operation("preflight", "check", {"product": p}), needs=[prev], hop="in_place"))
                    prev = pf.id
                    rc = add(Step(f"{s['id']}-respcheck", p, "verify", f"Validate the installer input for {pdef['name']}: console mode needs nothing; silent mode needs response files that exist, are mode 600, point at the existing install directory and have no empty password keys. Runs without approval; fails the plan here instead of inside the installer.", "agent", mode="auto", operation=Operation("validate_response_files", "check", {"product": p}), needs=[prev], hop="in_place"))
                    prev = rc.id
                st = mk(s["id"], p, s["type"], s["text"], _src(s, guide), hop="in_place", executor=s.get("executor"), needs=[prev])
                if note:
                    st.notes.append(note)
                prev = st.id
            if any(x.get("executor") == "unica_installer" for x in pdef["in_place"]["steps"]):
                pv = add(Step(f"{p.lower()}-postverify", p, "verify", f"Post-upgrade verification for {pdef['name']}: version in the configuration equals {inv.get('target_version')}, configuration diff against the pre-upgrade export (lost settings fail), scheduled jobs not fewer than the baseline, invalid objects not more than the baseline, runtime responds, ERROR lines in the product logs since the deploy are reported. Fails the plan on a problem.", "agent", mode="auto", operation=Operation("post_verify", "check", {"product": p}), needs=[prev], hop="in_place"))
                prev = pv.id
            ends.append(prev)
        if pdef.get("fast_upgrade") and fu_possible:
            if not fu_common_ids:
                for c in prods["fast_upgrade_common"]["steps"]:
                    cs = mk(c["id"], "Suite", c["type"], c["text"], _src(c, "FU"), hop="fast_upgrade", needs=suite_gates)
                    cs.notes.append("Applies only if a Fast Upgrade route is chosen."); fu_common_ids.append(cs.id)
            prev = chain_head
            for i, s in enumerate(pdef["fast_upgrade"]["steps"]):
                needs = [prev] + (fu_common_ids if i == 0 else [])
                st = mk(s["id"], p, s["type"], s["text"], _src(s, "FU"), hop="fast_upgrade", executor=s.get("executor"), needs=needs)
                if s.get("args"):
                    st.operation = st.operation or Operation(f"tool:{s.get('executor')}", tool_classes.get(s.get("executor"), "control"), {})
                    st.operation.args.update(s["args"])
                st.notes.append("Applies only if the Fast Upgrade route is chosen for this product.")
                prev = st.id
            ends.append(prev)
        if route.get("decided"):
            drop = "fast_upgrade" if route["decided"] == "in_place" else "in_place"
            for st in steps:
                if st.product == p and st.hop == drop and st.kind != "gate" and st.status == "pending":
                    st.status = "skipped"; st.notes.append(f"skipped: route decided from inventory ({route['decided']})")
        if not ends:
            for n in pdef.get("notes", []):
                mk(sid(f"{p.lower()}-note", n["text"]), p, "info", n["text"], _src(n, guide))
            last_of[p] = chain_head
        else:
            # a join node so dependants wait for whichever branch was taken
            join = mk(f"{p.lower()}-complete", p, "verify", f"{pdef['name']} upgrade complete: all steps of the chosen route recorded. Record this after the product's verify step.", "agent", needs=ends)
            last_of[p] = join.id
        for d in pdef.get("doc_defects", []):
            mk(sid(f"{p.lower()}-defect", d["text"]), p, "info", f"DOC DEFECT: {d['text']}", _src(d, guide))
        for r in pdef.get("risks", []):
            mk(f"{p.lower()}-risk-{r['kind'].lower()}", p, "info", f"{r['kind']}: {r['text']}", _src(r, guide))

    for p in unknown:
        mk(f"{p.lower()}-unknown", p, "info", f"Product '{p}' is not in the knowledge base. No steps planned.", "inventory", status="blocked")

    if fu_common_ids and not any(st.hop == "fast_upgrade" and st.product != "Suite" and st.status == "pending" for st in steps):
        for st in steps:
            if st.id in fu_common_ids and st.status == "pending":
                st.status = "skipped"; st.notes.append("skipped: no product uses Fast Upgrade (decided from inventory)")
    tails = list(last_of.values())
    if ((inv.get("app_server") or {}).get("type") or "") == "tomcat":
        mk("suite-reencrypt", "Suite", "manual", sw["tomcat_reencrypt"]["text"], _src(sw["tomcat_reencrypt"]), needs=tails)
    mk("suite-browser", "Suite", "info", sw["browser_origin_clusters"]["text"], _src(sw["browser_origin_clusters"]))
    mk("suite-final-verify", "Suite", "verify", "Final post-upgrade validation for every product and integration, then sign-off.", "engine", needs=tails + (["suite-reencrypt"] if any(s.id == "suite-reencrypt" for s in steps) else []))
    return routes, steps


def rollback_steps(session_steps: List[Step], failed: Step, auto: Dict[str, Any]) -> List[Step]:
    touched: List[str] = []
    for st in session_steps:
        if st.operation and st.operation.cls in ("install", "schema") and st.status in ("done", "failed") and st.product not in touched and st.product not in ("Suite", "Rollback"):
            touched.append(st.product)
        if st.id == failed.id:
            break
    if not touched:
        touched = [failed.product]
    contexts = [c for p in touched for c in auto["contexts"].get(p, [])]
    out: List[Step] = []; prev = None
    for r in auto["rollback"]["steps"]:
        args = dict(r.get("args", {}))
        if r["op"] in ("restore_files", "restore_db"):
            args["products"] = touched
        if r["op"] == "deploy_and_check":
            args.update({"product": touched[0], "contexts": contexts})
        if r["op"] == "incident_report":
            args["failed_step"] = failed.id
        st = Step(r["id"], "Rollback", "execute", r["text"] + f" Products: {', '.join(touched)}.", "automation.json", mode="auto", operation=Operation(r["op"], r["class"], args), needs=[prev] if prev else [])
        out.append(st); prev = st.id
    return out
