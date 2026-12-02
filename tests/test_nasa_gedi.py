from datetime import datetime, timezone
from io import BytesIO
import json
import ssl
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
from urllib.response import addinfourl

import h5py
import numpy as np
import pytest
import requests
from shapely.geometry import Polygon, mapping

from gedi_grits import nasa_gedi as nasa


AOI = mapping(Polygon([(113, 22), (114, 22), (113, 23)]))
FIELDS = ["shot_number", "delta_time", "beam", "orbit_number", "degrade_flag", "quality_flag",
          "rh0", "rh98", "rh100", "sensitivity", "landsat_treecover"]
GRANULE = "GEDI02_A_2021004000840_O11683_03_T07923_02_004_02_V003"
CMR_ITEM = {
    "meta": {"concept-id": "G4036078662-LPCLOUD", "revision-id": 1, "collection-concept-id": "C3974616071-LPCLOUD"},
    "umm": {"GranuleUR": GRANULE,
            "TemporalExtent": {"RangeDateTime": {"BeginningDateTime": "2021-01-04T00:08:40Z",
                                                   "EndingDateTime": "2021-01-04T01:41:33Z"}},
            "RelatedUrls": [{"Type": "GET DATA",
                             "URL": f"https://data.lpdaac.earthdatacloud.nasa.gov/lp-prod-protected/GEDI02_A.003/{GRANULE}/{GRANULE}.h5"}]},
}


@pytest.mark.parametrize("version,quality", [("002", "quality_flag"), ("003", "l2a_quality_flag_rel3")])
def test_native_footprints_area_time_qa_and_unsigned_identity(tmp_path, version, quality):
    path = tmp_path / "native.h5"
    start = (datetime(2021, 1, 1, tzinfo=timezone.utc) - datetime(2018, 1, 1, tzinfo=timezone.utc)).total_seconds()
    number = 116830000300000001
    with h5py.File(path, "w") as f:
        beam = f.create_group("BEAM0000")
        beam["lat_lowestmode"] = [22.1, 22.1, 22.7, 22.0, 22.2]
        beam["lon_lowestmode"] = [113.1, 113.1, 113.8, 113.0, 113.1]
        beam["delta_time"] = [start - 1, start, start + 1, start + 2, start + 365 * 86400]
        beam["shot_number"] = np.array([number + n for n in range(5)], dtype="u8")
        beam["beam"] = np.zeros(5, dtype="u2")
        beam["degrade_flag"] = np.zeros(5, dtype="u1")
        beam[quality] = np.array([0, 1, 1, 0, 1], dtype="u1")
        if version == "003":
            beam["l2a_quality_flag_rel2"] = np.zeros(5, dtype="u1")
        rh = np.tile(np.arange(101, dtype="f4"), (5, 1))
        rh[3, 98] = -9999.0
        beam.create_dataset("rh", data=rh, fillvalue=-9999.0)
        beam["sensitivity"] = np.array([.9, .9, .9, np.nan, .9])
        treecover = beam.create_group("land_cover_data").create_dataset(
            "landsat_treecover", data=[0., -9999., 50., 0., 100.])
        treecover.attrs["_FillValue"] = -9999.

    rows = [f for page in nasa.hdf_pages(path, AOI, 2021, FIELDS, version=version) for f in page]
    assert [r["properties"]["shot_number"] for r in rows] == [str(number + 1), str(number + 3)]
    assert rows[0]["properties"] == {
        "shot_number": str(number + 1), "delta_time": start, "orbit_number": 11683, "beam": 0,
        "degrade_flag": 0, "quality_flag": 1, "rh0": 0.0, "rh98": 98.0, "rh100": 100.0,
        "sensitivity": .9, "landsat_treecover": None,
    }
    assert rows[1]["geometry"]["coordinates"] == [113.0, 22.0]
    assert rows[1]["properties"]["rh98"] is rows[1]["properties"]["sensitivity"] is None
    assert rows[1]["properties"]["landsat_treecover"] == 0
    assert rows[1]["properties"]["quality_flag"] == 0


