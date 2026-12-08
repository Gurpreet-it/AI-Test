# Unica Upgrade Agent

Guided, sign-off-per-step upgrades of HCL Unica to 26.1.0. Runs inside the customer's
network on the Unica servers. No external model, no internet, no installs beyond Python 3.8+.

## Two modes

| | guided (default) | full (`AUTOMATION=full`) |
|---|---|---|
| Plan, gates, decisions, conflicts, audit | agent | agent |
| Backups (database, files, configTool export) | human, recorded | **agent**, verified by size, checksum and archive listing before the gate clears |
| Stop, undeploy, deploy, start the app server | human | **agent** (Tomcat, JBoss) with health checks |
| Installer | agent launches console mode, human answers | **agent**, silent mode with response files rendered from the inventory (mode 600, deleted after) |
| Upgrade tools (acUpgradeTool, aciUpgradeTool, quartzjobtool, umodbsetup, configTool) | agent | agent |
| Documented SQL (DDL from the guides) | shown to the DBA | **agent**, only where HCL documents it for the customer's database, two approvals, backup verified, `allow_schema_execution` policy on |
| Post-checks | human ticks verify | **agent**: HTTP probes, log scan, version checks; a failed check fails the step |
| Failure | human decides | **agent proposes a rollback plan** (stop, restore files, restore DB, redeploy, incident report) and blocks everything else until it is done |

Full mode is available for Platform, Campaign, Interact, Journey and Plan on Linux with Tomcat or JBoss. Other products and Windows stay guided until QA has proven them.

## Guardrails (both modes)

Named approvals; two approvers from two OS logins for installs, schema changes and restores; approvals signed with a session key; every earlier step complete before an execute; backups verified before any install or schema step; documentation conflicts block installs until acknowledged with the answer; only allow-listed HCL tools and database clients run; SQL only from `knowledge/sql` and only where documented for the database; credentials prompted and held in memory, passed by environment or 0600 parfile, redacted from every log; one agent per workdir (lock); a `STOP` file halts everything; every tool call has a timeout; hash-chained audit log; incident report on failure.

## What it does

