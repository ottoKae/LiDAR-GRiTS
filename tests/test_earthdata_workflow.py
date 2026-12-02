import json

import h5py
import pyarrow.parquet as pq

from gedi_grits import nasa_gedi, sync
from gedi_grits.catalog import active_files, list_collections, status_by_year
from gedi_grits.cli import _parser
from gedi_grits.collection import create_collection
from gedi_grits.query import query
from gedi_grits.validate import validate
from test_storage_contracts import _write_grid


def test_earthdata_plan_revision_resume_and_canopy_export(tmp_path, monkeypatch):
    grid, store = tmp_path / "grid.parquet", tmp_path / "archive"
    _write_grid(grid)
    fields = ["shot_number", "delta_time", "quality_flag", "degrade_flag", "rh98"]
    kwargs = dict(name="region", mgrs_grid=grid, tile_ids=["T1"], store=store, product_fields=fields)
    ee = create_collection(**kwargs, backend="earth-engine")
    nasa = create_collection(**kwargs)
    cid = nasa["collection_id"]
    assert cid != ee["collection_id"] and ee["management_aoi_sha256"] == nasa["management_aoi_sha256"]
    assert {c["collection_id"] for c in list_collections(store, ["T1"])} == {cid, ee["collection_id"]}
    args = _parser().parse_args(["collection", "create", "--name", "region", "--mgrs-grid", str(grid),
                                 "--tiles", "T1", "--store", str(store)])
    assert args.backend == "earthdata"

    path = tmp_path / "granule.h5"
    with h5py.File(path, "w") as h5:
        beam = h5.create_group("BEAM0000")
        beam["shot_number"] = [123456789012345678]
        beam["delta_time"] = [94694400.0]  # 2021-01-01 UTC
        beam["lon_lowestmode"] = [0.25]
        beam["lat_lowestmode"] = [0.5]
        beam["degrade_flag"] = [0]
        beam["l2a_quality_flag_rel3"] = [1]
        beam["rh"] = [[float(i) / 5 for i in range(101)]]
    revision = 1
    def discover(version, area, year):
        return [{"source_table_id": "test-granule", "product_version": version, "revision_id": revision}]
    def pages(task, aoi, year, requested, *, session):
        return nasa_gedi.hdf_pages(path, aoi, year, requested, version=task["product_version"])
    monkeypatch.setattr(nasa_gedi, "discover_granules", discover)
    monkeypatch.setattr(nasa_gedi, "authenticated_session", lambda: object())
    monkeypatch.setattr(nasa_gedi, "granule_pages", pages)
    plan = tmp_path / "plan.json"
    def discover_year():
        return sync.make_plan(store=store, collection_id=cid, years=[2021], output=plan,
                              project=None, auth_source="auto")
    def run():
        return sync.sync_plan(store=store, plan_path=plan, project=None, auth_source="auto")
    discover_year()
    assert run()["records"] == 1
    assert run()["skipped_tasks"] == 1
    revision = 2
    discover_year()
    status = status_by_year(store, cid)[0]
    assert status["coverage_status"] == "incomplete"
    assert status["stale_revision_source_ids"] == ["test-granule"]
    partial = query(store=store, collection_id=cid, start="2021-01-01", end="2022-01-01",
                    tile_ids=None, quality="standard", columns=None, output=tmp_path / "partial.parquet",
                    unique_shot=True, canopy_samples=True, allow_partial=True)
    assert partial["n_records"] == 0
    assert run()["completed_tasks"] == 1
    assert validate(store=store, collection_id=cid, deep=True)["status"] == "complete"
    active = active_files(store, cid)
    assert len(active) == 1 and active[0]["generation"] == 2
    source = pq.ParquetFile(store / active[0]["path"])
    assert "GEDI02_A/003/" in active[0]["path"]
    assert source.schema_arrow.metadata[b"gedi_grits:product_version"] == b"003"
    out = tmp_path / "points.parquet"
    result = query(store=store, collection_id=cid, start="2021-01-01", end="2022-01-01", tile_ids=None,
                   quality="standard", columns=None, output=out, unique_shot=True, canopy_samples=True)
    assert result["n_records"] == 1
    row = pq.read_table(out).to_pylist()[0]
    assert row["sample_id"] == "GEDI02_A:003:123456789012345678" and row["canopy_height_m"] == 19.6
    assert json.loads(out.with_suffix(".parquet.manifest.json").read_text())["product_version"] == "003"
