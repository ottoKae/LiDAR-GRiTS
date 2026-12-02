from datetime import datetime, timezone
import json

import pyarrow.parquet as pq
import pytest
from shapely.geometry import box

from gedi_grits.area_query import query_region
from gedi_grits.catalog import begin_task, commit_task, record_year_scans
from gedi_grits.collection import create_collection
from gedi_grits.query import query
from gedi_grits.store import write_task
from gedi_grits.validate import validate
from test_storage_contracts import _write_grid


def _partition(store, config, source, year, observations):
    cid = config["collection_id"]
    generation = begin_task(store, cid, source, year, "local")
    features = [{"properties": {"observation_id": key, "can_quality_score": 2 if key != "left" else None,
                                "elev_use_flg": {"key": 0, "bad": 1}.get(key)},
                 "observed_at": datetime(year, 6, 1, tzinfo=timezone.utc),
                 "geometry": {"type": "Point", "coordinates": [x, 0.0]}} for key, x in observations]
    path, rows, size, digest, extent = write_task(
        store=store, collection_id=cid, table_id=source, year=year, generation=generation, run_id="local",
        product_fields=config["product_fields"], version=config["product_version"], product=config["product"],
        aoi_geojson=json.loads((store / "collections" / cid / "management_aoi.geojson").read_text()),
        pages=[features],
    )
    commit_task(store, collection_id=cid, table_id=source, year=year, generation=generation,
                relative_path=path, row_count=rows, size_bytes=size, sha256=digest, extent=extent,
                revision_id=1)


def test_region_coverage_counts_only_current_native_observations(tmp_path):
    grid, store = tmp_path / "grid.parquet", tmp_path / "store"
    _write_grid(grid, tiles={"A": box(-1, -1, .25, 1), "B": box(-.25, -1, 1, 1)})
    atl = create_collection(name="atl", mgrs_grid=grid, tile_ids=["A", "B"], store=store,
                            product="ATL08", product_fields=["observation_id", "can_quality_score"])
    gla = create_collection(name="glas", mgrs_grid=grid, tile_ids=["A", "B"], store=store,
                            product="GLAH14", product_fields=["observation_id", "elev_use_flg"])
    _partition(store, atl, "one", 2021, [("left", -.7), ("shared", 0.0), ("right", .7)])
    _partition(store, atl, "two", 2021, [("shared", 0.0)])
    _partition(store, atl, "old", 2021, [("obsolete", 0.0)])
    _partition(store, atl, "withdrawn", 2021, [("retired", 0.0)])
    _partition(store, gla, "empty", 2006, [])
    as_of = "2026-11-28T00:00:00Z"
    record_year_scans(store, atl["collection_id"], {2021: ["one", "two", "old", "missing"]}, {2021: as_of},
                      "atl-plan", {2021: {"one": 1, "two": 1, "old": 2, "missing": 1}})
    record_year_scans(store, gla["collection_id"], {2005: [], 2006: ["empty"]},
                      {2005: as_of, 2006: as_of}, "gla-plan", {2006: {"empty": 1}})
    region = query_region(store=store, tile_ids=["A"], years=[2005, 2006, 2021, 2022])
    products = {p["product"]: p for p in region["products"]}
    assert len(products) == 3
    atl05, atl06, atl21, atl22 = products["ATL08"]["years"]
    assert atl05["coverage_status"] == atl06["coverage_status"] == "outside_mission"
    assert atl21["coverage_status"] == "incomplete"
    assert atl21["resume_source_ids"] == ["missing", "old"]
    assert [f["source_table_id"] for f in atl21["files"]] == ["one", "two"]
    assert (atl21["n_source_records"], atl21["unique_observations"]) == (3, 2)
    assert atl21["native_quality"] == {"field": "can_quality_score", "valid_source_records": 2,
                                       "missing_source_records": 1, "source_records_by_value": {2: 2}}
    assert "standard_quality" not in atl21
    assert atl22["coverage_status"] == "not_scanned" and atl22["unique_observations"] is None
    gla05, gla06, gla21, _ = products["GLAH14"]["years"]
    assert gla05["coverage_status"] == "no_sources" and gla05["source_tables"] == 0
    assert gla06["coverage_status"] == "complete" and gla06["source_tables"] == 1
    assert gla05["unique_observations"] == gla06["unique_observations"] == 0
    assert gla06["standard_quality"] == {"equals": {"elev_use_flg": 0}, "passing_source_records": 0}
    assert gla21["coverage_status"] == "outside_mission"
    assert products["GEDI02_A"]["collection_id"] is None
    full = query_region(store=store, collection_id=gla["collection_id"])
    atl21 = next(y for p in full["products"] if p["product"] == "ATL08" for y in p["years"] if y["year"] == 2021)
    assert (atl21["n_source_records"], atl21["unique_observations"]) == (4, 3)
    assert full["management_aoi_sha256"] == atl["management_aoi_sha256"]


