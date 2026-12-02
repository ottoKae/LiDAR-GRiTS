"""Native ATL08 V007 land segments and GLAH14 V034 40 Hz laser shots."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import h5py
import numpy as np
import pyarrow as pa
from pyproj import Transformer
from shapely import intersects_xy, prepare
from shapely.geometry import shape

from .ee_source import _geometry
from .nasa_gedi import _native_values


# Paths are relative to gt*/land_segments or Data_40HZ, respectively.
_FIELDS = {
    "ATL08": {
        "segment_id_beg": ("segment_id_beg", pa.int32()),
        "segment_id_end": ("segment_id_end", pa.int32()),
        "delta_time": ("delta_time", pa.float64()),
        "h_canopy": ("canopy/h_canopy", pa.float32()),
        "h_canopy_uncertainty": ("canopy/h_canopy_uncertainty", pa.float32()),
        "h_te_best_fit": ("terrain/h_te_best_fit", pa.float32()),
        "h_te_uncertainty": ("terrain/h_te_uncertainty", pa.float32()),
        "can_quality_score": ("canopy/can_quality_score", pa.int8()),
        "te_quality_score": ("terrain/te_quality_score", pa.int8()),
        "n_ca_photons": ("canopy/n_ca_photons", pa.int32()),
        "n_te_photons": ("terrain/n_te_photons", pa.int32()),
        "msw_flag": ("msw_flag", pa.int8()),
        "cloud_flag_atm": ("cloud_flag_atm", pa.int8()),
        "terrain_flg": ("terrain_flg", pa.uint8()),
        "night_flag": ("night_flag", pa.uint8()),
    },
    "GLAH14": {
        "i_rec_ndx": ("Time/i_rec_ndx", pa.int32()),
        "i_shot_count": ("Time/i_shot_count", pa.int32()),
        "DS_UTCTime_40": ("DS_UTCTime_40", pa.float64()),
        "d_lat": ("Geolocation/d_lat", pa.float64()),
        "d_lon": ("Geolocation/d_lon", pa.float64()),
        "d_elev": ("Elevation_Surfaces/d_elev", pa.float64()),
        "elev_use_flg": ("Quality/elev_use_flg", pa.int8()),
        "sigma_att_flg": ("Quality/sigma_att_flg", pa.int8()),
        "sat_corr_flg": ("Quality/sat_corr_flg", pa.int8()),
        "d_satElevCorr": ("Elevation_Corrections/d_satElevCorr", pa.float64()),
    },
}
FIELD_TYPES = {
    product: {"observation_id": pa.string(), **({"beam": pa.string()} if product == "ATL08" else {}),
              **{name: dtype for name, (_, dtype) in fields.items()}}
    for product, fields in _FIELDS.items()
}
DEFAULT_FIELDS = {product: tuple(fields) for product, fields in FIELD_TYPES.items()}
TIME_ORIGINS = {
    "ATL08": "2018-01-01T00:00:00Z; GPS delta_time anchored to granule data_start_utc and start_delta_time",
    "GLAH14": "2000-01-01T12:00:00Z; DS_UTCTime_40 in UTC seconds",
}
_TO_WGS84 = Transformer.from_pipeline(
    "+proj=pipeline +step +proj=unitconvert +xy_in=deg +xy_out=rad "
    "+step +proj=cart +a=6378136.3 +rf=298.257 "
    "+step +inv +proj=cart +ellps=WGS84 "
    "+step +proj=unitconvert +xy_in=rad +xy_out=deg"
)


def hdf_pages(file, aoi_geojson, year, product_fields, *, product, source_table_id):
    """Clip native points by WGS84 AOI and UTC year, retaining all quality classes."""
    geometry = shape(_geometry(aoi_geojson))
    prepare(geometry)
    xmin, ymin, xmax, ymax = geometry.bounds
    native = _FIELDS[product]
    unknown = set(product_fields) - FIELD_TYPES[product].keys()
    if unknown:
        raise ValueError(f"Unsupported {product} fields: {sorted(unknown)}")
    with h5py.File(file, "r") as granule:
        if product == "ATL08":
            groups = [(b, granule[b]["land_segments"]) for b in ("gt1l", "gt1r", "gt2l", "gt2r", "gt3l", "gt3r")
                      if b in granule]
            if not groups:
                raise ValueError("ATL08 granule contains no ground tracks")
            ancillary = granule["ancillary_data"]
            start_utc = datetime.fromisoformat(ancillary["data_start_utc"][0].decode().replace("Z", "+00:00"))
            epoch = start_utc - timedelta(seconds=float(ancillary["start_delta_time"][0]))
            time_name, lat_name, lon_name = "delta_time", "latitude", "longitude"
            key_fields = ("segment_id_beg", "segment_id_end")
        else:
            groups = [(None, granule["Data_40HZ"])]
            epoch = datetime(2000, 1, 1, 12, tzinfo=timezone.utc)
            time_name, lat_name, lon_name = "DS_UTCTime_40", "Geolocation/d_lat", "Geolocation/d_lon"
            key_fields = ("i_rec_ndx", "i_shot_count")
        start = (datetime(year, 1, 1, tzinfo=timezone.utc) - epoch).total_seconds()
        end = (datetime(year + 1, 1, 1, tzinfo=timezone.utc) - epoch).total_seconds()
        fields = tuple(dict.fromkeys([*key_fields, *(f for f in product_fields if f in native)]))
        for beam, group in groups:
            for first in range(0, len(group[time_name]), 8192):
                block = slice(first, first + 8192)
                seconds = group[time_name][block]
                lon, lat = group[lon_name][block], group[lat_name][block]
                if product == "GLAH14":
                    # Retain shots with valid locations and missing elevations. At those
                    # spots use the ellipsoid surface for the horizontal transformation.
                    heights = np.asarray(_native_values(group["Elevation_Surfaces/d_elev"], block, slice(None)),
                                         dtype=np.float64)
                    valid = (lon >= -180) & (lon <= 360) & (np.abs(lat) <= 90)
                    lon, lat, _ = _TO_WGS84.transform(np.where(valid, lon, np.nan), np.where(valid, lat, np.nan),
                                                      np.where(np.isfinite(heights), heights, 0.0))
                indices = np.flatnonzero((seconds >= start) & (seconds < end) & (lon >= xmin) & (lon <= xmax)
                                         & (lat >= ymin) & (lat <= ymax))
                indices = indices[intersects_xy(geometry, lon[indices], lat[indices])]
                if not indices.size:
                    continue
                columns = {name: _native_values(group[native[name][0]], block, indices).tolist() for name in fields}
                rows = []
                for index, values in zip(indices, zip(*columns.values())):
                    record = dict(zip(fields, values))
                    key_a, key_b = (record[name] for name in key_fields)
                    if key_a is None or key_b is None:
                        raise ValueError(f"Missing native {product} observation key in {source_table_id}")
                    if product == "ATL08":
                        record["beam"] = beam
                        identity = f"{source_table_id}/{beam}/{key_a}-{key_b}"
                    else:
                        identity = f"{source_table_id}/{key_a}/{key_b}"
                    record["observation_id"] = identity
                    rows.append({"geometry": {"type": "Point", "coordinates": [float(lon[index]), float(lat[index])]},
                                 "observed_at": epoch + timedelta(seconds=float(seconds[index])),
                                 "properties": {name: record[name] for name in product_fields}})
                yield rows