| Command | Purpose |
|---|---|
| `engine/collect.sh` / `engine/collect.ps1` | Read-only environment scan into `inventory.json`. Refuses to run if the config holds a password. |
| `uagent.py new` | Builds the plan for every product in the inventory, in HCL's install order, with a guide and page citation on every step. Writes the engine assessment and Fast Upgrade runbook to `reports/`. |
| `uagent.py status` / `plan` / `show` | What is next, the full plan, one step with its command preview, checkpoint and rollback. |
| `uagent.py approve` / `run` | A named person approves; the agent runs the allow-listed tool attached to the operator's terminal. `--dry-run` shows the exact command without approvals. |
| `UPGRADE_METHOD` (inventory) | `ask`, `in_place` or `fast_upgrade`. Set it and the route is decided at `new` from the inventory, audited, with the other branch skipped; leave `ask` for a per-product decision step. |
| `uagent.py decide` | Record a route or option decision. Choosing Fast Upgrade prunes that product's in-place steps (gates stay) and adds a Fast Upgrade step. |
| `uagent.py preapprove --by NAME --product P --note TEXT` (and the button) | Approve every executable step of a product in one signed action, change-board style. Off by default (`allow_preapproval`); enabling it needs a note. The two-login rule still applies: the second approver pre-approves from their own login. |
| UI terminal panel | Console-mode installers run inside the page under a pseudo-terminal; prompts are answered there and everything printed goes to the step log. |
| `uagent.py auto --by NAME` (and the **Auto** button) | Run every ready step that needs no person and every step that already has its approvals; stop at the first gate, decision, conflict, approval or console-mode installer and list it. |
| `uagent.py done STEP [STEP ...]` | Several steps in one command. |
| `uagent.py replan --by NAME` | Rebuild an existing plan with the current knowledge and planner after installing a new package. Statuses, approvals and notes are carried over for steps that still exist; new steps start pending; removed steps are listed and audited. A plan never changes on its own. |
| `uagent.py unica-state [PRODUCT]` | Read-only Unica state check, also a plan step before every installer: no flowchart or listener running, no other active sessions on the schema, free space, migration privileges, invalid-object and scheduled-job baseline, custom audience levels, custom files, JRE certificates, installer temp, ulimit, hostname. Database password prompted; SELECT only. Writes `baseline/<product>.json`. |
| (plan step) `<product>-postverify` | After the deploy: version in the configuration equals the target, configuration diff against the pre-upgrade export (lost settings fail), scheduled jobs not fewer than baseline, invalid objects not more than baseline, runtime responds, ERROR lines since the deploy reported. |
| `uagent.py preflight [PRODUCT]` | Read-only environment check, also a plan step before every installer: install user owns the directories, installer present and executable, free disk, JAVA_HOME is a JDK 17, app server port closed and WAR undeployed, listener stopped, database host reachable. Fails the plan with a plain list; nothing is marked failed and no rollback is proposed. |
| (automatic) response-file recording | Every console-mode installer run adds `-r`, so the installer records its answers. The agent blanks passwords, replaces environment values with placeholders and saves the template; silent mode and full automation then work for that product. Nobody writes a response file by hand. |
| `uagent.py validate-response PRODUCT [--file F]` | Check the response files for a silent install without running anything. The same check runs as a plan step (`<product>-installer-respcheck`) before every installer step. |
| `uagent.py fail` / `reset` | Declare an interrupted or externally run step failed (proposes rollback) or safe to rerun. Interrupted steps are detected on start-up from heartbeats. |
| `uagent.py import-status` | Import completed steps from another host's session so cross-host dependencies are satisfied. |
| `uagent.py done` / `ack` / `skip` | Record manual steps, acknowledge documentation conflicts with the answer from product or support, skip optional steps with a reason. |
| `uagent.py logscan` | Match installer and upgrade-tool logs against 21 known patterns with cause and fix. |
| `uagent.py audit` | Verify the hash-chained audit log and the approval signatures. |
| `uagent.py ui [--port N] [--readonly]` | Local web UI on 127.0.0.1 (reach it over your SSH tunnel). Dashboard with per-product progress; plan with filters (ready, blocked, failed, done, product, kind) and search; step panel with dependencies, approvals, dry-run preview and actions; runs execute in the background with a live log tail; confirmations on run, fail and reset; per-process request token; `--readonly` for auditors. Same runtime and policy as the CLI; actions carry the OS login that started the UI, so two approvers run two UIs. Console-mode installers still need the CLI. |
| `uagent.py split` / `merge` | Split one plan into per-host workdirs (Platform host, Journey host, Kubernetes bastion) and merge their audits and status back into one record. |

Step types: **GATE** (must be recorded done before the next execute), **DECISION** (route or option to record),
**MANUAL**, **EXECUTE** (runs through the agent after sign-off), **DESTRUCTIVE** (shown, never run),
**VERIFY**, **CONFLICT** (blocks until acknowledged), **INFO**.

## Product coverage (26.1.0)

| Product | Route source | Executable steps | Notes |
|---|---|---|---|
| Platform, Campaign, Optimize, Interact, Deliver, Contact Central, Content Integration, Insights, Cognos | Public Upgrade Paths page | installer, quartzjobtool, preUpgradeTool, acUpgradeTool, segmentUpgradeTool, aciUpgradeTool (+runtab/lrntab/crhtab/usrtab) | |
| Plan, Journey, Offer Management, Segment Central, Audience Central | Own guide | installer | Journey minimum base depends on the database |
| Detect | Own guide | installer | 26.1.0 -> IF1 only; older Detect is a clean install |
| CDP | Own guide | `helm upgrade --atomic` | 12.1.8+ only; Kubernetes |
| Collaborate, RTP, MaxAI, MaxAI CDM | none documented | - | The agent says so and lists the risks. New installs follow the install guides |

