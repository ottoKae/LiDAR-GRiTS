import json
import shutil

import pytest

from gedi_grits import sync
from gedi_grits.catalog import active_files, database, register_collection, status_by_year
from gedi_grits.query import query
from gedi_grits.validate import validate
from test_storage_contracts import _collection


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    """Replace only the EE boundary. Plans, sync, file publication and catalog are real."""
    store, config = _collection(tmp_path)
    collection_id = config["collection_id"]
    listed = {}
    responses = {}

    def discover(ee, aoi, year, event):
        return [{"source_table_id": name} for name in listed[year]]

    def pages(ee, table, aoi, year, fields, event):
        for page in responses[(table, year)]:
            if isinstance(page, BaseException):
                raise page
            yield page

    monkeypatch.setattr(sync, "initialize", lambda project, auth_source: (None, {}))
    monkeypatch.setattr(sync, "discover_tables", discover)
    monkeypatch.setattr(sync, "table_pages", pages)

    def plan(year, *tables):
        listed[year] = tables
        path = tmp_path / f"{year}-{'-'.join(tables)}.json"
        sync.make_plan(store=store, collection_id=collection_id, years=[year], output=path,
                       project=None, auth_source="auto")
        return path

    def run(path, refresh=False):
        return sync.sync_plan(store=store, plan_path=path, project=None,
                              auth_source="auto", refresh=refresh)

    return store, collection_id, responses, plan, run


def shot(number, seconds):
    return {"geometry": {"type": "Point", "coordinates": [0.1, 0.1]},
            "properties": {"shot_number": number, "delta_time": seconds}}


def test_sync_resume_extend_and_refresh(workflow):
    store, collection, responses, plan, run = workflow
    pages = [[shot("before", 31535999), shot("after", 31536000)]]
    responses[("A", 2018)] = pages
    first = plan(2018, "A")
    assert run(first)["records"] == 1
    original = active_files(store, collection)[0]["path"]

    added = plan(2018, "A", "B")
    assert run(first)["skipped_tasks"] == 1
    assert status_by_year(store, collection)[0]["missing_source_tables"] == 1
    responses[("B", 2018)] = [[shot("discard", 10)], RuntimeError("page interrupted")]
    failed = run(added)
    assert failed["skipped_tasks"] == 1 and len(failed["failed_tasks"]) == 1
    assert not list(store.rglob("*.partial"))
    assert [r["path"] for r in active_files(store, collection)] == [original]
    responses[("B", 2018)] = [[]]
    recovered = run(added)
    assert recovered["skipped_tasks"] == recovered["empty_tasks"] == 1
    assert run(added)["skipped_tasks"] == 2

    responses[("A", 2019)] = pages
    assert run(plan(2019, "A"))["records"] == 1
    assert active_files(store, collection)[0]["path"] == original
    assert validate(store=store, collection_id=collection, deep=True)["active_rows"] == 2
    responses[("A", 2018)] = [RuntimeError("refresh failed")]
    assert run(first, refresh=True)["status"] == "partial"
    assert active_files(store, collection)[0]["path"] == original
    annual = status_by_year(store, collection)
    assert [r["coverage_status"] for r in annual] == ["complete_with_refresh_failure", "complete"]
    assert query(store=store, collection_id=collection, start="2018-01-01", end="2020-01-01",
                 tile_ids=None, quality="all", columns=None, output=None)["n_records"] == 2

    responses[("A", 2018)] = pages
    assert run(first)["completed_tasks"] == 1
    assert active_files(store, collection)[0]["generation"] == 2
    assert validate(store=store, collection_id=collection, deep=True)["status"] == "complete"


def test_catalog_read_before_legacy_migration(workflow):
    store, collection, _, plan, _ = workflow
    plan(2018, "A")
    with database(store) as db:
        db.execute("ALTER TABLE year_scans DROP COLUMN source_table_ids_json")
        db.execute("ALTER TABLE year_scans DROP COLUMN plan_id")
    assert status_by_year(store, collection)[0]["coverage_status"] == "legacy_unverified"


def test_ctrl_c_then_resume_reconciles_previous_run(workflow):
    store, collection, responses, plan, run = workflow
    path = plan(2018, "A")
    responses[("A", 2018)] = [[shot("before", 1)], KeyboardInterrupt()]
    with pytest.raises(KeyboardInterrupt):
        run(path)
    assert active_files(store, collection) == []
    responses[("A", 2018)] = [[shot("before", 1)]]
    assert run(path)["records"] == 1
    with database(store) as db:
        running = db.execute("SELECT count(*) FROM runs WHERE status='running'").fetchone()[0]
    assert (len(list(store.rglob("*.partial"))), running) == (0, 0)


def test_plan_copy_registers_discovery_in_destination_store(workflow, tmp_path):
    store, collection, responses, plan, _ = workflow
    plan_path = plan(2018, "A")
    responses[("A", 2018)] = [[shot("copied-plan", 10)]]
    destination = tmp_path / "second-store"
    (destination / "collections").mkdir(parents=True)
    shutil.copytree(store / "collections" / collection, destination / "collections" / collection)
    with database(store) as db:
        config = json.loads(db.execute(
            "SELECT config_json FROM collections WHERE collection_id=?", (collection,)
        ).fetchone()[0])
    register_collection(destination, config)

    report = sync.sync_plan(
        store=destination, plan_path=plan_path, project=None, auth_source="auto"
    )
    assert report["status"] == "complete"
    assert status_by_year(destination, collection)[0]["coverage_status"] == "complete"
