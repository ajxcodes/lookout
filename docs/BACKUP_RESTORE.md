# Backup & restore

Lookout can export the two pieces of state that define an installation — the
YAML configuration and the SQLite database — into one versioned archive, and
restore that archive on the same or a clean instance.

The archive is intentionally small and self-describing:

```
lookout-backup-<UTC>.zip
├── manifest.json          # versions, hashes, counts, media reference manifest
├── config.yaml            # normalized YAML; secrets redacted by default
└── database/lookout.db    # consistent SQLite online-backup snapshot
```

Event clips, snapshots, continuous segments, exports, entity photos, sidecar env
files, and model files are **not** copied. The manifest records an entity/media
**reference manifest** instead: which relative media paths existed, which were
missing, and which were unsafe at export time. Existing media files are never
deleted by a restore.

## Export

```bash
lookout backup export --config config.yaml --out lookout-backup.zip
```

`--config` is validated, then re-serialized as normalized YAML (comments are not
preserved). `--database` and `--data-dir` default to the resolved storage paths
from that config. The SQLite snapshot uses the online backup API, so a running
server may keep writing and committed WAL content is captured without copying
`-wal`/`-shm` files.

By default the output path is `backups/lookout-backup-<UTC>.zip` under the data
root. Archives, temporary files, restored configs, and pre-restore backups are
written with owner-only permissions.

### Secret redaction

The default archive contains no API keys, access/refresh tokens, passwords,
account emails/IDs, 2FA session IDs, or ntfy/webhook destinations. Optional secret
values are replaced with `null`; required destinations such as
`notification_targets[].destination` are replaced with `***REDACTED***`. URL
userinfo and secret-looking query values are masked too. Every redacted location
is listed in `manifest.json` as a JSON Pointer.

To deliberately include secrets, use the explicit opt-in:

```bash
lookout backup export --config config.yaml --out lookout-backup-with-secrets.zip \
  --include-secrets
```

The same rule applies in the web UI: **Download with secrets** shows an in-app
confirmation dialog before the request is sent. The archive manifest then records
`include_secrets: true` and an empty `redacted_paths` list.

## Inspect and dry-run

```bash
lookout backup inspect lookout-backup.zip
lookout backup restore lookout-backup.zip \
  --config /data/config.yaml \
  --database /data/lookout.db \
  --data-dir /data \
  --dry-run
```

`inspect` and `--dry-run` report the archive format, creator version, every
member and size, config/entity counts, database table counts, and media
reference totals. A dry run prints `Issues: none` when the archive is valid and
writes nothing. `inspect` still lists a readable archive's contents but exits
non-zero when validation reports issues. Archives that cannot be opened are
rejected with a named reason.

The web UI exposes export and archive validation in **Settings → Storage**. The
actual restore is deliberately not a live endpoint: it replaces the SQLite file
and config, so it must run while the service is stopped.

## Restore

Stop Lookout first. Then run the maintenance command from the host:

```bash
lookout backup restore lookout-backup.zip \
  --config /data/config.yaml \
  --database /data/lookout.db \
  --data-dir /data
```

For the container image, mount the same persistent data volume and run the CLI
inside it with the service stopped:

```bash
docker compose stop lookout
docker compose run --rm --entrypoint lookout lookout \
  backup restore /data/backups/lookout-backup.zip \
  --config /data/config.yaml \
  --database /data/lookout.db \
  --data-dir /data
docker compose up -d lookout
```

Restore validates the **entire** archive and the target paths before any write:
member allowlist, manifest and hashes, config schema, SQLite integrity and
foreign keys, required tables and columns, the version window, target path
conflicts, and the secret policy. Rejections print a named reason such as
`version_unsupported`, `db_integrity_failed`, `db_schema_mismatch`,
`config_invalid`, `unsafe_archive_path`, `path_conflict`, or
`secrets_not_confirmed` and exit non-zero.

Storage paths are rebased onto the target instance, so a cross-host restore
cannot redirect writes to archived host paths. When restoring a redacted archive
over an existing instance, values at `redacted_paths` are copied from the current
config so credentials are not silently wiped. On a clean instance they stay
`null`/`***REDACTED***` and the report tells you to re-enter credentials.

An archive that contains secrets requires an explicit second confirmation:

```bash
lookout backup restore lookout-backup-with-secrets.zip \
  --config /data/config.yaml \
  --database /data/lookout.db \
  --data-dir /data \
  --confirm-secrets INCLUDE-SECRETS
```

### Pre-restore backup and rollback

Before replacing anything, restore creates
`<data_dir>/backups/pre-restore-<UTC>/` (mode `0700`). It contains the previous
`config.yaml`, a consistent SQLite snapshot of the previous database, best-effort
WAL/SHM sidecars, and a `manifest.json` naming the archive. If validation, the
pre-restore backup, or installation fails, the current config and database are
left byte-identical or restored from displaced copies, and the pre-restore
backup is retained.

Config and database are two files, so the guarantee is rollback rather than a
single atomic rename. The service must be stopped for a restore; a crash between
the two replacements is recoverable from the pre-restore backup.

## Supported version window

Archive format **1** is accepted. The app version in the manifest must share the
running build's **major.minor** series (any patch level). The supported version window
accepts, for example, `0.10.x` on a `0.10.4` build, while a different or future
major/minor archive is rejected with `version_unsupported`. An unparseable version
yields `version_invalid`.

Cross-major/minor database migrations are out of scope. Keep the pre-restore
backup until the restored instance has started cleanly and served an event.
