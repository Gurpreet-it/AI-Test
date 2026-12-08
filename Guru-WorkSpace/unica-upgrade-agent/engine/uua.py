#!/usr/bin/env python3
"""
Unica Upgrade Assistant (uua) - fully offline, no LLM, Python standard library only.

Commands
  assess   inventory.json            -> gap and risk report against the compatibility matrix
  plan     inventory.json            -> upgrade route + runbook (markdown)
  logscan  <logfile> [<logfile>...]  -> known-issue matches with line numbers and fixes
  diff     before.xml after.xml      -> configTool export comparison (secrets masked)

Design rules
  * Read-only. Never connects to a DB or app server, never runs installers.
  * Never guesses. If the knowledge files are PLACEHOLDER, checks report UNVERIFIED.
  * Never prints secrets. Values of keys that look like passwords/tokens are masked.
"""
import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

KB = Path(__file__).resolve().parent.parent / "knowledge"
SECRET_KEY = re.compile(r"(password|passwd|pwd|secret|token|apikey|api_key)", re.I)


# ----------------------------------------------------------------- helpers
def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        sys.exit(f"ERROR: file not found: {path}")
    except json.JSONDecodeError as e:
        sys.exit(f"ERROR: invalid JSON in {path}: {e}")


def vtuple(v):
    """'11.1.0.2' -> (11, 1, 0, 2). Non-numeric parts are dropped."""
    return tuple(int(p) for p in re.findall(r"\d+", str(v))) or (0,)


def vcmp(a, b):
    ta, tb = vtuple(a), vtuple(b)
    n = max(len(ta), len(tb))
    ta, tb = ta + (0,) * (n - len(ta)), tb + (0,) * (n - len(tb))
    return (ta > tb) - (ta < tb)


def version_supported(actual, supported_list):
    """Matrix entries can be exact ('9.0.80'), a family prefix ('9.0') or a range ('9.0.0-9.0.99')."""
    for s in supported_list:
        if "-" in s:
            lo, hi = s.split("-", 1)
            if vcmp(actual, lo) >= 0 and vcmp(actual, hi) <= 0:
                return True
        elif vtuple(actual)[: len(vtuple(s))] == vtuple(s):
            return True
    return False


def write_or_print(text, out):
    if out:
        Path(out).write_text(text, encoding="utf-8")
        print(f"Wrote {out}")
    else:
        print(text)


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


# ----------------------------------------------------------------- assess
def in_range(v, lo, hi_excl):
    return vcmp(v, lo) >= 0 and vcmp(v, hi_excl) < 0


def check_version(add, area, actual, supported, recommended, target):
    """Strict match first; same major.minor with a different patch is MEDIUM, not HIGH."""
    if not actual or actual == "NOT_DETECTED":
        add("HIGH", area, "Version not known. Set it in inventory.conf.")
        return
    if version_supported(actual, supported):
        if recommended and not version_supported(actual, recommended):
            add("LOW", area, f"'{actual}' is supported but not a recommended version for {target} "
                             f"(recommended: {', '.join(recommended)}). Recommended versions stay supported for the full service life.")
        return
    mm = vtuple(actual)[:2]
    if any(vtuple(s)[:2] == mm for s in supported):
        add("MEDIUM", area, f"'{actual}' differs in patch level from the listed version(s) {', '.join(supported)}. Confirm with support.")
    else:
        add("HIGH", area, f"'{actual}' is not in the {target} matrix. Supported: {', '.join(supported)}.")


