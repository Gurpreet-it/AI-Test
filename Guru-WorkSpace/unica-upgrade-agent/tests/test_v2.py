"""Tests for the v2 agent: graph planner, policy, signer, dispatch, rollback, multi-host, resume.
Run: python3 -m unittest discover -s tests -v"""
import json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from agent import planner, dispatch, ops, executors, multihost, signer  # noqa: E402
from agent.runtime import Runtime  # noqa: E402
from agent.policy import PolicyError  # noqa: E402
from agent.core import Audit  # noqa: E402

BASE = {"target_version": "26.1.0", "source_version": "12.1.4", "deployment_target": "on_prem", "products": ["Platform", "Campaign", "Interact", "Journey"], "journey_version": "12.1.8",
        "os": {"family": "rhel", "version": "8.6"}, "app_server": {"type": "tomcat", "version": "10.1.55", "port": "8080"}, "db": {"type": "oracle", "version": "23"},
        "paths": {"PLATFORM_HOME": "/opt/HCL/Unica/Platform", "CAMPAIGN_HOME": "/opt/HCL/Unica/Campaign", "INTERACT_HOME": "/opt/HCL/Unica/Interact", "INTERACTDT_HOME": "/opt/HCL/Unica/Interact"}}


def inv(**over):
    d = json.loads(json.dumps(BASE)); d.update(over); return d


def complete_until(rt, step_id, by="asha"):
    """Drive the graph: record everything the target depends on (transitively) as done, acking conflicts and deciding routes."""
    s = rt.session
    def satisfy(sid):
        st = s.step(sid)
        for n in st.needs:
            satisfy(n)
        if st.status in ("done", "skipped"):
            return
        if st.kind == "decision":
            rt.decide(st.id, by, "Option 1: In-place upgrade")
        elif st.kind == "conflict":
            rt.ack(st.id, by, "Product confirmed per email of 2026-10-05")
        elif st.kind == "info" and st.status == "blocked":
            rt.ack(st.id, by, "Reviewed and accepted for the test environment")
        else:
            rt.done(st.id, by, "completed during unit test, note long enough")
    for n in s.step(step_id).needs:
        satisfy(n)
    for c in s.steps:
        if c.kind == "conflict" and c.status == "blocked":
            rt.ack(c.id, by, "Product confirmed per email of 2026-10-05")