def test_region_accepts_only_matching_geometries_and_nasa_versions(tmp_path):
    grid, store = tmp_path / "grid.parquet", tmp_path / "store"
    _write_grid(grid)
    anchor = create_collection(name="legacy", mgrs_grid=grid, tile_ids=["T1"], store=store,
                               backend="earth-engine", product_fields=["shot_number", "delta_time"])
    _write_grid(grid, tiles={"T1": box(5, 5, 6, 6)})
    create_collection(name="other geometry", mgrs_grid=grid, tile_ids=["T1"], store=store, product="ATL08")
    with pytest.raises(ValueError, match="Registered geometries differ"):
        query_region(store=store, tile_ids=["T1"], years=[2021])
    by_anchor = query_region(store=store, collection_id=anchor["collection_id"], years=[2021])
    assert all(p["collection_id"] is None for p in by_anchor["products"])


@pytest.mark.parametrize("product,year", [("ATL08", 2021), ("GLAH14", 2006)])
def test_product_export_and_annual_validation(tmp_path, product, year):
    grid, store = tmp_path / "grid.parquet", tmp_path / "store"
    _write_grid(grid)
    config = create_collection(name=product, mgrs_grid=grid, tile_ids=["T1"], store=store,
                               product=product, product_fields=["observation_id",
                                   "elev_use_flg" if product == "GLAH14" else "can_quality_score"])
    cid = config["collection_id"]
    for source in ("one", "two"):
        _partition(store, config, source, year, [("key", 0.0)])
    as_of = "2026-11-28T00:00:00Z"
    record_year_scans(store, cid, {year: ["one", "two"], year + 1: ["missing"]},
                      {year: as_of, year + 1: as_of}, "plan")
    out = tmp_path / "native.parquet"
    args = dict(store=store, collection_id=cid, start=f"{year}-01-01", end=f"{year + 1}-01-01",
                tile_ids=None, columns=["observation_id", "geometry"], unique_shot=True)
    report = query(**args, output=out, quality="all")
    assert report["n_unique_observations"] == 1 and report["n_source_records"] == 2
    assert report["observation_key"] == "observation_id"
    assert pq.read_table(out, columns=["observation_id", "source_table_ids"]).to_pylist() == [
        {"observation_id": "key", "source_table_ids": ["one", "two"]}]
    if product == "ATL08":
        with pytest.raises(ValueError, match="No standard quality filter"):
            query(**args, output=None, quality="standard")
    else:
        _partition(store, config, "one", year, [("key", 0.0), ("bad", .2), ("fill", -.2)])
        assert query(**args, output=None, quality="standard")["n_unique_observations"] == 1
        assert query(**(args | {"unique_shot": False}), output=None, quality="standard")["n_records"] == 2
        by_area = query_region(store=store, tile_ids=["T1"], years=[year])
        gla = next(p for p in by_area["products"] if p["product"] == product)["years"][0]
        assert gla["standard_quality"]["passing_source_records"] == 2
        assert gla["native_quality"]["missing_source_records"] == 1
    assert validate(store=store, collection_id=cid)["status"] == "incomplete"
    annual = validate(store=store, collection_id=cid, years=[year], deep=True, duplicates=True)
    assert annual["status"] == "complete" and annual["checked_files"] == 2
    assert annual["duplicate_audit"]["n_unique_observations"] == (3 if product == "GLAH14" else 1)
