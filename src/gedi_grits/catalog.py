from __future__ import annotations

from datetime import datetime, timezone
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from typing import Iterator
import uuid

import pyarrow.parquet as pq


@contextmanager
def database(store: Path, *, initialize: bool = False) -> Iterator[sqlite3.Connection]:
    path = store / "catalog.sqlite"
    if initialize:
        store.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, timeout=30)
    else:
        if not path.is_file():
            raise FileNotFoundError(f"GEDI catalog does not exist: {path}")
        connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        if initialize:
            connection.executescript(
                """
        CREATE TABLE IF NOT EXISTS collections (
            collection_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            identity_sha256 TEXT NOT NULL,
            config_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY,
            collection_id TEXT NOT NULL,
            status TEXT NOT NULL,
            requested_years_json TEXT NOT NULL,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            report_json TEXT
        );
        CREATE TABLE IF NOT EXISTS year_scans (
            collection_id TEXT NOT NULL,
            observation_year INTEGER NOT NULL,
            source_tables INTEGER NOT NULL,
            cache_as_of TEXT NOT NULL,
            run_id TEXT,
            source_table_ids_json TEXT NOT NULL DEFAULT '[]',
            plan_id TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (collection_id, observation_year)
        );
        CREATE TABLE IF NOT EXISTS tasks (
            collection_id TEXT NOT NULL,
            source_table_id TEXT NOT NULL,
            observation_year INTEGER NOT NULL,
            status TEXT NOT NULL,
            generation INTEGER NOT NULL,
            row_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            run_id TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (collection_id, source_table_id, observation_year)
        );
        CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY,
            collection_id TEXT NOT NULL,
            source_table_id TEXT NOT NULL,
            observation_year INTEGER NOT NULL,
            generation INTEGER NOT NULL,
            row_count INTEGER NOT NULL,
            size_bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            active INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            min_time TEXT,
            max_time TEXT,
            min_lon REAL,
            min_lat REAL,
            max_lon REAL,
            max_lat REAL
        );
        CREATE INDEX IF NOT EXISTS files_collection_year_active
            ON files(collection_id, observation_year, active);
        CREATE INDEX IF NOT EXISTS tasks_collection_year_status
            ON tasks(collection_id, observation_year, status);
        CREATE TABLE IF NOT EXISTS earthdata_revisions (
            path TEXT PRIMARY KEY, revision_id INTEGER NOT NULL
        );
                """
            )
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(year_scans)")}
            if "source_table_ids_json" not in columns:
                connection.execute(
                    "ALTER TABLE year_scans ADD COLUMN source_table_ids_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "plan_id" not in columns:
                connection.execute("ALTER TABLE year_scans ADD COLUMN plan_id TEXT NOT NULL DEFAULT ''")
            if "revisions_json" not in columns:
                connection.execute("ALTER TABLE year_scans ADD COLUMN revisions_json TEXT NOT NULL DEFAULT '{}'")
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def register_collection(store: Path, config: dict[str, object]) -> None:
    with database(store, initialize=True) as db:
        db.execute(
            "INSERT INTO collections VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(collection_id) DO UPDATE SET name=excluded.name, "
            "identity_sha256=excluded.identity_sha256, config_json=excluded.config_json",
            (config["collection_id"], config["name"], config["identity_sha256"],
             json.dumps(config, ensure_ascii=False, sort_keys=True), utc_now()),
        )


def list_collections(store: Path, tile_ids: list[str] | None = None) -> list[dict[str, object]]:
    wanted = set(tile_ids or [])
    with database(store) as db:
        configs = [json.loads(row[0]) for row in db.execute(
            "SELECT config_json FROM collections ORDER BY name, collection_id"
        )]
    keys = ("collection_id", "name", "backend", "product", "product_version", "mgrs_tiles",
            "management_aoi_sha256")
    return [{key: config[key] for key in keys} for config in configs
            if wanted.issubset(config["mgrs_tiles"])]


def start_run(store: Path, collection_id: str, years: list[int]) -> str:
    run_id = uuid.uuid4().hex[:16]
    with database(store, initialize=True) as db:
        db.execute(
            "INSERT INTO runs(run_id, collection_id, status, requested_years_json, started_at) "
            "VALUES (?, ?, 'running', ?, ?)",
            (run_id, collection_id, json.dumps(years), utc_now()),
        )
    return run_id


def finish_run(store: Path, run_id: str, status: str, report: dict[str, object]) -> None:
    with database(store, initialize=True) as db:
        db.execute(
            "UPDATE runs SET status=?, finished_at=?, report_json=? WHERE run_id=?",
            (status, utc_now(), json.dumps(report, ensure_ascii=False), run_id),
        )


def record_year_scans(
    store: Path, collection_id: str, sources_by_year: dict[int, list[str]],
    discovered_at_by_year: dict[int, str], plan_id: str,
    revisions_by_year: dict[int, dict[str, int]] | None = None,
) -> None:
    with database(store, initialize=True) as db:
        for year, source_table_ids in sources_by_year.items():
            source_table_ids = sorted(set(source_table_ids))
            db.execute(
                "INSERT INTO year_scans(collection_id,observation_year,source_tables,cache_as_of,run_id,source_table_ids_json,plan_id,revisions_json) "
                "VALUES (?, ?, ?, ?, '', ?, ?, ?) ON CONFLICT(collection_id, observation_year) "
                "DO UPDATE SET source_tables=excluded.source_tables, cache_as_of=excluded.cache_as_of, "
                "source_table_ids_json=excluded.source_table_ids_json, plan_id=excluded.plan_id, revisions_json=excluded.revisions_json "
                "WHERE excluded.cache_as_of > year_scans.cache_as_of",
                (collection_id, year, len(source_table_ids), discovered_at_by_year[year],
                 json.dumps(source_table_ids, separators=(",", ":")), plan_id,
                 json.dumps((revisions_by_year or {}).get(year, {}), separators=(",", ":"))),
            )


def completed_task(
    store: Path, collection_id: str, table_id: str, year: int, expected_schema,
) -> sqlite3.Row | None:
    with database(store) as db:
        row = db.execute(
            "SELECT t.*, f.path, f.size_bytes, f.sha256, r.revision_id FROM tasks t "
            "JOIN files f ON f.collection_id=t.collection_id AND f.source_table_id=t.source_table_id "
            "AND f.observation_year=t.observation_year AND f.generation=t.generation AND f.active=1 "
            "LEFT JOIN earthdata_revisions r ON r.path=f.path "
            "WHERE t.collection_id=? AND t.source_table_id=? AND t.observation_year=? AND t.status='complete'",
            (collection_id, table_id, year),
        ).fetchone()
    if row is None:
        return None
    path = store / row["path"]
    if not path.is_file() or path.stat().st_size != row["size_bytes"]:
        return None
    try:
        parquet = pq.ParquetFile(path)
        if parquet.metadata.num_rows != row["row_count"]:
            return None
        if not parquet.schema_arrow.equals(expected_schema, check_metadata=True):
            return None
    except Exception:
        return None
    return row


def begin_task(store: Path, collection_id: str, table_id: str, year: int, run_id: str) -> int:
    with database(store, initialize=True) as db:
        row = db.execute(
            "SELECT COALESCE(MAX(generation), 0) AS generation FROM files "
            "WHERE collection_id=? AND source_table_id=? AND observation_year=?",
            (collection_id, table_id, year),
        ).fetchone()
        generation = int(row["generation"]) + 1
        db.execute(
            "INSERT INTO tasks(collection_id,source_table_id,observation_year,status,generation,run_id,updated_at) "
            "VALUES (?, ?, ?, 'running', ?, ?, ?) "
            "ON CONFLICT(collection_id,source_table_id,observation_year) DO UPDATE SET "
            "status='running', generation=excluded.generation, last_error=NULL, run_id=excluded.run_id, "
            "updated_at=excluded.updated_at",
            (collection_id, table_id, year, generation, run_id, utc_now()),
        )
    return generation


def commit_task(
    store: Path, *, collection_id: str, table_id: str, year: int, generation: int,
    relative_path: str, row_count: int, size_bytes: int, sha256: str,
    extent: dict[str, object] | None, revision_id: int | None = None,
) -> None:
    extent = extent or {}
    with database(store, initialize=True) as db:
        db.execute("BEGIN IMMEDIATE")
        if revision_id is not None:
            db.execute("INSERT INTO earthdata_revisions VALUES (?, ?)", (relative_path, revision_id))
        db.execute(
            "UPDATE files SET active=0 WHERE collection_id=? AND source_table_id=? AND observation_year=?",
            (collection_id, table_id, year),
        )
        db.execute(
            "INSERT INTO files VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
            (relative_path, collection_id, table_id, year, generation, row_count, size_bytes, sha256, utc_now(),
             extent.get("min_time"), extent.get("max_time"), extent.get("min_lon"),
             extent.get("min_lat"), extent.get("max_lon"), extent.get("max_lat")),
        )
        db.execute(
            "UPDATE tasks SET status='complete', row_count=?, last_error=NULL, updated_at=? "
            "WHERE collection_id=? AND source_table_id=? AND observation_year=?",
            (row_count, utc_now(), collection_id, table_id, year),
        )


def fail_task(
    store: Path, collection_id: str, table_id: str, year: int, error: str, *, status: str = "failed",
) -> None:
    with database(store, initialize=True) as db:
        db.execute(
            "UPDATE tasks SET status=?, last_error=?, updated_at=? "
            "WHERE collection_id=? AND source_table_id=? AND observation_year=?",
            (status, error[:2000], utc_now(), collection_id, table_id, year),
        )


def active_files(
    store: Path, collection_id: str, years: list[int] | None = None,
    *, start: str | None = None, end: str | None = None,
    bbox: tuple[float, float, float, float] | None = None,
) -> list[sqlite3.Row]:
    conditions = ["collection_id=?", "active=1"]
    values: list[object] = [collection_id]
    if years:
        conditions.append(f"observation_year IN ({','.join('?' for _ in years)})")
        values.extend(years)
    if start:
        conditions.append("(max_time IS NULL OR max_time>=?)")
        values.append(start)
    if end:
        conditions.append("(min_time IS NULL OR min_time<?)")
        values.append(end)
    if bbox:
        minx, miny, maxx, maxy = bbox
        conditions.extend(("(max_lon IS NULL OR max_lon>=?)", "(min_lon IS NULL OR min_lon<=?)",
                           "(max_lat IS NULL OR max_lat>=?)", "(min_lat IS NULL OR min_lat<=?)"))
        values.extend((minx, maxx, miny, maxy))
    with database(store) as db:
        revision_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='earthdata_revisions'"
        ).fetchone()
        source_sql = ("SELECT f.*, r.revision_id FROM files f LEFT JOIN earthdata_revisions r ON r.path=f.path"
                      if revision_table else "SELECT *, NULL AS revision_id FROM files")
        return db.execute(
            f"{source_sql} WHERE {' AND '.join(conditions)} ORDER BY observation_year, source_table_id",
            values,
        ).fetchall()


