import json

import pyarrow.parquet as pq
import pytest

from gedi_grits.catalog import begin_task, commit_task, record_year_scans
from gedi_grits.query import query
from gedi_grits.store import write_task
from test_storage_contracts import _collection


def _publish(store, config, source, shots):
    cid = config["collection_id"]
    generation = begin_task(store, cid, source, 2018, "samples")
    boundary = store / "collections" / cid / "management_aoi.geojson"
    features = [
        {"geometry": {"type": "Point", "coordinates": [0.5, -0.25]},
         "properties": {"shot_number": shot, "delta_time": 0, "rh98": height,
                        "quality_flag": quality, "degrade_flag": 0}}
        for shot, height, quality in shots
    ]
    path, rows, size, digest, extent = write_task(
        store=store, collection_id=cid, table_id=source, year=2018, generation=generation,
        run_id="samples", product_fields=config["product_fields"],
        aoi_geojson=json.loads(boundary.read_text()), pages=[features],
    )
    commit_task(store, collection_id=cid, table_id=source, year=2018, generation=generation,
                relative_path=path, row_count=rows, size_bytes=size, sha256=digest, extent=extent)


def _export(store, config, destination):
    return query(store=store, collection_id=config["collection_id"],
                 start="2018-01-01", end="2019-01-01", tile_ids=["T1"],
                 quality="standard", columns=None, output=destination,
                 unique_shot=True, canopy_samples=True)


def test_canopy_samples_keep_native_id_qa_support_and_lineage(tmp_path):
    store, config = _collection(tmp_path, ["shot_number", "delta_time", "quality_flag", "degrade_flag", "rh98"])
    shot = "91723456789012345"
    _publish(store, config, "part-a", [
        (shot, 18.25, 1), ("10", 6.0, 0), ("11", None, 1), ("12", -9999.0, 1),
        ("13", float("nan"), 1), ("14", 0.0, 1),
    ])
    _publish(store, config, "part-b", [(shot, 18.25, 1)])
    record_year_scans(store, config["collection_id"], {2018: ["part-a", "part-b"]},
                      {2018: "2026-12-01T00:00:00+00:00"}, "test")
    path = tmp_path / "samples.parquet"
    report = _export(store, config, path)
    table = pq.read_table(path)
    assert table.schema.metadata[b"coordinate_crs"] == b"OGC:CRS84"
    assert b"geo" not in table.schema.metadata
    assert report["n_records"] == 2 and report["n_source_records"] == 7
    assert report["n_invalid_height_after_qa"] == 3
    assert table["canopy_height_m"].to_pylist() == [0.0, 18.25]
    row = table.to_pylist()[1]
    assert row["sample_id"] == f"GEDI02_A:002:{shot}"
    assert row["observed_at"].isoformat() == "2018-01-01T00:00:00+00:00"
    assert (row["lon"], row["lat"], row["observation_year"]) == (0.5, -0.25, 2018)
    assert row["shot_number"] == shot and row["source_table_ids"] == ["part-a", "part-b"]
    assert (row["support_type"], row["footprint_diameter_m"], row["height_metric"]) == ("footprint", 25.0, "rh98")
    assert row["quality_flag"] == 1 and row["degrade_flag"] == 0 and row["sensitivity"] is None
    manifest = json.loads(path.with_suffix(".parquet.manifest.json").read_text())
    assert manifest["view"] == "canopy_samples_v1" and len(manifest["source_files"]) == 2


def test_canopy_samples_reject_conflicting_labels_before_qa(tmp_path):
    store, config = _collection(tmp_path, ["shot_number", "delta_time", "quality_flag", "degrade_flag", "rh98"])
    _publish(store, config, "a", [("23", 14, 1)])
    _publish(store, config, "b", [("23", 20, 0)])
    record_year_scans(store, config["collection_id"], {2018: ["a", "b"]},
                      {2018: "2026-12-01T00:00:00+00:00"}, "test")
    path = tmp_path / "conflict.parquet"
    with pytest.raises(ValueError, match="Conflicting GEDI records for shot_number=23"):
        _export(store, config, path)
    assert not path.exists()