def assess(inv):
    target = inv.get("target_version", "")
    src = inv.get("source_version", "")
    products = inv.get("products", [])
    mx = load_json(KB / "compatibility_matrix.json")["targets"].get(target)
    findings = []

    def add(sev, area, msg):
        findings.append({"severity": sev, "area": area, "message": msg})

    # ---- gates
    g = inv.get("gates", {})
    if not g.get("backup_done"):
        add("BLOCKER", "Gate", "No confirmed backup of the installation, partitions folders and system tables.")
    if not g.get("config_exported"):
        add("BLOCKER", "Gate", "Configuration not exported with configTool. Export to XML and record the file location.")
    if not g.get("preupgrade_tool_clean"):
        add("HIGH", "Gate", "Pre-upgrade checks not done or not clean (preUpgradeTool for in-place; constraint and index verification after DB migration for Fast Upgrade).")
    if target.startswith("26.") and not g.get("licenses_ready"):
        add("BLOCKER", "Gate", "26.1.0 products are licence based. Get HCL Licensing portal access via HCL Unica Sales and configure licences before starting.")
    if not g.get("qa_rehearsal_planned"):
        add("HIGH", "Gate", "HCL requires the upgrade to be executed, verified and tested on QA before production.")

    # ---- inventory completeness
    for key in ("source_version", "target_version"):
        if not inv.get(key):
            add("BLOCKER", "Inventory", f"'{key}' missing.")
    if "Campaign" in products and not inv.get("campaign_configuration_xml_found"):
        add("MEDIUM", "Inventory", "campaign_configuration.xml not found under CAMPAIGN_HOME/conf on this host.")
    if not inv.get("jdbc_driver_jars"):
        add("MEDIUM", "Inventory", "No JDBC driver JAR found. HCL does not ship drivers; the customer must procure them.")
    if len(inv.get("partitions", [])) > 1:
        add("MEDIUM", "Scope", f"{len(inv['partitions'])} partitions. Each partition folder must be backed up, copied and upgraded.")
    if inv.get("listener_clustered"):
        add("MEDIUM", "Scope", "Clustered listener. Every node must be stopped, upgraded and verified.")

    # ---- product rules (26.1 only)
    if target == "26.1.0":
        pr = load_json(KB / "product_rules.json")
        for p in products:
            for dep in pr["dependencies"].get(p, []):
                if dep not in products:
                    add("HIGH", "Dependencies", f"{p} requires {dep}, which is not in the product list.")
            if p in pr["product_notes"]:
                add("INFO", p, pr["product_notes"][p])
        if src and vcmp(src, pr["fast_upgrade_min_version"]) < 0:
            add("BLOCKER", "Route", f"Source {src} is below 10.1. No 26.1.0 route is documented. Contact Unica support.")
        new_here = [p for p in products if p in pr["new_products_clean_install_after_fast_upgrade"] and p != "Journey"]
        if new_here:
            add("INFO", "Sequencing", "If these are being added as new products, Fast Upgrade the base suite first, then clean-install: " + ", ".join(new_here))
        for c in applicable_conflicts(inv):
            add("DOC CONFLICT", c["id"], f"{c['summary']} Action: {c['action']}")
        det = pr.get("product_rules_internal", {}).get("Detect")
        if det and "Detect" in products:
            add("HIGH", "Detect", det + " [internal source]")
        if "Journey" in products and not inv.get("journey_version"):
            add("HIGH", "Journey", "Journey version unknown. The Journey route depends on it.")

    # ---- matrix
    if not mx:
        add("UNVERIFIED", "Matrix", f"No compatibility data for target '{target}'.")
    else:
        comps = mx["components"]

        def comp(name):
            c = comps.get(name, {})
            if not str(c.get("status", "")).startswith("VERIFIED"):
                add("UNVERIFIED", name, f"Not checked. {c.get('notes', 'No data loaded.')}")
                return None
            return c

        c = comp("os")
        if c:
            fam = inv.get("os", {}).get("family", "").lower()
            if fam not in c["supported"]:
                add("HIGH", "OS", f"OS family '{fam or 'unknown'}' not in the {target} matrix ({', '.join(c['supported'])}).")
            else:
                check_version(add, f"OS ({fam})", inv["os"].get("version", ""), c["supported"][fam], c["recommended"].get(fam, []), target)
        c = comp("app_server")
        if c:
            t = inv.get("app_server", {}).get("type", "").lower()
            if t not in c["supported"]:
                add("BLOCKER", "App server", f"'{t or 'unknown'}' is not in the {target} matrix. Supported: "
                    + ", ".join(f"{k} {'/'.join(v)}" for k, v in c["supported"].items())
                    + ". The clean 26.1.0 environment must move to a supported app server; plan JNDI, datasource, SSO and deployment rework.")
            else:
                check_version(add, f"App server ({t})", inv["app_server"].get("version", ""), c["supported"][t], c["recommended"].get(t, []), target)
            if t != "tomcat" and "tomcat" in c["supported"] and vtuple(c["supported"]["tomcat"][0])[0] >= 10:
                add("INFO", "App server", "If moving to Tomcat 10.1, custom web extensions built on javax.servlet will need migration to jakarta.* (Tomcat 10 namespace change).")
        c = comp("db_system_tables")
        if c:
            d = inv.get("db", {}).get("type", "").lower()
            if d not in c["supported"]:
                add("HIGH", "Database", f"System tables DB '{d or 'unknown'}' not in the {target} matrix.")
            else:
                check_version(add, f"Database ({d})", inv["db"].get("version", ""), c["supported"][d], c["recommended"].get(d, []), target)
        c = comp("jdk")
        if c:
            check_version(add, "JDK", inv.get("jdk", {}).get("version", ""), c["supported"]["any"], [], target)
            if c.get("status") == "VERIFIED_FROM_INTERNAL":
                add("INFO", "JDK", "JDK 17 requirement: public evidence in the Interact (p12) and Detect (p4) 26.1.0 guides, in addition to the internal deck.")

    return findings