class PlannerTests(unittest.TestCase):
    def test_all_products_plan_and_graph_valid(self):
        prods = list(planner.load("products.json")["products"])
        routes, steps = planner.build_plan(inv(products=prods))
        from agent.model import Session
        s = Session("t", "now", inv(products=prods), routes, steps, "k")
        self.assertEqual(s.validate_graph(), [])
        for p in prods:
            self.assertTrue(any(st.product == p for st in steps), f"no steps for {p}")

    def test_every_step_cited(self):
        _, steps = planner.build_plan(inv())
        self.assertTrue(all(st.source for st in steps))

    def test_dependencies_chain_products(self):
        _, steps = planner.build_plan(inv(products=["Platform", "Campaign"]))
        by = {s.id: s for s in steps}
        self.assertIn("platform-complete", by["campaign-route"].needs)
        self.assertIn("cmp-installer", by["cmp-preupgrade"].needs)
        self.assertTrue(all(g in by["platform-route"].needs for g in ("suite-licence", "suite-jre")))

    def test_no_path_products_block(self):
        _, steps = planner.build_plan(inv(products=["Platform", "Collaborate", "RTP", "MaxAI", "MaxAICDM"]))
        blocked = {s.product for s in steps if s.status == "blocked" and "NO DOCUMENTED UPGRADE PATH" in s.text}
        self.assertEqual(blocked, {"Collaborate", "RTP", "MaxAI", "MaxAICDM"})

    def test_journey_rules(self):
        _, steps = planner.build_plan(inv(products=["Platform", "Journey"], journey_version="12.1.5", db={"type": "postgresql"}))
        self.assertTrue(any("below the documented minimum 12.1.8" in s.text for s in steps))
        _, steps = planner.build_plan(inv(products=["Platform", "Journey"], journey_version="12.1.8"))
        self.assertTrue(any(s.id == "jrn-ignite-fix" for s in steps))
        _, steps = planner.build_plan(inv(products=["Platform", "Journey"], journey_version="12.1.11"))
        self.assertFalse(any(s.id == "jrn-ignite-fix" for s in steps))

    def test_guided_executes_carry_tool_operations(self):
        _, steps = planner.build_plan(inv())
        st = [s for s in steps if s.id == "cmp-acupgrade"][0]
        self.assertEqual(st.mode, "guided"); self.assertEqual(st.operation.name, "tool:ac_upgrade_tool"); self.assertEqual(st.operation.cls, "install")
        d = [s for s in steps if s.id == "jrn-oracle"][0]
        self.assertIsNone(d.operation)   # destructive in guided mode: no operation

    def test_full_mode_assigns_auto_operations(self):
        full = inv(automation="full", db={"type": "mariadb", "host": "h", "name": "n", "user": "u"}, paths=dict(BASE["paths"], APP_SERVER_HOME="/opt/tomcat", INSTALLER_DIR="/opt/inst"))
        _, steps = planner.build_plan(full)
        by = {s.id: s for s in steps}
        self.assertEqual(by["plt-backup"].mode, "auto"); self.assertEqual(by["plt-backup"].operation.cls, "backup")
        self.assertEqual(by["cmp-cdm-ddl"].operation.cls, "schema")
        self.assertIsNone(by["plt-roles"].operation)   # human judgement stays a gate

    def test_bad_inventory_rejected(self):
        for bad in (inv(source_version=""), inv(products=[]), inv(db={"type": "informix"}), inv(source_version="twelve"), inv(automation="full")):
            with self.assertRaises(ValueError):
                planner.build_plan(bad)

    def test_fuzz_no_crashes(self):
        import random
        prods = list(planner.load("products.json")["products"]); random.seed(7); ok = rej = 0
        for _ in range(250):
            i = {"target_version": "26.1.0", "source_version": random.choice(["9.1", "10.1.0.3", "11.1.0.2", "12.0.5", "12.1.4", "25.1.1", "26.1.0", "", None]),
                 "products": random.sample(prods, random.randint(0, len(prods))), "journey_version": random.choice(["12.1.5", "25.1.1", None]),
                 "os": {"family": random.choice(["rhel", "aix", "windows", ""])}, "app_server": {"type": random.choice(["tomcat", "jboss", "websphere", ""])},
                 "db": {"type": random.choice(["oracle", "mariadb", "db2", "", None])}, "features_in_use": None, "paths": None}
            try:
                planner.build_plan(i); ok += 1
            except ValueError:
                rej += 1
        self.assertGreater(ok, 50); self.assertEqual(ok + rej, 250)


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.wd = tempfile.mkdtemp(); self.rt = Runtime(self.wd); self.rt.new(inv())
        self.rt.session.policy["distinct_os_users_for_class"] = []   # one OS login in tests

    def tearDown(self):
        self.rt.lock.release(); shutil.rmtree(self.wd)

    def test_run_refused_without_approvals_and_deps(self):
        with self.assertRaises(PolicyError) as cm:
            self.rt.run("plt-quartz", "asha")
        self.assertIn("approval", str(cm.exception))

    def test_dependencies_enforced(self):
        self.rt.approve("plt-quartz", "asha"); self.rt.approve("plt-quartz", "vikram")
        with self.assertRaises(PolicyError) as cm:
            self.rt.run("plt-quartz", "asha")
        self.assertIn("waiting on", str(cm.exception))

    def test_two_distinct_approvers(self):
        complete_until(self.rt, "plt-installer")
        self.rt.approve("plt-installer", "asha"); self.rt.approve("plt-installer", "asha")
        with self.assertRaises(PolicyError) as cm:
            self.rt.run("plt-installer", "asha")
        self.assertIn("distinct named people", str(cm.exception))

    def test_two_os_logins_by_default(self):
        wd = tempfile.mkdtemp(); rt = Runtime(wd); rt.new(inv())
        complete_until(rt, "plt-installer"); rt.approve("plt-installer", "asha"); rt.approve("plt-installer", "vikram")
        with self.assertRaises(PolicyError) as cm:
            rt.run("plt-installer", "asha")
        self.assertIn("different OS logins", str(cm.exception))
        rt.lock.release(); shutil.rmtree(wd)

    def test_conflict_blocks_install_class_only(self):
        s = self.rt.session
        complete_until(self.rt, "cmp-installer")
        # reopen the Suite conflict
        for c in s.steps:
            if c.kind == "conflict" and c.product == "Suite":
                c.status = "blocked"
        self.rt.approve("cmp-installer", "asha"); self.rt.approve("cmp-installer", "vikram")
        with self.assertRaises(PolicyError) as cm:
            self.rt.run("cmp-installer", "asha")
        self.assertIn("DOC CONFLICT", str(cm.exception))

    def test_destructive_and_agent_approver(self):
        with self.assertRaises(PolicyError):
            self.rt.approve("jrn-oracle", "asha")
        with self.assertRaises(PolicyError):
            self.rt.approve("plt-quartz", "agent")

    def test_dry_run_free_and_harmless(self):
        r = self.rt.run("plt-quartz", "asha", dry_run=True)
        self.assertTrue(r["dry_run"]); self.assertIn("quartzjobtool", r["command"]); self.assertEqual(self.rt.session.step("plt-quartz").status, "pending")

    def test_gates_not_skippable_and_ack_needs_note(self):
        with self.assertRaises(PolicyError):
            self.rt.skip("plt-backup", "asha", "no time")
        cid = [s.id for s in self.rt.session.steps if s.kind == "conflict"][0]
        with self.assertRaises(PolicyError):
            self.rt.ack(cid, "asha", "ok")

    def test_decide_prunes_other_branch_keeps_gates(self):
        r = self.rt.decide("campaign-route", "asha", "Option 2: Fast Upgrade to 26.1.0")
        self.assertIn("cmp-acupgrade", r["pruned"]); self.assertNotIn("cmp-backup", r["pruned"])
        self.assertEqual(self.rt.session.step("fu-cmp-acupgrade").status, "pending")
        r = self.rt.decide("platform-route", "asha", "Option 1: In-place upgrade")
        self.assertIn("fu-plt-config", r["pruned"]); self.assertEqual(self.rt.session.step("fu-clean-env").status, "pending")  # Campaign still FU

    def test_forged_approval_detected_and_audit_tamper(self):
        self.rt.approve("plt-quartz", "asha")
        p = os.path.join(self.wd, "session.json"); d = json.loads(open(p).read())
        for st in d["steps"]:
            if st["id"] == "plt-quartz":
                st["approvals"].append(dict(st["approvals"][0], by="forged"))
        open(p, "w").write(json.dumps(d)); self.rt.lock.release()
        rt2 = Runtime(self.wd); rt2.session.policy["distinct_os_users_for_class"] = []
        complete_until(rt2, "plt-quartz")
        with self.assertRaises(PolicyError) as cm:
            rt2.run("plt-quartz", "asha")
        self.assertIn("invalid signature", str(cm.exception))
        ok, _ = rt2.verify_all(); self.assertTrue(ok)
        lines = open(os.path.join(self.wd, "audit.jsonl")).read().splitlines(); rec = json.loads(lines[1]); rec["data"]["by"] = "x"; lines[1] = json.dumps(rec, sort_keys=True)
        open(os.path.join(self.wd, "audit.jsonl"), "w").write("\n".join(lines) + "\n")
        ok, _ = Audit(os.path.join(self.wd, "audit.jsonl")).verify(); self.assertFalse(ok)
        rt2.lock.release(); self.rt.lock = rt2.lock

    def test_policy_changes(self):
        with self.assertRaises(PolicyError):
            self.rt.set_policy("allow_schema_execution", "true", "asha", "ok")
        self.rt.set_policy("allow_schema_execution", "true", "asha", "Approved by customer security owner R. Iyer")
        with self.assertRaises(PolicyError):
            self.rt.set_policy("allow_destructive_execution", "true", "asha", "Approved by customer security owner R. Iyer")
        ok, msg = self.rt.verify_all(); self.assertTrue(ok, msg)

    def test_external_signer_hook(self):
        d = tempfile.mkdtemp()
        sign = os.path.join(d, "sign"); Path(sign).write_text("#!/bin/sh\nprintf 'SIG-%s' \"$(cat | sha1sum | cut -c1-8)\"\n"); os.chmod(sign, 0o755)
        ver = os.path.join(d, "verify"); Path(ver).write_text("#!/bin/sh\nIN=$(cat); P=$(printf '%s' \"$IN\" | head -1); S=$(printf '%s' \"$IN\" | tail -1); [ \"$S\" = \"SIG-$(printf '%s' \"$P\" | sha1sum | cut -c1-8)\" ]\n"); os.chmod(ver, 0o755)
        sg = signer.ExternalSigner([sign], [ver])
        f = {"session": "s", "step": "x", "action": "approve", "by": "a", "os_user": "u", "host": "h", "at": "t"}
        self.assertTrue(sg.verify(sg.sign(f), f)); self.assertFalse(sg.verify("bad", f))
        shutil.rmtree(d)

    def test_resume_marks_interrupted(self):
        st = self.rt.session.step("plt-quartz"); st.status = "running"; st.heartbeat = {"pid": 999999, "at": "x"}; self.rt.store.save(self.rt.session); self.rt.lock.release()
        rt2 = Runtime(self.wd)
        self.assertEqual(rt2.session.step("plt-quartz").status, "interrupted")
        with self.assertRaises(PolicyError):
            rt2.run("plt-backup", "asha") if False else rt2.reset("plt-quartz", "asha", "short")
        rt2.reset("plt-quartz", "asha", "Checked scheduler tables; tool never started"); self.assertEqual(rt2.session.step("plt-quartz").status, "pending")
        rt2.lock.release(); self.rt.lock = rt2.lock


