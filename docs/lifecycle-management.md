# Lifecycle management and recovery

These tools handle exceptional operator work without weakening MetaFusion's
normal processing safeguards. Commands either read SQLite/live Plex without
changing them, or require an exact target and hold the normal single-job lock.
Conventional reports under `/config/reports` follow `REPORT_FORMAT` (`text`,
`json`, or `both`) and `REPORT_RETENTION`.

## Safe targeted output management

Select exactly one recorded item with `--library` and `--rating-key`. Preview
first:

```bash
metafusion --output-action preview \
  --library Movies --rating-key 12345 --output-type all
```

`remove` deletes only a regular, non-symlink artwork file inside a configured
managed root whose current SHA-256 checksum still equals the ownership record.
`forget` keeps the artwork file but removes MetaFusion's ownership claim, so a
later managed run treats it as user-owned. `rebuild` performs the same guarded
removal and immediately runs targeted full processing for the selected output.
No action targets video or audio media.

Kometa metadata is different: an entry can contain both generated and manually
maintained fields, so `remove` or `rebuild` requires
`--acknowledge-metadata-loss`. `forget` cannot safely split ownership inside a
YAML entry and is refused. Plex mode never owns Kometa YAML.

```bash
metafusion --output-action remove --output-type poster \
  --library Movies --rating-key 12345
metafusion --output-action rebuild --output-type season \
  --season-number 2 --library "TV Shows" --rating-key 67890
```

Successful manual removals or forgets are labelled `manual` in cleanup history
with relevant Plex/provider IDs, destination, checksum, action, and reason.

## Bulk output removal

Use `--output-action preview --bulk` with one output type and either
`--library` or `--all-libraries`. A preview lists eligible files, protected
outputs, estimated bytes, and a token. Repeat the same scope with
`--output-action remove` and `--output-plan TOKEN` to quarantine eligible files.
Any changed scope, checksum, ownership claim, or eligibility requires a fresh
preview. The apply step takes the regular MetaFusion job lock.

```bash
metafusion --output-action preview --bulk --output-type background --library Movies
metafusion --output-action remove --bulk --output-type background --library Movies \
  --output-plan TOKEN
```

Choose `poster` for movie and show posters or `season` for season posters.
For seasons, `--season-number 0` selects Specials. Leave the season number out
to include all seasons. Bulk artwork works in Kometa and Plex modes and
protects manually modified files, symbolic links, and files with out-of-scope
ownership claims.

Whole-file Kometa metadata removal requires `--output-type metadata`,
`--all-libraries`, and `--media-type movie` or `--media-type show`. Repeat
`--media-type` to select both files. Applying the preview also requires
`--acknowledge-metadata-loss` because each entire file, including manual
fields, goes into quarantine.

```bash
metafusion --output-action preview --bulk --output-type metadata \
  --all-libraries --media-type show
metafusion --output-action remove --bulk --output-type metadata \
  --all-libraries --media-type show --output-plan TOKEN --acknowledge-metadata-loss
```

The apply report includes each successful file's restore history ID.
Use `--cleanup-restore ID` while the quarantine copy is retained. Restore
requires an empty destination. Scheduled runs can regenerate enabled outputs
once they become eligible. Quarantine uses space in `/config` until its
copies expire and are purged.

## Cleanup confirmation, grace, and history

Cleanup requires a verified full inventory for the affected library. A sibling
library may run incrementally. Shared outputs require complete inventory or
unique ownership with the sibling inventory protected. The full Plex title
list protects live items even when provider processing selects a subset.
Season and episode removal requires verified child inventory for that show.
Global quarantine expiry waits for a complete cleanup scope.

Cleanup records an absence as a pending candidate. The default requires two
separate full scans and 48 hours from the first recorded absence. A returning
item cancels the candidate. A shorter grace period can make a candidate
eligible sooner, and removal still waits for a qualifying full scan.

```text
CLEANUP_CONFIRMATION_SCANS=2
CLEANUP_GRACE_HOURS=48
CLEANUP_QUARANTINE_DAYS=7
PLEX_CLEANUP_MANAGED_ARTWORK=False
```

Kometa cleanup can remove eligible generated YAML/state and checksum-proven
artwork. Plex cleanup remains state-only unless the final setting is explicitly
enabled; even then, only exact checksum-proven local artwork is eligible.
Eligible artwork is quarantined rather than immediately deleted. Cleanup never
removes Plex database records or media files.

Generate a human and JSON audit trail without contacting Plex or disk outputs:

