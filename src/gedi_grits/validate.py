from __future__ import annotations

import hashlib
from pathlib import Path

import pyarrow.parquet as pq

from .catalog import active_files, status_by_year
from .collection import read_collection
from .query import query
from .schema import collection_schema


def validate(
    *, store: Path, collection_id: str, deep: bool = False, duplicates: bool = False,
    years: list[int] | None = None,
) -> dict[str, object]:
    config, _ = read_collection(store, collection_id)
    expected_schema = collection_schema(list(config["product_fields"]), str(config["product_version"]), str(config["product"]))
    if years is not None and not years:
        raise ValueError("Select at least one observation year")
    files = active_files(store, collection_id, years)
    checked = []
    errors = []
    total_rows = 0
    total_bytes = 0
    for row in files:
        path = store / row["path"]
        if not path.is_file():
            errors.append({"path": row["path"], "error": "missing"})
            continue
        try:
            with pq.ParquetFile(path) as parquet:
                if not parquet.schema_arrow.equals(expected_schema, check_metadata=True):
                    raise ValueError("schema mismatch")
                rows = parquet.metadata.num_rows
            size = path.stat().st_size
            if rows != row["row_count"] or size != row["size_bytes"]:
                raise ValueError("row count or file size differs from catalog")
            digest = _sha256_file(path) if deep else None
            if deep and digest != row["sha256"]:
                raise ValueError("SHA-256 differs from catalog")
            checked.append(row["path"])
            total_rows += rows
            total_bytes += size
        except Exception as exc:
            errors.append({"path": row["path"], "error": f"{type(exc).__name__}: {exc}"})
    annual = status_by_year(store, collection_id, years)
    incomplete = [
        dict(row) for row in annual
        if row["coverage_status"] not in {
            "complete", "complete_with_historical_sources", "no_sources",
        }
        or row["failed_tasks"] or row["running_tasks"]
    ]
    status = (
        "not_scanned" if not annual or (not files and all(
            row["coverage_status"] == "not_scanned" and not row["failed_tasks"] and not row["running_tasks"]
            for row in annual
        ))
        else "incomplete" if errors or incomplete
        else "complete"
    )
    report: dict[str, object] = {
        "collection_id": collection_id,
        "product": config["product"],
        "product_version": config["product_version"],
        "coverage_by_year": annual,
        "deep_sha256": deep,
        "active_files": len(files),
        "checked_files": len(checked),
        "active_rows": total_rows,
        "active_bytes": total_bytes,
        "incomplete_years": incomplete,
        "errors": errors,
        "status": status,
    }
    if duplicates and files:
        file_years = sorted({int(row["observation_year"]) for row in files})
        windows = [(year, year) for year in file_years] if years else [(file_years[0], file_years[-1])]
        audits = [
            query(store=store, collection_id=collection_id, start=f"{first}-01-01", end=f"{last + 1}-01-01",
                  tile_ids=None, quality="all", columns=None, output=None, unique_shot=True)
            for first, last in windows
        ]
        if len(audits) == 1:
            report["duplicate_audit"] = audits[0]
        else:
            report["duplicate_audits_by_year"] = dict(zip(file_years, audits))
    return report


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