def make_env():
    root = tempfile.mkdtemp(); unica = os.path.join(root, "HCL", "Unica")
    for d in ("Platform/tools/bin", "Platform/logs", "Campaign/tools/upgrade", "Campaign/logs", "Campaign/conf", "jre/lib/security", "installers"):
        os.makedirs(os.path.join(unica, d), exist_ok=True)
    Path(os.path.join(unica, "jre/lib/security/cacerts")).write_text("certs")
    for t in ("Platform/tools/bin/quartzjobtool.sh", "Campaign/tools/upgrade/acUpgradeTool.sh", "Campaign/tools/upgrade/preUpgradeTool.sh", "Campaign/tools/upgrade/segmentUpgradeTool.sh"):
        p = os.path.join(unica, t); Path(p).write_text("#!/bin/sh\necho ok\n"); os.chmod(p, 0o755)
    ct = os.path.join(unica, "Platform/tools/bin/configTool.sh"); Path(ct).write_text('#!/bin/sh\nwhile [ $# -gt 0 ]; do if [ "$1" = "-f" ]; then echo "<config/>" > "$2"; fi; shift; done\n'); os.chmod(ct, 0o755)
    inst = os.path.join(unica, "installers", "HCL_Unica_Installer_26.1.0.sh"); Path(inst).write_text("#!/bin/sh\necho installed\n"); os.chmod(inst, 0o755)
    tomcat = os.path.join(root, "tomcat"); os.makedirs(os.path.join(tomcat, "conf", "Catalina", "localhost")); os.makedirs(os.path.join(tomcat, "bin"))
    for b in ("startup.sh", "shutdown.sh"):
        Path(os.path.join(tomcat, "bin", b)).write_text("#!/bin/sh\nexit 0\n"); os.chmod(os.path.join(tomcat, "bin", b), 0o755)
    Path(os.path.join(tomcat, "conf", "Catalina", "localhost", "unica.xml")).write_text("<Context/>")
    i = inv(products=["Platform", "Campaign"], automation="full", db={"type": "mariadb", "version": "11.4", "host": "dbhost", "port": "3306", "name": "unicadb", "user": "unica"},
            paths={"PLATFORM_HOME": os.path.join(unica, "Platform"), "CAMPAIGN_HOME": os.path.join(unica, "Campaign"), "INSTALLER_DIR": os.path.join(unica, "installers"), "APP_SERVER_HOME": tomcat})
    return root, i


def fake_run_ok(argv, env=None, stdin=None, timeout=3600, cwd=None):
    for a in argv:
        if a.startswith("--result-file="):
            Path(a.split("=", 1)[1]).write_text("-- dump\n")
    return subprocess.CompletedProcess(argv, 0, "ok", "")


def qa_templates(root):
    """Simulate QA having supplied installer-generated templates (no PLACEHOLDER marker)."""
    t = Path(root) / "templates"; t.mkdir()
    (t / "installer.mariadb.tomcat.properties").write_text("USER_INSTALL_DIR={{UNICA_HOME}}\nUNICA_DB_TYPE_INPUT_2={{DB_TYPE}}\nUNICA_DB_HOSTNAME={{DB_HOST}}\nUNICA_DB_USERNAME={{DB_USER}}\nUNICA_DB_PASSWORD={{DB_PASSWORD}}\n")
    (t / "Platform.properties").write_text("USER_INSTALL_DIR={{PRODUCT_HOME}}\nUNICA_DB_SETUP=Automatic\n")   # fallback form
    return t


