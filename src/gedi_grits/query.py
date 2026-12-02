from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from typing import Any
import uuid

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
import pyarrow.parquet as pq
from shapely import covers, normalize, points, to_wkb, union_all
from shapely.geometry import mapping, shape

from .catalog import active_files, coverage_by_year
from .collection import read_collection, read_geometries
from .samples import OPTIONAL_SAMPLE_INPUTS, SAMPLE_INPUTS, SAMPLE_SCHEMA, canopy_sample
from .schema import collection_schema


STANDARD_QUALITY = {"GEDI02_A": {"quality_flag": 1, "degrade_flag": 0},
                    "GLAH14": {"elev_use_flg": 0}}


def standard_quality_mask(table, rule):
    accepted = pa.scalar(True)
    for field, value in rule.items():
        accepted = pc.and_kleene(accepted, pc.equal(table[field], value))
    return accepted


def _time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _json_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"__bytes__": value.hex()}
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return {"__float__": "nan" if math.isnan(value) else ("inf" if value > 0 else "-inf")}
    return value


def _restore_json_value(value: Any) -> Any:
    if isinstance(value, dict) and "__bytes__" in value:
        return bytes.fromhex(value["__bytes__"])
    if isinstance(value, dict) and "__float__" in value:
        return {"nan": math.nan, "inf": math.inf, "-inf": -math.inf}[value["__float__"]]
    if isinstance(value, str) and "T" in value and (value.endswith("+00:00") or value.endswith("Z")):
        return _time(value)
    return value


