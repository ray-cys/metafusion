# Docker Compose setup

This guide installs MetaFusion with the repository's hardened
`docker-compose.yml`. For Unraid, use the separate [Unraid guide](unraid.md).
Review the [operation-mode guide](modes.md) before choosing output paths or
enabling direct Plex metadata. All guides are listed in the
[documentation index](index.md).

## 1. Prepare the project

Docker Compose v2 is required.

```bash
git clone https://github.com/ray-cys/metafusion.git
cd metafusion
mkdir -p config kometa
```

Create a short `.env` in step 3 for the recommended YAML-based setup.
Use `.env.example` as the reference for available variables. The Compose
service forwards only the variables listed in its `environment` section.

The image runs with a read-only root filesystem. Persistent state belongs in
`/config`; temporary files and the health heartbeat use `/tmp`.

## 2. Choose the output mode

### Kometa output

Use this when a separate Kometa installation will consume MetaFusion's YAML
and assets:

```text
RUN_MODE=kometa
KOMETA_HOST_PATH=./kometa
KOMETA_PATH=/kometa
PLEX_METADATA_UPDATES=False
```

Change `KOMETA_HOST_PATH` to the host directory used by Kometa. The default
Compose file maps it to `/kometa` in the container.

### Plex local artwork

Plex mode never writes Kometa YAML. When artwork generation is enabled, mount
every media root read/write. Keep site-specific mappings in an override file
so repository updates do not replace them:

```yaml
# docker-compose.override.yml
services:
  metafusion:
    volumes:
      - /srv/media:/media:rw
```

Then configure:

```text
RUN_MODE=plex
PLEX_METADATA_UPDATES=False
PLEX_PATH_MAPPINGS=/plex/server/path=>/media
```

The left side of each mapping is the path Plex reports. The right side is the
matching container mount. Multiple mappings are separated with semicolons:

```text
PLEX_PATH_MAPPINGS=/mnt/user/media=>/media;/mnt/disks/archive=>/archive
```

`PLEX_PATH_MAPPINGS` translates names only; it never creates a Docker mount.
The translated directory must already exist and be writable. If Plex and
MetaFusion see the same absolute paths, no translation is needed, but the
matching path still must be mounted.

Direct Plex metadata enrichment does not require media mounts when every
artwork option is disabled. It remains off unless
`PLEX_METADATA_UPDATES=True`.

## 3. Configure connections

Create `.env` and provide at least:

```text
RUN_MODE=kometa
PLEX_URL=http://192.168.1.10:32400
PLEX_TOKEN=your-token
PLEX_LIBRARIES=auto
TMDB_API_KEY=your-key
TZ=Asia/Singapore
```

`auto` processes every supported movie/show library. Replace it with exact
comma-separated Plex library names when only part of the server should be in
scope. A connection can use an IP address, Docker DNS name, or another URL
reachable from the MetaFusion container.

The complete variable list is in [Configuration](configuration.md). For
variables that the Compose service forwards, an omitted application value
usually arrives as a blank value. MetaFusion ignores blank application values
so YAML or a built-in default can supply the value. Keep
`PLEX_TOKEN` and `TMDB_API_KEY` out of screenshots and support attachments.
The optional `*_FILE` settings can read credentials from mounted secret files.

Fanart.tv artwork fallback uses MetaFusion's bundled project integration key;
no Fanart.tv environment variable is required.

Run `--preflight` after mounting Plex-mode media. It reports discovered
libraries and may suggest a `PLEX_PATH_MAPPINGS` value when a sampled Plex path
has one unambiguous visible mount; it never changes Docker mounts for you.

## 4. Set filesystem permissions

The default Compose runtime identity is `10001:10001`. The mapped config and
output directories must be writable by that identity, or set `PUID` and `PGID`
to an existing non-root host identity that owns the paths.

```text
PUID=10001
PGID=10001
```

Do not add Compose `user:` and do not replace the image entrypoint. Either
setting bypasses the image's `PUID`/`PGID` startup handling. Startup adjusts
only MetaFusion-managed state under `/config`; it does not recursively change
ownership or permissions across Kometa or media trees.

