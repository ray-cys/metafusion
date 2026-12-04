# Runtime safeguards and application verification

MetaFusion checks provider responses, qualifies new container builds, and verifies generated output against Plex. Kometa mode checks changed outputs directly in Plex on later runs. Stock Kometa can use its own scheduler.

## At a glance

| Safeguard | Default or command | When it runs | What it may write |
| --- | --- | --- | --- |
| TMDb change-aware rechecks | `TMDB_CHANGE_RECHECKS=True` | Eligible non-targeted, non-dry-run incremental jobs | Refreshed TMDb cache rows and a successful-job checkpoint in `meta_db.sqlite3` |
| Upgrade canary | `UPGRADE_CANARY=True` | Once per published commit, Plex server, mode, and compatibility profile | Detailed qualification state in `meta_db.sqlite3`; a report only when `--upgrade-canary-report` is requested |
| Post-Kometa application verification | `metafusion --kometa-application-audit` | During eligible later MetaFusion runs, or manually after Kometa runs | Automatic readback updates a SQLite queue and native findings. Manual audit writes a report |

Neither automatic safeguard changes the configured metadata or artwork policy.
They decide when an existing policy must be reevaluated and whether a newly
published build is safe to begin writing output.

## TMDb change-aware rechecks

Plex update timestamps cannot reveal a title, release-date, translation, or
artwork change made only at TMDb. When `TMDB_CHANGE_RECHECKS=True`, MetaFusion
therefore reads TMDb's bounded movie and television change feeds between the
last successfully committed checkpoint and the current job.

Only TMDb IDs already associated with items in the selected Plex inventory are
eligible. Unknown change-feed IDs are ignored. A matching item is selected as
`tmdb_change_detected`; its cached movie/show detail and applicable season
responses are refreshed, then the normal metadata, artwork, lock, ownership,
quality, and output-mode policies decide whether anything changes.

MetaFusion can inspect a changed local title's TMDb item history to narrow the
work even when there is no open finding. An overview change selects metadata.
A clearly identified poster or backdrop change selects that artwork operation.
Independent upgrade deadlines, missing-file repair, and premiere work still
apply. A Plex change, retry, configuration change, or full scan keeps broader
processing. Empty, malformed, paginated, or ambiguous detail also keeps broader
processing.

Each run probes up to 12 unique TMDb titles, with a four-second timeout per
probe. The budget favors TV shows, reserves up to four slots for movies, and
rotates candidates across UTC dates. Plex editions sharing one TMDb ID share a
probe. Titles outside the budget follow the usual change-aware path. The
change-feed log shows the number of detail probes and Plex items classified.

When a season already in Plex is missing its poster, MetaFusion records its
known TMDb air date alongside the gap. In addition to ordinary artwork retries,
the first eligible run on or after that UTC date checks season artwork and
refreshes that season's cached TMDb details. A successful check consumes that
date. A later observed premiere date reschedules the extra check; an absent
or invalid date leaves ordinary retries in place. The normal language, quality,
fallback, and ownership rules still apply.

With a complete Plex season inventory, a premiere-only artwork check visits
just the due seasons. Other seasons keep their regular upgrade schedule. A
full scan, broader season refresh, or incomplete inventory checks the wider
set. Incomplete inventory and failed or deferred checks leave the premiere
eligible for another run. The planner and both summaries reuse one library
state lookup per run.

TMDb change windows use calendar dates and can overlap between scheduled runs.
The run log therefore reports selected movie and television Plex-item counts
separately. MetaFusion compares the refreshed result semantically before
writing: provider order changes and duplicate values in set-like Kometa tag
fields do not create a metadata update, while meaningful field changes remain
visible at `INFO`.

The checkpoint rules fail closed:

- The first eligible run establishes an authoritative full-scan baseline.
- A missing, unreadable, future, or more-than-13-days-old checkpoint forces a
  full scan because TMDb cannot provide an unambiguous older change window.