def test_cmr_pages_and_revision_guard(monkeypatch):
    calls = []

    def cmr(params, after=None):
        calls.append((params, after))
        if "concept_id" in params:
            return {"hits": 1, "items": [CMR_ITEM]}, None
        other = GRANULE.replace("T07923", "T09999")
        item = CMR_ITEM if not after else json.loads(json.dumps(CMR_ITEM).replace(GRANULE, other))
        return {"hits": 2, "items": [item]}, "next" if not after else None

    monkeypatch.setattr(nasa, "_cmr", cmr)
    tasks = nasa.discover_granules("003", AOI, 2021)
    assert len(tasks) == 2
    assert calls[0][0]["bounding_box"] == "113.0,22.0,114.0,23.0"
    assert calls[1][1] == "next"
    assert tasks[0]["source_table_id"] == GRANULE
    tasks[0]["revision_id"] = 99
    with pytest.raises(ValueError, match="changed"):
        list(nasa.granule_pages(tasks[0], AOI, 2021, FIELDS))


def test_cmr_retries_same_page_after_tls_eof_and_gateway_error(monkeypatch):
    eof = URLError(ssl.SSLEOFError("EOF occurred in violation of protocol"))
    response = addinfourl(BytesIO(json.dumps({"hits": 1, "items": [CMR_ITEM]}).encode()),
                          {"CMR-Search-After": "next"}, "https://cmr.earthdata.nasa.gov/")
    gateway = HTTPError(nasa._CMR, 502, "Bad Gateway", {}, BytesIO())
    transport = Mock(side_effect=[eof, gateway, response])
    backoff = Mock()
    monkeypatch.setattr(nasa, "urlopen", transport)
    monkeypatch.setattr(nasa.time, "sleep", backoff)
    data, cursor = nasa._cmr({"page_size": 1}, "original")
    assert data["items"] == [CMR_ITEM] and cursor == "next"
    assert transport.call_args_list[0] == transport.call_args_list[1] == transport.call_args_list[2]
    assert dict(transport.call_args.args[0].header_items())["Cmr-search-after"] == "original"
    assert [call.args[0] for call in backoff.call_args_list] == [1, 2]

    transport.side_effect = eof
    with pytest.raises(URLError):
        nasa.discover_granules("003", AOI, 2021)
    assert transport.call_count == 6
    transport.reset_mock()
    transport.side_effect = URLError(ssl.SSLCertVerificationError("certificate verify failed"))
    with pytest.raises(URLError):
        nasa.discover_granules("003", AOI, 2021)
    assert transport.call_count == 1


def test_login_retries_transient_tls_eof_with_same_strategy(monkeypatch):
    import earthaccess
    from earthaccess.exceptions import LoginStrategyUnavailable

    login = Mock(side_effect=[LoginStrategyUnavailable("no environment credentials"),
                              requests.exceptions.SSLError("UNEXPECTED_EOF_WHILE_READING"),
                              Mock(authenticated=True)])
    session = requests.Session()
    monkeypatch.setattr(earthaccess, "login", login)
    monkeypatch.setattr(earthaccess, "get_requests_https_session", lambda: session)
    monkeypatch.setattr(nasa.time, "sleep", lambda delay: None)
    assert nasa.authenticated_session() is session
    assert [call.kwargs["strategy"] for call in login.call_args_list] == ["environment", "netrc", "netrc"]


def test_resumed_hdf_get_restarts_file_before_emitting_shots(monkeypatch):
    body = BytesIO()
    with h5py.File(body, "w") as f:
        beam = f.create_group("BEAM0000")
        beam["lon_lowestmode"], beam["lat_lowestmode"] = [113.1], [22.1]
        beam["delta_time"], beam["shot_number"] = [3 * 365 * 86400 + 86400], [123]
    info = {"Name": GRANULE + ".h5", "SizeInBytes": len(body.getvalue())}
    item = {**CMR_ITEM, "umm": {**CMR_ITEM["umm"], "DataGranule": {"ArchiveAndDistributionInformation": [info]}}}
    monkeypatch.setattr(nasa, "_cmr", lambda *args: ({"hits": 1, "items": [item]}, None))
    monkeypatch.setattr(nasa.time, "sleep", lambda delay: None)

    def broken_chunks(*args, **kwargs):
        yield b"partial download"
        raise requests.exceptions.ChunkedEncodingError("connection lost")

    interrupted, complete = requests.Response(), requests.Response()
    for response in (interrupted, complete):
        response.status_code = 200
    interrupted.raw = Mock(stream=broken_chunks)
    complete.raw = BytesIO(body.getvalue())
    session = Mock()
    gateway = requests.Response()
    gateway.status_code, gateway.raw = 502, BytesIO()
    session.get.side_effect = [interrupted, gateway, complete]
    pages = list(nasa.granule_pages(nasa._task(item, "003"), AOI, 2021, ["shot_number"], session=session))
    assert [f["properties"]["shot_number"] for page in pages for f in page] == ["123"]
    assert session.get.call_count == 3


