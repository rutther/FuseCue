# Engineering plan and acceptance ledger

Updated: 2026-09-21. This is the active implementation plan for turning the
current Vorntek source into a maintainable, independently deployable release.
`IMPLEMENTATION_STATUS.md` records observed evidence; this file records the work
sequence and acceptance gates.

## Evidence baseline

- Business reference: the reference production installation. The former Hubei host is
  not part of the current architecture and is not a deployment target.
- Production-corresponding CRM source: local commit `7ed9c56`. A read-only
  comparison found its 426 tracked files semantically aligned with the Hong Kong
  application source; fourteen text files differed only by line endings.
- Public software repository: `rutther/vorntek`, local `main` at `b5fb537` before
  this work. It already contained the Vorntek example, Compose isolation, 27 SQL
  migrations, CI, guarded initialization, backup/restore and public-input checks.
- Website reference: the checked Hong Kong and local website trees had 302/302
  matching files for the observed `20260916live04` build. Public Vorntek content
  remains a deliberately fictional and redistributable example, not a copy of
  private company content.
- Pre-change local baseline: 44 repository checks, 23 browser-script contracts
  and 669 Django tests passed; seven Django tests were explicitly skipped. Docker
  is unavailable on the current Windows host, so PostgreSQL 18 and Compose proof
  must run in CI or another disposable Docker-capable environment.

No production write, deployment, customer-data transfer, domain change, Meta
operation or WhatsApp enablement is authorized by this plan.

## Production delta classification

| Class | Treatment | Current examples |
| --- | --- | --- |
| Generic product capability | Port in reviewed, tested slices | 21-column customer pool, value scoring, filters, export, safe batch publishing |
| Public software hardening | Keep or improve public implementation | Vorntek demo, default-disabled external I/O, migration ledger, backup/restore, source and license guards |
| Private/company-specific input | Exclude or replace with a documented extension interface | Regional research bundles, locked private source manifests, real customer data, production credentials and host scripts |
| Known-defective or overstated behavior | Do not port until corrected and separately accepted | Guided-loop completion inferred from historical/test rows, weak credential readiness and overstated optimization claims |
| Production operations | Prepare instructions only until separately authorized | Hong Kong deployment, real-data restore, domain cutover and service interruption |

## Work stages

### 1. Baseline and source map

- [x] Read workspace handoff, repository rules and closed-loop evidence.
- [x] Identify authoritative production, website and public-source locations.
- [x] Recheck local Git state, public remote and Hong Kong runtime read-only state.
- [x] Establish repeatable Python and JavaScript test baselines.
- [x] Record the 106-path production-to-public matrix with an explicit
  disposition for every post-baseline input in
  [`PRODUCTION_PARITY.md`](PRODUCTION_PARITY.md); the file list was mechanically
  checked for missing, extra and duplicate entries.

Exit condition: every candidate input has a named owner, provenance and one of
the classifications above; unknown files are not silently shipped.

### 2. Generic business parity

- [x] Add migration 0028 and append-only integrity migration 0029 for the standard
  21-column data model.
- [x] Add strict CSV parsing, deterministic value reconciliation, bounded upload,
  idempotent preview/commit and persisted source rows.
- [x] Add authorized deterministic CSV export, round-trip tests and formula-prefix
  neutralization that preserves valid international phone text.
- [x] Add safe bulk review/publish with deterministic route selection,
  per-company transactions, itemized failures and role-denial coverage; when a
  standard-21 ledger exists, route selection fails closed instead of falling back
  to older unmapped contact evidence.
- [x] Complete customer-pool filtering, dense view and controlled column
  selection without importing private research adapters.
- [x] Add the product-neutral article snapshot and safe-rendering core, with
  deterministic digests, explicit translations, no raw HTML and no injected
  marketing scripts; see [`ARTICLE_DELIVERY.md`](ARTICLE_DELIVERY.md).
- [x] Add private content-addressed article storage and a pinned whole-build input;
  withdrawal cannot recover stale pages, preview artifacts cannot be promoted by
  a mode flag, and activation rejects stale expected versions.