class FullModeTests(unittest.TestCase):
    def setUp(self):
        self.root, self.inv = make_env(); self.wd = os.path.join(self.root, "wd")
        self._tpl = mock.patch.object(ops, "TEMPLATES", qa_templates(self.root)); self._tpl.start()
        self.rt = Runtime(self.wd); self.rt.new(self.inv); self.rt.session.policy["distinct_os_users_for_class"] = []; self.rt.creds.set("db:unica", "secret")

    def tearDown(self):
        self._tpl.stop(); self.rt.lock.release(); shutil.rmtree(self.root)

    def _drive_to(self, step_id):
        with mock.patch.object(ops, "_run", fake_run_ok), mock.patch.object(ops, "_wait_port"), \
             mock.patch.dict(dispatch.OPERATIONS, {"preflight": lambda c, a, d: {"dry_run": d, "ok": True, "checks": {"mocked": True}, "problems": []},
                                                   "unica_state": lambda c, a, d: {"dry_run": d, "ok": True, "problems": [], "notes": ["mocked"]},
                                                   "post_verify": lambda c, a, d: {"dry_run": d, "ok": True, "problems": [], "notes": ["mocked"]}}):
            s = self.rt.session
            def satisfy(sid):
                st = s.step(sid)
                for n in st.needs: satisfy(n)
                if st.status in ("done", "skipped"): return
                if st.kind == "decision": self.rt.decide(st.id, "asha", "Option 1: In-place")
                elif st.kind == "conflict": self.rt.ack(st.id, "asha", "Product confirmed per email of 2026-10-05")
                elif st.status == "blocked": self.rt.ack(st.id, "asha", "Reviewed and accepted for the test environment")
                elif st.operation and st.mode == "auto":
                    for who in ("asha", "vikram")[: st.approvals_needed()]: self.rt.approve(st.id, who)
                    self.rt.run(st.id, "asha")
                else: self.rt.done(st.id, "asha", "completed during unit test, note long enough")
            for n in s.step(step_id).needs: satisfy(n)
            for c in s.steps:
                if c.kind == "conflict" and c.status == "blocked": self.rt.ack(c.id, "asha", "Product confirmed per email of 2026-10-05")

    def test_backup_verified_then_install_runs(self):
        self._drive_to("plt-installer")
        ok = dispatch.verify_backups(dispatch.Ctx(self.wd, self.inv, {}, self.rt.creds), ["Platform"]); self.assertIsNone(ok)
        self.rt.approve("plt-installer", "asha"); self.rt.approve("plt-installer", "vikram")
        with mock.patch.object(ops, "_run", fake_run_ok):
            r = self.rt.run("plt-installer", "asha")
        self.assertEqual(r["response_files"], "rendered (mode 600) and deleted"); self.assertFalse(os.path.exists(os.path.join(self.wd, "run", "response")))

    def test_install_refused_without_backup(self):
        self._drive_to("plt-installer")
        m = ops.Manifest(self.wd); item = m.latest("files", "Platform")
        with open(item["path"], "ab") as f: f.write(b"x")   # tamper
        self.rt.approve("plt-installer", "asha"); self.rt.approve("plt-installer", "vikram")
        with self.assertRaises(PolicyError) as cm:
            self.rt.run("plt-installer", "asha")
        self.assertIn("re-verification", str(cm.exception))

    def test_schema_requires_policy_and_documented_sql(self):
        self.assertIsNone(ops.sql_available("campaign-cdm-contacthistory", "mariadb"))
        with self.assertRaises(ops.OpError) as cm:
            ops.run_sql(self.wd, self.inv, "campaign-cdm-contacthistory", self.rt.creds, True, {"SCHEMA": "unica"})
        self.assertIn("only for: oracle", str(cm.exception))
        st = self.rt.session.step("cmp-cdm-ddl")
        with self.assertRaises(PolicyError) as cm2:
            self.rt.run(st.id, "asha")
        self.assertIn("allow_schema_execution", str(cm2.exception))

    def test_failure_inserts_rollback_blocks_then_restores(self):
        self._drive_to("plt-installer")
        marker = os.path.join(self.inv["paths"]["PLATFORM_HOME"], "logs", "marker.txt"); Path(marker).write_text("before")
        # backups were taken before marker existed; junk added after simulates the half-upgrade
        self.rt.approve("plt-installer", "asha"); self.rt.approve("plt-installer", "vikram")
        with mock.patch.object(dispatch, "silent_install", side_effect=dispatch.DispatchError("installer exited 1")), mock.patch.dict(dispatch.OPERATIONS, {"silent_install": lambda c, a, d: (_ for _ in ()).throw(dispatch.DispatchError("installer exited 1"))}):
            with self.assertRaises(PolicyError): self.rt.run("plt-installer", "asha")
        ids = [s.id for s in self.rt.session.steps]; self.assertIn("rb-db", ids)
        self.rt.approve("plt-quartz", "asha"); self.rt.approve("plt-quartz", "vikram")
        with self.assertRaises(PolicyError) as cm: self.rt.run("plt-quartz", "asha")
        self.assertIn("rollback is pending", str(cm.exception))
        self.rt.set_policy("allow_schema_execution", "true", "asha", "Approved by customer security owner for rollback")
        with mock.patch.object(ops, "_run", fake_run_ok), mock.patch.object(ops, "_wait_port"), mock.patch.object(ops, "postchecks", return_value={"ok": True, "http": [], "logscan_high_hits": 0}):
            for rid in ("rb-stop", "rb-files", "rb-db", "rb-deploy", "rb-report"):
                st = self.rt.session.step(rid)
                for who in ("asha", "vikram")[: st.approvals_needed()]: self.rt.approve(rid, who)
                self.rt.run(rid, "asha")
        self.assertFalse(os.path.exists(marker))   # directory restored to the archived state
        self.assertTrue(os.path.exists(os.path.join(self.wd, "reports", "incident.md")))
        ok, msg = self.rt.verify_all(); self.assertTrue(ok, msg)

    def test_stop_and_lock(self):
        Path(os.path.join(self.wd, "STOP")).write_text("")
        with self.assertRaises(PolicyError): self.rt.run("plt-backup", "asha", dry_run=True)
        os.remove(os.path.join(self.wd, "STOP"))
        Path(os.path.join(self.wd, ".lock")).write_text("1 now")   # pid 1: alive, whether or not we may signal it
        with self.assertRaises(PolicyError): Runtime(self.wd)
        Path(os.path.join(self.wd, ".lock")).write_text("999999 now")  # dead pid: taken over
        rt2 = Runtime(self.wd); rt2.lock.release()

    def test_credentials_never_on_disk(self):
        self._drive_to("plt-installer")
        blob = ""
        for root, _, files in os.walk(self.wd):
            for f in files:
                if f.endswith((".json", ".jsonl", ".log", ".md")): blob += open(os.path.join(root, f), errors="replace").read()
        self.assertNotIn("secret", blob)