- Every advertised page of both feeds must be read successfully.
- A failed feed or failed MetaFusion job retains the previous checkpoint.
- Targeted and dry-run commands do not consume or advance the checkpoint.
- A successful full scan advances the baseline even when no changed items were
  reported.

The setting is global and requires no per-library configuration. Disable it
only when TMDb-side changes should wait for the next normal full scan:

```env
TMDB_CHANGE_RECHECKS=False
```

## Incomplete provider responses

During scheduled processing MetaFusion examines fresh TMDb movie, show and season responses. A missing expected field or a sharply reduced season or episode list can indicate a provider issue. When a matching cached response is available, MetaFusion retains the affected field and uses the healthy fields from the fresh response. It leaves the incomplete response out of the cache. A first lookup without a usable prior response cannot reconstruct missing values. An empty optional overview is valid.

Three distinct affected resources for the same provider and field in one job open one finding. Three healthy resources without an affected sample in a later job resolve it. Repeat requests for one title count once. Formula 1 uses the same findings mechanism for official circuit facts and previously available history or profile text. These checks reuse normal provider traffic.

## One-time upgrade canary

`UPGRADE_CANARY=True` protects the first real job after a published image
commit changes. The qualification scope combines the build commit, a hashed
Plex-server identity, output mode, and resolved compatibility profile. A
Kometa-mode pass therefore does not silently qualify Plex mode, and qualifying
one Plex server does not qualify another.

After connector and lightweight inventory checks, the canary deterministically
selects up to two records from every non-empty selected library and exercises
the existing identity, provider mapping, policy, edition, and destination
explanation path. At least one sample per non-empty library must succeed. Empty
libraries are valid when connector and compatibility checks pass.

The canary runs before YAML, media artwork, or Plex metadata writes. It never
edits Plex or media output. Every executed pass or failure stores its detailed
checks and deterministic samples in a bounded SQLite history. It does not
create a report during container startup, after an image update, or during a
normal scheduled job. Generate the latest stored result explicitly:

```bash
metafusion --upgrade-canary-report
```

This SQLite-only command does not contact Plex, TMDb, or Fanart.tv and writes
the configured `REPORT_FORMAT` under `/config/reports`. A canary failure stops
the job before output writes and tells the operator to run this command.

A pass marker is committed only after the surrounding MetaFusion job also
succeeds. If later processing fails, the next job repeats the canary. Local
development builds and dry runs do not create a published-build pass marker.

Disable the gate only for diagnosis, then restore it:

```env
UPGRADE_CANARY=False
```

## Post-Kometa application verification

MetaFusion queues changed, verifiable metadata and downloaded or upgraded artwork by Plex server, library, item and destination. The next eligible ordinary run at least one hour later checks Plex directly. The automatic queue runs only in Kometa mode. Dry runs skip it; targeted writes may queue changes for later. Unchanged outputs make no new work. Existing queue records carry forward on upgrade.

MetaFusion verifies each changed field against the generated YAML at the correct movie, show, season or episode. A manually managed studio or genre can differ while a changed summary still confirms. Each field and artwork destination has its own first-check time and retry schedule. Older queue records retain their deadlines; a legacy record without field names expands to the verifiable fields in that YAML entry.

The budget is shared across libraries: up to four groups of due work in a five-second observation window per job. Due fields on the same Plex node share one group and one response. Episode checks within one observation window also reuse successful show and season listings. Each episode still gets its own verification. Each artwork destination uses its own group in the same budget. No due work means no readback requests. Mismatches and unavailable results retry after 2, 4, 8, 16, then 24 hours. A Plex outage leaves work pending. Updating a poster does not postpone a summary check.

The final summary shows **Confirmed**, **Different in Plex** and **Unverifiable** for outputs observed during this run. **Due remaining** counts pending outputs whose deadline has passed, including work held by inventory safeguards. **Pending outputs** also includes outputs waiting for their grace period or retry time. **Awaiting first check** counts recently queued outputs still waiting for their first deadline. **Repeated differences** counts outputs with at least two consecutive differences. The log lists up to five oldest repeated differences with the Plex rating key, field or artwork output, and age. An unverifiable check resets the consecutive-difference count. **Oldest pending age** measures minutes since the oldest outstanding output was written, across the libraries included in the readback summary. Confirmation counters count fields and artwork destinations, so a single Plex response can confirm multiple fields. A pending result does not establish whether Kometa ran.