ORDER = ["BLOCKER", "HIGH", "DOC CONFLICT", "UNVERIFIED", "MEDIUM", "LOW", "INFO"]


def render_assess(inv, findings):
    findings.sort(key=lambda f: ORDER.index(f["severity"]))
    counts = {s: sum(1 for f in findings if f["severity"] == s) for s in ORDER}
    ready = not any(counts[s] for s in ORDER[:4])
    L = [
        "# Unica Upgrade Assessment",
        f"Customer ref: {inv.get('customer_ref') or '<CUSTOMER_ID>'} | Environment: {inv.get('environment','')} | Generated: {now()}",
        f"Upgrade: {inv.get('source_version')} -> {inv.get('target_version')} ({inv.get('deployment_target') or 'on_prem'}) | Products: {', '.join(inv.get('products', []))}",
        "", f"**Readiness: {'READY TO PLAN' if ready else 'NOT READY'}**", "",
        "| Severity | Count |", "|---|---|", *[f"| {s} | {counts[s]} |" for s in ORDER if counts[s]], "",
        "## Findings", "| # | Severity | Area | Finding |", "|---|---|---|---|",
    ]
    L += [f"| {i} | {f['severity']} | {f['area']} | {f['message']} |" for i, f in enumerate(findings, 1)]
    return "\n".join(L) + "\n"


# ----------------------------------------------------------------- plan
def find_route(inv):
    src, tgt = inv.get("source_version", ""), inv.get("target_version", "")
    t = load_json(KB / "upgrade_paths.json")["targets"].get(tgt)
    if not t:
        return None, f"No upgrade path data for target {tgt}.", None
    if (inv.get("deployment_target") or "on_prem") == "cloud_native" and "cloud_native_from_on_prem" in t:
        cn = t["cloud_native_from_on_prem"]
        return "cloud", t["source"], cn
    for rule in t["on_prem"]:
        if in_range(src, rule["from_min"], rule["from_max_exclusive"]):
            return rule, t["source"], None
    return None, f"No documented route from {src} to {tgt}. Contact Unica support.", None



