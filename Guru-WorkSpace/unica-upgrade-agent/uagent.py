#!/usr/bin/env python3
"""Unica Upgrade Agent CLI.

  uagent.py new      --inventory inv.json --workdir ./run1   create a session and plan
  uagent.py status   --workdir ./run1                        counts and next step
  uagent.py plan     --workdir ./run1 [-o plan.md]           full plan with citations
  uagent.py show     --workdir ./run1 <step>                 step detail incl. command preview
  uagent.py approve  --workdir ./run1 <step> --by NAME [--note ..]
  uagent.py run      --workdir ./run1 <step> --by NAME [--dry-run] [--arg k=v ...]
  uagent.py decide   --workdir ./run1 <step> --by NAME --choice "Option 2"   record a route/option decision
  uagent.py auto     --workdir ./run1 --by NAME                    run everything that needs no person; stop and say what does
  uagent.py done     --workdir ./run1 <step> --by NAME [--note ..]
  uagent.py ack      --workdir ./run1 <step> --by NAME --note "who answered and what"
  uagent.py fail     --workdir ./run1 <step> --by NAME --note "what was observed"   declare a step failed (proposes rollback)
  uagent.py reset    --workdir ./run1 <step> --by NAME --note "why rerun is safe"    return an interrupted/failed step to pending
  uagent.py import-status --workdir ./hosts/jrn ../app/session.json                 satisfy cross-host needs
  uagent.py replan   --workdir ./run1 --by NAME [--note ..]   rebuild the plan with the current knowledge; statuses and approvals carried over
  uagent.py skip     --workdir ./run1 <step> --by NAME --reason ..
  uagent.py logscan  --workdir ./run1 FILE [FILE ...]
  uagent.py policy   --workdir ./run1 allow_schema_execution true --by NAME --note "approved by <security owner>"
  uagent.py ui       --workdir ./run1 [--port 8765]           local web UI (127.0.0.1 only; use your SSH tunnel)
  uagent.py audit    --workdir ./run1                        verify the audit chain and approval signatures
  uagent.py split    --workdir ./run1 --host hostA=Platform,Campaign --host hostB=Journey --out ./hosts
  uagent.py merge    --workdir ./run1 ./hosts/hostA ./hosts/hostB --out ./merged
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent.runtime import Runtime  # noqa: E402
from agent.policy import PolicyError  # noqa: E402
from agent.executors import ExecutorError  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(prog="uagent", description="Unica Upgrade Agent (offline, sign-off per step)")
    ap.add_argument("--workdir", required=True)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("new"); p.add_argument("--inventory", required=True)
    sub.add_parser("status")
    p = sub.add_parser("plan"); p.add_argument("-o")
    p = sub.add_parser("show"); p.add_argument("step")
    p = sub.add_parser("approve"); p.add_argument("step"); p.add_argument("--by", required=True); p.add_argument("--note", default="")
    p = sub.add_parser("run"); p.add_argument("step"); p.add_argument("--by", required=True); p.add_argument("--dry-run", action="store_true"); p.add_argument("--arg", action="append", default=[])
    p = sub.add_parser("decide"); p.add_argument("step"); p.add_argument("--by", required=True); p.add_argument("--choice", required=True)
    p = sub.add_parser("done"); p.add_argument("step", nargs="+"); p.add_argument("--by", required=True); p.add_argument("--note", default="")
    p = sub.add_parser("auto"); p.add_argument("--by", required=True)
    p = sub.add_parser("preapprove"); p.add_argument("--by", required=True); p.add_argument("--product"); p.add_argument("--steps"); p.add_argument("--note", required=True)
    p = sub.add_parser("ack"); p.add_argument("step"); p.add_argument("--by", required=True); p.add_argument("--note", required=True)
    p = sub.add_parser("fail"); p.add_argument("step"); p.add_argument("--by", required=True); p.add_argument("--note", required=True)
    p = sub.add_parser("reset"); p.add_argument("step"); p.add_argument("--by", required=True); p.add_argument("--note", required=True)
    p = sub.add_parser("import-status"); p.add_argument("session_json")
    p = sub.add_parser("preflight"); p.add_argument("product", nargs="?", default="Platform")
    p = sub.add_parser("unica-state"); p.add_argument("product", nargs="?", default="Platform")
    p = sub.add_parser("validate-response"); p.add_argument("product"); p.add_argument("--file")
    p = sub.add_parser("replan"); p.add_argument("--by", required=True); p.add_argument("--note", default="")
    p = sub.add_parser("skip"); p.add_argument("step"); p.add_argument("--by", required=True); p.add_argument("--reason", required=True)
    p = sub.add_parser("logscan"); p.add_argument("files", nargs="+")
    sub.add_parser("audit")
    p = sub.add_parser("ui"); p.add_argument("--port", type=int, default=8765); p.add_argument("--open", action="store_true"); p.add_argument("--readonly", action="store_true", help="view only: no action buttons, all POSTs rejected")
    p = sub.add_parser("policy"); p.add_argument("key"); p.add_argument("value"); p.add_argument("--by", required=True); p.add_argument("--note", default="")
    p = sub.add_parser("split"); p.add_argument("--host", action="append", required=True, help="hostA=Platform,Campaign"); p.add_argument("--out", required=True)
    p = sub.add_parser("merge"); p.add_argument("dirs", nargs="+"); p.add_argument("--out", required=True)
    a = ap.parse_args(argv)

    if a.cmd == "ui":
        from agent.ui import serve
        try:
            serve(a.workdir, a.port, a.open, a.readonly)
        except PolicyError as e:
            print(f"REFUSED: {e}", file=sys.stderr); sys.exit(3)
        return
    rt = Runtime(a.workdir)
    for w in rt.warnings:
        print(f"WARNING: {w}", file=sys.stderr)
    try:
        if a.cmd == "new":
            inv = json.loads(Path(a.inventory).read_text())
            s = rt.new(inv)
            print(f"Session {s.session_id}: {len(s.steps)} steps. Reports in {a.workdir}/reports/. Run 'status'.")
        elif a.cmd == "status":
            print(json.dumps(rt.status(), indent=2))
        elif a.cmd == "plan":
            text = rt.export()
            if a.o:
                Path(a.o).write_text(text); print(f"Wrote {a.o}")
            else:
                print(text)
        elif a.cmd == "show":
            print(json.dumps(rt.show(a.step), indent=2))
        elif a.cmd == "approve":
            st = rt.approve(a.step, a.by, a.note); print(f"{st.id}: {st.status} ({len(st.approvals)} approval(s))")
        elif a.cmd == "run":
            args = dict(kv.split("=", 1) for kv in a.arg)
            print(json.dumps(rt.run(a.step, a.by, dry_run=a.dry_run, args=args), indent=2))
        elif a.cmd == "decide":
            print(json.dumps(rt.decide(a.step, a.by, a.choice), indent=2))
        elif a.cmd == "done":
            for sid in a.step:
                st = rt.done(sid, a.by, a.note); print(f"{st.id}: {st.status}")
        elif a.cmd == "preapprove":
            print(json.dumps(rt.preapprove(a.by, a.product, a.steps.split(",") if a.steps else None, a.note)))
        elif a.cmd == "auto":
            r = rt.auto(a.by)
            print("ran: " + (", ".join(r["ran"]) or "nothing"))
            for w in r["waiting"]:
                print(f"waiting: {w['step']}  ->  {w['why']}")
        elif a.cmd == "ack":
            st = rt.ack(a.step, a.by, a.note); print(f"{st.id}: {st.status}")
        elif a.cmd == "fail":
            st = rt.fail(a.step, a.by, a.note); print(f"{st.id}: {st.status}")
        elif a.cmd == "reset":
            st = rt.reset(a.step, a.by, a.note); print(f"{st.id}: {st.status}")
        elif a.cmd == "import-status":
            print(json.dumps({"imported": rt.import_status(a.session_json)}))
        elif a.cmd == "preflight":
            from agent import dispatch
            print(json.dumps(dispatch.preflight(rt._ctx(), {"product": a.product}, True), indent=2))
        elif a.cmd == "unica-state":
            from agent import dispatch
            print(json.dumps(dispatch.unica_state(rt._ctx(), {"product": a.product}, False), indent=2, default=str))
        elif a.cmd == "validate-response":
            from agent import dispatch
            print(json.dumps(dispatch.validate_response_files(rt._ctx(), {"product": a.product, "response_file": a.file}, True), indent=2))
        elif a.cmd == "replan":
            print(json.dumps(rt.replan(a.by, a.note), indent=2))
        elif a.cmd == "skip":
            st = rt.skip(a.step, a.by, a.reason); print(f"{st.id}: {st.status}")
        elif a.cmd == "logscan":
            print(rt.logscan(a.files))
        elif a.cmd == "policy":
            print(json.dumps(rt.set_policy(a.key, a.value, a.by, a.note)))
        elif a.cmd == "audit":
            ok, msg = rt.verify_all(); print(("OK: " if ok else "FAIL: ") + msg); sys.exit(0 if ok else 2)
        elif a.cmd == "split":
            from agent import multihost
            hosts = {h.split("=", 1)[0]: [x.strip() for x in h.split("=", 1)[1].split(",") if x.strip()] for h in a.host}
            out = multihost.split(a.workdir, hosts, a.out)
            for h, d in out.items(): print(f"{h}: {d}")
        elif a.cmd == "merge":
            from agent import multihost
            print(json.dumps(multihost.merge(a.dirs, a.out), indent=2))
    except (PolicyError, ExecutorError, KeyError, ValueError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        sys.exit(3)
    finally:
        rt.lock.release()


if __name__ == "__main__":
    main()