class ExecutorTests(unittest.TestCase):
    def test_allow_list_and_registry(self):
        self.assertFalse(executors.allowed(executors.Command(["/bin/rm", "-rf", "/"])))
        with self.assertRaises(dispatch.DispatchError):
            dispatch.run(dispatch.Ctx("/tmp", {}, {}, ops.Credentials(False)), "shell", "control", {}, "X", True)

    def test_response_file_validation(self):
        d = tempfile.mkdtemp(); rf = os.path.join(d, "r.properties"); open(rf, "w").write("USER_INSTALL_DIR=/elsewhere\nUNICA_DB_PASSWORD=\n")
        probs = executors.validate_response_file(rf, {"paths": {"PLATFORM_HOME": "/opt/HCL/Unica/Platform"}})
        self.assertTrue(any("does not match" in x for x in probs)); self.assertTrue(any("password keys are empty" in x for x in probs)); shutil.rmtree(d)

    def test_fast_upgrade_acupgrade_needs_version(self):
        with self.assertRaises(executors.ExecutorError):
            executors.ac_upgrade_tool({"paths": {"CAMPAIGN_HOME": "/x"}}, {"fast_upgrade": True})
        self.assertEqual(executors.ac_upgrade_tool({"paths": {"CAMPAIGN_HOME": "/x"}}, {"fast_upgrade": True, "fast_upgrade_version": "11.1.x"}).env["JAVA_OPTIONS"], "-DFAST_UPGRADE_VERSION=11.1.x")


class MultiHostTests(unittest.TestCase):
    def test_split_import_merge(self):
        wd = tempfile.mkdtemp(); rt = Runtime(wd); rt.new(inv()); rt.done("suite-licence", "asha", "licences loaded on the portal")
        out = multihost.split(wd, {"app": ["Platform", "Campaign", "Interact"], "jrn": ["Journey"]}, os.path.join(wd, "hosts")); rt.lock.release()
        a = Runtime(out["app"]); j = Runtime(out["jrn"])
        self.assertTrue(any(s.id == "plt-installer" for s in a.session.steps)); self.assertFalse(any(s.id == "plt-installer" for s in j.session.steps))
        self.assertIn("platform-complete", j.session.unmet(j.session.step("journey-route")))   # cross-host need
        a.done("platform-complete", "asha", "platform verified on app host, note long enough")
        j.import_status(os.path.join(out["app"], "session.json"))
        self.assertNotIn("platform-complete", j.session.unmet(j.session.step("journey-route")))
        summary = multihost.merge([out["app"], out["jrn"]], os.path.join(wd, "merged"))
        self.assertTrue(all(h["audit_ok"] for h in summary["hosts"].values()))
        with self.assertRaises(ValueError): multihost.split(wd, {"app": ["Platform"]}, os.path.join(wd, "h2"))
        a.lock.release(); j.lock.release(); shutil.rmtree(wd)


if __name__ == "__main__":
    unittest.main()


class RollbackTriggerTests(unittest.TestCase):
    def test_failed_deploy_after_install_proposes_rollback(self):
        root, i = make_env(); wd = os.path.join(root, "wd"); rt = Runtime(wd); rt.new(i); rt.session.policy["distinct_os_users_for_class"] = []; rt.creds.set("db:unica", "x")
        s = rt.session
        s.step("plt-installer").status = "done"; rt.store.save(s)
        rt.fail("plt-deploy", "asha", "Tomcat did not start after deploy, context failure")
        self.assertTrue(any(e.id == "rb-files" for e in rt.session.steps))
        rt.lock.release(); shutil.rmtree(root)

    def test_failed_backup_does_not_propose_rollback(self):
        root, i = make_env(); wd = os.path.join(root, "wd"); rt = Runtime(wd); rt.new(i)
        rt.fail("plt-backup", "asha", "disk full during the backup, nothing changed")
        self.assertFalse(any(e.product == "Rollback" for e in rt.session.steps))
        rt.lock.release(); shutil.rmtree(root)


class ResponseCheckTests(unittest.TestCase):
    def test_respcheck_precedes_installer_and_console_passes(self):
        wd = tempfile.mkdtemp(); rt = Runtime(wd); rt.new(inv())
        st = rt.session.step("plt-installer"); self.assertIn("plt-installer-respcheck", st.needs)
        r = rt.run("plt-installer-respcheck", "asha", dry_run=True); self.assertEqual(r["mode"], "console"); self.assertTrue(r["ok"])
        rt.lock.release(); shutil.rmtree(wd)

    def test_silent_guided_requires_valid_files(self):
        d = tempfile.mkdtemp(); wd = os.path.join(d, "wd")
        i = inv(install_mode="silent", paths=dict(BASE["paths"], INSTALLER_DIR=d))
        rt = Runtime(wd); rt.new(i)
        with self.assertRaises(PolicyError) as cm:
            rt.run("plt-installer-respcheck", "asha", dry_run=True)
        self.assertIn("missing", str(cm.exception))
        for n in ("installer.properties", "installer_Platform.properties"):
            f = os.path.join(d, n); Path(f).write_text("USER_INSTALL_DIR=/opt/HCL/Unica\nUNICA_DB_PASSWORD=x\n"); os.chmod(f, 0o600)
        r = rt.run("plt-installer-respcheck", "asha", dry_run=True); self.assertTrue(r["ok"])
        os.chmod(os.path.join(d, "installer.properties"), 0o644)
        with self.assertRaises(PolicyError) as cm2:
            rt.run("plt-installer-respcheck", "asha", dry_run=True)
        self.assertIn("world-readable", str(cm2.exception))
        rt.lock.release(); shutil.rmtree(d)

    def test_full_mode_placeholder_templates_fail_check(self):
        root, i = make_env(); wd = os.path.join(root, "wd"); rt = Runtime(wd); rt.new(i)
        with self.assertRaises(PolicyError) as cm:
            rt.run("plt-installer-respcheck", "asha", dry_run=True)
        self.assertIn("no recorded template", str(cm.exception))
        rt.lock.release(); shutil.rmtree(root)


