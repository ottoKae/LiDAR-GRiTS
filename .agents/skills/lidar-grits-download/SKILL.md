---
name: lidar-grits-download
description: Use LiDAR-GRiTS to plan, download, store, resume or query NASA GEDI, ICESat-2 and ICESat observations by MGRS tile and year. 适用于星载激光数据下载、归档、续跑和覆盖查询。
---

# Download and manage NASA lidar observations

Use the installed `lidar-grits` CLI in the environment that can access the requested store. The [README](../../../README.md#download-resume-and-query) has working PowerShell examples. When the user asks for a download, carry it through validation. A plan-only request ends after discovery. A local coverage question goes directly to `query-region`.

## Resolve the request

- Reuse the user's store and pass the same `--store` to every command. For a new archive with no location specified, use the README's sibling directory `../lidar-grits-data`, resolved from the checkout root, and tell the user where it is. For an existing archive of unknown location, locate it or ask. Keep credentials, plans, logs, exports and data outside the source checkout.
- Identify the tiles and the reference grid. The bundled `examples/49QHE.parquet` covers only 49QHE. Other tiles need a matching GeoParquet grid with `mgrs_tile_id` and polygon geometry. For a place name, use an established boundary and grid or clarify the intended extent. Registered collections can be reused without the original grid.
- Map each requested mission to its NASA product and time range. Defaults are GEDI → `GEDI02_A` V003 (from 2019), ICESat-2 → `ATL08` V007 (from 2018), and ICESat/GLAS → `GLAH14` V034 (2003–2009). Use the years requested for **each** product. Use `--all-years` only for an explicit full-history request. Report out-of-mission years separately. For acquisition, “all observations” retains the supported fields for in-area records, including low-quality ones.

## Use the CLI

1. **Find or create the collection.** Run `lidar-grits collection list --tiles … --store …` on an existing store. The list also returns collections covering a larger area. For acquisition, match the exact tile set, Earthdata backend, product, version and intended grid/fields. Inspect `collections/<collection_id>/collection.json` if needed. For a new collection use `collection create --name … --mgrs-grid … --tiles … --product … --store …` and take `collection_id` from its JSON. Use one collection per product in the same store.
2. **Discover or resume.** For new discovery run `lidar-grits plan --collection … --years … --output … --store …`. Replace `--years …` with `--all-years` for full history. Choose a fresh plan path under the private store's `plans/` directory for each collection and discovery. The plan records candidate granules by year and updates the local scan catalog. For a resume request, use the saved plan matching the collection and years. The CLI also saves a copy in the run directory. Replan when the user wants updated coverage or NASA reports a revised or withdrawn granule.
3. **Download.** Run `lidar-grits sync --plan … --store …`. NASA discovery is public. Fetching observations needs Earthdata Login configured for the executing environment. Use existing credentials through `earthaccess`. If login fails, point to the README's authentication instructions without asking the user to paste secrets. Read the JSON on stdout and monitor progress on stderr. On a recoverable interruption rerun the same plan. The CLI reuses completed granules of the same revision. Leave `--refresh` off for normal resumes. If the same error persists, report the cause and plan location.
4. **Verify and report.** Run `lidar-grits validate --collection … --years … --deep --duplicates --store …` for the actual years in each plan. Check the exit code, `status`, `errors` and incomplete years. Then run `lidar-grits query-region --tiles … --years … --store …` for the union of the requested years (or `--all-years` for a history query). This regional summary covers the three default NASA versions. For a specific nondefault version, use that collection's `status` and `query --unique-observation` for the requested UTC intervals.

Report the store and saved plans, then one row per requested collection/product and year with the actual coverage state, unique observation count and unit. Distinguish a verified zero from an unknown count (`null`), partial coverage and `outside_mission`. Overlapping collections can count the same records. Use `written_parquet_bytes` for new archive bytes. NASA transfer bytes can be unknown.

The store holds annual GeoParquet files indexed by `catalog.sqlite`. Read active records through `query`, using inclusive UTC start and exclusive end. Export only when requested. The `samples` command produces quality-filtered, deduplicated GEDI RH98 points. Keep the three products' heights and observation units distinct.