```bash
metafusion --cleanup-history-report
metafusion --cleanup-history-report --history-source automated
metafusion --cleanup-history-report --history-source manual \
  --library Movies --rating-key 12345
```

History says whether MetaFusion acted automatically during full-scan cleanup
or an operator acted through targeted output management. Pending candidates
show their confirmation count and eligibility time.

## Cleanup quarantine and restoration

Automated cleanup moves eligible managed artwork to
`/config/quarantine/cleanup`. It first verifies that the source is a regular,
non-symbolic-link file inside the current managed root and that its SHA-256
still matches MetaFusion ownership. The quarantine copy is verified before the
original is removed. A database failure triggers restoration of the source, so
cleanup does not intentionally leave an untracked quarantined file.

On Unraid, the host location is `quarantine/cleanup` under the appdata
folder mapped to `/config`. Files have generated names. The quarantine
report lists their history IDs, and its JSON output includes the original
and stored file paths.

The recovery window defaults to seven days. Set `cleanup.quarantine_days` in
the active YAML file, or pass `CLEANUP_QUARANTINE_DAYS` as a container
environment variable. Use a whole number from 1 to 3650. For example,
this setting makes the seven-day recovery window explicit:

```yaml
cleanup:
  quarantine_days: 7
```

Add the key to the existing `cleanup` section. Each file's expiry is recorded
when it enters quarantine. Existing files keep their recorded expiry if
you change the setting. The separate grace period controls when a missing
Plex item first becomes eligible for cleanup.

Generate the inventory without contacting Plex. The configured report format
controls whether MetaFusion writes text, JSON, or both:

```bash
metafusion --cleanup-quarantine-report
```

Restore one active record using the cleanup history ID shown in the report:

```bash
metafusion --cleanup-restore 123
```

Restoration refuses to overwrite any existing destination, requires the stored
checksum to remain valid, and requires the original destination to remain
inside the currently configured managed roots. If cleanup removed the now-empty
artwork directory, MetaFusion recreates only that required parent path.
Restoration returns the artwork file only; it does not recreate deleted Plex
media or stale MetaFusion state. If the item exists in Plex, its next eligible
scan rebuilds current state and applies the configured artwork policy.

Expired records are purged during a later eligible full cleanup. A held
or partial inventory defers the automatic purge. To check all expired
quarantine records explicitly, run:

```bash
metafusion --cleanup-purge
```

Purge removes only expired regular files whose path remains below the
quarantine root and whose checksum matches the SQLite record. Missing or
modified quarantine files are reported instead of followed or deleted.
Quarantine, restore, purge, missing-file, and protected outcomes remain in
cleanup history with their Plex/provider identities. Kometa YAML continues to
use its bounded metadata backups; quarantine is for artwork bytes only.

## Persistent item exceptions

Exceptions skip one output lane for one durable Plex identity across future
runs. They do not delete current output or change global configuration.

```bash
metafusion --exception-action add --exception-output poster \
  --library Movies --rating-key 12345 --reason "Keep commissioned poster"
metafusion --exception-action add --exception-output season \
  --season-number 0 --library "TV Shows" --rating-key 67890
metafusion --exception-action add --exception-output cleanup \
  --library Movies --rating-key 12345 --reason "Retain during migration"
metafusion --exception-action list --library Movies
metafusion --exception-action remove --exception-output poster \
  --library Movies --rating-key 12345
```

Scopes are `metadata`, `plex_metadata`, `poster`, `background`, `season`,
`cleanup`, or `all`. A season scope requires `--season-number`; use `0` for
Specials.

## Identity overrides and review queue

Normal automatic identity validation remains the default. Rejected or missing
identities are persisted in a review queue and can be reported without provider
access:

```bash
metafusion --identity-review-queue
```

After independently confirming the correct TMDb media type and ID, bind one
recorded Plex item explicitly:

```bash
metafusion --identity-override-action set --tmdb-id 550 \
  --library Movies --rating-key 12345 --reason "Verified against TMDb page"
metafusion --identity-override-action list --library Movies
metafusion --identity-override-action remove \
  --library Movies --rating-key 12345
```

An override is authoritative for that Plex server/library UUID/rating key and
prevents title/year aliases or stale learned bindings from selecting another
TMDb ID. The selected TMDb endpoint must still exist and match the media type.
Removing the override returns the item to normal validation.

## Library migration and rebinding

Use rebinding after Plex creates new library/rating-key identities for the same
media. Disable cleanup, scan the destination library once, and create a plan:

