from io import BytesIO
import json
from unittest.mock import Mock

import h5py
import pytest
import requests

from gedi_grits import nasa_gedi as nasa, sync
from gedi_grits.cli import _parser
from gedi_grits.collection import create_collection
from gedi_grits.validate import validate
from test_nasa_gedi import CMR_ITEM
from test_storage_contracts import _write_grid


JOB_ID = "314869ff-ccde-4e01-8a91-9c33d6ab16cf"
JOB_URL = f"https://harmony.earthdata.nasa.gov/jobs/{JOB_ID}"
DATA_URL = f"https://harmony.earthdata.nasa.gov/service-results/{JOB_ID}/gedi.h5"
BOUNDS = (-1.0, -1.0, 1.0, 1.0)
REQUEST = (
    "https://harmony.earthdata.nasa.gov/C3974616071-LPCLOUD/ogc-api-coverages/1.0.0/"
    "collections/all/coverage/rangeset?granuleId=G4036078662-LPCLOUD&skipPreview=true"
    "&subset=lat%28-1.0%3A1.0%29&subset=lon%28-1.0%3A1.0%29&ignoreErrors=false&forceAsync=true"
)
JOB = {"jobID": JOB_ID, "status": "successful", "request": REQUEST, "numInputGranules": 1,
       "createdAt": "2026-12-01T12:34:56.000Z", "links": [{"rel": "data", "href": DATA_URL}]}
REVISION_DATE = "2026-11-01T00:00:00.000Z"


def response(job):
    reply = requests.Response()
    reply.status_code = 200
    reply._content = json.dumps(job).encode()
    return reply


@pytest.mark.parametrize("changes", [
    {"request": REQUEST.replace("C3974616071-LPCLOUD", "C2142771958-LPCLOUD")},
    {"request": REQUEST.replace("G4036078662-LPCLOUD", "G1234567890-LPCLOUD")},
    {"request": REQUEST.replace("lon%28-1.0", "lon%280.0")},
    {"request": REQUEST.replace("/collections/all/", "/collections/rh98/")},
    {"request": REQUEST + "&variable=BEAM0000/rh"},
    {"createdAt": "2026-10-31T23:59:59Z"},
    {"status": "failed"},
    {"numInputGranules": 2},
    {"jobID": "1258ddda-39a6-4ae1-a8ff-a8ca4aaaddae"},
    {"links": []},
])
def test_reject_unusable_existing_harmony_job(changes):
    session = Mock()
    session.get.return_value = response({**JOB, **changes})
    with pytest.raises((ValueError, RuntimeError)):
        nasa._harmony_subset(session, nasa._task(CMR_ITEM, "003"), BOUNDS, job_id=JOB_ID, revision_date=REVISION_DATE)
    assert [call.args[0] for call in session.get.call_args_list] == [JOB_URL]


def test_confirm_existing_harmony_job_with_no_spatial_hits():
    session = Mock()
    session.get.return_value = response({**JOB, "links": [], "message":
        "WorkItem warned: nasa/harmony-trajectory-subsetter:1.0.12: No data found to process"})
    assert nasa._harmony_subset(
        session, nasa._task(CMR_ITEM, "003"), BOUNDS, job_id=JOB_ID, revision_date=REVISION_DATE
    ) is None
    assert [call.args[0] for call in session.get.call_args_list] == [JOB_URL]


def test_recover_native_download_with_sidecar_and_unmodified_plan(tmp_path, monkeypatch):
    grid, store, plan = tmp_path / "grid.parquet", tmp_path / "store", tmp_path / "plan.json"
    _write_grid(grid)
    cid = create_collection(name="test", mgrs_grid=grid, tile_ids=["T1"], store=store,
                            product_fields=["shot_number", "delta_time"])["collection_id"]
    item = {**CMR_ITEM, "meta": {**CMR_ITEM["meta"], "revision-date": REVISION_DATE}}
    monkeypatch.setattr(nasa, "_cmr", lambda *args, **kwargs: ({"hits": 1, "items": [item]}, None))
    sync.make_plan(store=store, collection_id=cid, years=[2021], output=plan, project=None, auth_source="auto")
    original_plan = plan.read_bytes()
    jobs = tmp_path / "harmony-jobs.json"
    jobs.write_text(json.dumps({item["meta"]["concept-id"]: JOB_ID}), encoding="utf-8")
    args = _parser().parse_args(["sync", "--store", str(store), "--plan", str(plan), "--harmony-jobs", str(jobs)])

    body = BytesIO()
    with h5py.File(body, "w") as file:
        beam = file.create_group("BEAM0000")
        beam["shot_number"], beam["delta_time"] = [123456789012345678], [94694400.0]
        beam["lon_lowestmode"], beam["lat_lowestmode"] = [0.25], [0.5]
    download = requests.Response()
    download.status_code, download.raw = 200, BytesIO(body.getvalue())
    session = Mock()
    session.get.side_effect = [response(JOB), download]
    monkeypatch.setattr(nasa, "authenticated_session", lambda: session)
    report = sync.sync_plan(store=args.store, plan_path=args.plan, project=None, auth_source="auto",
                            harmony_jobs=args.harmony_jobs)
    assert report["status"] == "complete" and report["records"] == 1
    assert [call.args[0] for call in session.get.call_args_list] == [JOB_URL, DATA_URL]
    assert plan.read_bytes() == original_plan
    assert json.loads(original_plan) == json.loads((store / "runs" / report["run_id"] / "plan.json").read_bytes())
    assert validate(store=store, collection_id=cid, deep=True)["status"] == "complete"
