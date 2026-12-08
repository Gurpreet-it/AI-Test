# Security model

**Where it runs.** On the Unica server, as the same non-root OS user that installed Unica (the installers require this). No network calls out. No service, no listening port.

**What it can execute.** Only binaries in the allow-list in `agent/executors.py`: the HCL Unica master installer, quartzjobtool, preUpgradeTool, acUpgradeTool, segmentUpgradeTool, aciUpgradeTool and its runtab/lrntab/crhtab/usrtab variants, and `helm`. Paths come from the inventory; the agent does not search the filesystem. Anything else is refused.

**Sign-off.** Every EXECUTE step needs approval by a named person. Steps that change schemas (installer, acUpgradeTool, aciUpgradeTool, helm) need two distinct named approvers from two different OS logins (recorded with host). An execute step also cannot run until every earlier gate, decision, execute and verify step is recorded. The approver cannot be "agent", "auto" or "system". `--dry-run` needs no approval and never executes.

**Gates.** An execute step is refused while its product's backup gate is not recorded done, or while a DOC CONFLICT for that product is unacknowledged. Acknowledging a conflict needs a note naming who in product or support gave the answer.

**Full-automation mode.** The agent performs backups, app-server control, silent installs, documented SQL and post-checks itself. Additional controls: database and file backups are verified (size, SHA-256, archive listing) and recorded in `backups/manifest.json`; an install or schema step is refused unless the product's backups re-verify at that moment; SQL runs only from `knowledge/sql/<id>/<db>.sql` with a `meta.json` naming the HCL source, and the agent refuses when HCL has not documented the statement for the customer's database; `allow_schema_execution` is off by default and can be turned on only with a note naming the customer's security owner; database passwords are prompted with getpass, kept in process memory, passed via environment variables or a mode-600 parameter file deleted immediately after, and redacted from tool output before it is logged; a `STOP` file in the workdir halts every operation; a lock file allows one agent per workdir; every subprocess has a timeout.

**Unattended runs.** For QA automation only, a database password may be supplied as UAGENT_PW_<KEY> in the environment of one agent process. It is read once into memory and never written. Do not set it in a profile or a job definition that is logged.

**Restore.** When an install or schema step fails, the agent inserts a rollback plan scoped to the products touched so far: stop the app server, restore product directories and `jre` from the verified archives, restore the system tables from the verified backups, redeploy and run post-checks, write `reports/incident.md` with the timeline from the audit. Nothing else can run while a rollback is pending. Restore steps need two approvals from two logins and re-verify the backup checksum before extracting.

**Destructive steps.** Steps that delete or alter data (SQL against system tables, column drops) are type DESTRUCTIVE. They are shown with their source. They cannot be approved, run or skipped. The operator does them manually and records them. `allow_destructive_execution` exists in the policy only so that its value `false` is visible; the agent has no code path that reads it as `true`.

**Credentials.** The collectors refuse to run if the config contains a password, secret or token key. Inventory and audit records pass through a scrubber that masks such keys. Interactive tools (installer, acUpgradeTool) prompt the operator directly; the agent never passes passwords. For silent installs the agent refuses a world-readable response file.

**Approval signing.** `new` creates a random 32-byte session key (`session.key`, mode 0600). Every approve, decide, done, ack and skip carries an HMAC-SHA256 over session id, step, action, approver name, OS user, host and time. `run` refuses approvals whose signature does not verify (so editing session.json by hand does not grant approval) and `audit` re-verifies every signed record. This proves provenance through the agent, not identity: identity rests on the OS login. For customers that need stronger identity, replace the signer with the customer's PAM or a per-user key (the signer is one function in `agent/multihost.py`).

**Response files.** Silent installs are validated without echoing the file: USER_INSTALL_DIR must be present and match an inventory path, password keys must not be empty, the file must not be world-readable. Delete the file after the run.

**Audit.** `audit.jsonl` is append-only and hash-chained. `uagent.py audit` verifies the chain and fails on any edit. The customer owns the workdir.

**Knowledge provenance.** Every planned step carries guide id and page. Rules from the internal enablement deck are tagged INTERNAL and must be reviewed before the package goes outside HCL.

**Known limits.** No cross-host orchestration; one session per host. No LLM in this package; an optional on-prem model can be added for log reading and must not be given execution authority.

**Packaging for release.** Sign the archive, publish checksums, include an SBOM (standard library only), and pin the Python minimum version. Rebuild `knowledge_version` on every knowledge change.
