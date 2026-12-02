# restore-drill

A backup you have never restored is a hope, not a backup. `restore-drill` takes Postgres backups with a manifest,
then proves that the newest backup restores. It restores the dump into a throwaway server and checks the
result. It reports the restore time and the age of the newest data, and exports both as Prometheus metrics.

```bash
restore-drill backup --dsn "dbname=app" --dir /var/backups/app
restore-drill drill  --dir /var/backups/app --checks checks.sql --metrics /var/lib/node_exporter/textfile/restore_drill.prom
```

## What the drill checks

| step | catches |
|---|---|
| SHA-256 of the dump against the manifest | bit rot, a truncated copy, a dump swapped after the backup |
| `pg_restore --exit-on-error` into a throwaway server (Unix socket only, no TCP, deleted afterwards) | a dump that cannot be read or does not restore |
| exact row count per table against the manifest | a dump that restores but is missing data |
| newest heartbeat timestamp in the restored data | a new file holding old data |
| your SQL checks (`checks.sql`, one query per line, each must return true) | broken business invariants |
| restore time against a limit | a restore too slow for your recovery-time target |

The source database is only read during `backup`. The drill never connects to it.

## Exact counts, not estimates

`backup` opens a `REPEATABLE READ` transaction and exports its snapshot with `pg_export_snapshot()`.
pg_dump runs on that snapshot, and the row counts are taken inside the same transaction. So the
manifest describes exactly what is in the dump, even while the application keeps writing. That makes the
count check exact, with no tolerance and no false alarms on a busy database. A test inserts rows during
the dump and checks that they appear in neither the dump nor the counts.

## Why the naive drill is not enough

Each test breaks a backup the way backups break in production. The control is a naive drill: restore and
trust that `pg_restore` exited 0.

| broken backup | naive drill | restore-drill |
|---|---|---|
| one byte flipped after the backup | depends on where the byte is | ❌ checksum mismatch |
| corrupted before the checksum was taken | depends on where the byte is | ❌ restore or counts fail |
| backup job misconfigured with `--exclude-table-data` | ✅ passes | ❌ `orders: 0 rows restored, 500 in the backup's snapshot` |
| dumped a replica that stopped replicating 3 days ago | ✅ passes | ❌ `newest data is 72.0 h old (limit 26.0 h)` |
| no heartbeat table, so the data age is unknown | ✅ passes | ❌ fails: unproven is not proven |
| an invariant in `checks.sql` broken | ✅ passes | ❌ `check failed: ...` |

A backup is complete only once its manifest is written (dump, then manifest, each renamed into place
atomically). The drill uses the newest complete backup, so a job that died halfway shows up as older data,
not as a broken restore.

The ✅ rows are the reason this tool exists. A job that dumps the schema without the data, or
dumps a stale replica, produces a file that restores cleanly every night.

## Setup

1. Add a heartbeat the drill can read, written often by something outside the backup job:
   ```sql
   create table drill_heartbeat (ts timestamptz not null);
   insert into drill_heartbeat values (now());
   -- every minute, from cron or pg_cron:  update drill_heartbeat set ts = now();
   ```
   The drill measures data age as now minus the newest heartbeat in the restored copy. That is your real
   recovery point: how much data you would lose if you restored this backup now. Use `--heartbeat` for your
   own query, for example the newest `created_at` in a busy table.
2. Run it nightly with `examples/restore-drill.service` and `.timer`. The service runs hardened:
   `ProtectSystem=strict`, `NoNewPrivileges` and a private `/tmp` for the throwaway server.
3. Load `examples/alerts.yml` into Prometheus. It pages when a drill fails, and when no drill ran for
   26 hours, because a silent timer is how backups quietly stop.

Metrics: `restore_drill_success`, `restore_drill_last_run_timestamp_seconds`, `restore_drill_restore_seconds`,
`restore_drill_data_age_seconds`.

Passwords: `backup` passes connection settings to pg_dump through environment variables, never on the
command line, so they do not show up in `ps`. Prefer `~/.pgpass` or peer authentication over a password in the DSN.

## Limits

- Logical dumps only (`pg_dump`). For large databases, physical backups and point-in-time recovery
  (pgBackRest, WAL-G) restore faster. The same checks apply, and a physical backend is the next step.
- The throwaway server needs free disk space about the size of the restored database, in `/tmp`.
- The restore time measured here is on the drill host. A real recovery also needs a server provisioned,
  DNS changed and the application restarted. Treat it as a lower bound.
- Roles and grants are not restored (`--no-owner --no-acl`), so checks that depend on them do not apply.
  Back up roles separately with `pg_dumpall --roles-only`.

## Development

Tests start real Postgres servers. Point `RESTORE_DRILL_PG_BIN` at a directory with `initdb`, `pg_ctl`,
`pg_dump` and `pg_restore` (on Debian and Ubuntu: `/usr/lib/postgresql/16/bin` from `postgresql-16`).

```bash
uv venv && uv pip install -e ".[dev]"
RESTORE_DRILL_PG_BIN=/usr/lib/postgresql/16/bin pytest -v
ruff check . && ruff format --check . && mypy
```

CI runs the suite on Postgres 16 and 17.
