# Development and release testing

MetaFusion uses `develop` for public testing and `main` for release-ready
builds. Feature branches must start from the current `develop` commit and must
not publish container images.

## CI and image lanes

| Git ref | Tests and security image scan | Published image |
| --- | --- | --- |
| Pull request | Yes, including a non-publishing multi-architecture build | None |
| Local feature or phase branch | Run locally before integration | None; local branches are not pushed |
| `develop` | Yes | `develop` and immutable `sha-<commit>` |
| `main` | Yes | `main` and immutable `sha-<commit>` |
| Release-candidate tag | Yes | Exact RC tag and `sha-<commit>`; never `latest` |
| Stable `vX.Y.Z` tag | Yes | Semantic-version tags, `latest`, and `sha-<commit>` from one manifest |

Routine dependency updates are reviewed on `develop`. Scheduled maintenance
checks for eligible runtime patches, security fixes and base image refreshes.
A maintainer can run **Dependency maintenance** with `publish_pr` enabled to
qualify a candidate. Routine Dependabot version PRs are disabled. GitHub
security alerts and security-fix PRs remain enabled.
Python 3.11 and 3.13 are the supported
test matrix. Python 3.10 is end-of-life and cannot install Pillow 13's security
fixes; local source installations now require Python 3.11 or newer. Docker
continues to use Python 3.13, so Unraid users need no configuration change.
A base Python upgrade remains a separate compatibility change, not an
automatic merge.

CI regenerates a representative Kometa contract corpus through MetaFusion's
real merge and serialization code, then validates every document with both the
supported baseline and current official Kometa containers pinned by immutable
digests in `.github/provider-contracts.json`. Release-tag
guards accept supported semantic or RC `v…` tags only when their commit is the
exact current `main` HEAD; the tag workflow's own test and security jobs must
then pass before an image publishes.

Published images include SBOM and maximum-mode build-provenance attestations.
Registry publication is serialized so overlapping branch and tag workflows
cannot write image aliases concurrently. CI verifies every published alias,
the keyless cosign signature, SBOM, provenance, embedded commit, and published
AMD64/ARM64 manifests before a tag workflow creates a GitHub Release. Tag
releases use generated notes from `.github/release.yml`; RC tags are marked
pre-release and stable tags become both the latest GitHub Release and the only
workflow allowed to move the container image's `latest` alias.

Pull requests build both supported image architectures without registry login,
publication, signing, or post-publication verification. This makes the image
build safe to require in branch protection while ensuring pull requests never
create package versions.

The separate weekly GHCR retention workflow resolves every tagged or otherwise
retained multi-arch manifest before deleting anything. Release, branch, SHA,
cosign, recent, newest-retained, and referenced platform manifests are
protected; only untagged, unreferenced versions older than 30 days are eligible,
and the newest 50 untagged versions are retained. Manual runs default to
report-only mode.

## Nightly reliability automation

`Dependency maintenance` runs daily at 16:17 UTC (00:17 Asia/Singapore).
The scheduled run reports eligible changes for `develop` and keeps audit
evidence for review. Manual runs also report by default. Enabling
`publish_pr` on a manual run opens or refreshes one temporary PR against
`develop`. The workflow regenerates both hash locks, qualifies the exact
candidate, follows the normal protected merge and verifies image publication
for the merged commit. It tracks the run returned by each dispatch and
verifies its branch and commit.

The runtime audit records a temporary review for Pillow 13.0.0 and
[CVE-2026-137940](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9).
MetaFusion does not call the affected Pillow ImageMath operations. The finding
remains in the raw audit and workflow summary. The review ends when the scanner
lists a fixed version, the installed version changes, or 1 February 2027 UTC
arrives. New findings and incomplete scans remain actionable.

Keep feature work on local branches. Push a temporary branch when a protected
branch requires a PR. GitHub deletes merged temporary branches automatically.
`main` and `develop` are the long-lived branches. Security-fix PRs can show a
temporary head branch while they are open.

### Promoting tested dependency changes to production

Select a major MetaFusion release after running the candidate `develop` image
on Unraid. Open a same-repository `develop` → `main` release PR. A maintainer
records the following line in the PR description using the full commit SHA:

