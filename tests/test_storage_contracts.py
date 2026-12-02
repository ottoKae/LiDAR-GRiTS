from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3
import sys

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from pyproj import CRS
from shapely import to_wkb
from shapely.geometry import box

from gedi_grits.catalog import (
    begin_task,
    commit_task,
    coverage_by_year,
    database,
    record_year_scans,
    status_by_year,
)
from gedi_grits.collection import _grid_geometry_column, create_collection
from gedi_grits.cli import _parser, main
from gedi_grits.query import query
from gedi_grits.schema import collection_schema
from gedi_grits.store import _record, _value, write_task
from gedi_grits.sync import _validate_plan
from gedi_grits.validate import validate


def _write_grid(path: Path, crs: object = "OGC:CRS84", *, tiles=None) -> None:
    geometry_metadata = {"encoding": "WKB", "geometry_types": ["Polygon"]}
    if crs != "missing":
        geometry_metadata["crs"] = crs
    metadata = {
        b"geo": json.dumps({
            "version": "1.1.0",
            "primary_column": "geometry",
            "columns": {"geometry": geometry_metadata},
        }).encode()
    }
    schema = pa.schema([
        pa.field("mgrs_tile_id", pa.string()),
        pa.field("geometry", pa.binary()),
    ], metadata=metadata)
    if tiles is None:
        tiles = {"T1": box(-1, -1, 1, 1)}
    table = pa.Table.from_pylist([
        {"mgrs_tile_id": tile, "geometry": to_wkb(polygon)} for tile, polygon in tiles.items()
    ], schema=schema)
    pq.write_table(table, path)


def _collection(tmp_path: Path, fields: list[str] | None = None):
    grid = tmp_path / "mgrs.parquet"
    store = tmp_path / "store"
    _write_grid(grid)
    config = create_collection(
        name="test area", mgrs_grid=grid, tile_ids=["T1"], store=store, backend="earth-engine",
        product_fields=fields or ["shot_number", "delta_time", "quality_flag", "degrade_flag", "rh95"],
    )
    return store, config


def test_geoparquet_schema_declares_crs84_and_grid_null_crs_fails(tmp_path: Path):
    schema = collection_schema(["shot_number", "delta_time"])
    geo = json.loads(schema.metadata[b"geo"])
    assert CRS.from_json_dict(geo["columns"]["geometry"]["crs"]).equals(
        CRS.from_user_input("OGC:CRS84")
    )

    missing_crs = tmp_path / "missing-crs.parquet"
    _write_grid(missing_crs, "missing")
    assert _grid_geometry_column(pq.ParquetFile(missing_crs))[1].equals(
        CRS.from_user_input("OGC:CRS84")
    )

    unknown_crs = tmp_path / "unknown-crs.parquet"
    _write_grid(unknown_crs, None)
    with pytest.raises(ValueError, match="unknown CRS"):
        _grid_geometry_column(pq.ParquetFile(unknown_crs))


def test_collection_identity_uses_canonical_fields_and_tile_geometry(tmp_path: Path):
    grid = tmp_path / "mgrs.parquet"
    _write_grid(grid)
    store = tmp_path / "store"
    first = create_collection(
        name="first label", mgrs_grid=grid, tile_ids=["T1"], store=store,
        product_fields=["rh95", "delta_time", "shot_number"],
    )
    second = create_collection(
        name="updated label", mgrs_grid=grid, tile_ids=["T1"], store=store,
        product_fields=["shot_number", "rh95", "delta_time"],
    )
    assert first["collection_id"] == second["collection_id"]
    assert first["identity_sha256"] == second["identity_sha256"]
    assert second["name"] == "updated label"
    assert second["product_fields"] == ["shot_number", "delta_time", "rh95"]


