from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any, Iterable

import pyarrow as pa
import pyarrow.parquet as pq
from shapely.geometry import Point, shape
from shapely import to_wkb

from .schema import collection_schema, observed_at, product_field_type


def _value(name: str, value: Any, field_type: pa.DataType) -> Any:
    if value is None:
        return None
    if pa.types.is_string(field_type):
        return str(value)
    if pa.types.is_integer(field_type):
        number = int(value)
        if number != value:
            raise ValueError(f"Product field {name} contains a non-integer value: {value!r}")
        return number
    if pa.types.is_floating(field_type):
        return float(value)
    return value


def _record(feature: dict[str, Any], table_id: str, year: int, product_fields: list[str],
            product: str = "GEDI02_A") -> dict[str, Any] | None:
    geometry = feature.get("geometry")
    if not geometry or geometry.get("type") != "Point":
        raise ValueError(f"{product} feature from {table_id} has no Point geometry")
    coordinates = geometry.get("coordinates", [])
    if len(coordinates) < 2:
        raise ValueError(f"{product} feature from {table_id} has invalid coordinates")
    longitude, latitude = float(coordinates[0]), float(coordinates[1])
    if not (-180 <= longitude <= 180 and -90 <= latitude <= 90):
        raise ValueError(f"{product} feature from {table_id} has out-of-range coordinates")
    properties = feature.get("properties", {})
    key = "shot_number" if product == "GEDI02_A" else "observation_id"
    if properties.get(key) is None:
        raise ValueError(f"{product} feature from {table_id} has no {key}")
    if product == "GEDI02_A":
        delta_time = properties.get("delta_time")
        if delta_time is None:
            raise ValueError(f"{product} feature from {table_id} has no delta_time")
        if not math.isfinite(float(delta_time)):
            raise ValueError(f"{product} feature from {table_id} has non-finite delta_time")
        timestamp = observed_at(delta_time)
    else:
        timestamp = feature["observed_at"]
    if timestamp.year != year:
        return None
    row: dict[str, Any] = {
        "source_table_id": table_id,
        "observation_year": year,
        "observed_at": timestamp,
        "longitude": longitude,
        "latitude": latitude,
        "geometry": to_wkb(Point(longitude, latitude)),
    }
    for name in product_fields:
        row[name] = _value(name, properties.get(name), product_field_type(name, product))
    return row


def write_task(
    *, store: Path, collection_id: str, table_id: str, year: int, generation: int,
    run_id: str, product_fields: list[str], aoi_geojson: dict[str, Any], pages: Iterable[list[dict[str, Any]]],
    version: str = "002", product: str = "GEDI02_A",
) -> tuple[str, int, int, str, dict[str, object]]:
    schema = collection_schema(product_fields, version, product)
    aoi = shape(aoi_geojson["features"][0]["geometry"])
    task_hash = hashlib.sha256(f"{table_id}\0{year}".encode()).hexdigest()[:16]
    relative = Path("data") / product / version / collection_id / f"year={year}" / \
        f"part-{task_hash}-g{generation:04d}-{run_id}.parquet"
    destination = store / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".partial")
    rows_written = 0
    extent: dict[str, object] = {
        "min_time": None, "max_time": None, "min_lon": None, "min_lat": None,
        "max_lon": None, "max_lat": None,
    }
    writer = pq.ParquetWriter(temporary, schema, compression="zstd", version="2.6")
    try:
        for features in pages:
            rows = []
            for feature in features:
                row = _record(feature, table_id, year, product_fields, product)
                if row is not None and aoi.covers(Point(row["longitude"], row["latitude"])):
                    rows.append(row)
                    timestamp = row["observed_at"].isoformat()
                    for key, value, fn in (
                        ("min_time", timestamp, min), ("max_time", timestamp, max),
                        ("min_lon", row["longitude"], min), ("max_lon", row["longitude"], max),
                        ("min_lat", row["latitude"], min), ("max_lat", row["latitude"], max),
                    ):
                        previous = extent[key]
                        extent[key] = value if previous is None else fn(previous, value)
            if rows:
                writer.write_table(pa.Table.from_pylist(rows, schema=schema), row_group_size=len(rows))
                rows_written += len(rows)
        writer.close()
    except BaseException:
        try:
            writer.close()
        except Exception:
            pass
        temporary.unlink(missing_ok=True)
        raise
    try:
        parquet = pq.ParquetFile(temporary)
        try:
            if parquet.metadata.num_rows != rows_written:
                raise ValueError("Temporary Parquet row count differs from the streamed count")
            if not parquet.schema_arrow.equals(schema, check_metadata=True):
                raise ValueError("Temporary Parquet schema differs from the collection schema")
        finally:
            parquet.close()
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    os.replace(temporary, destination)
    digest = _sha256_file(destination)
    return relative.as_posix(), rows_written, destination.stat().st_size, digest, extent


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def geojson(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))