Run an immediate, broader read-only audit when needed:

```bash
metafusion --kometa-application-audit
```

Limit the audit when investigating a particular library or item:

```bash
metafusion --kometa-application-audit --library Movies
metafusion --kometa-application-audit --library Movies --rating-key 12345
```

The command requires `RUN_MODE=kometa` and a working Plex connection. It does
not require TMDb, invoke Kometa, trigger a Plex metadata refresh, update Plex,
or rewrite YAML/assets/state. Its only writes are paired reports:

```text
/config/reports/kometa-application-audit-*.txt
/config/reports/kometa-application-audit-*.json
```

Metadata results are classified as:

| Status | Meaning |
| --- | --- |
| `applied` | Every verifiable generated value is visible in Plex. |
| `partial` | Some generated values are visible and some differ or are absent. |
| `not_applied` | None of the verifiable generated values match. |
| `missing_yaml` | The Plex item has no matching entry in generated YAML. |
| `no_verifiable_fields` | The entry contains no field that can be compared safely through PlexAPI. |
| `unverifiable` | Plex readback failed for the item or one of its children. |
| `not_found` | A requested rating key was not found in the selected libraries. |

For generated tag fields, MetaFusion requires the generated values to be a
subset of Plex's values. Additional tags supplied by Plex or another provider
do not cause a false failure. Artwork verification reuses durable ownership,
checksums, and perceptual hashes to determine whether Plex selected the managed
local image.

Run this command only after the relevant Kometa job. Running it earlier is safe
but will correctly report output that Kometa has not yet applied.

## Reports, retention, and privacy

Explicit reports follow `REPORT_RETENTION` and `REPORT_FORMAT`. Reports use normalized item identity
fields and do not include Plex tokens or provider API keys. Review paths and
titles before attaching a report to a public issue.

Use the [diagnostics guide](diagnostics.md) for all report commands and the
[operations guide](operations.md) for incremental scheduling and checkpoint
behavior.

## Native Kometa metadata reconciliation (develop)

Develop builds advertise `kometa_metadata_reconciliation: 1`,
`kometa_direct_readback: 1` and `kometa_artwork_max_bytes: 10000000` in the runtime
status `capabilities`. The existing `develop` version plus full source commit
continues to identify builds; this change does not create a stable release tag.

After a successful, untargeted inventory run (including incremental runs),
MetaFusion reconciles definitions it generated against exact Plex external IDs.
Movie IDs are TMDb, series IDs TVDB, and explicit IMDb matches remain supported.
Edition constraints are honoured. Manual/unclaimed entries, changed identities,
missing identifier evidence and unavailable/unselected library scopes are
protected. Dry runs and incomplete/failed inventories do not reconcile.

Absent owned definitions are preserved in
`<Kometa root>/.metafusion/metadata-reconciliation.json`; exact returning targets
can be restored without overwriting newer active aliases. MetaFusion uses only this native catalogue.
You can remove the legacy `.preflight` directory if no other script uses it.
Previously imported definitions remain available in the native catalogue.
Keep the `.metafusion` directory. Errors reading an existing native
catalogue or active metadata file still stop reconciliation. A durable catalogue superset precedes YAML removal;
restored YAML precedes catalogue compaction. The existing validated writer,
backups, permissions and concurrent-change checks are reused. Unchanged catalogue
state is not rewritten. Per-run counts/actions are included in logs, job metrics
and runtime status; no second notification sender is introduced.

## Artwork upload ceiling