def applicable_conflicts(inv):
    """Conflicts from knowledge/conflicts.json that apply to this inventory. Shared by assess and the agent planner."""
    src = inv.get("source_version", "")
    products = set(inv.get("products", []))
    db = ((inv.get("db") or {}).get("type") or inv.get("db_type") or "").lower()
    out = []
    for c in load_json(KB / "conflicts.json")["conflicts"]:
        if c.get("status") == "RESOLVED":
            continue
        conds = []
        if c.get("applies_if_product") or c.get("applies_if_product_any"):
            wanted = set(c.get("applies_if_product_any") or []) | ({c["applies_if_product"]} if c.get("applies_if_product") else set())
            conds.append(bool(products & wanted))
        if c.get("applies_if_source_any"):
            conds.append(bool(src) and any(in_range(src, lo, hi) for lo, hi in c["applies_if_source_any"]))
        if c.get("applies_if_db"):
            conds.append(db == c["applies_if_db"])
        if c.get("applies_if_db_not"):
            conds.append(db != c["applies_if_db_not"])
        hit = all(conds) if conds else True
        if hit:
            out.append(c)
    return out


def campaign_jvm_value(src):
    for r in load_json(KB / "product_rules.json")["campaign_fast_upgrade_jvm"]:
        if in_range(src, r["from_min"], r["from_max_exclusive"]):
            return r["value_pattern"]
    return None


def fast_upgrade_section(inv):
    src = inv.get("source_version", "")
    products = inv.get("products", [])
    pr = load_json(KB / "product_rules.json")
    base = pr["base"]
    jvm = campaign_jvm_value(src)
    L = [
        "## 4. Fast Upgrade procedure (applies if you choose a Fast Upgrade option)", "",
        f"Source: {base}fast_upgrade/t_high_level_fst_upgr_process.html", "",
        "### 4a. Build the clean 26.1.0 environment",
        "- [ ] Install a clean 26.1.0 environment with the same products as the old one.",
        "- [ ] Same OS family and same DB vendor as the old stack, at versions supported by 26.1.0.",
        "- [ ] Prefer separate hardware. If same host, size JVM memory, disk and CPU for both environments.",
        "- [ ] Confirm the 26.1.0 applications start, then stop all 26.1.0 services and listeners.", "",
        "### 4b. Migrate system tables (DBA)",
        "- [ ] Back up old system tables and the clean 26.1.0 system tables.",
        "- [ ] Clean the 26.1.0 system schemas, or create new schemas. **DESTRUCTIVE: DBA only, after backup.**",
        "- [ ] Restore old system tables into the 26.1.0 schemas for every product.",
        "- [ ] Verify all constraints and indexes migrated. HCL says missing ones will make the upgrade fail.",
        "- [ ] Oracle 'exp' skips empty tables. If used, check with DBA (see troubleshooting page).",
        "- [ ] User (customer data) DB in target must be the same as source, or flowcharts will not run.",
        "- [ ] Check whether temp tables are ON in the source DB; this can cause temp table issues in target.", "",
        "### 4c. Run product upgrades in this order", "",
        f"1. **Platform** first ({base}{pr['procedure_pages']['Platform']}): DB upgrade, JDBC files if schema changed, configuration upgrade, Help > About version, post-upgrade navigation URL and domain update via SQL.",
    ]
    n = 2
    if "Campaign" in products:
        jv = f"`-DFAST_UPGRADE_VERSION=<your base version>` (doc pattern for {src}: {jvm})" if jvm else \
             "**No JVM value documented for this source version. Confirm with support before running.**"
        L += [f"{n}. **Campaign** second ({base}{pr['procedure_pages']['Campaign']}):",
              "   - [ ] Back up and copy every CAMPAIGN_HOME/partitions/partition(n) folder from old to new.",
              "   - [ ] In Campaign/tools/upgrade/25.1.1+To26.1.0/setenv.sh set JAVA_HOME, CAMPAIGN_HOME, LOG_TEMP_DIR, JDBCDRIVER_CLASSPATH.",
              f"   - [ ] Add JVM option: {jv}",
              "   - [ ] Copy jdbc.properties from Platform/tools/bin to Campaign/install. Wrong values cause authentication failures.",
              "   - [ ] Run acUpgradeTool and select the fast upgrade base version when prompted.",
              "   - [ ] Update Campaign JNDI (schema/SID, user, password) in the app server for the new DB schema.",
              "   - [ ] Set Help > About version via configTool export/edit/import; run populateDb -n Campaign.",
              "   - [ ] Register REST API filters (API, V2, V3, Engage) and Optimize navigation via configTool.",
              "   - [ ] Apply the 17 Spring navigation updates (.do to .go) listed on the procedure page.",
              "   - [ ] Update navigation URLs, unicaACListener serverHost, DSN and JNDI under UA_SYSTEM_TABLES if needed.",
              "   - [ ] **Mandatory DDL** on ua_contacthistory (CHANNELNAME, LOAD_TIMESTAMP). Doc SQL uses Oracle MODIFY syntax; DBA must adapt for other DBs and repeat for custom audience level history tables.",
              "   - [ ] Remap system tables: stop listener, remove unica_tblcache.mgr, start listener, open Table mapping.",
              "   - [ ] Switch logging to campaign_log4j.xml; import resource bundles with DBResourceBundle.",
              "   - [ ] Point Campaign navigation URL to the new environment (SQL in Platform DB).",
              "   - [ ] UAT: every flowchart opens and runs."]
        if "Insights Reports" in inv.get("integrations", []) or "Insights Reports" in products:
            L.append("   - [ ] Insights reports: import report schemas, then InsightsDBUtil. Note: it takes the DB password on the command line; clear shell history afterwards or use a controlled session.")
        n += 1
    others = [p for p in products if p not in ("Platform", "Campaign")]
    for p in others:
        page = pr["procedure_pages"].get(p)
        L.append(f"{n}. **{p}**: " + (f"{base}{page}" if page else "No Fast Upgrade page found in the 26.1.0 guide. Check with support."))
        n += 1
    L += ["", "### 4d. After Fast Upgrade",
          "- [ ] Run each product's post-upgrade configuration steps.",
          "- [ ] Full UAT on the new environment. Shut down the old one only after UAT passes.",
          "- [ ] Clean-install any new products (Journey, COM, Content Integration, etc.) after the base upgrade.", ""]
    return L


