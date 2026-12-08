# Design review, 5 October 2026

Honest assessment of the agent as built. Written for the product owner.

## What was tested in this round
- 31 unit tests: planner coverage for all 21 products, every step cited, policy refusals (approvals, ordering, backup gates, conflicts, destructive steps, agent-as-approver, two OS logins), audit tamper detection, executor allow-list, silent-install response-file permissions, Fast Upgrade pruning, deterministic step ids, inventory validation, credential refusal.
- Fuzz: 800 random inventories across 15 source versions, 8 database values, 5 app servers, 5 OS values, random product sets including unknown products and null fields. Result: 523 plans, 277 rejected with a clear validation message, 0 crashes.
- End-to-end CLI run on the all-products sample.

## Defects found and fixed in this round
1. Planner crashed on null fields in hand-edited inventories. Added normalisation and validation with clear messages.
2. Step ids for notes and blockers used Python `hash()`, which is salted per process; ids differed between runs. Now SHA-1 based.
3. An execute step could run while earlier gates and executes of other products were still pending. Added `enforce_order`.
4. Choosing Fast Upgrade left in-place steps pending. Added `decide`, which prunes in-place steps and adds a Fast Upgrade pointer. First version also pruned backup gates; fixed, gates are never pruned.
5. Two approvals could be two names typed in one shell. Approvals now record OS user and host; schema-changing steps need two distinct OS logins by default.
6. Recording an execute step as done outside the agent needed no explanation. Now needs a note.
7. Interactive tools return exit 0 even when they log errors. Added automatic logscan of the tool's own logs after each run.
8. Conflicts for other products blocked unrelated executes under ordering. Scoped.
9. Knowledge changes after planning were silent. The CLI now warns when the knowledge hash differs from the plan's.

## Closed after the review (same day)
- Fast Upgrade is now first-class steps per product with executors (configTool, umodbsetup, acUpgradeTool with FAST_UPGRADE_VERSION).
- Multi-host: `split` and `merge`, shared session id and key, per-host audit chains verified on merge.
- Approval signing with a session key; forged approvals are detected (test `test_forged_approval_detected`).
- Silent-install response files validated (install dir, empty passwords, permissions).
- 37 tests. Fuzz 800 inventories, 0 crashes.

## Added for end-to-end automation (5 Oct, evening)
- Full mode: backups, app-server control, silent installs, documented SQL, post-checks, rollback with incident report. 49 tests including a full rollback chain with real file restore.
- Response-file templates are PLACEHOLDERS: QA must generate the real ones from the installer (knowledge/response_templates/README.md). Until then silent install is refused per product with a clear message.
- Oracle and SQL Server backups land on the database server; the agent records the remote path and verifies through the tool's exit status. Local verification by checksum applies to MariaDB, PostgreSQL and all file archives.

## v2 refactor (7 Oct)
- Plan is a dependency graph with explicit `needs`; Fast Upgrade branches, multi-host and rollback compose without positional rules. Graph validated for unknown needs and cycles at `new`.
- Steps carry an explicit Operation (name, class, args) and a mode; no more type flipping or notes parsing.
- `runtime.py` split into model, store, policy, dispatch, signer, runtime.
- Signer interface with an external-command hook for PAM/SSO; default remains the session key.
- Post-checks retry with a configurable interval; URLs come from `base_url` in the inventory.
- Resume: steps left running by a dead process are marked interrupted and need done/fail/reset.
- Dispatch fails a tool step when its own log matches a known HIGH pattern, even with exit 0.
- 32 tests, graph fuzz, full rollback chain, external signer, cross-host import.

## Found in the mock-server walk-through (7 Oct) and fixed
- A failed deploy after a successful install did not propose a rollback (only install/schema failures did). Now any failure in a product that is past an install proposes one.
- Full mode still raised 'no confirmed backup' and 'configuration not exported' as blockers although the agent performs both. Suppressed in full mode.
- The plan export had no step id column; operators need it for ack/approve/run. Added.
- Sessions created before a new policy key was added could not set it. Loaded sessions now receive new defaults.
- App-server wait was a fixed 600 s; now policy appserver_wait_s.
- No unattended way to supply a database password for QA automation; UAGENT_PW_<key> for one process, documented as QA-only.
- The interrupted-step path was exercised for real when the sandbox killed the process mid-deploy: the step was flagged, everything else refused, fail proposed the rollback.

## Found in QA Phase 3 (7 Oct) and fixed
- Guided mode demanded an agent manifest backup before the installer although the backup is a recorded human gate. Manifest verification now applies to full mode and to restores only.
- A pre-check refusal (manifest, response file, STOP) marked the step failed and could propose a rollback although nothing had run. Pre-checks now raise PreflightError: the step keeps its status, the refusal is audited, no rollback.
- Plans built before a planner change did not contain new steps. Added `replan`, which carries over statuses, approvals and notes.

## Found by QA on the real server (8 Oct) and fixed
- Lock treated 'permission denied' on another user's pid as a dead process; a live agent could be taken over. Now alive.
- Installer matched by prefix picked a .sh; HCL's Linux installer is .bin. .bin preferred on Linux, .exe on Windows.
- Response templates were per product only; now per product, database and app server with a fallback.
- No documented procedure for closing assessment findings; added to the Administrator Guide and README.

## Where the design is still not the best it can be
These are real gaps. Each has a reason and a proposed fix.

| Gap | Why it matters | Proposed fix | When |
|---|---|---|---|
| Approver identity is an OS login (signatures prove provenance, not identity) | A bank will ask how the two-person rule is enforced | Plug the customer's PAM or per-user keys into the signer in `agent/multihost.py` | Before customer release |
| Installer answers are visible only in silent mode | Console mode leaves the agent with the exit code and the post-run logscan | Response-file templates per product for QA to fill; console mode as fallback | QA pilot |
| Windows and AIX untested | Half the customer base is Windows | Run collectors and dry-runs on QA Windows and AIX servers | QA pilot |
| No conversational layer | Log reading for unknown errors, plain-language explanation | Optional on-prem model behind the MaxAI OSS interface, read-only, no execution authority | After QA |
| Knowledge is only as good as the guides | Eight conflicts are still open; several guides contain broken SQL | Product and documentation own the conflict register; the agent will keep blocking on open ones | Now |

## What I would not change
- Rules, not a model, decide routes, gates and versions. Deterministic and testable.
- Every step cites a guide and page. The customer can check the agent.
- The agent never picks a side in a documentation conflict.
- Destructive steps are never executed and that cannot be configured away.
- Standard library only, no network, no service. Fits a bank network.
