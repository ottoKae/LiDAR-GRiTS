from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pyarrow.parquet as pq
from pyproj import CRS, Transformer
from shapely import from_wkb, normalize, to_wkb, union_all
from shapely.geometry import mapping, shape
from shapely.ops import transform

from .schema import DEFAULT_PRODUCT_FIELDS, SCHEMA_VERSION, collection_schema, product_field_type


PRODUCT = "GEDI02_A"
VERSION = "002"
INDEX_ID = "LARSE/GEDI/GEDI02_A_002_INDEX"


MISSION_YEARS = {"GEDI02_A": (2019, None), "ATL08": (2018, None), "GLAH14": (2003, 2009)}
DEFAULT_VERSIONS = {"GEDI02_A": "003", "ATL08": "007", "GLAH14": "034"}


def _grid_geometry_column(table: pq.ParquetFile) -> tuple[str, CRS]:
    metadata = json.loads(table.schema_arrow.metadata[b"geo"].decode("utf-8"))
    column = metadata["primary_column"]
    column_metadata = metadata["columns"][column]
    if "crs" not in column_metadata:
        crs = CRS.from_user_input("OGC:CRS84")
    elif column_metadata["crs"] is None:
        raise ValueError(f"MGRS reference GeoParquet has unknown CRS for {column!r}")
    elif isinstance(column_metadata["crs"], dict):
        crs = CRS.from_json_dict(column_metadata["crs"])
    else:
        crs = CRS.from_user_input(column_metadata["crs"])
    return column, crs