class UiTests(unittest.TestCase):
    def _server(self, rt, readonly=False):
        import threading
        from http.server import ThreadingHTTPServer
        from agent import ui
        ui.Handler.rt = rt; ui.Handler.token = "T0K"; ui.Handler.readonly = readonly; ui.Handler.jobs = ui.Jobs()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), ui.Handler); threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return httpd, httpd.server_address[1]

    def _call(self, port, path, body=None, token="T0K"):
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode() if body else None, headers={"Content-Type": "application/json", "X-Agent-Token": token}, method="POST" if body else "GET")
        try:
            with urllib.request.urlopen(req) as r: return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e: return e.code, json.loads(e.read())

    def test_ui_policy_token_and_background_run(self):
        import time
        wd = tempfile.mkdtemp(); rt = Runtime(wd); rt.new(inv()); httpd, port = self._server(rt)
        code, d = self._call(port, "/api/session"); self.assertEqual(code, 200); self.assertIn("suite-licence", d["ready"]); self.assertIn("Platform", d["products"])
        code, d = self._call(port, "/api/action", {"action": "done", "step": "suite-licence", "by": "asha", "note": "licence loaded"}, token="wrong"); self.assertEqual(code, 403)
        code, d = self._call(port, "/api/action", {"action": "approve", "step": "plt-quartz", "by": "agent"}); self.assertEqual(code, 400)
        code, d = self._call(port, "/api/action", {"action": "skip", "step": "plt-backup", "by": "asha", "note": "no"}); self.assertEqual(code, 400)
        code, d = self._call(port, "/api/action", {"action": "run", "step": "plt-quartz", "by": "asha", "dry_run": True}); self.assertEqual(code, 200)
        for _ in range(50):
            code, j = self._call(port, "/api/job")
            if j.get("state") != "running": break
            time.sleep(0.1)
        self.assertEqual(j["state"], "done"); self.assertIn("quartzjobtool", j["result"]["command"])
        code, d = self._call(port, "/api/action", {"action": "run", "step": "plt-installer", "by": "asha"}); self.assertEqual(code, 200); self.assertTrue(d["terminal"])   # opens in the page terminal
        for _ in range(50):
            code, j = self._call(port, "/api/job")
            if j.get("state") != "running": break
            time.sleep(0.1)
        self.assertEqual(j["state"], "failed")   # no approvals yet; refused by policy inside the job
        code, d = self._call(port, "/api/step/plt-installer"); self.assertIn("plt-quartz", d["dependants"])
        code, d = self._call(port, "/api/audit"); self.assertTrue(d["ok"])
        httpd.shutdown(); rt.lock.release(); shutil.rmtree(wd)

    def test_readonly_rejects_actions(self):
        wd = tempfile.mkdtemp(); rt = Runtime(wd); rt.new(inv()); httpd, port = self._server(rt, readonly=True)
        code, d = self._call(port, "/api/session"); self.assertTrue(d["readonly"])
        code, d = self._call(port, "/api/action", {"action": "done", "step": "suite-licence", "by": "asha", "note": "licence loaded ok"}); self.assertEqual(code, 403)
        httpd.shutdown(); rt.lock.release(); shutil.rmtree(wd)


class ReplanTests(unittest.TestCase):
    def test_replan_carries_state_and_adds_new_steps(self):
        wd = tempfile.mkdtemp(); rt = Runtime(wd); rt.new(inv()); rt.session.policy["distinct_os_users_for_class"] = []
        rt.done("suite-licence", "asha", "licence loaded and verified"); rt.approve("plt-quartz", "asha")
        # simulate an older plan that lacked the respcheck step
        rt.session.steps = [s for s in rt.session.steps if not s.id.endswith("-respcheck")]
        for s in rt.session.steps:
            s.needs = [n for n in s.needs if not n.endswith("-respcheck")]
        rt.store.save(rt.session)
        r = rt.replan("asha", "picked up new package")
        self.assertIn("plt-installer-respcheck", r["added"]); self.assertEqual(r["removed"], [])
        self.assertEqual(rt.session.step("suite-licence").status, "done"); self.assertEqual(len(rt.session.step("plt-quartz").approvals), 1)
        self.assertIn("plt-installer-respcheck", rt.session.step("plt-installer").needs)
        ok, msg = rt.verify_all(); self.assertTrue(ok, msg)
        rt.lock.release(); shutil.rmtree(wd)


class PreflightTests(unittest.TestCase):
    def test_guided_install_does_not_need_manifest_and_preflight_does_not_fail_step(self):
        wd = tempfile.mkdtemp(); rt = Runtime(wd); rt.new(inv(paths=dict(BASE["paths"], INSTALLER_DIR="/nonexistent-dir")))
        rt.session.policy["distinct_os_users_for_class"] = []
        complete_until(rt, "plt-installer"); rt.approve("plt-installer", "asha"); rt.approve("plt-installer", "vikram")
        with self.assertRaises(PolicyError) as cm:
            rt.run("plt-installer", "asha")          # installer dir missing -> executor error, not a manifest error
        self.assertNotIn("manifest", str(cm.exception))
        rt.lock.release(); shutil.rmtree(wd)

    def test_full_mode_missing_backup_is_preflight(self):
        root, i = make_env(); wd = os.path.join(root, "wd"); rt = Runtime(wd); rt.new(i); rt.session.policy["distinct_os_users_for_class"] = []
        s = rt.session
        for e in s.steps:
            if e.id == "plt-installer": break
            if e.status not in ("done", "skipped") and e.kind != "info": e.status = "done"
        rt.store.save(s); rt.approve("plt-installer", "asha"); rt.approve("plt-installer", "vikram")
        with self.assertRaises(PolicyError) as cm:
            rt.run("plt-installer", "asha")
        self.assertIn("No verified", str(cm.exception))
        self.assertEqual(rt.session.step("plt-installer").status, "approved")              # not failed
        self.assertFalse(any(e.product == "Rollback" for e in rt.session.steps))           # no rollback proposed
        rt.lock.release(); shutil.rmtree(root)


class PreflightStepTests(unittest.TestCase):
    def test_preflight_precedes_respcheck_and_reports_problems(self):
        root, i = make_env(); wd = os.path.join(root, "wd"); i["automation"] = "guided"; i["install_mode"] = "console"
        rt = Runtime(wd); rt.new(i)
        self.assertIn("plt-installer-preflight", rt.session.step("plt-installer-respcheck").needs)
        r = rt.run("plt-installer-preflight", "asha", dry_run=True)
        self.assertIn("checks", r)
        # mock env: tomcat context still deployed, JAVA_HOME not 17 -> problems listed, nothing executed
        self.assertTrue(any("unica.xml is still deployed" in p for p in r["problems"]))
        complete_until(rt, "plt-installer-preflight")
        with self.assertRaises(PolicyError) as cm:
            rt.run("plt-installer-preflight", "asha")
        self.assertIn("not started", str(cm.exception)); self.assertEqual(rt.session.step("plt-installer-preflight").status, "pending")
        self.assertFalse(any(e.product == "Rollback" for e in rt.session.steps))
        rt.lock.release(); shutil.rmtree(root)


