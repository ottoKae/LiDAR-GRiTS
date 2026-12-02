from __future__ import annotations

from datetime import datetime, timezone
import json

import pyarrow as pa
from pyproj import CRS


INTEGER_FIELDS = {
    "beam", "degrade_flag", "elevation_bias_flag", "leaf_off_flag", "leaf_on_cycle",
    "leaf_off_doy", "leaf_on_doy", "num_detectedmodes", "pft_class", "quality_flag",
    "region_class", "selected_algorithm", "selected_mode", "selected_mode_flag", "surface_flag",
    "urban_focal_window_size", "orbit_number", "minor_frame_number", "shot_number_within_beam",
    "landsat_water_persistence", "urban_proportion",
}
DOUBLE_FIELDS = {
    "delta_time", "digital_elevation_model", "digital_elevation_model_srtm", "elev_highestreturn",
    "elev_lowestmode", "energy_total", "landsat_treecover", "lat_highestreturn",
    "lon_highestreturn", "modis_nonvegetated", "modis_nonvegetated_sd", "modis_treecover",
    "modis_treecover_sd", "sensitivity", "solar_azimuth", "solar_elevation",
    "local_beam_azimuth", "local_beam_elevation",
}
STRING_FIELDS = {"shot_number"}
SCHEMA_VERSION = 1
DEFAULT_PRODUCT_FIELDS = (
    "shot_number", "beam", "delta_time", "degrade_flag", "quality_flag", "sensitivity",
    "orbit_number", *(f"rh{index}" for index in range(101)),
)
BASE_FIELDS = (
    pa.field("source_table_id", pa.string()),
    pa.field("observation_year", pa.int16()),
    pa.field("observed_at", pa.timestamp("us", tz="UTC")),
    pa.field("longitude", pa.float64()),
    pa.field("latitude", pa.float64()),
    pa.field("geometry", pa.binary()),
)


def product_field_type(name: str, product: str = "GEDI02_A") -> pa.DataType:
    if product != "GEDI02_A":
        from .nsidc_products import FIELD_TYPES

        try:
            return FIELD_TYPES[product][name]
        except KeyError:
            raise ValueError(f"Unsupported {product} field: {name}") from None
    if name in STRING_FIELDS:
        return pa.string()
    if name in INTEGER_FIELDS:
        return pa.int32()
    if name in DOUBLE_FIELDS or (name.startswith("rh") and name[2:].isdigit() and 0 <= int(name[2:]) <= 100):
        return pa.float64()
    raise ValueError(f"Unsupported GEDI L2A field: {name}")


def collection_schema(product_fields: list[str], version: str = "002", product: str = "GEDI02_A") -> pa.Schema:
    fields = [*BASE_FIELDS, *(pa.field(name, product_field_type(name, product)) for name in product_fields)]
    geo = {
        "version": "1.1.0",
        "primary_column": "geometry",
        "columns": {
            "geometry": {
                "encoding": "WKB",
                "geometry_types": ["Point"],
                "crs": CRS.from_user_input("OGC:CRS84").to_json_dict(),
            }
        },
    }
    metadata = {b"geo": json.dumps(geo, separators=(",", ":")).encode("utf-8"),
                b"gedi_grits:product": product.encode("ascii"),
                b"gedi_grits:product_version": version.encode("ascii"),
                b"gedi_grits:schema_version": str(SCHEMA_VERSION).encode("ascii"),
                b"gedi_grits:product_fields": json.dumps(product_fields, separators=(",", ":")).encode("utf-8"),
                b"gedi_grits:time_origin": b"2018-01-01T00:00:00Z; delta_time in source seconds"}
    if product != "GEDI02_A":
        from .nsidc_products import TIME_ORIGINS

        metadata[b"gedi_grits:time_origin"] = TIME_ORIGINS[product].encode("utf-8")
        metadata[b"gedi_grits:height_semantics"] = {
            "ATL08": b"h_canopy: relative canopy height RH98 (m); h_te_best_fit: WGS84 ellipsoidal terrain height (m)",
            "GLAH14": b"d_elev: TOPEX/Poseidon ellipsoidal land surface elevation (m)",
        }[product]
    return pa.schema(fields, metadata=metadata)


def observed_at(delta_time: float) -> datetime:
    from datetime import timedelta

    return datetime(2018, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=float(delta_time))