def create_collection(
    *, name: str, mgrs_grid: Path, tile_ids: list[str], store: Path,
    product_fields: list[str] | None = None, backend: str = "earthdata",
    version: str | None = None, product: str = PRODUCT,
) -> dict[str, object]:
    if backend not in {"earthdata", "earth-engine"}:
        raise ValueError(f"Unsupported backend: {backend}")
    if product not in DEFAULT_VERSIONS:
        raise ValueError(f"Unsupported product: {product}")
    version = version or (DEFAULT_VERSIONS[product] if backend == "earthdata" else VERSION)
    if backend == "earth-engine" and (product != PRODUCT or version != VERSION):
        raise ValueError("The Earth Engine adapter supports GEDI02_A.002")
    if not tile_ids or len(tile_ids) != len(set(tile_ids)):
        raise ValueError("Provide a non-empty list of unique MGRS tile IDs")
    if product == PRODUCT:
        defaults = DEFAULT_PRODUCT_FIELDS
        required = {"shot_number", "delta_time"}
        time_origin = "2018-01-01T00:00:00Z"
        provider = "LPCLOUD"
    else:
        from .nsidc_products import DEFAULT_FIELDS, TIME_ORIGINS

        if version != DEFAULT_VERSIONS[product]:
            raise ValueError(f"Supported {product} version: {DEFAULT_VERSIONS[product]}")
        defaults = DEFAULT_FIELDS[product]
        required = {"observation_id"}
        time_origin = TIME_ORIGINS[product]
        provider = "NSIDC_CPRD"
    requested_fields = set(product_fields or defaults)
    fields = [field for field in defaults if field in requested_fields]
    fields.extend(sorted(requested_fields - set(defaults)))
    if not required.issubset(fields):
        raise ValueError(f"The collection schema must include {' and '.join(sorted(required))}")
    for field in fields:
        product_field_type(field, product)
    if product == PRODUCT and backend == "earthdata":
        from .nasa_gedi import validate_fields
        validate_fields(version, fields)

    grid_path = mgrs_grid.expanduser().resolve(strict=True)
    parquet = pq.ParquetFile(grid_path)
    geometry_column, source_crs = _grid_geometry_column(parquet)
    if "mgrs_tile_id" not in parquet.schema_arrow.names:
        raise ValueError("MGRS reference GeoParquet has no mgrs_tile_id column")
    table = parquet.read(columns=["mgrs_tile_id", geometry_column])
    ids = table.column("mgrs_tile_id").to_pylist()
    geometries = table.column(geometry_column).to_pylist()
    wanted = set(tile_ids)
    selected = {}
    to_wgs84 = Transformer.from_crs(source_crs, CRS.from_user_input("OGC:CRS84"), always_xy=True).transform
    for tile_id, raw_geometry in zip(ids, geometries, strict=True):
        if tile_id not in wanted:
            continue
        geom = from_wkb(bytes(raw_geometry))
        geom = transform(to_wgs84, geom)
        if geom.is_empty or not geom.is_valid:
            raise ValueError(f"MGRS tile {tile_id} has an empty or invalid geometry")
        selected[tile_id] = geom
    missing = sorted(wanted - set(selected))
    if missing:
        raise ValueError(f"MGRS reference has no geometry for: {', '.join(missing)}")

    ordered_ids = sorted(selected)
    aoi = union_all([selected[tile_id] for tile_id in ordered_ids])
    if aoi.is_empty or not aoi.is_valid:
        raise ValueError("Selected MGRS tile union is empty or invalid")
    identity = {
        "backend": backend,
        "product": product,
        "product_version": version,
        "schema_version": SCHEMA_VERSION,
        "product_fields": [
            {"name": field, "type": str(product_field_type(field, product))} for field in fields
        ],
        "time_origin": time_origin,
        "geometry_crs": "OGC:CRS84",
        "boundary_interpretation": "planar_lon_lat",
        "tiles": [
            {"tile_id": tile_id, "geometry_sha256": hashlib.sha256(to_wkb(normalize(selected[tile_id]))).hexdigest()}
            for tile_id in ordered_ids
        ],
    }
    identity_hash = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    collection_id = f"{product.lower().replace('_', '-')}-{identity_hash[:16]}"
    collection_dir = store.expanduser().resolve() / "collections" / collection_id
    config = {
        "collection_id": collection_id,
        "name": name,
        "backend": backend,
        "product": product,
        "product_version": version,
        "index_id": f"CMR:{provider}/{product}.{version}" if backend == "earthdata" else INDEX_ID,
        "product_fields": fields,
        "schema_version": SCHEMA_VERSION,
        "time_origin": time_origin,
        "geometry_crs": "OGC:CRS84",
        "mgrs_tiles": ordered_ids,
        "mgrs_grid_source": str(grid_path),
        "mgrs_grid_sha256": _sha256_file(grid_path),
        "identity_sha256": identity_hash,
        "management_aoi_sha256": hashlib.sha256(to_wkb(normalize(aoi))).hexdigest(),
    }
    if collection_dir.exists():
        existing = json.loads((collection_dir / "collection.json").read_text(encoding="utf-8"))
        if existing["identity_sha256"] != identity_hash:
            raise FileExistsError(f"Collection ID collision: {collection_id}")
        existing["name"] = name
        (collection_dir / "collection.json").write_text(
            json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        from .catalog import register_collection

        register_collection(store.expanduser().resolve(), existing)
        return existing

    collection_dir.mkdir(parents=True)
    _write_geojson(collection_dir / "tiles.geojson", [
        {"type": "Feature", "id": tile_id, "properties": {"mgrs_tile_id": tile_id},
         "geometry": mapping(selected[tile_id])}
        for tile_id in ordered_ids
    ])
    _write_geojson(collection_dir / "management_aoi.geojson", [
        {"type": "Feature", "properties": {"collection_id": collection_id}, "geometry": mapping(aoi)}
    ])
    (collection_dir / "schema.json").write_text(
        json.dumps({"schema_version": SCHEMA_VERSION, "product_fields": fields,
                    "arrow_schema": str(collection_schema(fields, version, product))}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (collection_dir / "collection.json").write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    from .catalog import register_collection

    register_collection(store.expanduser().resolve(), config)
    return config


def _write_geojson(path: Path, features: list[dict[str, object]]) -> None:
    path.write_text(json.dumps({"type": "FeatureCollection", "features": features}, separators=(",", ":")), encoding="utf-8")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_collection(store: Path, collection_id: str) -> tuple[dict[str, object], Path]:
    path = store.expanduser().resolve() / "collections" / collection_id
    config = json.loads((path / "collection.json").read_text(encoding="utf-8"))
    if config["collection_id"] != collection_id:
        raise ValueError("Collection directory and metadata ID differ")
    return config, path


def read_geometries(path: Path) -> dict[str, object]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    return {
        str(feature["properties"].get("mgrs_tile_id", feature["properties"].get("collection_id"))):
        shape(feature["geometry"])
        for feature in payload["features"]
    }