New metadata and artwork outputs use mode `0664` and the configured runtime
identity. Atomic replacement preserves the existing destination's owner,
group, and permissions. If the runtime identity cannot preserve ownership,
MetaFusion refuses the replacement and reports the permission error.

## 5. Start and validate

```bash
docker compose pull metafusion
docker compose up -d metafusion
docker compose logs -f metafusion
```

Validate the effective configuration without contacting Plex or TMDb:

```bash
docker compose run --rm metafusion --doctor
```

Show scheduler state and recent jobs:

```bash
docker compose exec metafusion metafusion --status
```

The long-running service normally uses `METAFUSION_RUN=False` and
`RUN_SCHEDULE=True`. To run one temporary job without changing the service:

```bash
docker compose run --rm -e METAFUSION_RUN=True metafusion
```

See [Operations](operations.md) for targeted repairs, dry runs, support
reports, cleanup, and health checks.

## Choose environment-only or YAML

Environment-only installations need no YAML. Compose uses the project
`.env` to substitute values in the service definition. Adding a setting
to `.env` takes effect inside MetaFusion only if the service forwards it
to the container. A value omitted from the container environment falls back
to the built-in default when no active YAML supplies it.
[Docker Compose environment variables](https://docs.docker.com/compose/how-tos/environment-variables/set-environment-variables/)

For an optional variable absent from the bundled Compose service, either
set its YAML key in the active profile or add a forwarding rule to your
local Compose override. For example, this forwards a quarantine retention
override from `.env`:

```yaml
# docker-compose.override.yml
services:
  metafusion:
    environment:
      CLEANUP_QUARANTINE_DAYS: ${CLEANUP_QUARANTINE_DAYS-}
```

An explicit `CLEANUP_QUARANTINE_DAYS=7` in `.env` then reaches the container.
MetaFusion synchronizes inactive template references at startup and reads
active configuration from the file you choose.

For the recommended split configuration, retain connection and container
values in `.env` and copy one complete mode profile after the first container
start. The commands below use the default host mount `./config`. If you set
`CONFIG_PATH`, use that host directory instead:

- Download or review the [Kometa profile](../config/examples/kometa.yml).
- Download or review the [Plex profile](../config/examples/plex.yml).
- The [conventional template](../config/config_template.yml) remains available
  for users who prefer `config.yml`.

```bash
# Choose one; the filename remains unchanged.
cp config/examples/kometa.yml config/kometa.yml
cp config/examples/plex.yml config/plex.yml

# Validate the selected profile. The scheduler reloads it between jobs.
docker compose run --rm metafusion --doctor
```

The conventional alternative remains available:

```bash
cp config/config_template.yml config/config.yml
```

Do not edit the files under `config/examples` or `config_template.yml`; the
container automatically refreshes those inactive references in `/config`.
Active `config.yml`,
`kometa.yml`, and `plex.yml` files are never replaced. `config.yml` wins when
present. One mode profile is auto-selected; both profiles require `RUN_MODE`.
Non-empty environment variables override the selected YAML, while blank
Compose bindings are ignored. See [Configuration](configuration.md) for the
complete selection and conflict rules.

With `CONFIG_RELOAD=True`, edits to an active YAML file are validated and
adopted between scheduled jobs without restarting the container. Recreate the
container for `.env`, secret-file path, bind-mount, `TZ`, `PUID`, or `PGID`
changes because Docker supplies those outside the application process.

## Update or roll back

Production deployments should pin an exact release in `.env`:

```text
METAFUSION_IMAGE=ghcr.io/ray-cys/metafusion:1.2.3
```

Use `develop` only for testing changes before promotion to `main`:

```text
METAFUSION_IMAGE=ghcr.io/ray-cys/metafusion:develop
```

Apply an update:

```bash
docker compose pull metafusion
docker compose up -d metafusion
docker compose exec metafusion metafusion --status
```

To roll back, change only `METAFUSION_IMAGE` to the previous exact release or
an immutable `sha-<full-commit>` tag and run the same commands. Do not delete
or recreate `/config`, `/kometa`, or media mappings during rollback.