Fast Upgrade is modelled as first-class steps (gates, DBA imports as DESTRUCTIVE, configTool, acUpgradeTool with -DFAST_UPGRADE_VERSION, aciUpgradeTool, umodbsetup) for Platform, Campaign, Interact, Plan, Journey and COM, and as guided pointer steps for Deliver, Content Integration, Contact Central, Audience/Segment Central, Insights and Cognos. `decide` on the route step keeps the chosen hop's steps and skips the other's; gates are never skipped.

## Quick start, minimal (one host)

Four commands on the server; everything else in the browser.

```bash
unzip -o unica-upgrade-agent.zip && cd unica-upgrade-agent && python3 -m unittest discover -s tests
cp samples/inventory.conf my.conf && vi my.conf && ./engine/collect.sh my.conf inventory.json
python3 uagent.py --workdir ./upg new --inventory inventory.json
python3 uagent.py --workdir ./upg ui --port 8765        # then: ssh -L 8765:127.0.0.1:8765 <server>; open http://127.0.0.1:8765/
```

In the page: press **Auto**. The agent runs every check and every already-approved step and stops at the first thing that needs a person, listing it. Record the gate, decide, acknowledge or approve from the step panel, press Auto again. A console-mode installer opens in a terminal panel inside the page; you answer its prompts there, and the response template is recorded for silent runs later. Nothing after the four setup commands needs a shell.

## Quick start, command line (one host)

```bash
cp samples/inventory.conf my.conf        # fill it; never add passwords
./engine/collect.sh my.conf inventory.json
python3 uagent.py --workdir ./upg-2026-10 new --inventory inventory.json
python3 uagent.py --workdir ./upg-2026-10 plan -o plan.md
python3 uagent.py --workdir ./upg-2026-10 status
python3 uagent.py --workdir ./upg-2026-10 done plt-backup --by "A. Rao" --note "RMAN backup verified"
python3 uagent.py --workdir ./upg-2026-10 approve plt-installer --by "A. Rao"
python3 uagent.py --workdir ./upg-2026-10 approve plt-installer --by "V. Mehta"
python3 uagent.py --workdir ./upg-2026-10 run plt-installer --by "A. Rao" --dry-run
python3 uagent.py --workdir ./upg-2026-10 run plt-installer --by "A. Rao"
python3 uagent.py --workdir ./upg-2026-10 audit
```

Distributed topology: `split` the plan per host, run each host's workdir where the binaries live, `merge` at the end.
Cloud-native products: run on the operator workstation where `helm` and `kubectl` already work.

## Knowledge files (the product)

| File | Content |
|---|---|
| `knowledge/products.json` | Per-product routes, gates, steps, defects and risks, each with guide id and page |
| `knowledge/conflicts.json` | Documentation conflict register (12 entries, status and owner) |
| `knowledge/sources.json` | Guide catalogue; PUBLIC vs INTERNAL |
| `knowledge/upgrade_paths.json`, `compatibility_matrix.json`, `product_rules.json`, `known_issues.json` | Engine data |

`knowledge_version` in every session is a hash of these files, so a report can be tied to the knowledge it was built from.

## Platform support

| | Linux | AIX | Windows |
|---|---|---|---|
| Agent (plan, approvals, audit, logscan, diff) | Yes | Yes with Python 3.8+ (AIX Toolbox) | Yes |
| Collector | `collect.sh` | `collect.sh` | `collect.ps1` (new, untested on a Unica server) |
| Executors | Yes | Yes | `.bat` selection implemented, untested |

## Tests

`python3 -m unittest discover -s tests -v` (32 tests: planner coverage, policy refusals, audit tamper detection, executor allow-list).


## Closing the findings in assessment.md

The assessment is a snapshot taken at `new`. Findings are closed by recording the matching plan step; `status` shows them leaving the blocked list.