All newly published provider artwork and Formula 1 renders must be at most
10,000,000 bytes, below Kometa's observed 10,480,000-byte upload ceiling. Compliant
payloads remain byte-for-byte unchanged. Oversized images are recompressed and,
if required, reduced in dimensions while preserving format, PNG transparency and
PNG provenance text. Provider minimum dimensions are enforced; an image that
cannot fit is rejected before replacing existing artwork. Normalization logs the
old/new byte sizes and dimensions. Download-size limits remain independent.
Formula 1 renderer revisions are advanced so managed renders can refresh through
normal ownership policy; manual artwork is not forcibly rewritten.

## Standalone operation with stock Kometa

MetaFusion serializes its own jobs with a private lock in its configuration directory. Kometa keeps its normal entrypoint and scheduler. MetaFusion neither participates in a consumer lock nor launches Kometa. Atomic output writes keep individual files readable during replacement. Separate schedules are useful if a Kometa run should see the entire generation together.

If you previously configured the retired coordinator as Kometa's startup command, restore the stock entrypoint, command and desired Kometa schedule before removing your copied launcher. Existing coordinator files are ignored. Keep the native metadata reconciliation catalogue. External scripts that require the old output-lock capability need to update their coordination assumptions.

When the RAM-backed heartbeat is absent after container recreation, runtime
status recovers completed outcomes from the existing SQLite job history. Latest
failure and last successful completion remain distinct. PID/heartbeat liveness
is always newly established; interrupted jobs are never fabricated as successful.
Unavailable history falls back to unknown outcomes without preventing startup.

### Large inventory drops and Docker stops

Each successful, untargeted, writable full scan records the Plex rating keys and titles for each library in SQLite. If the inventory becomes empty, at least two titles disappear and represent half the baseline, or at least 20 titles disappear and represent a quarter of the baseline, MetaFusion holds absence-based cleanup and Kometa deferrals for that library. Newly added titles cannot offset disappearances. Visible items still process normally. Automatic expiry of shared quarantine files pauses while any library is held. The first full scan establishes the baseline. Verified incremental observations add newly visible keys to that baseline, so a later mass disappearance also protects titles added between full scans. Only a verified full scan can retire absent keys. Restoring the library automatically clears the hold on the next verified scan.

Run `metafusion --library-audit` to see the missing titles and their Plex IDs. If the removal was intentional, run `metafusion --accept-inventory-drop TOKEN` with the token from that audit. This starts a full run and accepts only that exact change in that library. Normal cleanup ownership and grace rules still apply.

MetaFusion does not wait for a shared Kometa output lock during startup or shutdown.

### Partial responses and artwork downloads

When a TMDb detail response omits or malforms its requested credits, external IDs, certification or image lists, MetaFusion requests the affected section once with the original locale settings. A valid empty list needs no extra request. If recovery fails, a previous valid section may be used for the same TMDb ID. An incomplete response does not replace the good cached detail. An outstanding credits, certification or external-ID failure defers metadata for that item while artwork can continue independently.

A missing poster can try one other eligible image from the same provider after an image-specific failure such as a removed or undecodable image. The download sequence has a five-attempt ceiling. A provider outage takes the ordinary retry path. The alternate-download path only applies while the destination is missing.

## Disk I/O during ordinary runs

Kometa processing parses the opening YAML and calculates its checksum from the
same read. Before replacing a changed file, MetaFusion reads it again to detect
an intervening edit. An unchanged document requires no rewrite.

The artwork summary obtains file type and size from a single status check per
destination. A deleted file counts as absent. A failed inspection or a
non-regular destination counts as unreadable. This check does not open the
image or grant permission to repair or replace it.

TMDb cache hits coalesce updates to the timestamp used for eviction. Below
80% of both the entry and byte limits, the interval is one quarter of the
configured cache lifetime, capped at 12 hours. At or above either threshold,
the cap drops to one hour. Both intervals have a one-minute floor. Reading a
cached response never extends its expiry. The DEBUG cache statistics include
`Access timestamp rows written` to measure this bookkeeping during a run.

Scheduled runs keep library totals and release each detailed item result after
counting it. TV processing releases the raw Plex episode objects after extracting
the episode and season information needed later in the run.