def coverage_by_year(store: Path, collection_id: str, years: list[int]) -> list[dict[str, object]]:
    with database(store) as db:
        scan_columns = {row["name"] for row in db.execute("PRAGMA table_info(year_scans)")}
        scans = {
            row["observation_year"]: row
            for row in db.execute(
                "SELECT * FROM year_scans WHERE collection_id=?", (collection_id,)
            ).fetchall()
        }
        if years:
            placeholders = ",".join("?" for _ in years)
            revision_sql = ("SELECT f.*, r.revision_id FROM files f LEFT JOIN earthdata_revisions r ON r.path=f.path"
                            if "revisions_json" in scan_columns else "SELECT *, NULL AS revision_id FROM files")
            files = db.execute(
                f"{revision_sql} WHERE collection_id=? AND active=1 AND observation_year IN ({placeholders})",
                (collection_id, *years),
            ).fetchall()
            tasks = db.execute(
                "SELECT source_table_id, observation_year, status FROM tasks "
                f"WHERE collection_id=? AND observation_year IN ({placeholders})",
                (collection_id, *years),
            ).fetchall()
        else:
            files = []
            tasks = []

    active_by_year: dict[int, dict[str, sqlite3.Row]] = {}
    unavailable_by_year: dict[int, set[str]] = {}
    rows_by_year: dict[int, int] = {}
    for row in files:
        year = int(row["observation_year"])
        path = store / row["path"]
        usable = False
        if path.is_file() and path.stat().st_size == row["size_bytes"]:
            try:
                parquet = pq.ParquetFile(path)
                usable = parquet.metadata.num_rows == row["row_count"]
                parquet.close()
            except Exception:
                usable = False
        if usable:
            active_by_year.setdefault(year, {})[row["source_table_id"]] = row
            rows_by_year[year] = rows_by_year.get(year, 0) + int(row["row_count"])
        else:
            unavailable_by_year.setdefault(year, set()).add(row["source_table_id"])
    task_status = {
        (int(row["observation_year"]), row["source_table_id"]): row["status"] for row in tasks
    }

    report = []
    for year in years:
        scan = scans.get(year)
        active = active_by_year.get(year, {})
        unavailable = sorted(unavailable_by_year.get(year, set()))
        stale = []
        if scan is None:
            status, expected, missing, refresh_failed = "not_scanned", [], [], []
            historical = sorted(set(active) | set(unavailable))
        else:
            has_source_ids = "source_table_ids_json" in scan_columns
            expected = json.loads(scan["source_table_ids_json"]) if has_source_ids else []
            historical = sorted((set(active) | set(unavailable)) - set(expected)) if has_source_ids else []
            missing = sorted(set(expected) - set(active))
            revisions = json.loads(scan["revisions_json"]) if "revisions_json" in scan_columns else {}
            stale = sorted(key for key, revision in revisions.items()
                           if key in active and active[key]["revision_id"] != revision)
            refresh_failed = sorted(
                source_id for source_id in expected
                if source_id in active and task_status.get((year, source_id)) in {"failed", "interrupted"}
            )
            if not has_source_ids or len(expected) != int(scan["source_tables"]):
                status = "legacy_unverified"
            elif not expected:
                status = "no_sources_with_historical_data" if historical else "no_sources"
            elif missing or stale:
                status = "incomplete"
            elif unavailable:
                status = "incomplete"
            elif refresh_failed:
                status = "complete_with_refresh_failure"
            elif historical:
                status = "complete_with_historical_sources"
            else:
                status = "complete"
        report.append({
            "observation_year": year,
            "coverage_status": status,
            "source_tables": int(scan["source_tables"]) if scan is not None else None,
            "available_source_tables": len(active),
            "missing_source_tables": len(missing),
            "missing_source_table_ids": missing,
            "stale_revision_source_ids": stale,
            "historical_source_tables": len(historical),
            "historical_source_table_ids": historical,
            "unavailable_source_table_ids": unavailable,
            "refresh_failed_source_tables": len(refresh_failed),
            "refresh_failed_source_table_ids": refresh_failed,
            "active_rows": rows_by_year.get(year, 0),
            "cache_as_of": scan["cache_as_of"] if scan is not None else None,
            "plan_id": scan["plan_id"] if scan is not None and "plan_id" in scan_columns else None,
            "file_check": "footer_row_count_size",
        })
    return report


