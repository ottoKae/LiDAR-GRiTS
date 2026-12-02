"""Read current NASA partitions and coverage across missions for one management area."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from shapely import covers, normalize, points, to_wkb, union_all

from .catalog import active_files, coverage_by_year, list_collections
from .collection import DEFAULT_VERSIONS, MISSION_YEARS, read_collection, read_geometries
from .query import STANDARD_QUALITY, standard_quality_mask


def query_region(
    *, store: Path, tile_ids: list[str] | None = None, collection_id: str | None = None,
    years: list[int] | None = None,
) -> dict[str, object]:
    """Summarize each registered product/version separately; dates are UTC observation years."""
    if bool(tile_ids) == bool(collection_id):
        raise ValueError("Select either a collection or a non-empty list of tiles")
    current_year = datetime.now(timezone.utc).year
    if years is None:
        years = list(range(min(first for first, _ in MISSION_YEARS.values()), current_year + 1))
    elif not years or any(not 1 <= year <= 9999 for year in years):
        raise ValueError("Select one or more valid observation years")
    years = sorted(set(years))
    geometries = {}
    if collection_id:
        anchor, _ = read_collection(store, collection_id)
        wanted = sorted(anchor["mgrs_tiles"])
        geometry_hash = anchor["management_aoi_sha256"]
        configs = [c for c in list_collections(store) if c["management_aoi_sha256"] == geometry_hash]
    else:
        wanted = sorted(set(tile_ids))
        configs = list_collections(store, wanted)
        geometry_hash = None
        for config in configs:
            cid = config["collection_id"]
            if wanted == sorted(config["mgrs_tiles"]):
                candidate_hash = config["management_aoi_sha256"]
            else:
                tiles = read_geometries(store / "collections" / cid / "tiles.geojson")
                geometry = union_all([tiles[tile] for tile in wanted])
                candidate_hash = hashlib.sha256(to_wkb(normalize(geometry))).hexdigest()
                geometries[cid] = geometry
            if geometry_hash is not None and geometry_hash != candidate_hash:
                raise ValueError("Registered geometries differ for these tile IDs; select a collection")
            geometry_hash = candidate_hash

    result = []
    for product, version in DEFAULT_VERSIONS.items():
        matches = [c for c in configs if c["product"] == product and c["backend"] == "earthdata"
                   and c["product_version"] == version]
        first, last = MISSION_YEARS[product]
        eligible = [year for year in years if first <= year <= (last or current_year)]
        for config in matches or [None]:
            cid = config["collection_id"] if config else None
            key = "shot_number" if product == "GEDI02_A" else "observation_id"
            annual = {}
            files = defaultdict(list)
            fields = None
            if cid:
                registered, _ = read_collection(store, cid)
                fields = registered["product_fields"]
                annual = {r["observation_year"]: r for r in coverage_by_year(store, cid, eligible)}
                if eligible:
                    for file in active_files(store, cid, eligible):
                        files[int(file["observation_year"])].append(file)
            summaries = []
            for year in years:
                coverage = annual.get(year)
                summary = {
                    "year": year, "coverage_status": "not_scanned" if year in eligible else "outside_mission",
                    "source_tables": None, "cache_as_of": None, "resume_source_ids": [],
                    "files": [], "n_source_records": None, "unique_observations": None,
                }
                if coverage:
                    status = coverage["coverage_status"]
                    stale = set(coverage["stale_revision_source_ids"])
                    exclude = stale.union(coverage["unavailable_source_table_ids"])
                    if status not in {"not_scanned", "legacy_unverified"}:
                        exclude.update(coverage["historical_source_table_ids"])
                    current = [f for f in files[year] if f["source_table_id"] not in exclude]
                    summary.update(
                        coverage_status=status, source_tables=coverage["source_tables"],
                        cache_as_of=coverage["cache_as_of"],
                        resume_source_ids=sorted(stale.union(coverage["missing_source_table_ids"],
                                                             coverage["refresh_failed_source_table_ids"])),
                        files=[{k: f[k] for k in ("path", "source_table_id", "revision_id", "sha256")}
                               for f in current],
                    )
                    if current or status not in {"not_scanned", "legacy_unverified"}:
                        qa = {"ATL08": "can_quality_score", "GLAH14": "elev_use_flg"}.get(product)
                        standard = STANDARD_QUALITY.get(product)
                        if standard and not set(standard).issubset(fields):
                            standard = None
                        rows, distinct, histogram, passed = _count_observations(
                            store, current, key, geometries.get(cid), qa if qa in fields else None, standard,
                        )
                        summary.update(n_source_records=rows, unique_observations=distinct)
                        if standard:
                            summary["standard_quality"] = {"equals": standard, "passing_source_records": passed}
                        if qa in fields:
                            summary["native_quality"] = {
                                "field": qa, "valid_source_records": sum(histogram.values()),
                                "missing_source_records": rows - sum(histogram.values()),
                                "source_records_by_value": dict(sorted(histogram.items())),
                            }
                summaries.append(summary)
            result.append({
                "product": product, "product_version": version, "collection_id": cid,
                "observation_unit": {"GEDI02_A": "footprint", "ATL08": "100 m land segment",
                                     "GLAH14": "40 Hz shot"}[product],
                "observation_key": key, "product_fields": fields,
                "coverage_mgrs_tiles": config["mgrs_tiles"] if config else None, "years": summaries,
            })
    return {"backend": "earthdata", "mgrs_tiles": wanted, "management_aoi_sha256": geometry_hash,
            "products": result}


def _count_observations(store, files, key, geometry, qa, standard):
    # The store already clips full-management shards; a tile subset needs its own point-in-polygon test.
    columns = [key] if geometry is None else [key, "longitude", "latitude"]
    if qa is not None:
        columns.append(qa)
    if standard:
        columns.extend(name for name in standard if name not in columns)
    keys = []
    rows = 0
    histogram = Counter()
    passed = 0
    for file in files:
        with pq.ParquetFile(store / file["path"]) as parquet:
            for batch in parquet.iter_batches(columns=columns):
                if geometry is not None:
                    inside = covers(geometry, points(batch.column(1).to_numpy(), batch.column(2).to_numpy()))
                    batch = batch.filter(pa.array(inside))
                ids = batch.column(0)
                if ids.null_count:
                    raise ValueError(f"Missing observation identifier {key} in {file['path']}")
                rows += len(ids)
                if len(ids):
                    keys.append(ids)
                if standard:
                    passed += pc.sum(standard_quality_mask(batch, standard)).as_py() or 0
                if qa is not None:
                    for item in pc.value_counts(batch.column(qa)).to_pylist():
                        if item["values"] is not None:
                            histogram[item["values"]] += item["counts"]
    unique = pc.count_distinct(pa.chunked_array(keys)).as_py() if keys else 0
    return rows, unique, histogram, passed
