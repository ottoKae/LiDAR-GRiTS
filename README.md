# LiDAR-GRiTS

English | [简体中文](README.zh-CN.md)

LiDAR-GRiTS discovers, downloads and queries NASA spaceborne lidar observations for a fixed set of MGRS tiles. Select individual years or a product’s full history. Each product retains its native measurements, observation identifiers and quality flags.

| Mission and default NASA product | Observation stored | Meaning of the height field |
|---|---|---|
| GEDI · [GEDI02_A V003](https://data.nasa.gov/dataset/gedi-l2a-elevation-and-height-metrics-data-global-footprint-level-v003) | Laser footprint | `rh98` is the 98th percentile relative height of the waveform above the detected ground, in metres. V002 is also supported. |
| ICESat-2 · [ATL08 V007](https://nsidc.org/data/atl08/versions/7) | Nominal 100 m along-track land segment | `h_canopy` estimates canopy height above local terrain. `h_te_best_fit` gives terrain elevation above the WGS84 ellipsoid. |
| ICESat / GLAS · [GLAH14 V034](https://nsidc.org/data/glah14/versions/34) | 40 Hz land-surface laser shot | `d_elev` gives surface elevation above the TOPEX/Poseidon ellipsoid. Estimating canopy height requires a separate ground reference. |

### Quick start

Use Python 3.10 or later. These PowerShell commands create and list a local GEDI collection using the included [49QHE example grid](examples/49QHE.parquet). After installation this step runs offline.

```powershell
git clone https://github.com/ottoKae/LiDAR-GRiTS.git
cd LiDAR-GRiTS
python -m pip install .
$grid = './examples/49QHE.parquet'
$store = '../lidar-grits-data'
$gedi = lidar-grits collection create --name 49qhe-gedi --mgrs-grid $grid --tiles 49QHE --store $store | ConvertFrom-Json
lidar-grits collection list --tiles 49QHE --store $store
```

The result includes a `collection_id`. To manage another area, provide a GeoParquet grid with a `mgrs_tile_id` column and tile polygons, then pass one or more IDs to `--tiles`. Their union defines the collection boundary. Existing GEDI-GRiTS users can keep using the `gedi-grits` command and existing stores. When migrating a Python environment, uninstall the old distribution with `python -m pip uninstall gedi-grits` before installing this one. Both distributions install the same Python import package.

### Download, resume and query

NASA Common Metadata Repository discovery is public. For downloads configure Earthdata Login through `earthaccess` using an environment credential or netrc. Keep credentials outside the repository. [Earthdata Login](https://urs.earthdata.nasa.gov/) · [earthaccess authentication](https://earthaccess.readthedocs.io/en/stable/user/explanation/authenticate/)

```powershell
$plan = Join-Path $store 'gedi-2021.json'
lidar-grits plan --collection $gedi.collection_id --years 2021 --output $plan --store $store
lidar-grits sync --plan $plan --store $store
lidar-grits status --collection $gedi.collection_id --store $store
lidar-grits validate --collection $gedi.collection_id --years 2021 --deep --duplicates --store $store
lidar-grits query --collection $gedi.collection_id --start 2021-01-01 --end 2022-01-01 --unique-observation --store $store
```

Use `--years 2021 2024` for selected years or `--all-years` for mission history. To resume, rerun `sync` on the saved plan. Completed granules of the same revision are reused. Rerun `plan` to discover new or revised granules. NASA sync processes one granule at a time by default and accepts `--workers 4` for parallel downloads.

Create the other two collections on the same grid. The following example selects 2021 for ATL08 and 2006 for GLAH14, which operated from 2003 to 2009.

```powershell
$atl = lidar-grits collection create --name 49qhe-atl08 --mgrs-grid $grid --tiles 49QHE --product ATL08 --store $store | ConvertFrom-Json
$glas = lidar-grits collection create --name 49qhe-glah14 --mgrs-grid $grid --tiles 49QHE --product GLAH14 --store $store | ConvertFrom-Json
$atlPlan = Join-Path $store 'atl08-2021.json'
$glasPlan = Join-Path $store 'glah14-2006.json'
lidar-grits plan --collection $atl.collection_id --years 2021 --output $atlPlan --store $store
lidar-grits plan --collection $glas.collection_id --years 2006 --output $glasPlan --store $store
lidar-grits sync --plan $atlPlan --store $store
lidar-grits sync --plan $glasPlan --store $store
lidar-grits query-region --tiles 49QHE --years 2006 2021 --store $store
```

### Archive and local access

- **Coverage.** `query-region` reads the local catalog for all three default NASA product versions. It reports coverage status, source granules, active files, unique in-area observations and available quality counts by UTC observation year. Unscanned years, partial downloads, completed empty years and dates outside a mission have distinct states.
- **Storage.** GeoParquet partitions live under `data/<product>/<version>/<collection_id>/year=YYYY/` inside the store. Read active partitions through the CLI or `catalog.sqlite` to avoid counting superseded revisions. The archive keeps the selected fields for in-area observations, including low-quality records. Original granules can be retrieved from NASA when needed.
- **Queries.** `query` uses an inclusive UTC start and exclusive end. Add `--output result.parquet` to export, `--tiles` or `--aoi polygon.geojson` to narrow the area. Incomplete coverage requires an explicit `--allow-partial` for export. GEDI `samples` exports unique, quality-filtered RH98 points for downstream workflows. For ATL08, inspect the native canopy and terrain quality scores for the intended analysis.

### Verified tile-years

These full-year runs used the 49QHE management area. The granule counts include candidates whose bounding boxes intersected the tile but contributed zero in-area observations. [NASA discovery snapshot](docs/evidence/49QHE-three-mission-cmr.json) · [Local archive counts](docs/evidence/49QHE-three-mission-archive.json)

| Product | UTC year | Granules processed (empty in tile) | Unique in-area observations | Quality or height count |
|---|---:|---:|---:|---|
| GEDI02_A V003 | 2021 | 66 (3) | 673,090 footprints | 244,036 with `quality_flag=1` and `degrade_flag=0` |
| ATL08 V007 | 2021 | 35 (9) | 56,003 segments | 13,488 with finite `h_canopy` |
| GLAH14 V034 | 2006 | 9 (3) | 1,676 shots | 1,676 with `elev_use_flg=0` |

Repeating the saved plans reused all 110 partitions and wrote zero new observation data bytes. Independent spot checks against native NASA HDF5 granules matched 17,288 GEDI shot IDs and quality flags, 270 ATL08 segments and 58 GLAH14 shots.