def status_by_year(store: Path, collection_id: str, years: list[int] | None = None) -> list[dict[str, object]]:
    with database(store) as db:
        if db.execute(
            "SELECT 1 FROM collections WHERE collection_id=?", (collection_id,)
        ).fetchone() is None:
            raise KeyError(f"Unknown GEDI collection: {collection_id}")
        rows = db.execute(
            "WITH task_summary AS (SELECT observation_year, "
            "SUM(CASE WHEN status='complete' THEN 1 ELSE 0 END) AS complete_tasks, "
            "SUM(CASE WHEN status IN ('failed','interrupted') THEN 1 ELSE 0 END) AS failed_tasks, "
            "SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) AS running_tasks, "
            "SUM(row_count) AS rows FROM tasks WHERE collection_id=? GROUP BY observation_year), "
            "all_years AS (SELECT observation_year FROM year_scans WHERE collection_id=? UNION "
            "SELECT observation_year FROM tasks WHERE collection_id=?) "
            "SELECT y.observation_year, s.source_tables, s.cache_as_of, "
            "COALESCE(t.complete_tasks, 0) AS complete_tasks, COALESCE(t.failed_tasks, 0) AS failed_tasks, "
            "COALESCE(t.running_tasks, 0) AS running_tasks, COALESCE(t.rows, 0) AS rows "
            "FROM all_years y LEFT JOIN year_scans s ON s.observation_year=y.observation_year AND s.collection_id=? "
            "LEFT JOIN task_summary t ON t.observation_year=y.observation_year ORDER BY y.observation_year",
            (collection_id, collection_id, collection_id, collection_id),
        ).fetchall()
    tasks_by_year = {int(row["observation_year"]): dict(row) for row in rows}
    wanted = sorted(set(years)) if years is not None else list(tasks_by_year)
    empty_tasks = {"complete_tasks": 0, "failed_tasks": 0, "running_tasks": 0, "rows": 0}
    return [
        {**tasks_by_year.get(row["observation_year"], empty_tasks), **row}
        for row in coverage_by_year(store, collection_id, wanted)
    ]