def test_harmony_retries_job_poll_only(monkeypatch):
    def response(job, status=200):
        reply = requests.Response()
        reply.status_code = status
        reply._content = json.dumps(job).encode()
        return reply

    monkeypatch.setattr(nasa.time, "sleep", lambda delay: None)
    eof = requests.exceptions.SSLError("EOF occurred in violation of protocol")
    url = "https://harmony.earthdata.nasa.gov/service-results/retry/gedi.h5"
    session = Mock()
    session.get.side_effect = [response({"jobID": "retry", "status": "accepted"}), eof, response({}, 502),
                               response({"status": "successful", "links": [{"rel": "data", "href": url}]})]
    task = nasa._task(CMR_ITEM, "003")
    assert nasa._harmony_subset(session, task, (113, 22, 114, 23)) == url
    assert [call.args[0].split("/")[-1] for call in session.get.call_args_list] == ["rangeset", "retry", "retry", "retry"]
    session.get.reset_mock()
    session.get.side_effect = eof
    with pytest.raises(requests.exceptions.SSLError):
        nasa._harmony_subset(session, task, (113, 22, 114, 23))
    assert session.get.call_count == 1
    session.get.reset_mock()
    session.get.side_effect = [response({}, 502)]
    with pytest.raises(requests.HTTPError):
        nasa._harmony_subset(session, task, (113, 22, 114, 23))
    assert session.get.call_count == 1


def test_harmony_ancillary_only_beam(tmp_path):
    path = tmp_path / "subset.h5"
    with h5py.File(path, "w") as f:
        f.attrs["short_name"] = "GEDI_L2A"
        f.attrs["history"] = "Harmony Trajectory Subsetter 1.0.12"
        beam = f.create_group("BEAM0000")
        beam.create_group("ancillary")["l2a_alg_count"] = 4
        beam.create_group("rx_assess/ancillary")["threshold"] = 1
        beam.create_group("geolocation/partials")["dRPYTdLLA"] = [[0.] * 12]
    assert list(nasa.hdf_pages(path, AOI, 2021, FIELDS)) == []
    with h5py.File(path, "r+") as f:
        f["BEAM0000/shot_number"] = [123]
    with pytest.raises(KeyError, match="lon_lowestmode"):
        list(nasa.hdf_pages(path, AOI, 2021, FIELDS))


def test_only_explicit_harmony_empty_counts_as_no_observations(monkeypatch):
    session = requests.Session()
    response = requests.Response()
    response.status_code = 200
    monkeypatch.setattr(session, "get", lambda *args, **kwargs: response)
    task = nasa._task(CMR_ITEM, "003")
    job = {"jobID": "example", "status": "successful", "numInputGranules": 1, "links": [],
           "message": "WorkItem warned: nasa/harmony-trajectory-subsetter:1.0.12: No data found to process"}
    response._content = json.dumps(job).encode()
    bounds = (114.16501, 22.48501, 114.16502, 22.48502)
    assert nasa._harmony_subset(session, task, bounds) is None
    url = "https://harmony.earthdata.nasa.gov/service-results/example/gedi.h5"
    response._content = json.dumps({**job, "message": "", "links": [{"rel": "data", "href": url}]}).encode()
    assert nasa._harmony_subset(session, task, bounds) == url
    for changes in ({"status": "failed"}, {"message": ""}, {"numInputGranules": 0}):
        response._content = json.dumps({**job, **changes}).encode()
        with pytest.raises(RuntimeError):
            nasa._harmony_subset(session, task, bounds)