def test_plan_requires_an_explicit_source_list_for_each_year():
    plan = {
        "protocol": "gedi-grits-plan-v1",
        "plan_id": "plan-1",
        "collection_id": "collection-1",
        "collection_identity_sha256": "identity-1",
        "years": [2023, 2024],
        "source_discovered_at_utc": {
            "2023": "2026-12-01T00:00:00.000000+00:00",
            "2024": "2026-12-01T00:00:00.000000+00:00",
        },
        "source_tasks": {"2023": [], "2024": [{"source_table_id": "table-1"}]},
    }
    _validate_plan(plan)
    plan["source_tasks"].pop("2024")
    with pytest.raises(ValueError, match="complete source table set"):
        _validate_plan(plan)
    plan["years"] = [True]
    with pytest.raises(ValueError, match="complete source table set"):
        _validate_plan(plan)


def test_discovery_coverage_is_monotonic_and_distinguishes_unscanned(tmp_path: Path):
    store, config = _collection(tmp_path)
    collection_id = str(config["collection_id"])
    assert coverage_by_year(store, collection_id, [2024])[0]["coverage_status"] == "not_scanned"

    record_year_scans(
        store, collection_id, {2024: ["new-table"]}, {2024: "2026-12-01T01:00:00+00:00"}, "new-plan"
    )
    record_year_scans(
        store, collection_id, {2024: ["old-table"]}, {2024: "2026-11-30T01:00:00+00:00"}, "old-plan"
    )
    coverage = coverage_by_year(store, collection_id, [2024])[0]
    assert coverage["coverage_status"] == "incomplete"
    assert coverage["missing_source_tables"] == 1
    assert coverage["plan_id"] == "new-plan"
    with database(store) as db:
        row = db.execute(
            "SELECT source_table_ids_json FROM year_scans WHERE collection_id=? AND observation_year=2024",
            (collection_id,),
        ).fetchone()
    assert json.loads(row["source_table_ids_json"]) == ["new-table"]

    record_year_scans(
        store, collection_id, {2025: []}, {2025: "2026-12-01T01:00:00+00:00"}, "empty-plan"
    )
    assert coverage_by_year(store, collection_id, [2025])[0]["coverage_status"] == "no_sources"


@pytest.mark.parametrize("command", ["lidar-grits", "gedi-grits"])
def test_empty_collection_status_and_validation_are_not_scanned(tmp_path: Path, monkeypatch, capsys, command):
    store, config = _collection(tmp_path)
    collection_id = str(config["collection_id"])
    assert validate(store=store, collection_id=collection_id)["status"] == "not_scanned"
    with pytest.raises(KeyError, match="Unknown GEDI collection"):
        status_by_year(store, "unknown-collection")

    monkeypatch.setattr(sys, "argv", [
        command, "status", "--collection", collection_id, "--store", str(store),
    ])
    assert main() == 0
    output = json.loads(capsys.readouterr().out)
    assert output["coverage_status"] == "not_scanned"
    assert _parser().prog == command


def test_query_cli_exposes_explicit_partial_export_flag():
    args = _parser().parse_args([
        "query", "--collection", "collection-1", "--start", "2024-01-01",
        "--end", "2025-01-01", "--store", "store", "--output", "result.parquet",
        "--allow-partial",
    ])
    assert args.allow_partial is True


def test_read_status_does_not_create_an_empty_catalog(tmp_path: Path):
    missing_store = tmp_path / "missing"
    with pytest.raises(FileNotFoundError, match="catalog does not exist"):
        status_by_year(missing_store, "missing-collection")
    assert not missing_store.exists()


def test_legacy_catalog_migrates_exact_discovery_set(tmp_path: Path):
    store = tmp_path / "legacy"
    store.mkdir()
    db = sqlite3.connect(store / "catalog.sqlite")
    try:
        db.execute(
            "CREATE TABLE year_scans (collection_id TEXT NOT NULL, observation_year INTEGER NOT NULL, "
            "source_tables INTEGER NOT NULL, cache_as_of TEXT NOT NULL, run_id TEXT NOT NULL, "
            "PRIMARY KEY (collection_id, observation_year))"
        )
        db.commit()
    finally:
        db.close()

    record_year_scans(
        store, "collection-1", {2022: ["table-b", "table-a"]},
        {2022: "2026-12-01T01:00:00+00:00"}, "plan-1",
    )
    with database(store) as db:
        row = db.execute("SELECT * FROM year_scans").fetchone()
    assert json.loads(row["source_table_ids_json"]) == ["table-a", "table-b"]
    assert row["run_id"] == ""
    assert row["plan_id"] == "plan-1"