- [x] Add authenticated, site-scoped private article preview with immutable
  artifacts, version-bound review records, traversal-safe referenced assets and a network-silent response
  policy; preview generation never changes an active pointer.
- [x] Compose the complete checked-in website and live-mode article artifact into
  one immutable candidate, with frozen CSS/JS/images, internal-link verification,
  source-drift refusal and audited version bindings; no pointer is selected.
- [x] Add append-only migration 0030 and an explicit high-risk capability plus
  site-scoped POST action for building a candidate from one reviewed preview;
  the action cannot select, serve or deploy the result.
- [x] Add append-only migration 0031 and an immutable candidate-selection ledger
  with a separate capability, CAS precondition, idempotent receipt and append-only
  update/rollback chain; selection cannot activate artifacts or deploy files.
- [x] Add the authenticated operator confirmation page for that selection core,
  with explicit candidate evidence, reason capture and stale-form handling.
- [x] Add the serving-store foundation: a dedicated shared volume,
  read-only Nginx mount, immutable verified materialization, stale-pointer CAS
  and relative-symlink atomic switch/rollback. It is intentionally not exposed
  until the database deployment permission and receipt layer is complete.
- [x] Add append-only migration 0032 and the crash-resumable deployment service:
  separate permission, latest-selection binding, prepared-operation interlock,
  filesystem/ledger CAS, exact replay recovery and immutable deployment receipt.
- [x] Add the exact-permission deployment confirmation route and release-center
  states for selected, recovery-pending and deployed candidates. Recovery reuses
  the original request facts and the route never exposes internal errors.
- [x] Encode a destructive synthetic-only PostgreSQL/Compose acceptance gate for
  selection, initial deployment, update, crash replay, rollback, SQL immutability,
  real Nginx serving and restart persistence. It refuses live/scheduled settings,
  non-loopback targets and nonempty release ledgers; current-commit CI execution
  is still required before recording runtime acceptance.
- [ ] Compare remaining generic article delivery and CRM improvements against the
  public abstractions; next run Linux PostgreSQL/Compose end-to-end serving
  acceptance, including interrupted deployment and rollback.
- [ ] Correct the guided-loop semantics before considering any public inclusion.

Exit condition: generic Hong Kong capabilities selected for the public product
are present with success, denial, replay and failure-path tests; excluded private
inputs have documented extension boundaries.

### 3. Versioned installation and upgrade

- [x] Establish a semantic source version and expose it from CRM health output.
- [x] Add a preflight command that reports application version, database ledger,
  pending migrations, storage access and unsafe external-I/O settings without
  mutating state.
- [ ] Prove empty PostgreSQL 18 installation, 0.1.0-rc.1-to-current upgrade,
  repeat execution and rejected downgrade/unknown-ledger behavior.
- [x] Add a release manifest tying source version, migration tip and website asset
  build together.
- [x] Document stop-writers, backup, upgrade, health verification and
  rollback/restore as one operator runbook.

Exit condition: version mismatch is diagnosable before writes; an upgrade either
completes consistently or stops without concealing partial state.

### 4. Recovery, operations and security

- [x] Add a plan-first, stale-safe serving-cache reconciliation command that
  reconstructs only the latest durable deployment receipt from the restored
  candidate store, changes no database rows and refuses pending/mismatched state.
  Its real PostgreSQL/POSIX cache-loss path is included in both the synthetic
  lifecycle and separate database+runtime-file restore gates, but remains
  runtime-unaccepted until current-commit CI succeeds.
- [ ] Repeat database and file-volume restore into an independent environment and
  verify record counts, sequences, file hashes and vault decryption.
- [ ] Verify restart persistence, worker shutdown/restart and scheduler-disabled
  defaults with actual containers.
- [x] Review permissions, input limits, audit/log redaction, secret mounts and
  Python dependency advisories. The source review fixed stale Django, raw
  provider-error/access-log exposure and mismatched upload limits; exact Linux
  container privilege, Nginx and image-layer evidence remains part of the
  runtime/release gates. See [`review/SECURITY_REVIEW_20260921.md`](review/SECURITY_REVIEW_20260921.md).
