"""NSIDC collection identity, UMM file descriptors and native-file verification."""
import hashlib

import pytest

from gedi_grits import nasa_nsidc as nsidc


def item(product, version, name, file_info):
    return {
        "meta": {"concept-id": "G1-NSIDC_CPRD", "revision-id": 2,
                 "collection-concept-id": nsidc.COLLECTION_IDS[product, version]},
        "umm": {"GranuleUR": name, "RelatedUrls": [
            {"Type": "GET DATA", "URL": f"https://data.nsidc.earthdatacloud.nasa.gov/collection/{name}"}],
            "DataGranule": {"ArchiveAndDistributionInformation": [file_info]},
            "TemporalExtent": {"RangeDateTime": {"BeginningDateTime": "2021-01-01T00:00:00Z",
                                                "EndingDateTime": "2021-01-01T01:00:00Z"}}},
    }


def test_atl08_unspecified_size_and_precise_glas_checksum():
    atl = item("ATL08", "007", "ATL08_x.h5", {"Name": "Not provided", "SizeUnit": "NA", "Size": 32})
    assert nsidc._task(atl, "ATL08", "007")["size_bytes"] is None
    checksum = {"Algorithm": "SHA256", "Value": hashlib.sha256(b"original").hexdigest()}
    glas = item("GLAH14", "034", "GLAH14_x.H5", {"Name": "Not provided", "SizeInBytes": 8,
                                                 "Checksum": checksum})
    task = nsidc._task(glas, "GLAH14", "034")
    assert (task["size_bytes"], task["checksum"], task["source_table_id"]) == (8, checksum, "GLAH14_x.H5")
    with pytest.raises(ValueError, match="collection"):
        nsidc._task(atl, "GLAH14", "034")


def test_incorrect_native_bytes_or_revision_cannot_be_empty_success(monkeypatch):
    record = item("GLAH14", "034", "GLAH14_x.H5", {
        "Name": "Not provided", "SizeInBytes": 8,
        "Checksum": {"Algorithm": "SHA256", "Value": hashlib.sha256(b"original").hexdigest()},
    })
    task = nsidc._task(record, "GLAH14", "034")
    monkeypatch.setattr(nsidc, "_cmr", lambda params: ({"hits": 1, "items": [record]}, None))
    monkeypatch.setattr(nsidc, "_download_hdf", lambda session, url, stream: stream.write(b"corrupt!"))
    with pytest.raises(ValueError, match="checksum"):
        list(nsidc.granule_pages(task, {}, 2006, [], session=object()))
    record["meta"]["revision-id"] += 1
    with pytest.raises(ValueError, match="changed"):
        list(nsidc.granule_pages(task, {}, 2006, [], session=object()))