```bash
metafusion --library-rebind plan \
  --from-library "Old Movies" --to-library "Movies"
metafusion --library-rebind apply \
  --from-library "Old Movies" --to-library "Movies"
```

Matching requires one unique media type, TMDb ID, and edition on each side.
Apply transfers only non-conflicting artwork ownership, destination history,
exceptions, identity overrides, and unresolved-review references. It does not
transfer direct Plex metadata ownership or the old Plex GUID fingerprint; the
new Plex identity must establish those normally. Ambiguous and unmatched rows
remain unchanged and appear in the report.

## Disaster-recovery bundle

Create a consistent online SQLite backup plus redacted configuration, template,
Kometa YAML, ownership manifest, hashes, build data, and a manifest:

```bash
metafusion --recovery-bundle
metafusion --verify-recovery \
  /config/backups/metafusion-recovery-YYYYMMDD-HHMMSSffffff.tar.gz
```

The bundle excludes artwork bytes and disposable TMDb/Fanart.tv caches.
Verification checks archive paths and links, every file hash, the manifest, and
SQLite `quick_check`. Restore is deliberately manual: stop the container,
preserve the current files, extract and inspect the verified bundle, restore
`meta_db.sqlite3` and any required Kometa YAML with correct ownership, then run
SQLite maintenance `check` before restarting.

## Human-readable SQLite state report

The report opens SQLite query-only and does not initialize or migrate it, touch
timestamps, contact Plex/providers, or inspect artwork/YAML:

```bash
metafusion --state-report
metafusion --state-report --state-section problems
metafusion --state-report --state-section provenance
metafusion --state-report --include-state-items --library Movies
metafusion --state-report --rating-key 12345
```

It covers database health and size, table counts, library/full-scan state,
recent jobs, ownership, value-free field provenance, retries, exceptions,
overrides, identity reviews, cleanup candidates/history, and rebinding history.
Recorded state is historical evidence; use live diagnostics before concluding
Plex or a file currently matches it.

For the same bounded evidence in a browser-friendly offline view:

```bash
metafusion --dashboard-report
```

Set `output.dashboard_enabled: true` in YAML or `DASHBOARD_ENABLED=True` to
refresh `/config/reports/metafusion-dashboard-latest.html` after successful
non-dry runs. Automatic refresh is disabled by default; the explicit command
above works regardless of this setting. The file has
inline styling and behavior and never starts a web server or needs network
access. Timestamped dashboards follow `REPORT_RETENTION`; the stable `latest`
file is replaced atomically and is not counted against retention.

## Plex artwork adoption verification

This command contacts Plex but is read-only. It compares Plex's live selected
image with the checksum-proven local managed image using an exact content hash
or a narrow perceptual threshold:

```bash
metafusion --plex-artwork-verify --library Movies
metafusion --plex-artwork-verify \
  --library "TV Shows" --rating-key 67890
```

Statuses distinguish selected, not selected, local missing or modified,
unmanaged, unavailable Plex image, and unverifiable content. It does not ask
Plex to refresh, upload, select, or lock artwork.

## Configuration impact comparison

Compare the current effective configuration with a proposed YAML file before
changing the deployment:

```bash
metafusion --config-impact /config/proposed-config.yml
```

The proposed file is evaluated over MetaFusion defaults without importing the
current process environment, so differences are visible instead of masked by
current environment variables. Secrets are redacted. The report classifies
destination, cleanup, and replacement changes as high risk, estimates whether
saved items may be selected again, and directs cleanup-scope changes to a live
`--plan`. It never applies the proposed file.

### When another library of the same type is excluded

During an otherwise successful full scan, the final summary reports cleanup
scope for each detected media type and its pending record count. If a library
is excluded, MetaFusion reads its Plex title inventory and media locations to
protect shared outputs. It does not process the excluded shows or movies.
Cleanup of the selected library requires a matching stored Plex server and
library identity. Ambiguous YAML keys, shared destinations and unowned legacy
records are preserved. If the excluded inventory cannot be verified, the
affected type is deferred. Targeted, incremental and failed scans retain their
existing safeguards.

When a poster, background or season poster is disabled, its stored ownership
path and checksum survive title or season cleanup. The summary counts retained
ownership records. Re-enabling that output lets the next eligible full scan
verify the file before quarantine. Plex mode still defaults to state-only
cleanup. Files that lost ownership information in an older release remain
protected. Use `metafusion --cleanup-history-report` for confirmation counts
and eligibility dates.