- [x] Add static distribution checks that bind the 45-path private-exclusion
  ledger and reject its re-entry, secret/token shapes, credential URLs, key or
  backup artifacts, known production identifiers and retired-host scripts from
  tracked public release inputs.

Exit condition: recovery is demonstrated, not inferred from backup creation; no
external sending is enabled by default.

### 5. Documentation and clean-clone acceptance

- [x] Align English/Chinese install, configuration, administration, upgrade,
  backup/restore, development and troubleshooting documentation with commands.
  The README pair now routes operators through bilingual
  [configuration](CONFIGURATION.md), [administration](ADMINISTRATION.md),
  [upgrade](UPGRADE.md), [backup/restore](BACKUP_RESTORE.md),
  [development](DEVELOPMENT.md) and [troubleshooting](TROUBLESHOOTING.md) guides;
  root contracts verify their commands, management-command targets and local links.
- [x] Validate desktop/mobile browser paths including inquiry, login, customer
  import/export and an actual browser file save. The loopback synthetic run
  proved a responsive website, inquiry-to-CRM visibility, preview/commit import
  and a byte-inspected 21-column disk download; exact packaged Linux repetition
  remains under the separate runtime gate. See
  [`review/BROWSER_ACCEPTANCE_20260921.md`](review/BROWSER_ACCEPTANCE_20260921.md).
- [ ] Run all local suites, PostgreSQL lifecycle/HTTP acceptance and Compose
  build/start/health/stop in disposable environments.
- [x] Clone the candidate source into a separate clean directory without local
  object hardlinks, create a fresh virtual environment and repeat the locked
  install plus all source/JavaScript/application suites without untracked inputs.
  The exact source commit stayed clean after 63 + 23 + 806 checks; see the
  [clean source-clone record](review/CLEAN_SOURCE_CLONE_20260921.md).
- [ ] After pushing, clone the exact candidate commit anonymously from GitHub and
  repeat the documented install plus required Linux/PostgreSQL/Compose gates.

Exit condition: a third party can install and operate the source using only the
repository and documented prerequisites.

### 6. Release and GitHub delivery

- [x] Add repeatable candidate-history review from the trusted RC1 tag. The
  scanner covers deleted blobs, blocked private/secret inputs, runtime production
  identifiers and oversized objects without echoing matched content; it binds
  reused content to every changed path. The exact `e971f9c` run found zero
  findings across 32 commits and 359 blob/path bindings. See the
  [source-history review](review/SOURCE_HISTORY_REVIEW_20260921.md).
- [ ] Review `git diff`, provenance, licenses, secrets/privacy and generated files.
- [ ] Configure and verify a real private vulnerability-reporting channel and
  supported-version policy. GitHub private vulnerability reporting was observed
  disabled on 2026-09-21; do not document its advisory form until it is enabled.
- [ ] Create small, auditable commits and select a release-candidate version.
- [ ] Push the reviewed source to the existing GitHub repository without force.
- [ ] Confirm the remote commit and required CI jobs; repeat clean-clone checks
  against that exact remote commit.
- [ ] Publish a final acceptance report distinguishing automated, runtime,
  browser and external-platform evidence plus all remaining limits.

Exit condition: GitHub, the acceptance commit and the reported version are the
same immutable source state. Source push does not imply a Hong Kong deployment.

## Failure handling

- Preserve user changes and stop on overlapping uncommitted work.
- Never edit an applied migration; append a new numbered migration and update its
  checksum manifest.
- Keep migrations transactional and initialization ledger-guarded. Do not invent
  ledger entries or reset volumes to force success.
- Use synthetic data and isolated databases for tests. A failed test remains
  evidence to fix, not a reason to weaken the assertion.
- If a production-only action becomes necessary, finish all independent work,
  then present the exact target, expected interruption, backup evidence and
  rollback command for separate authorization.
