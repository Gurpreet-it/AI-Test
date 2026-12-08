# Release criteria

## QA (internal) release
- All unit tests pass on Linux, Windows and AIX (where Python is available).
- Collector run on at least one real 12.1.x and one real 25.1.x environment per OS in scope.
- Plan reviewed by a services lead for Platform, Campaign, Interact, Journey, Plan, COM, Segment Central, Audience Central, Detect, CDP.
- `split`/`merge` exercised on a two-host QA topology.
- Executors dry-run on real servers; at least one full guided upgrade completed end to end in QA with the audit log reviewed.

## Services and partner release
- Open DOC CONFLICT entries resolved by product or marked with the official answer in `conflicts.json`.
- Known-issue library contains patterns from at least 100 anonymised real upgrade tickets.
- Windows executors tested on a Unica Windows server.
- INTERNAL-tagged rules reviewed; either made PUBLIC with a public source or removed.

## Customer release
- Eval set: every QA scenario plus every ticket-derived scenario passes; pass bar set by the product owner.
- Legal review of the wording the agent uses about supported paths and about steps it will not perform.
- Signed package, checksums, SBOM, release notes mapped to the Unica fixpack the knowledge was built from.
- Named owner in support for `knowledge/` with a cadence tied to Unica fixpacks.