Each Kometa metadata worker edits a private copy of its title. A change to a
single episode is detected even when the input YAML uses an anchor to share data
between titles. If a worker fails, its edits are discarded while successful
titles can still be saved. Deferred entries stay in the recovery catalogue until
the YAML write succeeds. After an interruption, reconciliation compares the full
restored entry, including nested episodes, before clearing its recovery copy.

At the end of a run, artwork-gap and destination-history diagnostics share one
snapshot of SQLite media state. When a destination-history entry needs attention,
MetaFusion reads the current title record. Before removing an obsolete file it
also checks live ownership and both file checksums. A new claim preserves the file.

During Kometa reconciliation, MetaFusion reads the current YAML bytes and checks
their SHA-256 checksum. If library processing left that file unchanged and the
checksum still matches, reconciliation reuses the parsed document from this run.
A changed file is parsed again. Reconciliation still validates the document and
checks for intervening edits before replacing it.

When artwork moves, destination history retains the original pathname. Cleanup
preserves symbolic links and checks both the old file and its replacement
against the configured managed roots. It rechecks file identity after hashing
and checks the SQLite destination index, including unflushed ownership changes,
before removal. If the index is unavailable it checks the full media state.

SQLite commits season and artwork ownership changes in the same transaction as
their title. Changing only a show timestamp does not rewrite its season or
ownership rows. An interrupted transaction can be retried as a unit.

The storage summary measures database files and available filesystem space on
every run. Logs, reports, and quarantine totals are sampled at startup's first
summary, on the first summary each local day, and after a change to the cleanup
quarantine directory. The summary prints the sample time. This cache is held
in memory and requires no configuration.

A season-only change leaves the show row untouched when its stored fields
match. The run log reports the media-state flush duration, logical SQLite rows
changed, and artwork ownership paths resolved during the flush. These counts
help identify database work that produces no changes. Logical row counts do
not measure physical disk writes.

The final artwork table counts library inventory and the destinations selected
for this run separately. It reports deferred work and shows with unknown season
inventories. Missing outcomes trigger attention only when confirmed planning
counts exceed recorded outcomes.

TMDb change-aware rechecks still read the inclusive change window. A
successful refresh can be reused for six hours. Reuse across midnight UTC
requires a complete, dated change record for the same TMDb title. Newer
evidence, incomplete evidence across midnight, or an expired or unavailable
cache entry calls for a fresh lookup. For a window crossing adjacent UTC
dates, the active date is fetched live. A complete snapshot of the closed
date can be reused for up to eight hours if it was fetched at least two hours
after UTC midnight. The change-aware recheck log
reports closed pages reused, and the performance log separates change-feed
time from Plex inventory time.

The performance log reports each Plex inventory pass separately. Discovery
fetches lightweight records for library scope and cleanup decisions. Processing
fetches Plex objects for the selected library. These timings cover the fetches,
including retries and failures, and exclude the TMDb change feed.

The TMDb ordinary cache hit rate counts ordinary hits and misses. Refresh
lookups avoided counts detail requests served from a previous refresh in this
run or a prior run. The prior-run count is a subset. A cached response can still
require a separate section repair, which is tracked independently.

On eligible incremental runs, MetaFusion plans from lightweight Plex discovery
records and fetches full objects in batches for the selected titles. It uses
the complete inventory path for full scans, targeted diagnostics, broad
selections, or incomplete planning data. If the selected fetch disagrees with
discovery, MetaFusion checks a complete Plex inventory and plans again.
Cleanup requires a complete validated processing inventory even when only
selected titles need TMDb, metadata or artwork processing.

A decline in show coverage during a Kometa update can reflect an added episode
with incomplete source data. The log distinguishes this from the loss of
previously populated fields in the generated YAML.

Kometa movie updates also distinguish a drop in source coverage from populated
fields removed from the output. Movie coverage has no episode component.

Plex discovery reads the edition from the library listing. A blank edition
does not trigger a separate item request. Named editions remain available for
identity and ownership checks. Full scans still obtain detailed Plex objects
and verify inventory before cleanup.