def plan(inv, findings):
    src, tgt = inv.get("source_version", ""), inv.get("target_version", "")
    route, src_note, cloud = find_route(inv)
    open_items = [f for f in findings if f["severity"] in ORDER[:4]]
    L = ["# Unica Upgrade Runbook",
         f"Customer ref: {inv.get('customer_ref') or '<CUSTOMER_ID>'} | Environment: {inv.get('environment','')} | Generated: {now()}",
         f"Upgrade: {src} -> {tgt} | Deployment: {inv.get('deployment_target') or 'on_prem'}", "",
         "> Generated from rules and HCL documentation. A human runs every command. Steps marked DESTRUCTIVE need a backup and DBA review first.", ""]
    if open_items:
        L += ["## 1. Open items from assessment (resolve before execution)", ""]
        L += [f"- [{f['severity']}] {f['area']}: {f['message']}" for f in open_items] + [""]
    L += ["## 2. Upgrade route", "", f"Source: {src_note}", ""]
    uses_fast = False
    if route == "cloud":
        L += [cloud["rule"], "", f"Note: {cloud['special']}", ""]
    elif not route:
        L += [f"Route could not be determined: {src_note}", ""]
    else:
        L.append(f"Source version band: {route['label']}\n")
        for opt in route["options"]:
            L.append(f"**{opt['name']}**: " + " then ".join(f"{h['method']} to {h['to']}" for h in opt["hops"]))
            uses_fast = uses_fast or any(h["method"] == "Fast Upgrade" for h in opt["hops"])
        L.append("")
        if len(route["options"]) > 1:
            L += ["Pick one option with the upgrade owner and record why. Fast Upgrade runs on a clean environment and leaves the old one untouched, which gives a natural rollback.", ""]
    g = inv.get("gates", {})
    box = lambda k: "x" if g.get(k) else " "
    L += ["## 3. Pre-upgrade gates", "",
          f"- [{box('licenses_ready')}] Licences for 26.1.0 obtained and configured (HCL Licensing portal).",
          f"- [{box('backup_done')}] Back up installation, partitions folders and all system tables.",
          f"- [{box('config_exported')}] Export configuration with configTool and record the file.",
          f"- [{box('preupgrade_tool_clean')}] Pre-upgrade checks clean.",
          f"- [{box('qa_rehearsal_planned')}] Full rehearsal on QA before production.",
          "- [ ] Stop all application services, Campaign and Optimize listeners.",
          "- [ ] Maintenance window and rollback plan agreed.", ""]
    if tgt == "26.1.0" and uses_fast:
        L += fast_upgrade_section(inv)
    if (inv.get("deployment_target") or "on_prem") == "cloud_native" and tgt == "26.1.0":
        L += ["## 4. Cloud-native 26.1 changes to plan for (internal enablement deck; confirm against cloud-native docs)", "",
              "- [ ] Ingress: legacy Kubernetes Ingress (NGINX etc.) is deprecated in Unica. Default is Traefik with IngressRoute CRDs. Migrate custom routing, TLS and load-balancer rules.",
              "- [ ] Security: all containers run non-root (runAsNonRoot, no privilege escalation, OpenShift restricted v2). Check custom images, volume ownership and hardcoded root paths.",
              "- [ ] Superset: non-root deployment needs a custom Superset image; set runAsUser / fsGroup in values.yaml as documented.",
              "- [ ] Interact scaling: Ignite Kubernetes service discovery replaces static IPs/multicast. Needs Ignite Kubernetes module, Service and namespace config, discovery port 47500.",
              "- [ ] Log rotation: supercronic-based logrotate configured centrally in values.yaml. Review schedule, size and retention against the customer's log retention policy.",
              "- [ ] Detect: 26.1.0 has an on-prem (Tomcat, MariaDB) installer and a cloud-native image; existing pre-26.1 Detect has no documented upgrade path and is a clean install. Plan data and rule migration separately.",
              "- [ ] New images (GenAI, CDM) and Helm charts: confirm which the customer is licensed for before deploying.", ""]
    if route and route != "cloud" and any(h["method"] == "In-place upgrade" and h["to"] == "26.1.0" for o in route["options"] for h in o["hops"]):
        L += ["## 5. In-place upgrade to 26.1.0", "",
              "The in-place steps for every product are in the agent plan (`uagent.py plan`), built from the 26.1.0 product upgrade guides with page citations: Platform PLT, Campaign CMP, Interact INT, Plan PLN, Journey JRN, Offer Management COM, Segment Central SEG, Audience Central AUD, Detect DET, CDP. Work them through the agent; this runbook covers the Fast Upgrade branch and validation.", ""]
    L += ["## 6. Validation", "",
          "- [ ] Compare configTool exports: `python3 uua.py diff before.xml after.xml`",
          "- [ ] Scan all upgrade logs: `python3 uua.py logscan <logs>`"]
    L += [f"- [ ] Smoke test integration: {i}" for i in inv.get("integrations", [])]
    L += ["- [ ] Sign-off by upgrade owner and customer.", ""]
    return "\n".join(L) + "\n"


