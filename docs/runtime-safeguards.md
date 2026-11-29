# Runtime safeguards and application verification

MetaFusion checks provider responses, qualifies new container builds, and verifies generated output against Plex. Automatic Kometa readback requires the shared coordinator. Installations using another Kometa scheduler can run the application audit manually.

## At a glance

| Safeguard | Default or command | When it runs | What it may write |
| --- | --- | --- | --- |
| TMDb change-aware rechecks | `TMDB_CHANGE_RECHECKS=True` | Eligible non-targeted, non-dry-run incremental jobs | Refreshed TMDb cache rows and a successful-job checkpoint in `meta_db.sqlite3` |
| Upgrade canary | `UPGRADE_CANARY=True` | Once per published commit, Plex server, mode, and compatibility profile | Detailed qualification state in `meta_db.sqlite3`; a report only when `--upgrade-canary-report` is requested |
| Post-Kometa application verification | `metafusion --kometa-application-audit` | After a coordinator success receipt, or manually after Kometa runs | Automatic readback updates a SQLite queue and native findings. Manual audit writes a report |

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

The bundled coordinator writes a success receipt under the shared output lock after an unrestricted Kometa run exits successfully. On an existing installation, update the deployed copy of `tools/kometa_coordinator.py` to enable receipts. Scheduled MetaFusion runs check up to 25 changed Plex items per selected library whose output predates the start of that Kometa run. Only changed items are fetched for detailed readback. Unconfirmed output stays pending for a later successful Kometa run. Results use the normal log and native findings. A failed, interrupted or argument-filtered Kometa job cannot acknowledge new output.

Kometa mode generates YAML and artwork; Kometa later applies them to Plex.
MetaFusion cannot verify that final state during generation because Kometa may
run on a different schedule. After Kometa completes, run:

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
`kometa_output_lock: 1` and `kometa_artwork_max_bytes: 10000000` in the runtime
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

## Optional consumer coordination: explicit authorization required

The Hubble installation keeps stock Kometa's original image, entrypoint and
internal scheduler. Third-party container startup changes are outside its
ownership boundary. `kometa_output_lock: 1` advertises a MetaFusion writer lock;
it does not establish that an unmodified consumer participates. Preflight v2.1
uses native activity observations and this writer lock, with schedule-based
coordination rather than guaranteed consumer mutual exclusion.

The launcher below is an optional tool, not installed or invoked automatically.
It requires separate explicit permission to change the consumer's startup.
If authorized, both applications must use the same physical Kometa-root bind
mount. MetaFusion holds `.metafusion/output.lock` during real Kometa-mode jobs.
MetaFusion creates new lock files with mode `0664`. On reuse it preserves the
owner, group and permissions. A shared lock can belong to a different user
if the MetaFusion container user has read/write access. If a scheduled run
cannot open or write the lock, the job fails before processing and the scheduler
remains available for the next slot. Check the path and bind-mount permissions
in the lock error. Keep the lock file in place while either process is running.

For an explicitly opted-in consumer,
run `tools/kometa_coordinator.py` using Kometa's Python runtime **instead of** its
internal scheduler. It runs one `kometa.py --run` child at each local four-hour
boundary, waits up to two hours for the shared lock, forwards termination signals,
and stays resident between runs. A second scheduler is refused. MetaFusion also
waits up to two hours for the consumer; no YAML/artwork writes start before its
lock is acquired. Read-only and Plex-mode jobs do not require this output lock.

Example container entrypoint/command (adapt paths to the Kometa image):

```text
entrypoint: /tini
command: -s -- /.venv/bin/python3 /config/.metafusion/kometa_coordinator.py --python /.venv/bin/python3 --script /kometa.py
```

The `--` separator after `-s` is required: it prevents Tini from parsing the
launcher's `--python`/`--script` arguments as its own options.

Copy the launcher from this repository to that mounted path. Preserve `TZ` and
all existing container mounts/environment. This replaces the native scheduler;
do not also invoke scheduled `--run` commands elsewhere. The host's preflight v2.1 requires native MetaFusion capabilities and its writer
lock before editing personal overlay/collection templates. It observes stock
Kometa's run logs without installing a consumer launcher and does not rewrite
generated metadata. Unraid backup/maintenance locks remain a host responsibility.

When the RAM-backed heartbeat is absent after container recreation, runtime
status recovers completed outcomes from the existing SQLite job history. Latest
failure and last successful completion remain distinct. PID/heartbeat liveness
is always newly established; interrupted jobs are never fabricated as successful.
Unavailable history falls back to unknown outcomes without preventing startup.

### Large inventory drops and Docker stops

Each successful, untargeted, writable full scan records the Plex rating keys and titles for each library in SQLite. If the inventory becomes empty, at least two titles disappear and represent half the baseline, or at least 20 titles disappear and represent a quarter of the baseline, MetaFusion holds absence-based cleanup and Kometa deferrals for that library. Newly added titles cannot offset disappearances. Visible items still process normally. Automatic expiry of shared quarantine files pauses while any library is held. The first full scan establishes the baseline. Verified incremental observations add newly visible keys to that baseline, so a later mass disappearance also protects titles added between full scans. Only a verified full scan can retire absent keys. Restoring the library automatically clears the hold on the next verified scan.

Run `metafusion --library-audit` to see the missing titles and their Plex IDs. If the removal was intentional, run `metafusion --accept-inventory-drop TOKEN` with the token from that audit. This starts a full run and accepts only that exact change in that library. Normal cleanup ownership and grace rules still apply.

During a wait for the shared Kometa output lock, runtime status shows `waiting_for_kometa_output_lock`. A Docker stop interrupts the wait, releases the local job lock and records an interrupted run before processing.
