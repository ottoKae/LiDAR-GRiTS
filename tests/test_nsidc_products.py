from datetime import datetime, timezone

import h5py
import numpy as np
import pyarrow as pa
import pytest
from shapely.geometry import Polygon, box, mapping

from gedi_grits.nsidc_products import hdf_pages
from gedi_grits.schema import collection_schema


def test_atl08_native_segments_beam_identity_utc_year_and_quality(tmp_path):
    path = tmp_path / "atl08.h5"
    origin = datetime(2018, 1, 1, tzinfo=timezone.utc)
    new_year = datetime(2021, 1, 1, tzinfo=timezone.utc)
    seconds = (new_year - origin).total_seconds()
    with h5py.File(path, "w") as granule:
        granule["ancillary_data/data_start_utc"] = [b"2020-12-31T23:59:59.000000Z"]
        granule["ancillary_data/start_delta_time"] = [seconds - 1]
        for beam in ("gt1l", "gt1r"):
            g = granule.create_group(f"{beam}/land_segments")
            g["delta_time"] = [seconds - 1, seconds + 0.25, seconds + 1]
            g["longitude"], g["latitude"] = [113.2, 113.2, 113.8], [22.2, 22.2, 22.8]
            g["segment_id_beg"], g["segment_id_end"] = [0, 5, 10], [4, 9, 14]
            g["terrain/h_te_best_fit"] = np.array([23.0, 0.0, 42.0], dtype="f4")
            g.create_dataset("canopy/h_canopy", data=[11.5, -9999.0, 8.0], fillvalue=-9999.0)
            g["canopy/can_quality_score"] = [100, 0, 65]
    aoi = mapping(Polygon([(113, 22), (114, 22), (113, 23)]))
    fields = ["observation_id", "beam", "segment_id_beg", "segment_id_end", "delta_time",
              "h_te_best_fit", "h_canopy", "can_quality_score"]
    rows = [row for page in hdf_pages(path, aoi, 2021, fields, product="ATL08", source_table_id="atl")
            for row in page]
    assert [r["properties"]["observation_id"] for r in rows] == ["atl/gt1l/5-9", "atl/gt1r/5-9"]
    assert all(r["observed_at"] == new_year.replace(microsecond=250000) for r in rows)
    assert rows[0]["properties"] == dict(zip(fields, ["atl/gt1l/5-9", "gt1l", 5, 9, seconds + 0.25,
                                                       0.0, None, 0]))
    assert rows[0]["geometry"]["coordinates"] == [113.2, 22.2]
    schema = collection_schema(fields, "007", "ATL08")
    assert schema.field("beam").type == pa.string()
    assert schema.field("h_canopy").type == pa.float32()


def test_glah14_repeated_record_utc_native_elevation_and_wgs84_geometry(tmp_path):
    path = tmp_path / "glah14.h5"
    origin = datetime(2000, 1, 1, 12, tzinfo=timezone.utc)
    new_year = datetime(2006, 1, 1, tzinfo=timezone.utc)
    seconds = (new_year - origin).total_seconds()
    fill = np.finfo("f8").max
    with h5py.File(path, "w") as granule:
        g = granule.create_group("Data_40HZ")
        g["DS_UTCTime_40"] = [seconds - 1, seconds, seconds + 0.025, seconds + 0.05]
        g["Time/i_rec_ndx"], g["Time/i_shot_count"] = [123] * 4, [1, 2, 3, 4]
        # ICESat-2 Data Comparison User's Guide §3.1.3 two-step ellipsoid example.
        g["Geolocation/d_lat"], g["Geolocation/d_lon"] = [47.000000123] * 3 + [fill], [15.0] * 4
        g["Elevation_Surfaces/d_elev"] = [100.0, 1200.7073059, fill, fill]
        g["Elevation_Surfaces/d_elev"].attrs["_FillValue"] = [fill]
        g["Quality/elev_use_flg"] = [0, 0, 1, 1]
    fields = ["observation_id", "i_rec_ndx", "i_shot_count", "DS_UTCTime_40", "d_elev", "d_lat", "elev_use_flg"]
    aoi = mapping(box(14, 46, 16, 48))
    rows = [row for page in hdf_pages(path, aoi, 2006, fields, product="GLAH14", source_table_id="glas")
            for row in page]
    assert [r["properties"]["observation_id"] for r in rows] == ["glas/123/2", "glas/123/3"]
    assert [r["observed_at"] for r in rows] == [new_year, new_year.replace(microsecond=25000)]
    assert [r["properties"]["d_elev"] for r in rows] == [1200.7073059, None]
    assert [r["properties"]["elev_use_flg"] for r in rows] == [0, 1]
    assert rows[0]["properties"]["d_lat"] == 47.000000123
    assert rows[0]["geometry"]["coordinates"] == pytest.approx([15, 47], rel=0, abs=1e-9)
    schema = collection_schema(fields, "034", "GLAH14")
    assert schema.field("d_elev").type == pa.float64()
    assert b"2000-01-01T12:00:00Z" in schema.metadata[b"gedi_grits:time_origin"]