# ----------------------------------------------------------------- logscan
def logscan(files):
    issues = load_json(KB / "known_issues.json")["issues"]
    compiled = [(i, re.compile(i["pattern"])) for i in issues]
    hits = {}
    for f in files:
        p = Path(f)
        if not p.is_file():
            print(f"WARN: skipping {f} (not a file)", file=sys.stderr)
            continue
        with p.open(encoding="utf-8", errors="replace") as fh:
            for ln, line in enumerate(fh, 1):
                for issue, rx in compiled:
                    if rx.search(line):
                        h = hits.setdefault(issue["id"], {"issue": issue, "locations": []})
                        if len(h["locations"]) < 5:  # cap examples per issue
                            h["locations"].append(f"{p.name}:{ln}")
                        h["count"] = h.get("count", 0) + 1

    L = [f"# Log scan ({now()})", f"Files: {', '.join(Path(f).name for f in files)}", ""]
    if not hits:
        L += ["No known issues matched. If the upgrade still failed, escalate to support with the logs and add the new pattern to knowledge/known_issues.json once root-caused."]
        return "\n".join(L) + "\n"
    sev = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    for h in sorted(hits.values(), key=lambda x: sev.get(x["issue"]["severity"], 9)):
        i = h["issue"]
        L += [
            f"## [{i['severity']}] {i['title']} ({i['id']})",
            f"- Matches: {h['count']} (e.g. {', '.join(h['locations'])})",
            f"- Likely cause: {i['cause']}",
            f"- Fix: {i['fix']}",
            f"- Knowledge origin: {i['origin']}",
        ] + ([f"- Reference: {i['ref']}"] if i.get("ref") else []) + [""]
    return "\n".join(L) + "\n"