| Finding in assessment | Plan step | Command |
|---|---|---|
| BLOCKER: licences | `suite-licence` (gate) | `done suite-licence --by NAME --note "licence loaded, seen in Platform > Licensing"` |
| HIGH or MEDIUM environment (JDK, app server patch, OS, database) | `env-<id>` (gate) | Fix the environment, then `done env-<id> --by NAME --note "..."`; or note who accepted the deviation |
| BLOCKER: unsupported app server (WebSphere, WebLogic) | `blocker-<id>` (info, blocked) | Migrate to Tomcat or JBoss first; then `ack blocker-<id> --by NAME --note "..."` |
| BLOCKER: no documented upgrade path for a product | `<product>-nopath` | `ack` with the support or product answer; the product is upgraded outside the agent |
| DOC CONFLICT | `conflict-<id>` | `ack conflict-<id> --by NAME --note "who in product answered, what they said, date"` |
| HIGH: pre-upgrade checks not clean | `cmp-preupgrade` (Campaign) | Runs through the agent as a step |
| Gate: backup, config export, services stopped | `plt-backup`, `plt-undeploy` and the product equivalents | `done` with what was done and where the files are |
| LOW, INFO | none | Informational; nothing to record |

A finding that is wrong for the server is a knowledge defect: log it with the guide page, and the knowledge owner corrects the JSON. `replan` then removes the step.

## Documentation (docs/)

| Document | Audience | Format |
|---|---|---|
| Administrator_Guide.docx | Services and QA: install, configure, operate, policies, knowledge maintenance | Word |
| Red_Book.docx | Everyone doing an upgrade: product-by-product steps for in-place and Fast Upgrade, conflicts, rollback, known issues, sources | Word, 31 pages |
| Security_and_Compliance.docx | Customer security teams and HCL security review | Word |
| QA_Runbook.docx | QA: the six-phase test campaign and defect tracker | Word |
| Test_Cases.docx | QA: 112 test cases with prerequisites, test data, steps and expected results, by area (collector, planning, controls, pre-flight, guided upgrade, failure and restore, UI, full automation, Fast Upgrade and multi-host, known issues) | Word |
| Upgrade_Agent_Overview.pptx | Leadership, services, partners: what it is, coverage, guardrails, findings, plan | PowerPoint, 9 slides |
| SECURITY.md, DESIGN_REVIEW.md, RELEASE_CRITERIA.md | Engineering | Markdown |

## Architecture (v2)

| Module | Responsibility |
|---|---|
| `agent/model.py` | Step, Operation, Session. The plan is a dependency graph: each step lists the steps it needs. Readiness is computed, not positional |
| `agent/planner.py` | Builds the graph from the knowledge files. Guided executes carry `tool:*` operations; full mode attaches operations from `automation.json` |
| `agent/policy.py` | Every rule about who may do what and when: approvals, two OS logins, dependencies, conflicts, rollback pending, interrupted steps, policy changes |
| `agent/dispatch.py` | One operation registry wrapping executors and ops. Verifies backups before install and schema classes. Post-checks with retries |
| `agent/store.py` | Atomic session writes, lock, heartbeat, resume after a dead process |
| `agent/signer.py` | Signer interface: session-key HMAC by default; external command hook for the customer's PAM or SSO |
| `agent/runtime.py` | Orchestration only: new, approve, run, decide, done, ack, skip, fail, reset, import-status, export |
| `agent/multihost.py` | Split by host with cross-host needs; import-status; merge with per-host audit verification |

## Status

- Synthetic testing only. Not yet run on a real Unica server. QA pilot is the next gate.
- Optional on-prem LLM layer (log reading, plain-language plan) is a separate component and not required.
- See `docs/SECURITY.md`, `docs/RELEASE_CRITERIA.md` and `docs/DESIGN_REVIEW.md` (open gaps and planned fixes) and `docs/QA_Runbook.docx` (QA test campaign).