class RestoreSafetyTests(unittest.TestCase):
    def test_restore_refuses_path_traversal(self):
        import tarfile, io
        wd = tempfile.mkdtemp(); target = os.path.join(wd, "home"); os.makedirs(target); Path(os.path.join(target, "f")).write_text("x")
        r = ops.backup_files(wd, "Platform", [target], False)
        # rebuild the archive with an escaping member and re-register it so the checksum matches
        bad = os.path.join(wd, "backups", "evil.tar.gz")
        with tarfile.open(bad, "w:gz") as t:
            t.add(target, arcname=target.lstrip("/")); ti = tarfile.TarInfo("etc/evil"); ti.size = 1; t.addfile(ti, io.BytesIO(b"x"))
        m = ops.Manifest(wd); m.add("files", "Platform", bad, {"paths": [target], "members": 2})
        with self.assertRaises(ops.OpError) as cm:
            ops.restore_files(wd, "Platform", False)
        self.assertIn("outside the restore paths", str(cm.exception))
        shutil.rmtree(wd)


class UnicaStateTests(unittest.TestCase):
    def test_plan_has_state_and_postverify_steps(self):
        _, steps = planner.build_plan(inv(products=["Platform", "Campaign"]))
        by = {s.id: s for s in steps}
        self.assertIn("plt-installer-unica-state", by["plt-installer-preflight"].needs)
        self.assertEqual(by["platform-postverify"].operation.name, "post_verify"); self.assertIn("plt-deploy", by["platform-postverify"].needs)
        self.assertIn("platform-postverify", by["platform-complete"].needs)
        self.assertIn("cmp-installer-unica-state", by["cmp-installer-preflight"].needs)

    def test_unica_state_without_db_skips_db_and_writes_baseline(self):
        from agent import checks
        wd = tempfile.mkdtemp()
        r = checks.unica_state(wd, inv(), ops.Credentials(False), "Platform", False)
        self.assertTrue(any("database checks skipped" in n for n in r["notes"]))
        self.assertTrue(os.path.exists(os.path.join(wd, "baseline", "Platform.json")))
        shutil.rmtree(wd)

    def test_unica_state_db_problems_with_fake_client(self):
        from agent import checks
        wd = tempfile.mkdtemp(); i = inv(db={"type": "oracle", "host": "h", "port": "1521", "name": "orcl", "user": "u", "schema": "u"}); c = ops.Credentials(False); c.set("db:u", "x")
        answers = {"v$session": "3", "INVALID": "2", "dba_free_space": "512", "session_privs": "CREATE TABLE,CREATE INDEX", "usch_task": "12", "about": "version 12.1.11"}
        def fake(inv_, creds, sql, timeout=60):
            for k, v in answers.items():
                if k in sql: return v
            return "0"
        with mock.patch.object(checks, "query", fake):
            r = checks.unica_state(wd, i, c, "Platform", False)
        self.assertFalse(r["ok"]); self.assertTrue(any("active session" in p for p in r["problems"])); self.assertTrue(any("free" in p for p in r["problems"]))
        self.assertEqual(r["baseline"]["invalid_objects"], 2); self.assertEqual(r["baseline"]["scheduled_jobs"], 12)
        # post verify: version wrong, jobs dropped, invalid rose
        answers.update({"about": "version 12.1.11", "usch_task": "10", "INVALID": "5"})
        with mock.patch.object(checks, "query", fake), mock.patch.object(ops, "postchecks", return_value={"ok": True}):
            r2 = checks.post_verify(wd, i, c, "Platform", "26.1.0", False)
        self.assertFalse(r2["ok"]); self.assertEqual(len([p for p in r2["problems"] if "about" in p or "jobs dropped" in p or "invalid objects rose" in p]), 3)
        shutil.rmtree(wd)

    def test_query_rejects_non_select(self):
        from agent import checks
        with self.assertRaises(checks.CheckError):
            checks.query(inv(db={"type": "oracle", "host": "h", "name": "o", "user": "u"}), ops.Credentials(False), "DELETE FROM x")
        with self.assertRaises(checks.CheckError):
            checks.query(inv(db={"type": "oracle", "host": "h", "name": "o", "user": "u"}), ops.Credentials(False), "SELECT 1; DROP TABLE x")


class UpgradeMethodTests(unittest.TestCase):
    def test_inventory_decides_route(self):
        _, steps = planner.build_plan(inv(upgrade_method="in_place"))
        by = {s.id: s for s in steps}
        self.assertEqual(by["platform-route"].status, "done"); self.assertEqual(by["fu-plt-config"].status, "skipped"); self.assertEqual(by["plt-installer"].status, "pending")
        self.assertEqual(by["fu-clean-env"].status, "skipped")      # no product uses Fast Upgrade
        self.assertEqual(by["plt-backup"].status, "pending")         # gates never skipped
        _, steps = planner.build_plan(inv(upgrade_method="fast_upgrade"))
        by = {s.id: s for s in steps}
        self.assertEqual(by["platform-route"].status, "done"); self.assertEqual(by["plt-installer"].status, "skipped"); self.assertEqual(by["fu-plt-config"].status, "pending"); self.assertEqual(by["fu-clean-env"].status, "pending")

    def test_method_not_documented_stays_decision(self):
        _, steps = planner.build_plan(inv(products=["Platform", "Journey"], upgrade_method="fast_upgrade", source_version="25.1.1"))
        by = {s.id: s for s in steps}
        self.assertEqual(by["platform-route"].status, "done")   # single documented route (in-place)
        self.assertTrue(any("ignored" in n for n in by["platform-route"].notes))
        self.assertEqual(by["plt-installer"].status, "pending")

    def test_bad_method_rejected(self):
        with self.assertRaises(ValueError):
            planner.build_plan(inv(upgrade_method="sideways"))