def query(
    *, store: Path, collection_id: str, start: str, end: str, tile_ids: list[str] | None,
    quality: str, columns: list[str] | None, output: Path | None, unique_shot: bool = False,
    aoi_path: Path | None = None, allow_partial: bool = False, canopy_samples: bool = False,
) -> dict[str, object]:
    start_at, end_at = _time(start), _time(end)
    if start_at >= end_at:
        raise ValueError("Query start must be before end")
    years = list(range(start_at.year, (end_at - timedelta(microseconds=1)).year + 1))
    output_path = output.expanduser().resolve() if output else None
    if output_path and (
        output_path.exists()
        or output_path.with_suffix(output_path.suffix + ".manifest.json").exists()
    ):
        raise FileExistsError(f"Refusing to overwrite query output: {output_path}")
    config, collection_dir = read_collection(store, collection_id)
    product = str(config["product"])
    product_name = "GEDI" if product == "GEDI02_A" else product
    observation_key = "shot_number" if product == "GEDI02_A" else "observation_id"
    full_schema = collection_schema(list(config["product_fields"]), str(config["product_version"]), product)
    if canopy_samples and product != "GEDI02_A":
        raise ValueError("The canopy samples view applies only to GEDI02_A")
    standard_qa = STANDARD_QUALITY.get(product)
    requested_columns = list(columns or full_schema.names)
    if canopy_samples:
        if output_path is None or not unique_shot or quality != "standard" or columns is not None:
            raise ValueError("Canopy samples require an output, standard quality, unique shots and fixed columns")
        requested_columns = list(SAMPLE_INPUTS)
        requested_columns.extend(name for name in OPTIONAL_SAMPLE_INPUTS if name in full_schema.names)
    if len(requested_columns) != len(set(requested_columns)):
        raise ValueError("Output columns must be unique")
    if not canopy_samples and "geometry" not in requested_columns:
        raise ValueError("GeoParquet output must include geometry")
    unknown = sorted(set(requested_columns) - set(full_schema.names))
    if unknown:
        raise ValueError(f"Unknown output columns: {', '.join(unknown)}")
    required = {"observed_at", "longitude", "latitude"}
    if quality == "standard":
        if standard_qa is None:
            raise ValueError(f"No standard quality filter is defined for {product}; use --quality all")
        if missing_qa := sorted(set(standard_qa) - set(full_schema.names)):
            raise ValueError(f"This collection lacks {', '.join(missing_qa)}; use --quality all")
        required.update(standard_qa)
    if unique_shot and not canopy_samples:
        required |= set(full_schema.names)
    read_columns = sorted(required | (set(requested_columns) if output else set()))

    tile_geometries = read_geometries(collection_dir / "tiles.geojson")
    if tile_ids and aoi_path:
        raise ValueError("Choose either --tiles or --aoi for a spatial query")
    if tile_ids:
        missing = sorted(set(tile_ids) - set(tile_geometries))
        if missing:
            raise ValueError(f"Tiles are not part of this collection: {', '.join(missing)}")
        query_geometry = union_all([tile_geometries[tile_id] for tile_id in sorted(set(tile_ids))])
    else:
        management_aoi = read_geometries(collection_dir / "management_aoi.geojson")[collection_id]
        if aoi_path:
            payload = json.loads(aoi_path.expanduser().read_text(encoding="utf-8"))
            if payload.get("type") == "FeatureCollection":
                query_geometry = union_all([shape(feature["geometry"]) for feature in payload["features"]])
            elif payload.get("type") == "Feature":
                query_geometry = shape(payload["geometry"])
            else:
                query_geometry = shape(payload)
            if (
                query_geometry.geom_type not in {"Polygon", "MultiPolygon"}
                or query_geometry.is_empty
                or not query_geometry.is_valid
                or not management_aoi.covers(query_geometry)
            ):
                raise ValueError("Query AOI must be valid and fully inside this collection")
        else:
            query_geometry = management_aoi

    minx, miny, maxx, maxy = query_geometry.bounds
    files = active_files(
        store, collection_id, years, start=start_at.isoformat(), end=end_at.isoformat(),
        bbox=(minx, miny, maxx, maxy),
    )
    coverage = coverage_by_year(store, collection_id, years)
    unavailable_files = {
        (int(row["observation_year"]), source_id)
        for row in coverage for source_id in row["unavailable_source_table_ids"]
    }
    if (canopy_samples or product != "GEDI02_A") and config["backend"] == "earthdata":
        # Use current granules for NSIDC observations and GEDI training labels.
        # The original GEDI source-record view also exposes historical files.
        for row in coverage:
            if row["coverage_status"] not in {"not_scanned", "legacy_unverified"}:
                unavailable_files.update((int(row["observation_year"]), source_id) for source_id in
                                         [*row["historical_source_table_ids"], *row["stale_revision_source_ids"]])
    files = [
        row for row in files
        if (int(row["observation_year"]), row["source_table_id"]) not in unavailable_files
    ]
    incomplete_coverage = [
        row for row in coverage
        if row["coverage_status"] not in {
            "complete", "complete_with_historical_sources", "no_sources",
        } or row["unavailable_source_table_ids"]
    ]
    if output_path and incomplete_coverage and not allow_partial:
        years_with_gaps = [row["observation_year"] for row in incomplete_coverage]
        raise ValueError(
            f"Refusing to export incomplete {product_name} coverage for years {years_with_gaps}; "
            "rescan/sync these years or pass allow_partial=True"
        )
    missing_files = [row["path"] for row in files if not (store / row["path"]).is_file()]
    if missing_files:
        raise FileNotFoundError(f"Catalog references missing file: {missing_files[0]}")
    files_considered = len(files)
    row_count = 0
    invalid_height_count = 0
    source_record_count = 0
    unique_count = None
    temp_db_path: Path | None = None
    unique_db: sqlite3.Connection | None = None
    if unique_shot:
        scratch = output_path.parent if canopy_samples else store / ".query-state"
        scratch.mkdir(parents=True, exist_ok=True)
        temp_db_path = scratch / f"unique-{uuid.uuid4().hex}.sqlite"
        unique_db = sqlite3.connect(temp_db_path)
        unique_db.execute("PRAGMA temp_store=FILE")
        unique_db.execute(
            "CREATE TABLE unique_shots (shot_number TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, "
            "row_json TEXT NOT NULL, source_table_ids TEXT NOT NULL)"
        )
    output_schema = None
    writer = None
    temporary_output = None
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_output = output_path.with_suffix(output_path.suffix + ".partial")
        metadata = dict(full_schema.metadata or {})
        if unique_shot:
            projected = [field for field in full_schema if field.name in requested_columns and field.name != "source_table_id"]
            projected.append(pa.field("source_table_ids", pa.list_(pa.field("element", pa.string()))))
            exported_product_fields = [field.name for field in projected if field.name in config["product_fields"]]
        else:
            projected = [full_schema.field(name) for name in requested_columns]
            exported_product_fields = [field.name for field in projected if field.name in config["product_fields"]]
        metadata[b"gedi_grits:product_fields"] = json.dumps(
            exported_product_fields, separators=(",", ":")
        ).encode("utf-8")
        output_schema = SAMPLE_SCHEMA if canopy_samples else pa.schema(projected, metadata=metadata)
        writer = pq.ParquetWriter(temporary_output, output_schema, compression="zstd", version="2.6")

    try:
        data_filter = (
            (ds.field("observed_at") >= pa.scalar(start_at, type=full_schema.field("observed_at").type))
            & (ds.field("observed_at") < pa.scalar(end_at, type=full_schema.field("observed_at").type))
            & (ds.field("longitude") >= minx)
            & (ds.field("longitude") <= maxx)
            & (ds.field("latitude") >= miny)
            & (ds.field("latitude") <= maxy)
        )
        for file_row in files:
            dataset = ds.dataset(store / file_row["path"], format="parquet")
            scanner = dataset.scanner(columns=read_columns, filter=data_filter, batch_size=8192)
            for batch in scanner.to_batches():
                table = pa.Table.from_batches([batch])
                if not table.num_rows:
                    continue
                spatial = covers(query_geometry, points(table["longitude"].to_numpy(), table["latitude"].to_numpy()))
                table = table.filter(pa.array(spatial))
                if not table.num_rows:
                    continue
                source_record_count += table.num_rows
                if unique_db is None and quality == "standard":
                    table = table.filter(standard_quality_mask(table, standard_qa))
                    if not table.num_rows:
                        continue
                if unique_db is None:
                    row_count += table.num_rows
                    if writer:
                        writer.write_table(table.select(requested_columns), row_group_size=table.num_rows)
                    continue
                for row in table.to_pylist():
                    if row[observation_key] is None:
                        raise ValueError(f"{product} record has no {observation_key}")
                    shot = str(row[observation_key])
                    comparable = {key: _json_value(value) for key, value in row.items() if key != "source_table_id"}
                    fingerprint = hashlib.sha256(json.dumps(comparable, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                    stored_row = {key: _json_value(value) for key, value in row.items() if key != "source_table_id"}
                    found = unique_db.execute(
                        "SELECT fingerprint, row_json, source_table_ids FROM unique_shots WHERE shot_number=?", (shot,)
                    ).fetchone()
                    if found is None:
                        unique_db.execute(
                            "INSERT INTO unique_shots VALUES (?, ?, ?, ?)",
                            (shot, fingerprint, json.dumps(stored_row, separators=(",", ":")),
                             json.dumps([row["source_table_id"]], separators=(",", ":"))),
                        )
                    elif found[0] != fingerprint:
                        sources = sorted(set(json.loads(found[2])) | {row["source_table_id"]})
                        raise ValueError(
                            f"Conflicting {product_name} records for {observation_key}={shot}; sources={sources}"
                        )
                    else:
                        sources = set(json.loads(found[2]))
                        sources.add(row["source_table_id"])
                        unique_db.execute(
                            "UPDATE unique_shots SET source_table_ids=? WHERE shot_number=?",
                            (json.dumps(sorted(sources), separators=(",", ":")), shot),
                        )
        if unique_db is not None:
            unique_db.commit()
            unique_count = 0
            cursor = unique_db.execute("SELECT row_json, source_table_ids FROM unique_shots ORDER BY shot_number")
            while rows := cursor.fetchmany(1000):
                payload = []
                for row_json, sources in rows:
                    full_row = {key: _restore_json_value(value) for key, value in json.loads(row_json).items()}
                    if quality == "standard" and any(full_row[k] != v for k, v in standard_qa.items()):
                        continue
                    if canopy_samples:
                        height = full_row["rh98"]
                        if height is None or not math.isfinite(height) or height < 0:
                            invalid_height_count += 1
                            continue
                    row_count += 1
                    unique_count += 1
                    if writer:
                        source_ids = json.loads(sources)
                        if canopy_samples:
                            item = canopy_sample(full_row, source_ids, config)
                        else:
                            item = {key: full_row[key] for key in requested_columns if key != "source_table_id"}
                            item["source_table_ids"] = source_ids
                        payload.append(item)
                if writer and payload:
                    writer.write_table(pa.Table.from_pylist(payload, schema=output_schema))
        if writer:
            writer.close()
            writer = None
            parquet = pq.ParquetFile(temporary_output)
            try:
                if parquet.metadata.num_rows != row_count:
                    raise ValueError("Temporary query Parquet row count differs from the query count")
                if not parquet.schema_arrow.equals(output_schema, check_metadata=True):
                    raise ValueError("Temporary query Parquet schema differs from the requested output schema")
            finally:
                parquet.close()
            temporary_output.replace(output_path)
    except BaseException:
        if writer:
            try:
                writer.close()
            except Exception:
                pass
        if temporary_output:
            temporary_output.unlink(missing_ok=True)
        raise
    finally:
        if unique_db:
            unique_db.close()
        if temp_db_path:
            temp_db_path.unlink(missing_ok=True)

    report = {
        "collection_id": collection_id,
        "product": product,
        "product_version": config["product_version"],
        "backend": config["backend"],
        "start": start_at.isoformat(),
        "end": end_at.isoformat(),
        "mgrs_tiles": sorted(set(tile_ids)) if tile_ids else (None if aoi_path else sorted(config["mgrs_tiles"])),
        "query_aoi": str(aoi_path.expanduser().resolve()) if aoi_path else None,
        "query_geometry_sha256": hashlib.sha256(to_wkb(normalize(query_geometry))).hexdigest(),
        "quality": quality,
        "quality_equals": standard_qa if quality == "standard" else {},
        "record_mode": "unique_observations" if unique_shot else "source_records",
        "observation_key": observation_key,
        "n_unique_observations": unique_count,
        "n_records": row_count,
        "n_source_records": source_record_count,
        "uniqueness_checked": unique_shot,
        "files_considered": files_considered,
        "coverage_by_year": coverage,
        "allow_partial": allow_partial,
        "requested_columns": requested_columns,
        "output_columns": [field.name for field in output_schema] if output_schema else None,
        "output": str(output_path) if output_path else None,
    }
    if product == "GEDI02_A":
        if unique_shot:
            report["record_mode"] = "unique_shots"
        report["n_unique_shots"] = unique_count
    if canopy_samples:
        report.update({
            "view": "canopy_samples_v1", "height_metric": "rh98",
            "height_filter": "finite and >= 0 m", "n_invalid_height_after_qa": invalid_height_count,
            "uniqueness_compared_columns": sorted(set(read_columns) - {"source_table_id"}),
        })
    if output_path:
        report["output_sha256"] = _sha256_file(output_path)
        manifest = {
            **report,
            "created_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "collection_identity_sha256": config["identity_sha256"],
            "schema_version": config["schema_version"],
            "query_geometry_geojson": mapping(normalize(query_geometry)),
            "source_files": [
                {"path": row["path"], "sha256": row["sha256"], "generation": row["generation"],
                 "source_table_id": row["source_table_id"], "revision_id": row["revision_id"]}
                for row in files
            ],
        }
        output_path.with_suffix(output_path.suffix + ".manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return report


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