# ----------------------------------------------------------------- diff
def flatten_xml(path):
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as e:
        sys.exit(f"ERROR: cannot parse {path}: {e}")
    out = {}

    def walk(el, prefix):
        name = el.attrib.get("name") or el.tag
        key = f"{prefix}/{name}"
        for k, v in el.attrib.items():
            if k != "name":
                out[f"{key}@{k}"] = v
        text = (el.text or "").strip()
        if text:
            out[key] = text
        seen = {}
        for child in el:
            cname = child.attrib.get("name") or child.tag
            seen[cname] = seen.get(cname, 0) + 1
            walk(child, key if seen[cname] == 1 else f"{key}[{seen[cname]}]")

    walk(root, "")
    return out


def mask(key, val):
    return "****" if SECRET_KEY.search(key) else val


def diff(before, after):
    a, b = flatten_xml(before), flatten_xml(after)
    added = sorted(set(b) - set(a))
    removed = sorted(set(a) - set(b))
    changed = sorted(k for k in set(a) & set(b) if a[k] != b[k])
    L = [f"# Configuration diff ({now()})", f"Before: {Path(before).name} | After: {Path(after).name}", "",
         f"Changed: {len(changed)} | Removed: {len(removed)} | Added: {len(added)}", ""]
    if removed:
        L += ["## Removed (check these were not lost in the upgrade)", "| Key | Old value |", "|---|---|"]
        L += [f"| {k} | {mask(k, a[k])} |" for k in removed] + [""]
    if changed:
        L += ["## Changed", "| Key | Before | After |", "|---|---|---|"]
        L += [f"| {k} | {mask(k, a[k])} | {mask(k, b[k])} |" for k in changed] + [""]
    if added:
        L += ["## Added (new in target version; review defaults)", "| Key | Value |", "|---|---|"]
        L += [f"| {k} | {mask(k, b[k])} |" for k in added] + [""]
    return "\n".join(L) + "\n"


# ----------------------------------------------------------------- CLI
def main():
    ap = argparse.ArgumentParser(description="Unica Upgrade Assistant (offline, no LLM)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("assess", "plan"):
        p = sub.add_parser(name)
        p.add_argument("inventory")
        p.add_argument("-o", "--out")
    p = sub.add_parser("logscan")
    p.add_argument("logs", nargs="+")
    p.add_argument("-o", "--out")
    p = sub.add_parser("diff")
    p.add_argument("before")
    p.add_argument("after")
    p.add_argument("-o", "--out")
    args = ap.parse_args()

    if args.cmd in ("assess", "plan"):
        inv = load_json(args.inventory)
        findings = assess(inv)
        text = render_assess(inv, findings) if args.cmd == "assess" else plan(inv, findings)
    elif args.cmd == "logscan":
        text = logscan(args.logs)
    else:
        text = diff(args.before, args.after)
    write_or_print(text, args.out)


if __name__ == "__main__":
    main()
