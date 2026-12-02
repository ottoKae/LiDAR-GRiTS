"""Integration checks for exports and filters on real local source partitions."""
import json

import pyarrow.parquet as pq
import pytest
from shapely.geometry import Polygon, box, mapping

from gedi_grits.catalog import active_files, begin_task, commit_task, record_year_scans
from gedi_grits.collection import create_collection
from gedi_grits.query import query
from gedi_grits.store import write_task
from gedi_grits.validate import validate
from test_storage_contracts import _collection, _write_grid


def _add(store, config, source, shots, year=2018):
    cid = config["collection_id"]
    generation = begin_task(store, cid, source, year, "test-run")
    features = [
        {"geometry": {"type": "Point", "coordinates": xy}, "properties": {
            "shot_number": shot, "delta_time": delta, "quality_flag": quality,
            "degrade_flag": 0, "rh95": rh95,
        }}
        for shot, delta, xy, quality, rh95 in shots
    ]
    path, rows, size, digest, extent = write_task(
        store=store, collection_id=cid, table_id=source, year=year, generation=generation,
        run_id="test-run", product_fields=config["product_fields"],
        aoi_geojson=json.loads((store / "collections" / cid / "management_aoi.geojson").read_text()),
        pages=[features],
    )
    commit_task(store, collection_id=cid, table_id=source, year=year, generation=generation,
                relative_path=path, row_count=rows, size_bytes=size, sha256=digest, extent=extent)


def _query(store, config, **kwargs):
    args = dict(store=store, collection_id=config["collection_id"], start="2018-01-01",
                end="2019-01-01", tile_ids=None, quality="all", columns=None, output=None)
    return query(**(args | kwargs))


def _scan(store, config, sources, year=2018, at="2026-12-01T00:00:00+00:00"):
    record_year_scans(store, config["collection_id"], {year: sources},
                      {year: at}, "plan")


def test_overlapping_tiles_count_shared_shot_once_in_union(tmp_path):
    grid, store = tmp_path / "overlap.parquet", tmp_path / "store"
    _write_grid(grid, tiles={"A": box(-1, -1, 0.5, 1), "B": box(-0.5, -1, 1, 1)})
    config = create_collection(name="overlap", mgrs_grid=grid, tile_ids=["A", "B"],
                               store=store, product_fields=["shot_number", "delta_time"], backend="earth-engine")
    _add(store, config, "source", [("1", 0, [-0.75, 0], 1, 1), ("2", 0, [0, 0], 1, 1),
                                   ("3", 0, [0.75, 0], 1, 1), ("4", 0, [2, 0], 1, 1)])
    _scan(store, config, ["source"])
    for tiles, expected in [(["A"], 2), (["B"], 2), (["A", "B"], 3), (None, 3)]:
        report = _query(store, config, tile_ids=tiles)
        assert report["files_considered"] == 1
        assert report["n_source_records"] == expected


def test_unique_export_merges_sources_and_retains_collocated_shots(tmp_path):
    store, config = _collection(tmp_path)
    shared = ("12345678901234567", 0, [0, 0], 1, 12.5)
    other = ("12345678901234568", 1, [0, 0], 1, 7.5)
    _add(store, config, "a", [shared, other])
    _add(store, config, "b", [shared])
    _scan(store, config, ["a", "b"])
    out = tmp_path / "unique.parquet"
    counts = _query(store, config, unique_shot=True, quality="standard")
    assert counts["n_source_records"] == 3 and counts["n_unique_shots"] == 2
    report = _query(store, config, unique_shot=True, quality="standard", output=out,
                    columns=["shot_number", "source_table_id", "geometry"])
    assert report["n_source_records"] == 3 and report["n_unique_shots"] == 2
    rows = pq.read_table(out, columns=["shot_number", "source_table_ids"]).to_pylist()
    assert rows == [{"shot_number": shared[0], "source_table_ids": ["a", "b"]},
                    {"shot_number": other[0], "source_table_ids": ["a"]}]
    manifest = json.loads(out.with_suffix(".parquet.manifest.json").read_text())
    assert manifest["output_columns"] == pq.read_schema(out).names


def test_conflict_precedes_qa_and_projection(tmp_path):
    store, config = _collection(tmp_path)
    _add(store, config, "a", [("17", 12, [0, 0], 0, 4.0)])
    _add(store, config, "b", [("17", 12, [0, 0], 0, 4.1)])
    _scan(store, config, ["a", "b"])
    out = tmp_path / "conflict.parquet"
    with pytest.raises(ValueError, match="Conflicting.*17.*'a', 'b'"):
        _query(store, config, unique_shot=True, columns=["geometry"], quality="standard", output=out)
    assert not out.exists() and not out.with_suffix(".parquet.partial").exists()


