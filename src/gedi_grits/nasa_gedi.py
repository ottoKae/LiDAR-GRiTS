"""NASA LP DAAC GEDI02_A V002/V003 granules and native footprint observations."""
from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from http.client import IncompleteRead
import json
from pathlib import Path
import re
import ssl
from tempfile import TemporaryFile
import time
from typing import Any, BinaryIO
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request, urlopen

import numpy as np
import requests
from shapely import intersects_xy, prepare
from shapely.geometry import shape

from .ee_source import _geometry, _year_delta_seconds


_CMR = "https://cmr.earthdata.nasa.gov/search/granules.umm_json"
_HARMONY = "https://harmony.earthdata.nasa.gov"
_LAND_COVER = {
    "landsat_treecover", "landsat_water_persistence", "leaf_off_flag", "modis_nonvegetated",
    "modis_nonvegetated_sd", "modis_treecover", "modis_treecover_sd", "pft_class",
    "region_class", "urban_focal_window_size", "urban_proportion",
}
_GEOLOCATION = {"local_beam_elevation", "local_beam_azimuth"}
_V002_PHENOLOGY = {"leaf_off_doy", "leaf_on_cycle", "leaf_on_doy"}
_DIRECT = {
    "beam", "delta_time", "degrade_flag", "digital_elevation_model", "digital_elevation_model_srtm",
    "elev_highestreturn", "elev_lowestmode", "elevation_bias_flag", "energy_total",
    "lat_highestreturn", "lon_highestreturn", "num_detectedmodes", "quality_flag",
    "selected_algorithm", "selected_mode", "selected_mode_flag", "sensitivity", "shot_number",
    "solar_azimuth", "solar_elevation", "surface_flag",
}
_RH = {f"rh{i}": i for i in range(101)}


def validate_fields(version: str, fields: list[str]) -> None:
    if version not in {"002", "003"}:
        raise ValueError("NASA GEDI02_A supports versions 002 and 003")
    version_fields = _V002_PHENOLOGY if version == "002" else _GEOLOCATION
    unknown = set(fields) - _DIRECT - _LAND_COVER - version_fields - _RH.keys() - {"orbit_number"}
    if unknown:
        raise ValueError(f"Unsupported NASA GEDI02_A field(s): {', '.join(sorted(unknown))}")


def discover_granules(version: str, aoi_geojson: dict, year: int) -> list[dict[str, Any]]:
    validate_fields(version, [])
    bounds = shape(_geometry(aoi_geojson)).bounds
    params = {
        "provider": "LPCLOUD", "short_name": "GEDI02_A", "version": version,
        "bounding_box": ",".join(map(str, bounds)), "page_size": 1000,
        "temporal": f"{year:04d}-01-01T00:00:00Z,{year:04d}-12-31T23:59:59.999999Z",
    }
    tasks = []
    after = None
    while True:
        result, next_after = _cmr(params, after)
        tasks.extend(_task(item, version) for item in result["items"])
        if len(tasks) == result["hits"]:
            return sorted(tasks, key=lambda task: task["source_table_id"])
        if not next_after or next_after == after or not result["items"]:
            raise RuntimeError("Incomplete NASA CMR result set; repeat the discovery")
        after = next_after


def _cmr(params: dict, after: str | None = None) -> tuple[dict, str | None]:
    headers = {"CMR-Search-After": after} if after else {}
    request = Request(f"{_CMR}?{urlencode(params)}", headers=headers)

    def read_page():
        with urlopen(request, timeout=90) as response:
            return json.load(response), response.headers.get("CMR-Search-After")

    return _retry_connection(read_page, retry_gateway=True)


