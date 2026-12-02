"""Back up a Postgres database with a manifest, and prove that the newest backup restores."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

TABLES = """
select format('%I.%I', n.nspname, c.relname)
from pg_class c join pg_namespace n on n.oid = c.relnamespace
where c.relkind = 'r' and n.nspname not in ('pg_catalog', 'information_schema') and n.nspname not like 'pg_toast%'
order by 1
"""


def pg_dump_conn(dsn: str) -> tuple[str, dict[str, str]]:
    """The DSN without its password, plus an environment holding it, so a password never shows up in `ps`."""
    params = conninfo_to_dict(dsn)
    password = params.pop("password", None)
    env = {**os.environ, "PGPASSWORD": str(password)} if password is not None else dict(os.environ)
    return make_conninfo("", **params), env


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def count(conn: psycopg.Connection, table: str) -> int:
    # `table` comes from format('%I.%I'), so it is already a quoted identifier
    return int(conn.execute(sql.SQL("select count(*) from {}").format(sql.SQL(table))).fetchall()[0][0])


def backup(dsn: str, out_dir: Path, pg_bin: Path, dump_args: Sequence[str] = ()) -> Path:
    """pg_dump the database plus a manifest of exact row counts taken from the same snapshot."""
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    dump, manifest = out_dir / f"{stamp}.dump", out_dir / f"{stamp}.manifest.json"
    with psycopg.connect(dsn) as conn:
        conn.execute("set transaction isolation level repeatable read, read only")
        snapshot = conn.execute("select pg_export_snapshot()").fetchall()[0][0]
        # pg_dump reads the same snapshot, so the counts below describe exactly what it dumps
        conninfo, env = pg_dump_conn(dsn)
        # the dump holds all the data: create it 0600 first, pg_dump keeps the mode when it opens the file
        os.close(os.open(f"{dump}.tmp", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        subprocess.run(  # noqa: S603
            [
                pg_bin / "pg_dump",
                "--format=custom",
                f"--snapshot={snapshot}",
                f"--file={dump}.tmp",
                *dump_args,
                conninfo,
            ],
            env=env,
            check=True,
        )
        tables = {t: count(conn, t) for (t,) in conn.execute(TABLES).fetchall()}
    os.replace(f"{dump}.tmp", dump)
    body = {"created_at": datetime.now(UTC).isoformat(), "dump": dump.name, "sha256": sha256(dump), "tables": tables}
    Path(f"{manifest}.tmp").write_text(json.dumps(body, indent=2) + "\n")
    os.replace(f"{manifest}.tmp", manifest)  # the manifest is written last: it marks a complete backup
    return manifest


@contextlib.contextmanager
def cluster(pg_bin: Path) -> Iterator[str]:
    """A throwaway Postgres on a Unix socket only (no TCP), deleted afterwards. Yields an unprivileged DSN."""
    # under /tmp: a Unix socket path must fit in 107 bytes, and $TMPDIR can be longer
    with tempfile.TemporaryDirectory(prefix="rd-", dir="/tmp") as tmp:
        data = Path(tmp) / "data"
        run = {"check": True, "capture_output": True}
        subprocess.run([pg_bin / "initdb", "-D", data, "-U", "drill", "--auth=trust", "-E", "UTF8", "--no-sync"], **run)  # type: ignore[call-overload]  # noqa: S603
        opts = f"-c listen_addresses='' -c unix_socket_directories={tmp} -c fsync=off"
        subprocess.run([pg_bin / "pg_ctl", "-D", data, "-w", "-o", opts, "-l", Path(tmp) / "log", "start"], **run)  # type: ignore[call-overload]  # noqa: S603
        admin = f"host={tmp} user=drill dbname=postgres"
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute("create role restorer login nosuperuser nocreaterole nocreatedb")
            conn.execute("create database restored owner restorer")
        try:
            # a dump runs code while it restores (index expressions, defaults, triggers); as a superuser that
            # code could reach the shell with COPY ... TO PROGRAM, so everything after this runs as `restorer`
            yield f"host={tmp} user=restorer dbname=restored"
        finally:
            subprocess.run([pg_bin / "pg_ctl", "-D", data, "-m", "immediate", "stop"], capture_output=True)  # noqa: S603


@dataclass
class Report:
    backup: str = ""
    ok: bool = False
    failures: list[str] = field(default_factory=list)
    restore_seconds: float = 0.0
    data_age_seconds: float | None = None
    tables: int = 0


def drill(
    backup_dir: Path,
    pg_bin: Path,
    checks: Sequence[str] = (),
    heartbeat_sql: str = "select max(ts) from drill_heartbeat",
    max_data_age: float = 26 * 3600,
    max_restore_seconds: float = 15 * 60,
) -> Report:
    """Restore the newest complete backup into a throwaway server and check it. Never touches the source."""
    started = time.monotonic()
    report = Report()
    try:
        _drill(report, backup_dir, pg_bin, checks, heartbeat_sql, max_data_age)
    finally:
        report.restore_seconds = round(time.monotonic() - started, 3)
    if report.restore_seconds > max_restore_seconds:
        report.failures.append(
            f"restore and checks took {report.restore_seconds:.0f} s (limit {max_restore_seconds:.0f} s)"
        )
    report.ok = not report.failures
    return report


def _drill(
    report: Report, backup_dir: Path, pg_bin: Path, checks: Sequence[str], heartbeat_sql: str, max_age: float
) -> None:
    manifests = sorted(backup_dir.glob("*.manifest.json"))
    if not manifests:
        report.failures.append(f"no complete backup in {backup_dir}")
        return
    m = json.loads(manifests[-1].read_text())
    dump = backup_dir / m["dump"]
    report.backup = m["dump"]
    if not dump.exists() or sha256(dump) != m["sha256"]:
        report.failures.append(f"{dump.name}: missing or checksum mismatch")
        return
    with cluster(pg_bin) as dsn:
        restore = subprocess.run(  # noqa: S603
            [pg_bin / "pg_restore", "--exit-on-error", "--no-owner", "--no-acl", "-d", dsn, dump],
            capture_output=True,
            text=True,
        )
        if restore.returncode:
            report.failures.append(f"pg_restore failed: {restore.stderr.strip().splitlines()[-1:]}")
            return
        with psycopg.connect(dsn, autocommit=True) as conn:  # autocommit: one failing check must not abort the rest
            restored = {t for (t,) in conn.execute(TABLES).fetchall()}
            report.tables = len(restored)
            for table, expected in m["tables"].items():
                got = count(conn, table) if table in restored else None
                if got != expected:
                    report.failures.append(f"{table}: {got} rows restored, {expected} in the backup's snapshot")
            try:
                newest = conn.execute(heartbeat_sql).fetchone()
            except psycopg.Error as e:
                newest = None
                report.failures.append(f"cannot measure data age: {e}".strip())
            if newest and not (isinstance(newest[0], datetime) and newest[0].tzinfo):
                report.failures.append("cannot measure data age: the heartbeat query must return a timestamptz")
            elif newest and newest[0]:
                report.data_age_seconds = round((datetime.now(UTC) - newest[0]).total_seconds())
                if report.data_age_seconds > max_age:
                    report.failures.append(
                        f"newest data is {report.data_age_seconds / 3600:.1f} h old (limit {max_age / 3600:.1f} h)"
                    )
            elif newest is not None:
                report.failures.append("cannot measure data age: the heartbeat query returned nothing")
            for check in checks:
                try:
                    row = conn.execute(check).fetchone()
                except psycopg.Error as e:
                    row = None
                    report.failures.append(f"check errored: {check}: {e}".strip())
                    continue
                if not row or row[0] is not True:
                    report.failures.append(f"check failed: {check}")


def write_metrics(report: Report, path: Path) -> None:
    """Prometheus textfile-collector format, written atomically."""
    lines = [
        f"restore_drill_success {int(report.ok)}",
        f"restore_drill_last_run_timestamp_seconds {time.time():.0f}",
        f"restore_drill_restore_seconds {report.restore_seconds}",
    ]
    if report.data_age_seconds is not None:
        lines.append(f"restore_drill_data_age_seconds {report.data_age_seconds:.0f}")
    Path(f"{path}.tmp").write_text("\n".join(lines) + "\n")
    os.replace(f"{path}.tmp", path)
