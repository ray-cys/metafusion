# Diagnostics and support reports

MetaFusion diagnostics are read-only with respect to Plex metadata, Kometa
YAML, artwork, ownership, incremental markers, retry state, and cleanup state.
Commands that retain a report write only that report under `/config/reports`.
Use the [complete command-line reference](operations.md#command-line-reference)
for every public flag and supported value.

## On-demand exports and retention

By default, scheduled processing refreshes `/config/reports/findings-latest.json`.
Review it for open issues and verified recoveries. Use `--export-report` to write a detailed file. For example, run
`docker exec metafusion metafusion --export-report artwork-gaps` (substitute your container name).

| Command | Evidence |
| --- | --- |
| `--export-report artwork-gaps` | Latest recorded gap snapshot, including runs with zero open gaps. |
| `--export-report adoption-audit` | Most recent run with verification records meeting the adoption audit policy. |
| `--export-report destination-history` | Most recent run that reconciled renamed artwork destinations. Exporting reads the saved decisions. |
| `--export-report plex-metadata` | Latest recorded direct Plex metadata run, including field actions and policy skips. |
| `--export-report findings` | Full open and recently resolved findings and run history from SQLite. |
| `--export-report action-needed` | Findings to review, next checks, and overdue Plex readbacks. |
| `--export-report run-selection` | Latest recorded run plan with totals and selection reasons for all libraries. |
| `--export-report unresolved-work` or `--identity-review-queue` | Current SQLite ledger or review queue. |

Use `docker exec metafusion metafusion --export-report run-selection` to see
why titles were selected across the whole run. The report counts available,
eligible, and selected titles by library, then shows the triggers and operations
for each library and in total. One title can have several triggers, so the
trigger counts can exceed the selected count. Libraries without a recorded plan
and libraries routed to the Formula 1 extension are identified in the report.
This is a record of what the planner selected before processing. If the run
failed after planning, the report marks it incomplete. MetaFusion keeps the
latest recorded plan in SQLite and creates the report file when requested.

The first four exports use a single replaceable SQLite snapshot per type. Check its
observation time, especially after changing mode or disabling a feature. On upgrade,
each snapshot becomes available after its first qualifying run. For a fresh live
comparison use `--asset-audit`, `--metadata-audit`, `--plex-artwork-verify` or
`--kometa-application-audit`. The optional dashboard and Formula 1 extension keep
their own generation behavior.

After the first successful non-dry job that publishes findings each UTC day,
MetaFusion sweeps the core reports directory using `REPORT_RETENTION` (default 10)
per type. Text and JSON companions count together, as do timestamped dashboard pairs.
Only regular files matching a known MetaFusion report name and timestamp are eligible.
Keep personal files under distinct names. Latest snapshots, subdirectories and
symbolic links are excluded. Unconsumed verification JSON and its text companion
are protected. Dry runs skip the sweep. Run-log counts and rotation are independent.

## Choose the right command

| Need | Command | External access | Retained output |
| --- | --- | --- | --- |
| Validate configuration and show each value's source | `--doctor` or `--check-config` | None | None; prints locally |
| Read scheduler heartbeat, recent jobs, and retry totals | `--status` | None | None; prints JSON |
| List persistent unresolved artwork/identity work | `--problems` | None | None; prints JSON |
| Prepare a value-free attachment for a support request | `--support-report` | None | `support-report-*.txt` |
| Check connections, selected libraries, mappings, and required storage | `--preflight` | Plex and TMDb | None; prints guidance |
| Qualify a build and its local state before release | `--release-check` | Plex and TMDb | `release-qualification-*.txt` |
| Validate the configured Kometa or Plex contract | `--compatibility-check` | Plex and TMDb | `compatibility-*.txt` |
| Audit artwork choice, ownership, quality, and fallback outcome | `--asset-audit` | Plex, TMDb, and Fanart.tv as needed | `asset-audit-*.txt` |
| Compare generated or direct Plex metadata with TMDb | `--metadata-audit` | Plex and TMDb | `metadata-audit-*.txt` |
| Preview metadata, artwork, and eligible cleanup together | `--plan` | Plex, TMDb, and Fanart.tv as needed | `change-plan-*.txt` |
| Inventory selected libraries and explain artwork health in both modes | `--library-audit` | Plex, TMDb, and Fanart.tv as needed | `library-asset-audit-*.txt` |
| Diagnose TV season/episode numbering | `--mapping-diagnose --rating-key KEY` | Plex and TMDb | `mapping-diagnosis-*.txt` |
| Explain how one Plex item is bound to TMDb | `--identity-inspect --rating-key KEY` | Plex and TMDb | `identity-inspection-*.txt` |
| Explain identity, scheduling, policy, mapping, retry, and destinations together | `--explain-item --rating-key KEY` | Plex and TMDb | `item-explanation-*.txt` |
| Capture sanitized item evidence for a reproducible support case | `--capture-replay --rating-key KEY` | Plex and TMDb | `provider-replay-capture-*.txt` |
| Inspect durable state without opening raw SQLite | `--state-report` | None | `state-report-*.txt` and `.json` |
| Review the latest automatically stored upgrade qualification | `--upgrade-canary-report` | None | `upgrade-canary-*.txt`, `.json`, or both according to `REPORT_FORMAT` |
| Browse run, library, problem, cleanup, provider, and provenance state offline | `--dashboard-report` | None | `metafusion-dashboard-*.html` and `.json` |
| Review pending and completed cleanup actions | `--cleanup-history-report` | None | `cleanup-history-*.txt` and `.json` |
| Review unresolved identity work | `--identity-review-queue` | None | `identity-review-*.txt` and `.json` |
| Verify whether Plex selected managed local artwork | `--plex-artwork-verify` | Plex only | `plex-artwork-verification-*.txt` and `.json` |
| Verify generated Kometa output after Kometa applies it | `--kometa-application-audit` | Plex only | `kometa-application-audit-*.txt` and `.json` |
| Compare a proposed configuration with the current effective one | `--config-impact /path/config.yml` | None | `configuration-impact-*.txt` and `.json` |

The full artwork audits can take about as long as normal artwork evaluation.
They exercise the configured source order rather than merely checking whether
an API endpoint responds.

SQLite-only reports describe recorded evidence, not current Plex/provider or
filesystem truth. Plex artwork verification is the live read-only check for
adoption. Detailed command examples and report limitations are in
[Lifecycle management](lifecycle-management.md).

### Offline HTML dashboard

```bash
metafusion --dashboard-report
```

The command always generates both a retained timestamped dashboard and
`/config/reports/metafusion-dashboard-latest.html`. Automatic refresh after a
successful non-dry run is disabled by default. Opt in with either:

```yaml
output:
  dashboard_enabled: true
```

or `DASHBOARD_ENABLED=True`. Disabling automatic refresh does not delete an
existing dashboard. Open either file directly in a browser; it contains its
own styling, tables, filtering, section
navigation, and print support and makes no network request. The dashboard is
built only from bounded SQLite evidence and covers recent jobs, library scan
state, unresolved work, retries, identity review, cleanup, provider health,
database health, and value-free field-level metadata provenance. A same-name
JSON companion is available for automation. It does not embed artwork,
provider response bodies, metadata values, credentials, or configuration.

The provenance view records which source supplied or retained each field, the
target (`kometa_yaml` or `plex_api`), policy, decision, one-way value
fingerprint, and the time that provenance state last changed. Repeated
identical decisions do not rewrite the row. Use `--state-report
--state-section provenance` for the equivalent text/JSON view or
`--explain-item --rating-key KEY` to combine recorded provenance with live
identity and policy diagnosis.

## Local checks and support

### Configuration diagnosis

```bash
metafusion --doctor
```

`--doctor` and `--check-config` are aliases. They validate the effective
configuration and identify whether each value came from a built-in default,
the active YAML file (`config.yml`, `kometa.yml`, or `plex.yml`), a secret file,
an environment variable, or a CLI override. They do not contact
Plex, TMDb, or Fanart.tv and do not create a report.

### Runtime status

```bash
metafusion --status
```

`--status` reads the ephemeral scheduler heartbeat and query-only durable job
and retry summaries, then prints JSON. It does not start a job or write a
report. A missing heartbeat normally means the long-running container has not
started successfully or `STATUS_FILE` points somewhere else.

### Support attachment

```bash
metafusion --support-report
```

The support report records the image version and commit, platform details,
configuration binding names, validation status, and state/cache health. It does
not contact providers and intentionally omits configuration values, tokens,
API keys, metadata values, and library contents. Attach it with only the
relevant redacted log section and problem-specific report.

## Connector and release checks

### Preflight

```bash
metafusion --preflight
```

Preflight verifies Plex and TMDb authentication, selected library names,
required output storage, and Plex-mode path visibility. With
`PLEX_LIBRARIES=auto`, it prints discovered movie/show libraries. It samples a
small number of Plex media paths and can suggest an unambiguous
`PLEX_PATH_MAPPINGS` translation. Suggestions do not create Docker mounts,
directories, probe files, or change ownership.

### Release qualification

```bash
metafusion --release-check
```

Release qualification adds architecture, storage, durable SQLite state, and
provider-cache health checks to the connector preflight. It writes a redacted
release-qualification report and exits nonzero when an automated gate fails.
Use it before promoting a tested image; it is not a replacement for a real
library soak test.

### Compatibility contract

```bash
metafusion --compatibility-check
```

This command validates connector, path, and configured-mode requirements for
the effective `COMPATIBILITY_PROFILE`. In Kometa mode it checks the generated
YAML/assets contract. In Plex mode it checks the Plex API and mapped local
artwork requirements enabled by the configuration. The report explains each
capability and the command exits nonzero when a required capability is absent.

## Full library audits

### Artwork audit

```bash
metafusion --asset-audit
```

The asset audit performs a full read-only artwork selection pass. It evaluates
TMDb first, Fanart.tv when TMDb does not provide an acceptable candidate, Plex
artwork next, and the best available TMDb/Fanart.tv reserve. When the computed
destination is missing and those standard stages are empty, it also evaluates
the automatic missing-only relaxed-language stage. Existing artwork is never
eligible for that final stage. The report
records attempted provider stages, selected source and image ID when available,
language, dimensions, quality score, ownership, collision protection, rejected
candidates, and the action a normal run would consider.

It does not prove that a later image download will succeed, and it does not
write artwork, YAML, caches, ownership, or incremental state. The report omits
host paths.

### Metadata audit

```bash
metafusion --metadata-audit
```

The metadata audit uses a full dry-run comparison against TMDb. Kometa mode
compares generated fields with existing YAML. Plex mode compares supported
TMDb candidates with current Plex fields and reports locks, policy exclusions,
conflicts, missing source values, differences, unchanged fields, and proposed
actions. Artwork and cleanup are disabled. Metadata values are omitted from the
report, and no metadata, cache, ownership, or incremental state is written.

### Combined change plan

```bash
metafusion --plan
```

The change plan applies the same identity, schema, metadata policy, artwork
selection, ownership, and cleanup gates as a normal full scan while forcing
read-only behavior. When cleanup is enabled and inventory is complete, it
separates stale cache/YAML scope, managed artwork eligible for removal,
protected artwork, unchanged valid output, and failures. Targeted plans disable
cleanup because a partial library or item scope cannot prove an orphan.

### Cross-mode library and artwork audit

```bash
metafusion --library-audit
```

The library audit works in Kometa and Plex modes. It lists available and
selected libraries, item counts, ownership outcomes, provider attempts,
candidate dimensions, normalized quality scores, and highest-scoring rejected
candidates. It explains whether language order, hard dimensions, vote
threshold, aspect ratio, downgrade protection, or a deterministic tie-break
produced the decision.

Use this command instead of `--explain-item` when live provider candidate
scoring and fallback-stage evidence are required.

## Item-level diagnosis

The following commands require at least one `--rating-key`. The option can be
repeated or contain comma-separated keys. Each command must run as a standalone
diagnostic; do not combine them with scheduling, processing, another audit, or
Plex metadata maintenance.

### TV mapping diagnosis

```bash
metafusion --mapping-diagnose --rating-key 12345
```

Mapping diagnosis compares the complete Plex season/episode inventory with
TMDb standard ordering, `TMDB_EPISODE_OVERRIDES`, split-series mappings, and
available TMDb episode groups. When one complete one-step offset is uniquely
provable, it includes a proposed configuration snippet for manual review. It
never applies the proposal or changes a learned identity. An unresolved result
is a successful diagnostic outcome.

### Identity and binding inspection

```bash
metafusion --identity-inspect --rating-key 12345
```

Identity inspection reports the Plex rating key, media type, GUIDs and external
IDs, localized/original titles, year, edition, selected TMDb ID, resolution
source, confidence, warnings or rejection reasons, active learned binding, and
the newest 50 binding-history events. It also computes the Kometa YAML or Plex
API target and poster, background, and season destinations.

Provider response caching is bypassed and SQLite is queried read-only. Binding
history begins when the history feature is installed; it cannot reconstruct
transitions from older versions.

### Unified item explanation

```bash
metafusion --explain-item --rating-key 12345
```

This is the normal starting point for one-item investigation. It combines
identity and binding evidence with the scheduled-run decision, last full scan,
configuration and Plex update markers, TV child inventory, retry status,
effective library overrides, metadata policy, artwork policy and recheck
cadence, TV mapping outcome, cached artwork provider, and computed destinations.

The command does not perform a live multi-provider artwork candidate audit.
Use `--library-audit` when candidate scores, rejected alternatives, or provider
fallback stages are the question.

#### When Kometa changes have reached Plex

Look under **Kometa verification in Plex** for each pending field or artwork path,
its write time and age, the last recorded check, and the next eligible check.
Times are UTC. A due time means a later eligible job may check the output.
The history lists observations newest first, including confirmations after an
output leaves the queue. Compare the write time when the same poster was replaced twice.

`confirmed` means Plex exposed the expected value or image. `different` means
Plex exposed a different value or selection. `unverifiable` means the check
could not establish a result. A blank last check means no observation was recorded
for that write. MetaFusion retains the most recent 2,048 output observations per
Plex server, library and Kometa output root. Older confirmations and checks from
before this feature cannot be reconstructed. `no_records` is not proof that all
artwork was applied. This section reads only SQLite and triggers no new check.
In Plex mode it shows `not_applicable`. Other sections still use live providers.

Each scheduled Kometa readback also appears under `run.plex_readback` in
`/config/reports/findings-latest.json`. Each observation identifies the item,
field or artwork path, write and check times, outcome, and next eligible retry
in UTC. A difference or unverifiable result opens a finding for that output.
A confirmation closes it independently of other outputs on the same item.
First-time confirmations are visible in the run even when there was no incident.
A Kometa overlay-labelled poster can be confirmed when two central regions
closely match the managed image. The observation records `overlay_match` for
that comparison. The local file must still match the recorded ownership
checksum.

An empty list means no automatic readback observations were recorded that run.
Use the item explanation to inspect outputs still waiting for their first check.
The list also appears in retained run history. Plex-mode direct writes and manual
audit commands have their own reporting paths.

### Sanitized replay capture

```bash
metafusion --capture-replay --rating-key 12345
```

Replay capture retains the same read-only identity, scheduling, policy,
mapping, retry, and destination evidence as the item explanation in a
sanitized JSON bundle. Connector secrets, Plex rating keys, private provider
hosts, and local paths are removed or replaced deterministically. Titles and
other matching evidence remain useful for reproducing the problem, so review
the JSON before attaching it to a public issue.

## Reports, retention, and privacy

### Post-Kometa application verification

The complete status, safety, retention, and scheduling contract is in [runtime
safeguards and application verification](runtime-safeguards.md#post-kometa-application-verification).

Run Kometa first, then use:

```bash
metafusion --kometa-application-audit
metafusion --kometa-application-audit --library Movies --rating-key 12345
```

This Kometa-mode command reads MetaFusion's generated YAML, durable managed
artwork ownership, and the current Plex values. For generated tag fields, the
expected values must be present but extra Plex/provider values are allowed. It
reports applied, partial, not-applied, missing-YAML, and unverifiable metadata,
then reuses checksum and perceptual verification to report whether Plex has
selected managed artwork. It never invokes Kometa, triggers a Plex refresh, or
changes metadata/artwork. Run it only after Kometa has processed the generated
files; an earlier run naturally reports output as not yet applied.

Without `--rating-key`, it verifies the selected libraries. With one or more
rating keys it reports only those items plus explicit not-found entries. The
text form is concise; the JSON form retains field mismatches and normalized
TMDb/IMDb/TVDb/Plex identity fields. Choose either or both with `REPORT_FORMAT`.

### Retained report inventory

| Report | Created by |
| --- | --- |
| `/config/reports/asset-audit-*.txt` | `--asset-audit` |
| `/config/reports/metadata-audit-*.txt` | `--metadata-audit` |
| `/config/reports/change-plan-*.txt` | `--plan` |
| `/config/reports/library-asset-audit-*.txt` | `--library-audit` |
| `/config/reports/mapping-diagnosis-*.txt` | `--mapping-diagnose` |
| `/config/reports/identity-inspection-*.txt` | `--identity-inspect` |
| `/config/reports/item-explanation-*.txt` | `--explain-item` |
| `/config/reports/compatibility-*.txt` | `--compatibility-check` |
| `/config/reports/support-report-*.txt` | `--support-report` |
| `/config/reports/release-qualification-*.txt` | `--release-check` |
| `/config/reports/provider-replay-capture-*.txt` | `--capture-replay` |
| `/config/reports/kometa-application-audit-*.txt` | `--kometa-application-audit` |
| `/config/reports/upgrade-canary-*.txt` | `--upgrade-canary-report`; the automatic check stores details in SQLite without creating files |
| `/config/reports/run-history-*.txt` | `--run-history` |
| `/config/reports/schedule-advice-*.txt` | `--schedule-advice` |
| `/config/reports/cleanup-quarantine-*.txt` | `--cleanup-quarantine-report`, restore, or purge. Shows the history ID, status, and recorded expiry. The JSON output includes the original and quarantine paths. |

`REPORT_FORMAT` controls conventional diagnostic output: `text`, `json`, or
`both` (the default). `REPORT_RETENTION` keeps the newest logical reports
independently for each report type; the default is `10`. The HTML dashboard
always keeps its JSON data companion, and sanitized replay capture always keeps
its required JSON payload. Use the [on-demand exports](#on-demand-exports-and-retention) for artwork gaps,
destination history, unresolved work, post-write adoption and Plex metadata.
The recorded artwork-gap snapshot includes an explicit zero-open result. It separates current
observations, carried-forward open work, and recently resolved history; its
structured JSON form also records destination state and recheck timing. This applies
to movie posters and backgrounds as well as show posters, backgrounds, and
individual season posters in both output modes. See
[generated output and reports](operations.md#generated-output-and-reports).

Every item-level JSON record uses the same nullable identity fields:
`plex_rating_key`, `tmdb_id`, `imdb_id`, `tvdb_id`, `edition`,
`season_number`, and `identity_source`. This applies to artwork gaps,
unresolved work, asset and metadata audits, change plans, adoption audits,
Plex metadata results, mapping/identity diagnostics, item explanations, and
sanitized replay captures. A field is `null` when Plex or the selected provider
did not expose it safely. Replay captures replace the Plex rating key with a
deterministic share-safe identifier.

Reports redact connector secrets, but identity, mapping, destination-history,
and item-explanation reports can contain media titles and computed or actual
paths. Review every report before sharing it. Never publish `config.yml`,
Docker inspection output, tokens, API keys, or unredacted private host paths.
Follow the [support and version policy](../SUPPORT.md) when opening an issue.

## Command rules and exit results

- Choose only one of `--asset-audit`, `--metadata-audit`, `--plan`, or
  `--library-audit` per invocation.
- `--mapping-diagnose`, `--identity-inspect`, `--explain-item`, and
  `--capture-replay` require
  `--rating-key` and run as standalone diagnostics.
- Target filters can reduce relevant audit scope, but a targeted plan cannot
  qualify cleanup.
- Exit code `0` means the command completed, including a diagnostic that found
  reviewable differences. Exit code `1` means an operational, connector, or
  qualification failure. Exit code `2` means invalid configuration or an
  unsupported command combination.
- Docker forwards public arguments, for example
  `docker run --rm IMAGE --support-report`.

## Native findings for weekly reviews

Each processing run that reaches finalization outside dry-run mode atomically replaces
`/config/reports/findings-latest.json`. Both Kometa and Plex mode publish it automatically,
including incomplete runs. No extra setting or scheduled report command is required.
The automatic JSON now uses schema version 2. It contains the latest run and
aggregate counts. It no longer embeds the full open findings, recently resolved
records, or run history. Unraid scripts can use `open_count`, `open_by_reason`,
`issue_groups`, `provider_field_gaps`, and `run.changes` directly.

Run `metafusion --export-report findings` for full SQLite evidence or
`metafusion --export-report action-needed` for findings that need review and
overdue Plex readbacks. Actionable entries include the age of the last check
and whether they were checked in the latest run. A successful trusted library
scan can resolve an old unscoped provider-field gap when the live item has
exactly one matching scoped finding. The resolved record links to the
current finding during normal history retention. A finding stays open while it
awaits a recheck. New findings and reason changes rank ahead of older findings
within the same urgency. Grouped entries show the number of findings,
episode slots, and the last check for each title. Full records and IDs
remain available in the exports. Both exports work without Plex or TMDb calls. When JSON
output is enabled, detailed arrays are under the export's `data` object.
The offline dashboard also lets you filter up to 250 open records by library or
title.

| JSON field | How to use it |
| --- | --- |
| `schema_version`, `generated_at` | Check format and freshness before interpreting any counts. A stopped container or a failure before job initialization leaves the previous snapshot in place. |
| `run` | Latest build, mode, enabled operations, full-scan libraries, processing results and cleanup counts. |
| `open_count`, `open_by_reason` | Total and grouped counts of outstanding issues. The detailed export includes stable IDs, evidence, and suggested next actions. |
| `actionable_count`, `new_actionable_count`, `actionable_examples`, `provider_gaps_by_title` | Actionable findings with recent examples first, plus the number of titles with absent provider fields and up to 12 examples with their most recent check. |
| `run.changes` | New, persistent, resolved and previously open findings without fresh confirmation in this run. |

For example, if a season poster is missing on Monday and Tuesday's incremental run skips
the show, Monday remains its last observation. A later verified local poster can close
the gap. A plain file-presence check cannot clear a checksum or ownership conflict.
A trusted complete library inventory can establish that an entire Plex item was
removed. A season can also close as removed when automated cleanup confirms that exact
season in the same trusted scan. Absence from an incremental or targeted run cannot
establish removal.

The export uses provider attempts, recorded field decisions, retry state, episode mapping,
inventory holds, protected cleanup outputs, Formula 1 championship cleanup and verification evidence when available.
Automatic Kometa checks contribute `kometa_readback` findings when changed output is still awaiting application. A later matching Plex observation resolves the finding. The [runtime safeguards guide](runtime-safeguards.md#post-kometa-application-verification) explains the timing.

For an explicit Plex artwork or post-Kometa verification to contribute readback findings,
generate its JSON companion with `REPORT_FORMAT=json` or `both`. A subsequent processing
run imports the retained report. Text-only audits remain readable separately.
The `issue_groups` counts group repeated errors (for example, permission failures)
and link up to three affected findings per group. The export contains private library titles, IDs and local output destinations. Review
these fields before sharing it.

**Retention.** Open findings remain until evidence resolves them. SQLite retains
resolved occurrences and run summaries for 30 days after resolution or run completion,
then prunes them at the next publication. A recurring issue can have multiple
occurrences under the same finding ID. Readers always get one complete JSON snapshot.
No timestamped findings files accumulate. Existing diagnostic reports keep their own
retention settings. Deleting the JSON alone lets the next processing run recreate it
from SQLite.

### TV ordering and artwork ownership after a Plex change

Use `--mapping-diagnose --rating-key KEY` to compare Plex episode slots with the TMDb installment, season and episode used for metadata. The library episode ordering is inherited unless the show supplies its own. A change to the library ordering or a visible show override triggers a metadata recheck on the next eligible scan. Kometa YAML retains Plex numbering. Direct Plex updates target the same Plex episodes. A translated title alone does not invalidate a match.

For an anthology, configured season mappings take precedence. For a new installment exposed by Plex, MetaFusion checks season 1 of each remaining TMDb series. It needs a unique episode ID or two matching episode titles and air dates, with no conflicting episode evidence. An ambiguous or unavailable installment stays unresolved. Under TMDb ordering an alternate group may fill an unmatched slot with corroborating evidence. MetaFusion does not rename media or change Plex preferences.

An older Plex episode beyond the available TMDb season listing is reported
as a mapping review when its known air date is over 30 days old. Without a
Plex date, dated TMDb evidence from an ended series or an earlier regular
season can establish that the catalogue is historical. The finding includes
the Plex episode ID, ordering, evidence dates, requested TMDb slot and last
reported episode number when available. Trusted direct TMDb ordering can
retry the affected season through the existing queue. MetaFusion preserves
the Plex or Kometa values until it verifies the episode identity. Under
direct TMDb ordering, a unique exact Plex TMDb episode GUID can recover an
episode from a different slot in an inspected season. When the provider's
catalogue contains a neighboring season that the run has yet to inspect, the
existing per-run and per-show request limits can be used to check that season.
Duplicate IDs and occupied slots with unclear Plex evidence stay protected. Output keeps Plex
numbering and records the actual TMDb source slot.

On a trusted full movie scan MetaFusion can move an artwork ownership claim when Plex recreates an item under a new rating key. The server, library, TMDb identity, unique live destination, and file checksum must agree. The transfer changes SQLite ownership only. Edited files and competing editions remain protected. A verified removal of the competing claim can also close an old collision in `findings-latest.json`. The export counts unavailable provider fields separately under `provider_field_gaps`.

If Kometa reports `audio_language zh Not Found` against a rating key, use `--kometa-application-audit` with that key. The audit correlates language warnings in the most recent 1 MiB of the mounted Kometa `logs/meta.log` with items actually found in Plex. A language warning on a present item does not require rematching the show.

### Reading extraction coverage

On ordinary runs the Coverage line groups core metadata fields and expected posters by library. It uses the Plex inventory, enabled outputs, field decisions and local file evidence. `verified` describes evidence from this run. `previously_verified` carries earlier evidence, and `never_checked` identifies outputs without evidence. A source can return an empty field, a policy can protect a value, or an interrupted request can defer processing. Unknown child inventories are counted separately because their season and episode totals cannot be confirmed.

MetaFusion rotates through known managed poster paths with a target sweep of 14 days. It divides the eligible paths by the scheduled runs in that period and rounds up, with a quota of 8–64 paths per library per run (or all eligible paths if fewer). With 2,000 posters and six scheduled runs per day the quota is 24. The sampler checks elapsed time between paths and yields after 250 ms, retaining its position. A single slow filesystem call can take longer. Up to eight pending repair destinations are rechecked separately, reusing overlapping probes.

The Coverage line and findings snapshot show eligible posters, the number sampled, and the estimated runs and days to sweep at the current pace. These are estimates based on this run and configured schedule. When scheduling is disabled only the run estimate applies. Poster probes and audit file reads happen before the findings write transaction. MetaFusion rechecks database ownership before recording a probe result or queueing a repair. A missing or empty managed file produces a finding. This small sample checks file presence, not image identity in Plex. Completed automatic Plex readbacks are queued in SQLite with a sequence number. If the container stops before findings publication, the next publication consumes pending checks in order.

### Automatic repair of a missing managed poster

On ordinary Kometa and Plex runs, the adaptive rotating sample queues a missing movie, series, or season poster in SQLite when its destination belongs to that exact Plex library, item, and artwork type. The next eligible run can select that output even when its upgrade interval is weeks away. A repair-only season check targets the affected season and leaves the normal season upgrade schedule intact. No extra setting or command is required.

The queue survives container restarts. Up to eight queued destinations per library are considered per run. If a checked destination is still missing after an attempt, the repair queue waits 24 hours before trying it again. A nonempty regular file at the managed destination clears the finding on verification. A later deletion can start the same cycle again. Manually restored files, changed destinations, excluded outputs, and unreadable or unexpected file types are protected. An empty file is reported for inspection.