def _retry_connection(operation, *args, retry_gateway=False, **kwargs):
    for attempt in range(3):
        try:
            return operation(*args, **kwargs)
        except (OSError, IncompleteRead) as exc:
            cause = exc.reason if isinstance(exc, URLError) else exc
            if isinstance(exc, (HTTPError, requests.HTTPError)):
                status = exc.code if isinstance(exc, HTTPError) else getattr(exc.response, "status_code", None)
                transient = retry_gateway and status in (502, 503, 504)
            elif isinstance(cause, (ssl.SSLError, requests.exceptions.SSLError)):
                detail = str(cause)
                transient = (isinstance(cause, ssl.SSLEOFError) or "UNEXPECTED_EOF_WHILE_READING" in detail
                             or "EOF occurred in violation of protocol" in detail)
            else:
                transient = isinstance(cause, (ConnectionError, TimeoutError, IncompleteRead,
                                               requests.ConnectionError, requests.Timeout,
                                               requests.exceptions.ChunkedEncodingError))
            if not transient or attempt == 2:
                raise
            time.sleep(2 ** attempt)


def _task(item: dict, version: str) -> dict[str, Any]:
    meta, umm = item["meta"], item["umm"]
    name = umm["GranuleUR"].removesuffix(".h5")
    filename = name + ".h5"
    url = next((
        link["URL"] for link in umm["RelatedUrls"]
        if link["Type"] == "GET DATA" and link["URL"].startswith("https://")
        and urlsplit(link["URL"]).path.endswith("/" + filename)
    ), None)
    if not name.startswith("GEDI02_A_") or not name.endswith("_V" + version) or not url:
        raise ValueError(f"CMR returned an unexpected GEDI02_A V{version} granule: {name}")
    parts = urlsplit(url)
    if parts.netloc != "data.lpdaac.earthdatacloud.nasa.gov" or parts.query or parts.fragment:
        raise ValueError(f"Expected an official LP DAAC download URL for {name}")
    times = umm["TemporalExtent"]["RangeDateTime"]
    files = umm.get("DataGranule", {}).get("ArchiveAndDistributionInformation", [])
    return {
        "source_table_id": name, "granule_ur": umm["GranuleUR"], "product_version": version, "url": url,
        "concept_id": meta["concept-id"], "revision_id": meta["revision-id"],
        "collection_concept_id": meta["collection-concept-id"],
        "size_bytes": next((f.get("SizeInBytes") for f in files if f["Name"] == filename), None),
        "estimated_size_mb": next((f["Size"] for f in files if f.get("SizeUnit") == "MB"), None),
        "time_start": times["BeginningDateTime"], "time_end": times["EndingDateTime"],
    }


def authenticated_session():
    """Authenticate with configured credentials, without interactive prompts."""
    import earthaccess
    from earthaccess.exceptions import LoginStrategyUnavailable

    for strategy in ("environment", "netrc"):
        try:
            auth = _retry_connection(earthaccess.login, strategy=strategy)
        except LoginStrategyUnavailable:
            continue
        if auth.authenticated:
            return _retry_connection(earthaccess.get_requests_https_session)
    raise RuntimeError("Set EARTHDATA_TOKEN, Earthdata username/password, or Earthdata netrc credentials")


def granule_pages(
    task: dict, aoi_geojson: dict, year: int, product_fields: list[str], *, session: Any = None,
    harmony_job_id: str | None = None,
) -> Iterator[list[dict]]:
    version = task["product_version"]
    current, _ = _cmr({"concept_id": task["concept_id"], "page_size": 1})
    if current["hits"] != 1:
        raise ValueError("NASA CMR granule was withdrawn; create a new plan")
    remote = _task(current["items"][0], version)
    if (remote["source_table_id"], remote["revision_id"]) != (task["source_table_id"], task["revision_id"]):
        raise ValueError("NASA CMR granule changed; create a new plan")
    if session is None:
        session = authenticated_session()
    try:
        url = remote["url"]
        # Small native files are cheaper to fetch directly than to submit a subset job.
        size_mb = (remote["size_bytes"] / 1024**2 if remote["size_bytes"] is not None
                   else remote["estimated_size_mb"])
        if harmony_job_id is not None or size_mb is None or size_mb > 32:
            url = _harmony_subset(session, remote, shape(_geometry(aoi_geojson)).bounds, job_id=harmony_job_id,
                                  revision_date=current["items"][0]["meta"].get("revision-date"))
            if url is None:
                return
        with TemporaryFile() as stream:
            _retry_connection(_download_hdf, session, url, stream, retry_gateway=True)
            stream.seek(0)
            yield from hdf_pages(stream, aoi_geojson, year, product_fields, version=version)
    except requests.RequestException as exc:
        # Do not propagate signed redirect URLs from the transport layer.
        status = exc.response.status_code if exc.response is not None else type(exc).__name__
        raise RuntimeError(f"NASA HTTP request failed for {remote['source_table_id']} ({status})") from None