```text
Major release soak-tested: <40-character develop commit SHA>
```

The required Python CI jobs check this declaration, the current PR head, and
a successful Docker publication for that exact develop commit whenever the PR
changes either requirements input, either hash lock, the Dockerfile, or a versioned GitHub Actions reference. If the
candidate changes, test the new image and update the declaration. After editing
the description, rerun the checks if needed. An upstream major version alone
does not authorize a production merge. Stable tagging remains a separate
maintainer action. Main continues to receive vulnerability alerts and nightly
test results during development.

GitHub does not evaluate `workflow_dispatch` job checks as required PR checks
([GitHub's required-check rules](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks#checks-from-some-workflow-jobs-are-not-evaluated)).
Bot-created PR workflows can also wait for a human's approval. To avoid a repair
passing all tests but failing at merge, maintenance explicitly
reports the successful Docker jobs as commit statuses on the repair PR. Each
status links to its actual test or build job; no test result is invented or
marked successful merely because a workflow was dispatched.

Before reporting statuses, `tools/maintenance_qualification.py` verifies the
repository, bot author, permitted repair branch, full commit SHA, current base
ancestry, and changed-file allowlist. All eight Docker qualification jobs must
have completed successfully, including both Python versions, both provider
contracts, performance, security and the multi-architecture build. Failed,
skipped, missing, duplicate, stale or unrelated evidence is rejected. The same
evidence is revalidated immediately before a normal, exact-head protected merge.
Branch protection is not disabled, administrator bypasses are not used, and PR
reviews are not approved automatically. A bounded reconciliation wait checks
GitHub's actual required statuses, not the aggregate PR label: `UNSTABLE` can
also describe optional bot-triggered workflows awaiting approval even when all
required checks pass. Normal protected merging still enforces every applicable
rule. A remaining policy block is an actionable failure,
not an endlessly queued or falsely successful repair.

The repository must enable **Settings → Actions → General → Workflow
permissions → Allow GitHub Actions to create and approve pull requests**.
GitHub combines creation and review capability in that setting; these workflows
do not approve PR reviews. Default token permissions remain read-only, and
maintenance receives write permissions only in its repair job. Automated
commit-status reporting needs `statuses: write` in that job; no personal access
token or additional repository secret is required. The qualification evidence
and original audit are retained for 14 days with links to the actual jobs.
The evidence-verification tool has its own enforced 100% line-and-branch test
gate in pull-request CI and nightly reliability. Automated
qualification of `automation/**` branches builds both architectures without
publishing images and uses a separate queue, so these checks cannot displace a
pending branch-image publication. A major-only fix remains a failed run with
the installed and published fix versions in its summary; no partial repair is
applied. Review upstream compatibility and Python requirements before
manually upgrading. An unavailable provider, failing test or security scan, or
protected-branch conflict also remains visible for investigation; arbitrary
future code errors cannot safely be repaired by dependency automation.

The `Nightly reliability` scheduler is defined on `main`, which is the
default branch required by GitHub's scheduled-workflow service. Every day at
18:17 UTC (02:17 Asia/Singapore), it dispatches and waits for
`nightly-branch-reliability.yml` separately on `main` and `develop`. Its own jobs
load the dispatch helper from the scheduler's exact workflow revision. Each
read-only worker checks out its own immutable event revision and uses its own
branch's cache and security context. The non-zero minute avoids the busiest
top-of-hour scheduling window.

For both branches it runs Python 3.11/3.13 tests, coverage and targeted floors,
static analysis, generated configuration checks, provider contracts, Kometa
corpus generation, dependency audit, the representative performance workload,
Docker builds, CLI smoke tests, and fixable-critical vulnerability scans. It
uses no live Plex or provider credentials and never publishes a container.
Worker checkouts do not retain Git credentials, and nightly Python setup does
not save a shared pip cache. Locked packages are still installed with hash
verification. The scheduler links to the exact run returned by each dispatch
and checks its outcome. It retries temporary status-read failures and records
when it cannot verify a result. Dependency maintenance follows its own schedule.
`workflow_dispatch` remains available for an immediate manual run.

GitHub sends scheduled-run notifications to the account associated with the
schedule. Enable email under **Settings → Notifications → System → Actions**
and select failed-workflow-only notifications if successful nightly mail is not
wanted. Test and performance reports are retained as workflow artifacts for 14
days.

## Provider compatibility automation

`.github/provider-contracts.json` is the single source of truth for the Kometa
support-floor and current releases, immutable image digests, metadata-schema
checksums, PlexAPI version source, and focused Plex replay suite. The support
floor prevents a new upstream release from silently dropping compatibility
with the oldest supported 2.4 release. The weekly provider workflow runs from
the default branch, checks out `develop`, and queries stable upstream releases.
It never uses Kometa nightly builds and never accesses a private Plex server.

For a new Kometa release, the workflow resolves the release-specific image
digest, verifies and compares the old and candidate JSON schemas, regenerates
the movie/edition/show/Specials/season/episode corpus, runs the candidate's own
`--validate-file` command for every document with a separate temporary writable
log directory while keeping the corpus read-only, and puts the results in the
workflow summary. A manual run with `publish_pr` enabled opens or refreshes a
draft PR against `develop`. It never auto-merges. The PR keeps MetaFusion's existing output
profile unless a reviewed code change deliberately adopts new schema features.
A failed candidate remains visible for diagnosis instead of silently changing
production output. The bot explicitly dispatches the normal qualification
workflow because GitHub suppresses recursive workflow events created with its
built-in token.

PlexAPI patches use the same qualified `develop` maintenance path. Maintainers
can propose other PlexAPI version changes on `develop`. Every such PR must
pass the named `plex-contract` job, which
runs the sanitized provider replays, Plex metadata writer and locking policies,
path discovery, identity inspection, provider mappings, pagination, and
temporary-disconnect tests. The scheduled workflow also runs that replay suite
weekly. Actual Plex credentials and server behavior remain covered by an
operator's explicit `--compatibility-check` and Unraid soak test.
The provider-maintenance script itself has independently enforced 100% line and
100% branch coverage floors so release automation cannot silently lose its
failure-path tests. It uses `.coveragerc-provider-tools`, keeping that
operational-tool measurement independent from the application-runtime
aggregate.

## Repository and operational automation

MetaFusion keeps GitHub's default CodeQL setup as its single CodeQL owner. Do
not add an advanced `codeql.yml` workflow while default setup is enabled;
GitHub rejects overlapping advanced and default SARIF results.

Pull requests that change dependency manifests, the Dockerfile, Dependabot, or
workflows run `Dependency review`. It blocks newly introduced high or critical
runtime vulnerabilities and reports dependency and license changes before the
normal build installs them. `Repository integrity` runs for relevant pull
requests and `develop` pushes, plus weekly. It validates Actions syntax and
embedded shell with actionlint/ShellCheck, audits workflow security with
zizmor, lints the Dockerfile and Markdown, checks generated configuration and
issue forms, validates local documentation links, and checks external links on
scheduled or manual runs. Third-party Actions and downloaded binaries remain
pinned to immutable commits or verified checksums.

`Live provider canary` runs daily at 19:47 UTC (03:47 Asia/Singapore). Fanart.tv
uses MetaFusion's bundled project key. To enable live TMDb checks, create the
repository Actions secret `TMDB_CANARY_API_KEY` under **Settings → Secrets and
variables → Actions**. The key may be a TMDb v3 API key or API read-access
token. Without it, TMDb is reported as `not_configured` while the Fanart.tv
canary still runs; a manual dispatch can require TMDb and fail when the secret
is absent. Checks are read-only and bounded to stable movie/show identities,
configuration, artwork delivery, a controlled 404, response structure,
latency, and retry behavior. Sanitized JSON is retained for 30 days. GitHub-
hosted runners never contact a private Plex server. A relevant `develop` push
runs the canary immediately; its daily schedule becomes active when the
workflow reaches the default `main` branch and still checks out `develop`.
The same bounded job also validates the current Jolpica Formula 1 schedule,
Formula1.com calendar-link markup, a manifest-discovered circuit SVG with an
attributed mirror fallback, and a current-season
Wikimedia Commons search. If the search is empty or unavailable, a known
reference image checks whether Commons still returns usable image metadata.
The job summary shows why the reference was used. The Commons check fails
when neither probe returns usable image metadata. These keyless checks detect
extension provider drift without requiring another repository secret.

`State and recovery drill` runs weekly against `develop` with synthetic data.
It verifies cleanup confirmation/history, item exceptions, secret-redacted
recovery bundles, online SQLite backup, independent restore, `quick_check`, and
committed records after a writer is stopped with `SIGTERM`. Focused tests also
repeat TMDb/Fanart.tv rate limiting, temporary Plex disconnection, atomic-file
failure, and interrupted-item recovery. The JSON report is retained for 30
days and contains no operator data. Relevant state/recovery changes on
`develop` also trigger the drill immediately; its weekly schedule becomes
active after the workflow reaches `main`.

Every published AMD64 and ARM64 image now runs the same operational acceptance
sequence after its basic version check: environment-only configuration
validation, support reporting, state creation, SQLite maintenance, state
reporting, recovery-bundle creation, offline bundle verification, template
presence, and confirmation that no `config.yml` was generated. These checks use
synthetic credentials and never contact Plex or TMDb.

## Python dependency manifests

`requirements.in` and `requirements-dev.in` are the human-maintained direct
dependency inputs. `requirements.txt` and `requirements-dev.txt` are the
generated, fully resolved, hash-verified manifests used by Docker and CI. The
runtime `requirements.txt` must remain self-contained: do not replace it with a
`-r` reference to another filename, because GitHub evaluates that standard
manifest in an isolated dependency-graph workspace.

Regenerate both manifests after changing either input:

```bash
uv pip compile --universal --python-version 3.11 --generate-hashes \
  requirements.in -o requirements.txt
uv pip compile --universal --python-version 3.11 --generate-hashes \
  requirements-dev.in -c requirements.txt -o requirements-dev.txt
```

The repository test suite verifies that both generated files are
self-contained, every declared direct pin is represented, development includes
the runtime graph, and every resolved package retains SHA-256 hashes. Docker
continues to install only `requirements.txt` with `--require-hashes`, then removes
the build-only pip installer and its vendored libraries from the runtime image.
This does not affect MetaFusion's CLI; install dependency changes by rebuilding
the image, not by running pip inside an existing container.

### Qualifying dependency updates

Use the latest stable version compatible with the supported Python versions and
the complete dependency graph, not an unconstrained `pip install --upgrade`
inside a running container. Review upstream changes before widening a major
version bound. Regenerate **both** hash locks together, using the runtime lock
as a constraint for development; updating only one lock can make a Dependabot
PR fail the synchronization check even when the package itself is compatible.
Runtime packages and development tools remain separately installed so tools do
not enlarge the daily-use image.

The October 2026 refresh qualifies PlexAPI 4.18.3, aiolimiter 1.3.0 and multidict
7.1.0, alongside current compatible indirect dependencies. aiohttp 3.14.5 permits
multidict 7; MetaFusion uses supported header-access methods rather than relying
on the older duplicate-key iteration behavior. Local-only HTTP tests exercise
the real PlexAPI/Requests XML path, aiohttp duplicate request/response headers,
rate-limit responses, Pillow image decoding and limiter cancellation. They run
in the normal test suite without a private Plex server or provider credentials.

Kometa validation retains the 2.4.5 baseline and qualifies the current 2.5.3
release by immutable image digest and schema checksum. The `kometa-2.4` output
profile remains backward-compatible; validating against a newer Kometa does
not silently introduce new YAML fields or alter user configuration. CI actions,
Trivy and signing tools are also pinned to reviewed stable releases, while
Docker retains the supported Python 3.13 Bookworm runtime.

## Required release gate

Before promoting `develop` to `main`:

1. All required CI tests and the critical-vulnerability image scan pass.
2. Application-runtime line coverage remains at 100%, application-runtime
   branch coverage stays at or above 95%, and high-risk modules meet their
   explicit line/branch floors. Operational `tools/` and `.github/` scripts are
   excluded from the runtime aggregate and retain workflow-specific tests;
   the provider-maintenance tool has its own 100% line-and-branch gate. Raise any
   floor only with useful behavioral and failure-path tests.
3. `metafusion --preflight` passes in the intended deployment.
4. `metafusion --release-check` passes and its redacted report is retained.
5. A full scan completes with no unexpected item failures and with cleanup
   disabled or dry-run reviewed.
6. An immediate unchanged incremental run processes only items that are due.
7. Scheduler restart/catch-up and graceful stop complete on Unraid.
8. `/config` SQLite state and any Kometa output are backed up while the
   container is stopped.
9. The exact commit is soaked on `develop`, promoted unchanged to `main`, and
   the `main` workflow is allowed to finish before creating the release tag.
10. The release tag is created only from the current `main` HEAD. For a stable
    release, confirm `latest`, the exact version, and `sha-<commit>` resolve to
    the manifest verified by the tag workflow.

The performance-regression CI job models 2,000 movies, 300 shows, 1,000
seasons, and 8,000 episodes using real batched SQLite state writes, targeted
reads, Kometa corpus generation, validation, and YAML rendering. It records
wall-clock sections, throughput, peak traced memory, and database size in a
30-day workflow artifact and fails when a committed conservative budget is
exceeded. It is a deterministic regression signal, not a replacement for the
Unraid soak test against a real Plex server.

The nightly reliability matrix checks both `main` and `develop` on Python 3.11
and 3.13 and retains their branch-aware coverage reports for 14 days. A stable
branch that predates `.coveragerc-provider-tools` keeps its prior 85% line gate
while the newer policy is qualified on `develop`; as soon as the policy is
promoted, that branch automatically receives the 100% line, 95% branch, and
ratcheted high-risk module gates. This avoids treating an intentionally older
stable release as a regression while still measuring it every night.

## Fault-injection coverage

Automated tests preserve prior output or fail closed for interrupted atomic
writes and downloads, Plex ownership-ledger commit failure, partial library
inventory, cleanup permission failure, TMDb 404/429/5xx responses, bounded
shutdown, scheduler catch-up, timezone offsets, canonical artwork collisions,
and large inventory reconciliation. New write paths must add the corresponding
recovery test before the coverage floor is raised.

The suite treats leaked file and SQLite handles as failures. Every shared state
session has an explicit close path, short-lived SQLite inspection handles are
closed deterministically, and subprocess tests drain and close their pipes.

A dependency-free mutation gate runs on Python 3.13 in release CI and nightly
against `develop`. It temporarily changes four safety decisions—empty state
batches, positive provider IDs, worker cancellation propagation, and cleanup
checksum comparison—and requires the focused behavioral tests to kill every
mutant. Exact source matching makes the gate fail closed when implementation
changes require its sentinels to be reviewed.

Pytest also promotes `ResourceWarning` and unraisable-exception warnings to
failures. The final gate therefore requires both supported Python versions to
finish without leaked files, sockets, SQLite connections, or asynchronous task
failures before the coverage result is accepted.

The orchestration, durable-state and processing floors are separately ratcheted
after testing read-only startup, state normalization and deletion, diagnostic
failure isolation, task cancellation, final cache flushing, and successful
maintenance hooks. These focused floors prevent aggregate improvements elsewhere
from hiding a regression in lifecycle or persistence behavior.

Adaptive-concurrency tests use deterministic resource, pressure, clock, and
provider signals. They cover cgroup ceilings, healthy growth, rate-limit and
resource-pressure reduction, circuit opening/half-open recovery, shared
in-flight TMDb requests, and cancellation-safe worker bounds.

Phase 20 additionally covers interrupted-item recovery, exponential retry and
parking, Plex update-marker resets, automatic supported-library discovery,
missing-library cleanup protection, adaptive artwork timing, learned identity
invalidation, path-mapping advice, slow-Plex lane reduction, write-cap
deferral, storage-aware cache limits, and low-space artwork deferral.

Phase 22 covers read-only combined plans, cross-mode library/artwork audits,
rating-key/TMDb-ID/media-type targeting, selective retry filters, deterministic
artwork scoring, compatibility-profile validation, and explicit SQLite health,
backup, optimization, checkpoint, free-space, and vacuum paths. Release soak
testing should run `--plan` and `--compatibility-check` before a normal job, and
use `--sqlite-maintenance check` after the soak without overlapping an active
job.

Branch-aware focused coverage floors cover the builders, processing, cleanup,
download/image utilities, TMDb and Fanart.tv adapters, Plex metadata writer,
diagnostic/report/replay writers, logging/provider mappings, main
orchestration, and durable state paths. The highest-risk existing floors were
raised only after failure-path tests covered missing-only provider failover,
decoded-image validation, managed destination reconciliation, durable
unresolved work, post-application adoption, and replay sanitization.
Fault tests prove that HTTP 429 responses are not cached, a later TMDb request
can recover, and temporary Plex disconnects retry without duplicating a
successful mutation. SQLite backups are opened independently, checked, copied
to a separate restore path, and read back before the release gate passes.

Static checks use Ruff's Bugbear, Comprehensions, Simplify, and Ruff-specific
rule groups in addition to the existing correctness/security selectors. Mypy
checks the storage, provider mapping, logging, state, and builder modules as the
first typed boundary; its scope should expand only after each newly included
module is clean.

Phase 23 adds checked, redacted provider-shaped replay fixtures for editions,
localized titles, year disambiguation, Specials, alternate episode groups,
split-series mappings, and missing artwork. It also covers read-only mapping
diagnosis, stable paginated Plex inventory with duplicate/change/incomplete-page
rejection, and component-level explanations for selected and rejected artwork.
Replay fixtures must pass the credential, private-host, local-path, and server
identifier sanitizer before they can be committed.

Phase 24 adds schema-4-compatible identity-binding history and the read-only
`--identity-inspect` command. Regression tests prove unchanged bindings create
no history, GUID mismatches are deduplicated and never replace the active
binding, replacement events are transactional and bounded, schema-4 bindings
remain queryable without an inspection-time upgrade, provider requests bypass
the TMDb cache, older schema-4 writers remain compatible with the additive
extension, and the report is the command's only intentional write. Plex-mode
coverage also verifies API metadata destinations, mapped movie/show/season
artwork paths including Specials, stale-ID recovery, unresolved identities,
and the focused identity-diagnostics coverage floor. `REPORT_RETENTION`
uniformly bounds every report type, including Plex metadata, support, and
release-qualification reports.

The unified `--explain-item` diagnostic combines identity/binding history,
normal incremental/full-scan selection, effective per-library metadata and
artwork policies, retry status, TV episode mapping, and computed destinations
without mutating provider, cache, state, or output. Its focused tests also
prove that inspecting an installation with no SQLite database does not create
one.

Retained diagnostics can be text, structured JSON, or both and are retained as
logical reports. Routine runs maintain a persistent unresolved-work ledger
that is resolved only by a later successful full scan of the same library, and
a post-application artwork audit verifies installed bytes and ownership. The
support replay command sanitizes credentials, rating keys, private hosts, and
local paths before retaining a bundle. Managed rename reconciliation removes
only checksum-proven obsolete artwork inside configured roots; any modified,
unproven, symlinked, out-of-scope, or still-claimed file remains untouched.

Phase 25 adds TMDb change-feed checkpoints, the one-time published-build
upgrade canary, and post-Kometa application verification. The canary stores
detailed results in SQLite and creates a report only through
`--upgrade-canary-report`. Their three modules
have an independently enforced 100% line-and-branch coverage gate. This strict
boundary covers corrupt/future/stale checkpoints, incomplete or excessive TMDb
pagination, nonmatching local inventory, canary skip/pass/failure/retry states,
missing samples, generated scalar/tag comparison, missing children/YAML,
unverifiable Plex readback, report pairing, and targeted application audits.
The whole repository retains its honest aggregate floor rather than excluding
uncovered production code to manufacture a global 100% result.

### Historical appdata upgrade rehearsal

GitHub builds the candidate Docker image on relevant pull requests and develop pushes. The offline rehearsal uses synthetic core v1.2.0 and Formula 1 v1.7.0 schema fixtures. It interrupts a migration in a child process, reopens the databases twice, runs two full jobs against an offline empty Plex library fixture, and checks the identity binding, artwork claim, cleanup history, championship binding, manual artwork and recovery points. It runs without Plex credentials or access to live appdata.