class RecordedResponseTests(unittest.TestCase):
    def test_console_run_records_and_templatises(self):
        root, i = make_env(); wd = os.path.join(root, "wd"); i["automation"] = "guided"; i["install_mode"] = "console"
        tdir = Path(root) / "tpl"; tdir.mkdir()
        unica = os.path.dirname(i["paths"]["PLATFORM_HOME"])
        inst = os.path.join(i["paths"]["INSTALLER_DIR"], "HCL_Unica_Installer_26.1.0.sh")
        script = "#!/bin/sh\nwhile [ $# -gt 0 ]; do if [ \"$1\" = \"-r\" ]; then printf 'USER_INSTALL_DIR=%s\\nUNICA_DB_HOSTNAME=dbhost\\nUNICA_DB_USERNAME=unica\\nUNICA_DB_PASSWORD=s3cret\\n' '" + unica + "' > \"$2\"; fi; shift; done\necho done\n"
        Path(inst).write_text(script); os.chmod(inst, 0o755)
        with mock.patch.object(ops, "TEMPLATES", tdir):
            rt = Runtime(wd); rt.new(i); rt.session.policy["distinct_os_users_for_class"] = []
            with mock.patch.dict(dispatch.OPERATIONS, {"preflight": lambda c, a, d: {"ok": True, "problems": []}, "unica_state": lambda c, a, d: {"ok": True, "problems": [], "notes": []}}):
                complete_until(rt, "plt-installer")
                for sid in ("plt-installer-unica-state", "plt-installer-preflight", "plt-installer-respcheck"):
                    if rt.session.step(sid).status != "done":
                        rt.run(sid, "asha")
            rt.approve("plt-installer", "asha"); rt.approve("plt-installer", "vikram")
            r = rt.run("plt-installer", "asha")
            self.assertTrue(r["response_template"]["recorded"])
            t = (tdir / "installer.properties").read_text()
            self.assertIn("{{UNICA_HOME}}", t); self.assertIn("{{DB_HOST}}", t); self.assertIn("{{DB_PASSWORD}}", t); self.assertNotIn("s3cret", t)
            self.assertFalse(os.path.exists(os.path.join(wd, "run", "recorded-installer.properties")))
            self.assertTrue((tdir / "Platform.mariadb.tomcat.properties").exists()); self.assertTrue((tdir / "Platform.properties").exists())
        rt.lock.release(); shutil.rmtree(root)

    def test_installer_prefers_bin(self):
        d = tempfile.mkdtemp()
        for n in ("HCL_Unica_Installer_26.1.0.0.sh", "HCL_Unica_Installer_26.1.0.0.bin"):
            Path(os.path.join(d, n)).write_text(""); os.chmod(os.path.join(d, n), 0o755)
        cmd = executors.unica_installer({"paths": {"INSTALLER_DIR": d, "PLATFORM_HOME": "/x/Platform"}}, {"mode": "console"})
        self.assertTrue(cmd.argv[0].endswith(".bin")); self.assertEqual(cmd.argv[1:3], ["-i", "console"])
        shutil.rmtree(d)


class AutoTests(unittest.TestCase):
    def test_auto_runs_checks_and_stops_at_humans(self):
        wd = tempfile.mkdtemp(); rt = Runtime(wd); rt.new(inv(upgrade_method="in_place")); rt.session.policy["distinct_os_users_for_class"] = []
        r = rt.auto("asha")
        self.assertEqual(r["ran"], [])                       # only gates are ready at the start
        self.assertTrue(any(w["step"] == "suite-licence" and "done" in w["why"] for w in r["waiting"]))
        with mock.patch.dict(dispatch.OPERATIONS, {"preflight": lambda c, a, d: {"ok": True, "problems": []}, "unica_state": lambda c, a, d: {"ok": True, "problems": [], "notes": []}}):
            complete_until(rt, "plt-installer-unica-state")
            r = rt.auto("asha")
        self.assertEqual(r["ran"], ["plt-installer-unica-state", "plt-installer-preflight", "plt-installer-respcheck"])
        self.assertTrue(any(w["step"] == "plt-installer" and "terminal" in w["why"] for w in r["waiting"]))
        rt.done("plt-installer", "asha", "ran from the terminal in console mode, exit 0")   # simulate the terminal run
        rt.approve("plt-quartz", "asha"); rt.approve("plt-quartz", "vikram")
        rt.lock.release(); shutil.rmtree(wd)


class TerminalAndPreapprovalTests(unittest.TestCase):
    def test_pty_bridge_answers_prompts(self):
        d = tempfile.mkdtemp(); sc = os.path.join(d, "prompt.sh")
        Path(sc).write_text("#!/bin/sh\nprintf 'Install dir? '\nread X\necho \"got $X\"\nexit 0\n"); os.chmod(sc, 0o755)
        import threading, time
        b = executors.PtyBridge(); log = open(os.path.join(d, "l.log"), "w")
        t = threading.Thread(target=lambda: b.spawn([sc], d, None, log)); t.start()
        for _ in range(50):
            data, n = b.read(0)
            if b"Install dir?" in data: break
            time.sleep(0.05)
        b.write("/opt/x\n"); t.join(5); log.close()
        data, _ = b.read(0)
        self.assertIn(b"got /opt/x", data); self.assertEqual(b.exit_code, 0); self.assertTrue(b.done)
        shutil.rmtree(d)

    def test_preapprove_policy_and_bulk(self):
        wd = tempfile.mkdtemp(); rt = Runtime(wd); rt.new(inv(upgrade_method="in_place"))
        with self.assertRaises(PolicyError):
            rt.preapprove("asha", product="Platform", note="CAB-1234 approved on 8 Oct")
        rt.set_policy("allow_preapproval", "true", "asha", "Allowed by change manager R. Iyer for QA")
        with self.assertRaises(PolicyError):
            rt.preapprove("asha", product="Platform", note="short")
        done = rt.preapprove("asha", product="Platform", note="CAB-1234 approved on 8 Oct")
        self.assertIn("plt-installer", done); self.assertIn("plt-quartz", done); self.assertNotIn("plt-backup", done)   # gate has no operation in guided mode
        self.assertEqual(rt.session.step("plt-installer").status, "approved")
        done2 = rt.preapprove("vikram", product="Platform", note="CAB-1234 approved on 8 Oct")
        self.assertEqual(len({a["by"] for a in rt.session.step("plt-installer").approvals}), 2)
        ok, msg = rt.verify_all(); self.assertTrue(ok, msg)
        rt.lock.release(); shutil.rmtree(wd)