def _download_hdf(session, url, stream):
    # A failed GET may have written bytes. Restart that file before any shots are yielded.
    stream.seek(0)
    stream.truncate()
    with session.get(url, stream=True, timeout=90) as response:
        response.raise_for_status()
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            stream.write(chunk)


def _harmony_subset(session, task, bounds, *, job_id=None, revision_date=None):
    xmin, ymin, xmax, ymax = bounds
    params = {"subset": [f"lon({xmin}:{xmax})", f"lat({ymin}:{ymax})"],
              "granuleId": task["concept_id"], "forceAsync": "true", "skipPreview": "true",
              "ignoreErrors": "false"}
    endpoint = f"{_HARMONY}/{task['collection_concept_id']}/ogc-api-coverages/1.0.0/collections/all/coverage/rangeset"
    if job_id is None:
        job = _harmony_job(session, endpoint, params=params)
        job_id = job["jobID"]
        while job["status"] in {"accepted", "queued", "running", "previewing"}:
            time.sleep(5)
            job = _retry_connection(_harmony_job, session, f"{_HARMONY}/jobs/{job_id}", retry_gateway=True)
    else:
        job = _retry_connection(_harmony_job, session, f"{_HARMONY}/jobs/{job_id}", retry_gateway=True)
        request = urlsplit(job.get("request", ""))
        query = sorted(parse_qsl(request.query, keep_blank_values=True))
        expected = sorted(parse_qsl(urlencode(params, doseq=True)))
        if (job.get("jobID") != job_id or job.get("numInputGranules") != 1 or request.fragment
                or request._replace(query="").geturl() != endpoint or query != expected):
            raise ValueError(f"Harmony job {job_id} does not match this granule and full-field spatial request")
        if revision_date:
            created = datetime.fromisoformat(job["createdAt"].replace("Z", "+00:00"))
            revision = datetime.fromisoformat(revision_date.replace("Z", "+00:00"))
            if created < revision:
                raise ValueError(f"Harmony job {job_id} predates the granule's current CMR revision")
    if job["status"] != "successful":
        raise RuntimeError(f"NASA Harmony job {job_id} ended with status {job['status']}")
    links = [link["href"] for link in job.get("links", []) if link["rel"] == "data"]
    if not links and job.get("numInputGranules") == 1 and re.fullmatch(
        r"WorkItem warned: nasa/harmony-trajectory-subsetter:[^: ]+: No data found to process",
        job.get("message", ""),
    ):
        return None
    if len(links) != 1 or not links[0].startswith(_HARMONY + "/"):
        raise RuntimeError(f"NASA Harmony job {job_id} did not provide one official output")
    return links[0]


def _harmony_job(session, url, **kwargs):
    response = session.get(url, timeout=90, **kwargs)
    response.raise_for_status()
    return response.json()


