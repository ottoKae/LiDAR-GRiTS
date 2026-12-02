from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .catalog import list_collections, status_by_year
from .collection import DEFAULT_VERSIONS, create_collection
from .query import query
from .sync import make_plan, sync_plan
from .validate import validate


def _parser() -> argparse.ArgumentParser:
    prog = "gedi-grits" if Path(sys.argv[0]).stem.lower() == "gedi-grits" else "lidar-grits"
    parser = argparse.ArgumentParser(prog=prog, description="Manage NASA lidar observations by MGRS area and year")
    commands = parser.add_subparsers(dest="command", required=True)

    collection = commands.add_parser("collection", help="Create a fixed MGRS management collection")
    collection_commands = collection.add_subparsers(dest="collection_command", required=True)
    create = collection_commands.add_parser("create")
    create.add_argument("--name", required=True)
    create.add_argument("--mgrs-grid", type=Path, required=True, help="GeoParquet with mgrs_tile_id and tile polygons")
    create.add_argument("--tiles", nargs="+", required=True, help="MGRS tile IDs from the selected reference grid")
    create.add_argument("--product", choices=tuple(DEFAULT_VERSIONS), default="GEDI02_A")
    create.add_argument("--fields", nargs="+", help="Fields from the selected product schema")
    create.add_argument("--backend", choices=("earthdata", "earth-engine"), default="earthdata")
    create.add_argument("--version", help="NASA defaults: GEDI02_A 003, ATL08 007, GLAH14 034")
    create.add_argument("--store", type=Path, required=True)
    collections = collection_commands.add_parser("list", help="Find stored products covering the requested tiles")
    collections.add_argument("--store", type=Path, required=True)
    collections.add_argument("--tiles", nargs="+")

    plan = commands.add_parser("plan", help="Discover source granules or tables for selected years")
    plan.add_argument("--collection", required=True)
    period = plan.add_mutually_exclusive_group(required=True)
    period.add_argument("--years", nargs="+", type=int)
    period.add_argument("--all-years", action="store_true", help="Discover each year covered by the selected mission")
    plan.add_argument("--store", type=Path, required=True)
    plan.add_argument("--output", type=Path, required=True)
    plan.add_argument("--project", help="Earth Engine quota project for Earth Engine collections")
    plan.add_argument("--auth-source", choices=("auto", "earthengine", "adc"), default="auto",
                      help="Earth Engine credential source. NASA discovery uses public CMR.")

    sync = commands.add_parser("sync", help="Download or resume the tasks in a saved plan")
    sync.add_argument("--plan", type=Path, required=True)
    sync.add_argument("--store", type=Path, required=True)
    sync.add_argument("--project", help="Earth Engine quota project for Earth Engine collections")
    sync.add_argument("--auth-source", choices=("auto", "earthengine", "adc"), default="auto",
                      help="Earth Engine credential source. NASA uses the configured Earthdata Login.")
    sync.add_argument("--refresh", action="store_true", help="Create a new generation for completed source tasks")
    sync.add_argument("--workers", type=int, default=1, help="Concurrent NASA granules to sync (default: 1)")
    sync.add_argument("--harmony-jobs", type=Path,
                      help="Reuse completed NASA subsets from a JSON map of granule concept IDs to Harmony job IDs")

    query_cmd = commands.add_parser("query", help="Filter stored records locally and optionally export GeoParquet")
    samples = commands.add_parser("samples", help="Export unique GEDI RH98 labels as an AEF point Parquet")
    for cmd in (query_cmd, samples):
        cmd.add_argument("--collection", required=True)
        cmd.add_argument("--start", required=True, help="UTC date/time, inclusive")
        cmd.add_argument("--end", required=True, help="UTC date/time, exclusive")
        cmd.add_argument("--tiles", nargs="+", help="Optional MGRS subset of this collection")
        cmd.add_argument("--aoi", type=Path, help="Optional local GeoJSON polygon inside the management area")
        cmd.add_argument("--output", type=Path, required=cmd is samples)
        cmd.add_argument("--allow-partial", action="store_true",
                         help="Export despite incomplete, unverified, or unavailable annual coverage")
        cmd.add_argument("--store", type=Path, required=True)
    query_cmd.add_argument("--quality", choices=("all", "standard"), default="all")
    query_cmd.add_argument("--columns", nargs="+")
    query_cmd.add_argument("--unique-observation", "--unique-shot", dest="unique_shot", action="store_true")

    region = commands.add_parser("query-region", help="Count local NASA observations by product, year and coverage")
    area = region.add_mutually_exclusive_group(required=True)
    area.add_argument("--tiles", nargs="+")
    area.add_argument("--collection", help="Use the fixed management area of this collection")
    region_period = region.add_mutually_exclusive_group(required=True)
    region_period.add_argument("--years", type=int, nargs="+")
    region_period.add_argument("--all-years", action="store_true")
    region.add_argument("--store", type=Path, required=True)

    status = commands.add_parser("status", help="Show task state by observation year")
    status.add_argument("--collection", required=True)
    status.add_argument("--store", type=Path, required=True)

    check = commands.add_parser("validate", help="Check active files and task state")
    check.add_argument("--collection", required=True)
    check.add_argument("--years", nargs="+", type=int)
    check.add_argument("--deep", action="store_true", help="Recompute every active file SHA-256")
    check.add_argument("--duplicates", action="store_true", help="Scan for repeated shots and value conflicts")
    check.add_argument("--store", type=Path, required=True)
    return parser


def main() -> int:
    parser = _parser()
    args = parser.parse_args()
    try:
        if args.command == "collection" and args.collection_command == "list":
            result = list_collections(args.store, args.tiles)
        elif args.command == "collection":
            result = create_collection(
                name=args.name, mgrs_grid=args.mgrs_grid, tile_ids=args.tiles,
                product_fields=args.fields, store=args.store, backend=args.backend, version=args.version, product=args.product,
            )
        elif args.command == "plan":
            result = make_plan(
                store=args.store, collection_id=args.collection, years=args.years,
                output=args.output, project=args.project, auth_source=args.auth_source,
            )
        elif args.command == "sync":
            result = sync_plan(
                store=args.store, plan_path=args.plan, project=args.project,
                auth_source=args.auth_source, refresh=args.refresh, workers=args.workers, harmony_jobs=args.harmony_jobs,
                progress=lambda message: print(message, file=sys.stderr, flush=True),
            )
        elif args.command in {"query", "samples"}:
            samples = args.command == "samples"
            result = query(
                store=args.store, collection_id=args.collection, start=args.start, end=args.end,
                tile_ids=args.tiles, quality="standard" if samples else args.quality,
                columns=None if samples else args.columns, output=args.output,
                unique_shot=samples or args.unique_shot, aoi_path=args.aoi,
                allow_partial=args.allow_partial, canopy_samples=samples,
            )
        elif args.command == "query-region":
            from .area_query import query_region

            result = query_region(store=args.store, collection_id=args.collection, tile_ids=args.tiles, years=args.years)
        elif args.command == "status":
            years = [dict(row) for row in status_by_year(args.store, args.collection)]
            result = years or {
                "collection_id": args.collection,
                "coverage_status": "not_scanned",
                "years": [],
            }
        else:
            result = validate(
                store=args.store, collection_id=args.collection, deep=args.deep, duplicates=args.duplicates, years=args.years
            )
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        if args.command == "validate" and result["status"] != "complete":
            return 1
        if args.command == "sync" and result["failed_tasks"]:
            return 1
        return 0
    except Exception as exc:
        print(f"{parser.prog}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