def test_query_quality_filter_and_export_schema_use_actual_arrow_values(tmp_path: Path):
    store, config = _collection(tmp_path)
    collection_id = str(config["collection_id"])
    features = [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [0.1, 0.1]},
         "properties": {"shot_number": "shot-1", "delta_time": 10, "quality_flag": 1,
                        "degrade_flag": 0, "rh95": math.nan}},
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [0.2, 0.2]},
         "properties": {"shot_number": "shot-2", "delta_time": 20, "quality_flag": 0,
                        "degrade_flag": 0, "rh95": None}},
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [0.3, 0.3]},
         "properties": {"shot_number": "shot-3", "delta_time": 30, "quality_flag": 1,
                        "degrade_flag": None, "rh95": 12.0}},
    ]
    generation = begin_task(store, collection_id, "table-1", 2018, "run-1")
    relative, row_count, size, digest, extent = write_task(
        store=store, collection_id=collection_id, table_id="table-1", year=2018,
        generation=generation, run_id="run-1", product_fields=list(config["product_fields"]),
        aoi_geojson=json.loads((store / "collections" / collection_id / "management_aoi.geojson").read_text()),
        pages=[features],
    )
    commit_task(
        store, collection_id=collection_id, table_id="table-1", year=2018, generation=generation,
        relative_path=relative, row_count=row_count, size_bytes=size, sha256=digest, extent=extent,
    )
    record_year_scans(
        store, collection_id, {2018: ["table-1"]}, {2018: "2026-12-01T01:00:00+00:00"}, "plan-1"
    )

    source = pq.read_table(store / relative).to_pylist()
    assert math.isnan(source[0]["rh95"])
    assert source[1]["rh95"] is None

    output = tmp_path / "standard.parquet"
    report = query(
        store=store, collection_id=collection_id, start="2018-01-01", end="2019-01-01",
        tile_ids=None, quality="standard", columns=["shot_number", "quality_flag", "degrade_flag", "geometry"],
        output=output,
    )
    assert report["n_source_records"] == 3
    assert report["n_records"] == 1
    assert report["coverage_by_year"][0]["coverage_status"] == "complete"
    parquet = pq.ParquetFile(output)
    assert parquet.metadata.num_rows == 1
    assert parquet.schema_arrow.names == report["output_columns"]
    metadata_fields = json.loads(parquet.schema_arrow.metadata[b"gedi_grits:product_fields"])
    assert metadata_fields == ["shot_number", "quality_flag", "degrade_flag"]
    manifest = json.loads(output.with_suffix(".parquet.manifest.json").read_text())
    assert manifest["output_columns"] == parquet.schema_arrow.names
    assert manifest["query_geometry_geojson"]["type"] == "Polygon"


def test_fractional_integer_fields_are_not_truncated():
    with pytest.raises(ValueError, match="non-integer"):
        _value("quality_flag", 1.5, pa.int32())


def test_footprint_identity_and_time_are_required_at_ingest():
    geometry = {"type": "Point", "coordinates": [114.0, 22.0]}
    with pytest.raises(ValueError, match="no shot_number"):
        _record({"geometry": geometry, "properties": {"delta_time": 10}}, "table", 2018,
                ["shot_number", "delta_time"])
    with pytest.raises(ValueError, match="no delta_time"):
        _record({"geometry": geometry, "properties": {"shot_number": "shot-1"}}, "table", 2018,
                ["shot_number", "delta_time"])