def hdf_pages(
    file: Path | BinaryIO, aoi_geojson: dict, year: int, product_fields: list[str],
    *, version: str = "003",
) -> Iterator[list[dict]]:
    """Read intersecting native HDF5 shots; preserve unsigned shot IDs as decimal strings."""
    import h5py

    validate_fields(version, product_fields)
    geometry = shape(_geometry(aoi_geojson))
    prepare(geometry)
    xmin, ymin, xmax, ymax = geometry.bounds
    start, end = _year_delta_seconds(year)
    with h5py.File(file, "r") as granule:
        subset = (granule.attrs.get("short_name") in ("GEDI_L2A", b"GEDI_L2A")
                  and "Harmony Trajectory Subsetter" in str(granule.attrs.get("history", "")))
        beams = [granule[k] for k in granule if k.startswith("BEAM")]
        if not beams:
            raise ValueError("GEDI02_A granule contains no BEAM groups")
        for beam in beams:
            # An empty Harmony beam may retain ancillary settings and uncut pointing partials.
            if subset and "lon_lowestmode" not in beam and "ancillary" in beam and all(
                isinstance(group, h5py.Group) and (key == "ancillary" or set(group) == {"ancillary"}
                or (key == "geolocation" and set(group) == {"partials"} and
                    set(group["partials"]) <= {"YPR", "dRPYTdECF", "dRPYTdLLA", "dRPYTdRIC"}))
                for key, group in beam.items()
            ):
                continue
            lon = beam["lon_lowestmode"][:]
            lat = beam["lat_lowestmode"][:]
            hits = np.flatnonzero((lon >= xmin) & (lon <= xmax) & (lat >= ymin) & (lat <= ymax))
            if not hits.size:
                continue
            hits = hits[intersects_xy(geometry, lon[hits], lat[hits])]
            # Read science arrays only in blocks containing matching shots.
            if not hits.size:
                continue
            boundaries = np.flatnonzero(np.diff(hits // 2048)) + 1
            for indices in np.split(hits, boundaries):
                span = slice(indices[0], indices[-1] + 1)
                seconds = beam["delta_time"][span][indices - span.start]
                indices = indices[(seconds >= start) & (seconds < end)]
                if not indices.size:
                    continue
                properties = _properties(beam, indices, version, product_fields)
                yield [
                    {"geometry": {"type": "Point", "coordinates": [float(lon[i]), float(lat[i])]},
                     "properties": dict(zip(properties, values))}
                    for i, values in zip(indices, zip(*properties.values()))
                ]


def _properties(beam, indices, version, fields):
    span = slice(indices[0], indices[-1] + 1)
    offsets = indices - span.start
    properties = {}
    rh = None
    for name in fields:
        if name in _RH:
            if rh is None:
                rh = _native_values(beam["rh"], span, offsets)
            properties[name] = rh[:, _RH[name]].tolist()
            continue
        if name == "orbit_number":
            # OOOOOBBRRGNNNNNNNN in both the V002 and V003 user guides.
            shot = beam["shot_number"][span][offsets]
            properties[name] = (shot // 10**13).tolist()
            continue
        path = name
        if name in _LAND_COVER or name in _V002_PHENOLOGY:
            path = "land_cover_data/" + name
        elif name in _GEOLOCATION:
            path = "geolocation/" + name
        elif name == "quality_flag" and version == "003":
            path = "l2a_quality_flag_rel3"
        values = _native_values(beam[path], span, offsets).tolist()
        if name == "shot_number":
            values = [str(n) if n is not None else None for n in values]
        properties[name] = values
    return properties


def _native_values(dataset, span, offsets):
    import h5py

    values = dataset[span][offsets]
    missing = ~np.isfinite(values)
    for key in ("_FillValue", "missing_value"):
        if key in dataset.attrs:
            missing |= np.isin(values, dataset.attrs[key])
    if dataset.id.get_create_plist().fill_value_defined() == h5py.h5d.FILL_VALUE_USER_DEFINED:
        missing |= values == dataset.fillvalue
    if missing.any():
        values = values.astype(object)
        values[missing] = None
    return values
