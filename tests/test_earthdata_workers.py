from threading import Barrier, Event, Lock, get_ident

import h5py
import pyarrow.parquet as pq
import pytest
import requests

from gedi_grits import nasa_gedi, sync
from gedi_grits.catalog import active_files, status_by_year
from gedi_grits.cli import _parser
from gedi_grits.collection import create_collection
from gedi_grits.validate import validate
from test_storage_contracts import _write_grid


@pytest.mark.parametrize("workers", [2, 4])
def test_parallel_earthdata_download_resume_and_offline_replay(tmp_path, monkeypatch, workers):
    grid = tmp_path / "grid.parquet"
    store = tmp_path / "store"
    _write_grid(grid)
    fields = ["shot_number", "delta_time"]
    collection = create_collection(
        name="test", mgrs_grid=grid, tile_ids=["T1"], store=store, product_fields=fields
    )["collection_id"]
    tasks = []
    for i, name in enumerate(["one", "two", "empty", "retry"]):
        with h5py.File(tmp_path / (name + ".h5"), "w") as h5:
            beam = h5.create_group("BEAM0000")
            beam["shot_number"] = [123456789012345670 + i]
            beam["delta_time"] = [94694400.0]
            beam["lon_lowestmode"] = [2 if name == "empty" else 0.25]
            beam["lat_lowestmode"] = [0.5]
        tasks.append({"source_table_id": name, "product_version": "003", "revision_id": 1})

    gate = Barrier(workers)
    lock = Lock()
    seen_threads = set()
    owners = {}
    attempted = []
    first_sync = True

    def download(task, aoi, year, requested, *, session):
        name = task["source_table_id"]
        thread = get_ident()
        with lock:
            first_task = thread not in seen_threads
            seen_threads.add(thread)
            attempted.append(name)
            if first_sync:
                assert owners.setdefault(session, thread) == thread
        if first_sync and first_task:
            gate.wait(timeout=15)
        if first_sync and name == "retry":
            raise OSError("interrupted transfer")
        return nasa_gedi.hdf_pages(tmp_path / (name + ".h5"), aoi, year, requested, version="003")

    monkeypatch.setattr(nasa_gedi, "discover_granules", lambda *args: tasks)
    monkeypatch.setattr(nasa_gedi, "granule_pages", download)
    monkeypatch.setattr(nasa_gedi, "authenticated_session", lambda *args, **kwargs: requests.Session())
    plan = tmp_path / "plan.json"
    sync.make_plan(store=store, collection_id=collection, years=[2021], output=plan, project=None, auth_source="auto")

    def run():
        return sync.sync_plan(store=store, plan_path=plan, project=None, auth_source="auto", workers=workers)

    initial = run()
    assert len(seen_threads) == workers
    assert sorted(attempted) == ["empty", "one", "retry", "two"]
    assert [t["source_table_id"] for t in initial["failed_tasks"]] == ["retry"]
    assert (initial["status"], initial["completed_tasks"], initial["empty_tasks"], initial["records"]) == (
        "partial", 3, 1, 2
    )
    assert status_by_year(store, collection)[0]["missing_source_tables"] == 1

    first_sync = False
    attempted.clear()
    resumed = run()
    assert attempted == ["retry"]
    assert (resumed["status"], resumed["completed_tasks"], resumed["skipped_tasks"], resumed["reused_records"]) == (
        "complete", 1, 3, 2
    )
    before = [dict(f) for f in active_files(store, collection)]
    assert len(before) == 4
    shots = []
    for f in before:
        with pq.ParquetFile(store / f["path"]) as parquet:
            shots.extend(parquet.read(columns=["shot_number"])["shot_number"].to_pylist())
    assert sorted(shots) == ["123456789012345670", "123456789012345671", "123456789012345673"]
    assert validate(store=store, collection_id=collection, deep=True)["status"] == "complete"

    monkeypatch.setattr(nasa_gedi, "authenticated_session", lambda *a, **kw: pytest.fail("replay requested login"))
    replay = run()
    assert attempted == ["retry"]
    assert (replay["skipped_tasks"], replay["completed_tasks"], replay["pages"], replay["records"],
            replay["written_parquet_bytes"], replay["reused_records"]) == (4, 0, 0, 0, 0, 3)
    assert [dict(f) for f in active_files(store, collection)] == before


def test_sync_workers_cli_and_earth_engine_limit(tmp_path, monkeypatch):
    grid, store, plan = tmp_path / "grid.parquet", tmp_path / "store", tmp_path / "plan.json"
    cli_args = ["sync", "--store", str(store), "--plan", str(plan)]
    assert _parser().parse_args(cli_args).workers == 1
    assert _parser().parse_args([*cli_args, "--workers", "2"]).workers == 2

    _write_grid(grid)
    collection = create_collection(
        name="ee", mgrs_grid=grid, tile_ids=["T1"], store=store, backend="earth-engine"
    )["collection_id"]
    monkeypatch.setattr(sync, "initialize", lambda *a: (None, {}))
    monkeypatch.setattr(sync, "discover_tables", lambda *a, **kw: [])
    sync.make_plan(store=store, collection_id=collection, years=[2021], output=plan, project=None, auth_source="auto")
    with pytest.raises(ValueError):
        sync.sync_plan(store=store, plan_path=plan, project=None, auth_source="auto", workers=2)


def test_parallel_interrupt_finishes_inflight_jobs_and_leaves_rest(monkeypatch):
    both_started = Barrier(3, timeout=15)
    finishing = Event()
    completed = []

    def worker(year, source):
        both_started.wait()
        assert finishing.wait(timeout=15)
        completed.append(source)

    def interrupt_wait(*args, **kwargs):
        both_started.wait()
        finishing.set()
        raise KeyboardInterrupt

    jobs = [(2021, source) for source in ("A", "B", "C")]
    with monkeypatch.context() as patch:
        patch.setattr(sync, "wait", interrupt_wait)
        with pytest.raises(KeyboardInterrupt):
            sync._run_parallel(jobs, worker, workers=2)
    assert sorted(completed) == ["A", "B"]
