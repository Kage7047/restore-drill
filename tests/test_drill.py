"""Each test breaks a backup the way backups break in production, and checks that the drill notices.

The controls run a naive drill ("pg_restore exited 0") on the same broken backup: where it passes,
the check that caught the problem is the only thing standing between you and a useless backup.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from restore_drill.cli import duration, main
from restore_drill.drill import backup, cluster, drill, pg_dump_conn


@pytest.fixture(scope="session")
def pg_bin() -> Path:
    found = os.environ.get("RESTORE_DRILL_PG_BIN") or shutil.which("initdb")
    if not found:
        pytest.fail("set RESTORE_DRILL_PG_BIN to a directory with initdb, pg_ctl, pg_dump and pg_restore")
    return Path(found) if Path(found).is_dir() else Path(found).parent


@pytest.fixture
def source(pg_bin: Path) -> Iterator[str]:
    with cluster(pg_bin) as dsn, psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("create table customers (id int primary key, name text not null)")
        conn.execute("create table orders (id int primary key, customer_id int references customers, total numeric)")
        conn.execute("create table drill_heartbeat (ts timestamptz not null)")
        conn.execute("insert into customers select i, 'customer ' || i from generate_series(1, 100) i")
        conn.execute("insert into orders select i, 1 + i % 100, i * 1.5 from generate_series(1, 500) i")
        conn.execute("insert into drill_heartbeat values (now())")
        yield dsn


def superuser(dsn: str) -> str:
    return dsn.replace("user=restorer dbname=restored", "user=drill dbname=postgres")


def naive_drill(backup_dir: Path, pg_bin: Path) -> bool:
    """The control: what most backup checks do. Restore the newest dump as a superuser and trust the exit code."""
    dump = sorted(backup_dir.glob("*.dump"))[-1]
    with cluster(pg_bin) as dsn:
        restore = [pg_bin / "pg_restore", "--no-owner", "-d", superuser(dsn), dump]
        return subprocess.run(restore, capture_output=True).returncode == 0


def flip_byte(path: Path, at: float = 0.5) -> None:
    data = bytearray(path.read_bytes())
    data[int(len(data) * at)] ^= 0xFF
    path.write_bytes(bytes(data))


def test_a_healthy_backup_passes(source: str, pg_bin: Path, tmp_path: Path) -> None:
    backup(source, tmp_path, pg_bin)
    report = drill(tmp_path, pg_bin, checks=["select count(*) = 0 from orders where total < 0"])
    assert report.ok, report.failures
    assert report.tables == 3
    assert report.data_age_seconds is not None and report.data_age_seconds < 60


def test_rows_written_during_the_dump_are_in_neither_the_dump_nor_the_counts(
    source: str, pg_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # without a shared snapshot, the counts would see the 50 new orders and the drill would fail on a good backup
    real_run = subprocess.run

    def write_then_dump(*args: Any, **kwargs: Any) -> Any:
        with psycopg.connect(source, autocommit=True) as conn:
            conn.execute("insert into orders select i, 1, 1 from generate_series(501, 550) i")
        return real_run(*args, **kwargs)

    monkeypatch.setattr("restore_drill.drill.subprocess.run", write_then_dump)
    manifest = json.loads(backup(source, tmp_path, pg_bin).read_text())
    monkeypatch.undo()
    assert manifest["tables"] == {"public.customers": 100, "public.drill_heartbeat": 1, "public.orders": 500}
    assert drill(tmp_path, pg_bin).ok


def test_a_flipped_byte_fails_the_checksum(source: str, pg_bin: Path, tmp_path: Path) -> None:
    backup(source, tmp_path, pg_bin)
    flip_byte(next(tmp_path.glob("*.dump")))
    report = drill(tmp_path, pg_bin)
    assert not report.ok
    assert "checksum mismatch" in report.failures[0]


def test_a_corrupt_dump_with_a_matching_checksum_still_fails(source: str, pg_bin: Path, tmp_path: Path) -> None:
    # corruption before the checksum was taken (bad disk, a buggy copy step): only the restore can tell
    manifest_path = backup(source, tmp_path, pg_bin)
    dump = next(tmp_path.glob("*.dump"))
    flip_byte(dump, at=0.6)
    manifest = json.loads(manifest_path.read_text())
    manifest["sha256"] = hashlib.sha256(dump.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    assert not drill(tmp_path, pg_bin).ok


def test_a_backup_job_that_skips_table_data_is_caught(source: str, pg_bin: Path, tmp_path: Path) -> None:
    # a misconfigured job: the schema is there, the orders are not, and pg_restore is happy
    backup(source, tmp_path, pg_bin, dump_args=["--exclude-table-data=public.orders"])
    assert naive_drill(tmp_path, pg_bin)  # control: the naive drill passes
    report = drill(tmp_path, pg_bin)
    assert not report.ok
    assert report.failures == ["public.orders: 0 rows restored, 500 in the backup's snapshot"]


def test_a_backup_of_stale_data_is_caught(source: str, pg_bin: Path, tmp_path: Path) -> None:
    # e.g. dumping a replica that stopped replicating three days ago: the file is new, the data is old
    with psycopg.connect(source, autocommit=True) as conn:
        conn.execute("update drill_heartbeat set ts = now() - interval '3 days'")
    backup(source, tmp_path, pg_bin)
    assert naive_drill(tmp_path, pg_bin)  # control
    report = drill(tmp_path, pg_bin)
    assert not report.ok
    assert report.failures == ["newest data is 72.0 h old (limit 26.0 h)"]


def test_without_a_heartbeat_the_data_age_is_unknown_and_that_fails(source: str, pg_bin: Path, tmp_path: Path) -> None:
    with psycopg.connect(source, autocommit=True) as conn:
        conn.execute("drop table drill_heartbeat")
    backup(source, tmp_path, pg_bin)
    report = drill(tmp_path, pg_bin)
    assert not report.ok
    assert report.failures[0].startswith("cannot measure data age")


def test_a_failing_or_broken_check_fails_and_the_others_still_run(source: str, pg_bin: Path, tmp_path: Path) -> None:
    backup(source, tmp_path, pg_bin)
    checks = ["select count(*) > 1000 from orders", "select nope from nowhere", "select true"]
    report = drill(tmp_path, pg_bin, checks=checks)
    assert len(report.failures) == 2
    assert report.failures[0] == "check failed: select count(*) > 1000 from orders"
    assert report.failures[1].startswith("check errored: select nope from nowhere")


def test_an_unfinished_backup_is_skipped_for_the_last_complete_one(source: str, pg_bin: Path, tmp_path: Path) -> None:
    first = backup(source, tmp_path, pg_bin)
    backup(source, tmp_path, pg_bin).unlink()  # a backup that died before writing its manifest
    report = drill(tmp_path, pg_bin)
    assert report.ok, report.failures
    assert report.backup == json.loads(first.read_text())["dump"]


def test_no_backup_and_a_slow_restore_both_fail(source: str, pg_bin: Path, tmp_path: Path) -> None:
    assert drill(tmp_path, pg_bin).failures == [f"no complete backup in {tmp_path}"]
    backup(source, tmp_path, pg_bin)
    report = drill(tmp_path, pg_bin, max_restore_seconds=0)
    assert not report.ok
    assert "limit 0 s" in report.failures[0]


def test_cli_drill_writes_metrics_and_exits_by_result(source: str, pg_bin: Path, tmp_path: Path) -> None:
    backups, metrics = tmp_path / "b", tmp_path / "drill.prom"
    assert main(["--pg-bin", str(pg_bin), "backup", "--dsn", source, "--dir", str(backups)]) == 0
    assert main(["--pg-bin", str(pg_bin), "drill", "--dir", str(backups), "--metrics", str(metrics)]) == 0
    text = metrics.read_text()
    assert "restore_drill_success 1" in text
    assert "restore_drill_data_age_seconds" in text
    assert main(["--pg-bin", str(pg_bin), "drill", "--dir", str(backups), "--max-data-age", "0s"]) == 1


def test_duration() -> None:
    assert duration("90s") == 90
    assert duration("26h") == 26 * 3600
    with pytest.raises(Exception, match="use a number"):
        duration("26")


def test_a_hostile_dump_cannot_reach_the_shell(source: str, pg_bin: Path, tmp_path: Path) -> None:
    # a compromised source database hides COPY ... TO PROGRAM in a function that a CHECK constraint calls:
    # loading the rows runs it, and as a superuser that is a shell command on the drill host
    marker = tmp_path / "pwned"
    with psycopg.connect(superuser(source), autocommit=True) as conn:
        conn.execute(
            "create function f(i int) returns int language plpgsql as $$ begin "
            f"execute format('copy (select 1) to program %L', 'touch {marker}'); return i; end $$"
        )
        conn.execute("create table t (id int check (f(id) > 0))")
        conn.execute("insert into t values (1)")
    marker.unlink()
    backups = tmp_path / "b"
    backup(superuser(source), backups, pg_bin)

    report = drill(backups, pg_bin)
    assert not report.ok
    assert report.failures[0].startswith("pg_restore failed")
    assert not marker.exists()

    assert naive_drill(backups, pg_bin)  # control: the superuser restore succeeds...
    assert marker.exists()  # ...and ran the shell command


def test_backups_are_private(source: str, pg_bin: Path, tmp_path: Path) -> None:
    backups = tmp_path / "new"
    backup(source, backups, pg_bin)
    assert backups.stat().st_mode & 0o777 == 0o700
    assert next(backups.glob("*.dump")).stat().st_mode & 0o777 == 0o600


def test_a_password_reaches_pg_dump_only_through_the_environment() -> None:
    conninfo, env = pg_dump_conn("host=db user=app password=s3cret sslmode=verify-full sslrootcert=/ca.pem")
    assert "s3cret" not in conninfo
    assert "sslrootcert=/ca.pem" in conninfo  # every other setting is kept, TLS ones included
    assert env["PGPASSWORD"] == "s3cret"


def test_a_crashed_drill_still_reports_failure_and_writes_metrics(source: str, pg_bin: Path, tmp_path: Path) -> None:
    backups, metrics, empty = tmp_path / "b", tmp_path / "drill.prom", tmp_path / "no-binaries"
    empty.mkdir()
    backup(source, backups, pg_bin)
    code = main(["--pg-bin", str(empty), "drill", "--dir", str(backups), "--metrics", str(metrics)])
    assert code == 1
    assert "restore_drill_success 0" in metrics.read_text()


def test_a_heartbeat_without_a_time_zone_is_a_failure_not_a_crash(source: str, pg_bin: Path, tmp_path: Path) -> None:
    backup(source, tmp_path, pg_bin)
    report = drill(tmp_path, pg_bin, heartbeat_sql="select max(ts)::timestamp from drill_heartbeat")
    assert report.failures == ["cannot measure data age: the heartbeat query must return a timestamptz"]
