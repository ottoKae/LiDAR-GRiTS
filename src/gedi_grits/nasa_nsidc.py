"""Discover and read native NSIDC Earthdata granules for ATL08 and GLAH14."""
from __future__ import annotations

import hashlib
from pathlib import PurePosixPath
from tempfile import TemporaryFile
from urllib.parse import urlsplit

import requests
from shapely.geometry import shape

from .ee_source import _geometry
from .nasa_gedi import _cmr, _download_hdf, _retry_connection, authenticated_session


COLLECTION_IDS = {
    ("ATL08", "007"): "C3565574177-NSIDC_CPRD",
    ("GLAH14", "034"): "C2153551318-NSIDC_CPRD",
}


def discover_granules(product, version, aoi_geojson, year):
    collection_id = COLLECTION_IDS[product, version]
    params = {
        "collection_concept_id": collection_id, "page_size": 1000,
        "bounding_box": ",".join(map(str, shape(_geometry(aoi_geojson)).bounds)),
        "temporal": f"{year:04d}-01-01T00:00:00Z,{year:04d}-12-31T23:59:59.999999Z",
    }
    tasks = []
    after = None
    while True:
        result, next_after = _cmr(params, after)
        tasks.extend(_task(item, product, version) for item in result["items"])
        if len(tasks) == result["hits"]:
            return sorted(tasks, key=lambda task: task["source_table_id"])
        if not next_after or next_after == after or not result["items"]:
            raise RuntimeError("Incomplete NASA CMR result set; repeat discovery")
        after = next_after


def _task(item, product, version):
    meta, umm = item["meta"], item["umm"]
    name = umm["GranuleUR"]
    if meta["collection-concept-id"] != COLLECTION_IDS[product, version]:
        raise ValueError(f"Unexpected CMR collection for {product}.{version}")
    urls = [urlsplit(link["URL"]) for link in umm["RelatedUrls"] if link["Type"] == "GET DATA"]
    url = next((u.geturl() for u in urls if u.scheme == "https"
                and u.netloc == "data.nsidc.earthdatacloud.nasa.gov" and not u.query and not u.fragment
                and PurePosixPath(u.path).name == name and name.lower().endswith(".h5")), None)
    if url is None:
        raise ValueError(f"No official NSIDC HDF5 download URL for {name}")
    files = umm.get("DataGranule", {}).get("ArchiveAndDistributionInformation", [])
    # NSIDC may describe a single file with Name="Not provided" and SizeUnit="NA".
    entry = next((f for f in files if f["Name"] == name), files[0] if len(files) == 1 else {})
    times = umm["TemporalExtent"]["RangeDateTime"]
    return {
        "product": product, "product_version": version, "source_table_id": name, "granule_ur": name,
        "concept_id": meta["concept-id"], "collection_concept_id": meta["collection-concept-id"],
        "revision_id": meta["revision-id"], "url": url, "size_bytes": entry.get("SizeInBytes"),
        "checksum": entry.get("Checksum"), "time_start": times["BeginningDateTime"],
        "time_end": times["EndingDateTime"],
    }


def granule_pages(task, aoi_geojson, year, product_fields, *, session=None):
    from .nsidc_products import hdf_pages

    current, _ = _cmr({"concept_id": task["concept_id"], "page_size": 1})
    if current["hits"] != 1:
        raise ValueError("NASA CMR granule was withdrawn; create a new plan")
    product = task["product"]
    remote = _task(current["items"][0], product, task["product_version"])
    if (remote["source_table_id"], remote["revision_id"]) != (task["source_table_id"], task["revision_id"]):
        raise ValueError("NASA CMR granule changed; create a new plan")
    if session is None:
        session = authenticated_session()
    with TemporaryFile() as stream:
        try:
            _retry_connection(_download_hdf, session, remote["url"], stream, retry_gateway=True)
        except requests.RequestException as exc:
            # Redirect targets may include temporary signatures.
            status = exc.response.status_code if exc.response is not None else type(exc).__name__
            raise RuntimeError(f"NASA HTTP request failed for {remote['source_table_id']} ({status})") from None
        if remote["size_bytes"] is not None and stream.tell() != remote["size_bytes"]:
            raise ValueError(f"Incomplete native file for {remote['source_table_id']}")
        checksum = remote["checksum"]
        if checksum:
            stream.seek(0)
            digest = hashlib.new(checksum["Algorithm"].lower().replace("-", ""))
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
            if digest.hexdigest().lower() != checksum["Value"].lower():
                raise ValueError(f"CMR checksum mismatch for {remote['source_table_id']}")
        stream.seek(0)
        yield from hdf_pages(stream, aoi_geojson, year, product_fields,
                             product=product, source_table_id=remote["source_table_id"])