def test_half_open_utc_dates_and_exact_spatial_boundaries(tmp_path):
    store, config = _collection(tmp_path)
    _add(store, config, "a", [
        ("1", 9.999999, [0, 0], 1, 1),
        ("2", 10, [-1, -1], 1, 2),
        ("3", 10.5, [0, 0], 1, 3),
        ("4", 19.999999, [0.75, 0.75], 1, 4),
        ("5", 20, [0, 0], 1, 5),
    ])
    _scan(store, config, ["a"])
    aoi = tmp_path / "triangle.geojson"
    aoi.write_text(json.dumps(mapping(Polygon([(-1, -1), (-1, 1), (1, -1)]))))
    out = tmp_path / "hits.parquet"
    _query(store, config, start="2018-01-01T08:00:10+08:00", end="2018-01-01T00:00:20Z",
           aoi_path=aoi, output=out)
    assert pq.read_table(out, columns=["shot_number"])["shot_number"].to_pylist() == ["2", "3"]


def test_partial_year_export_requires_explicit_consent(tmp_path):
    store, config = _collection(tmp_path)
    _add(store, config, "a", [("1", 0, [0, 0], 1, 2)])
    _scan(store, config, ["a", "missing"])
    assert _query(store, config)["coverage_by_year"][0]["coverage_status"] == "incomplete"
    out = tmp_path / "partial.parquet"
    with pytest.raises(ValueError, match="incomplete GEDI coverage"):
        _query(store, config, output=out)
    assert not out.exists()
    report = _query(store, config, output=out, allow_partial=True)
    assert pq.read_table(out).num_rows == 1
    manifest = json.loads(out.with_suffix(".parquet.manifest.json").read_text())
    assert report["allow_partial"] is True
    assert manifest["allow_partial"] is True
    assert manifest["coverage_by_year"][0]["coverage_status"] == "incomplete"


def test_existing_output_is_rejected_before_unique_scratch_creation(tmp_path):
    store, config = _collection(tmp_path)
    out = tmp_path / "existing.parquet"
    out.write_bytes(b"keep")
    with pytest.raises(FileExistsError, match="Refusing to overwrite"):
        _query(store, config, unique_shot=True, output=out)
    assert not (store / ".query-state").exists()


def test_retired_source_remains_queryable_and_is_reported_as_historical(tmp_path):
    store, config = _collection(tmp_path)
    _add(store, config, "retired", [("1", 0, [0, 0], 1, 2)])
    _scan(store, config, ["retired"])
    _scan(store, config, [], at="2026-12-02T00:00:00+00:00")

    report = _query(store, config)
    annual = report["coverage_by_year"][0]
    assert annual["coverage_status"] == "no_sources_with_historical_data"
    assert annual["historical_source_table_ids"] == ["retired"]
    assert report["n_records"] == 1
    assert validate(store=store, collection_id=config["collection_id"])["status"] == "incomplete"
    with pytest.raises(ValueError, match="incomplete GEDI coverage"):
        _query(store, config, output=tmp_path / "history.parquet")
    exported = _query(store, config, output=tmp_path / "history.parquet", allow_partial=True)
    assert exported["allow_partial"] is True


def test_complete_current_sources_can_export_with_historical_sources(tmp_path):
    store, config = _collection(tmp_path)
    _add(store, config, "retired", [("1", 0, [0, 0], 1, 2)])
    _add(store, config, "current", [("2", 1, [0.1, 0.1], 1, 3)])
    _scan(store, config, ["retired"])
    _scan(store, config, ["current"], at="2026-12-02T00:00:00+00:00")

    out = tmp_path / "history-complete.parquet"
    report = _query(store, config, output=out)
    annual = report["coverage_by_year"][0]
    assert annual["coverage_status"] == "complete_with_historical_sources"
    assert annual["historical_source_table_ids"] == ["retired"]
    assert report["allow_partial"] is False
    assert report["n_records"] == 2
    assert validate(store=store, collection_id=config["collection_id"])["status"] == "complete"


def test_same_size_broken_parquet_footer_is_unavailable_coverage(tmp_path):
    store, config = _collection(tmp_path)
    _add(store, config, "broken", [("1", 0, [0, 0], 1, 2)])
    _scan(store, config, ["broken"])
    source = store / active_files(store, config["collection_id"])[0]["path"]
    with source.open("r+b") as stream:
        stream.seek(-4, 2)
        stream.write(b"NOPE")

    annual = _query(store, config)["coverage_by_year"][0]
    assert annual["coverage_status"] == "incomplete"
    assert annual["unavailable_source_table_ids"] == ["broken"]
    assert _query(store, config)["n_records"] == 0


def test_cross_year_source_is_partitioned_by_actual_shot_time(tmp_path):
    store, config = _collection(tmp_path)
    features = [("12", 31_535_999.999999, [0, 0], 1, 4),
                ("13", 31_536_000.0, [0, 0], 1, 6)]
    for year in (2018, 2019):
        _add(store, config, "same-source", features, year)
        _scan(store, config, ["same-source"], year)
    report = _query(store, config, start="2018-12-31T23:59:59.999999Z",
                    end="2019-01-01T00:00:00.000001Z", output=tmp_path / "both.parquet")
    assert [r["coverage_status"] for r in report["coverage_by_year"]] == ["complete", "complete"]
    assert pq.read_table(tmp_path / "both.parquet", columns=["observation_year", "shot_number"]).to_pylist() == [
        {"observation_year": 2018, "shot_number": "12"},
        {"observation_year": 2019, "shot_number": "13"},
    ]
