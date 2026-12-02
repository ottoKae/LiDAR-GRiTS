"""GEDI L2A canopy labels for downstream point sampling."""

from __future__ import annotations

import pyarrow as pa


SAMPLE_INPUTS = (
    "shot_number", "source_table_id", "observation_year", "observed_at",
    "longitude", "latitude", "rh98", "quality_flag", "degrade_flag",
)
OPTIONAL_SAMPLE_INPUTS = ("beam", "orbit_number", "sensitivity")

# AEF's point reader streams plain Parquet with numeric lon/lat as Arrow batches.
SAMPLE_SCHEMA = pa.schema([
    pa.field("sample_id", pa.string()),
    pa.field("lon", pa.float64()),
    pa.field("lat", pa.float64()),
    pa.field("observation_year", pa.int16()),
    pa.field("observed_at", pa.timestamp("us", tz="UTC")),
    pa.field("canopy_height_m", pa.float64()),
    pa.field("height_metric", pa.string()),
    pa.field("support_type", pa.string()),
    pa.field("footprint_diameter_m", pa.float32()),
    pa.field("product", pa.string()),
    pa.field("product_version", pa.string()),
    pa.field("backend", pa.string()),
    pa.field("shot_number", pa.string()),
    pa.field("beam", pa.int32()),
    pa.field("orbit_number", pa.int32()),
    pa.field("quality_flag", pa.int32()),
    pa.field("degrade_flag", pa.int32()),
    pa.field("sensitivity", pa.float64()),
    pa.field("source_table_ids", pa.list_(pa.field("element", pa.string()))),
], metadata={b"gedi_grits:view": b"canopy_samples_v1", b"coordinate_crs": b"OGC:CRS84"})


def canopy_sample(row: dict, source_ids: list[str], config: dict) -> dict:
    return {
        "sample_id": f"{config['product']}:{config['product_version']}:{row['shot_number']}",
        "lon": row["longitude"], "lat": row["latitude"],
        "observation_year": row["observation_year"], "observed_at": row["observed_at"],
        "canopy_height_m": row["rh98"], "height_metric": "rh98",
        "support_type": "footprint", "footprint_diameter_m": 25.0,
        "product": config["product"], "product_version": config["product_version"],
        "backend": config["backend"], "shot_number": row["shot_number"],
        "beam": row.get("beam"), "orbit_number": row.get("orbit_number"),
        "quality_flag": row["quality_flag"], "degrade_flag": row["degrade_flag"],
        "sensitivity": row.get("sensitivity"), "source_table_ids": source_ids,
    }
