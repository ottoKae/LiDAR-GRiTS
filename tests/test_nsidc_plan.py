from datetime import datetime, timezone

import pytest

from gedi_grits import nasa_nsidc
from gedi_grits.collection import create_collection
from gedi_grits.sync import make_plan, sync_plan
from test_storage_contracts import _write_grid


@pytest.mark.parametrize("product,version,first,last", [
    ("GLAH14", "034", 2003, 2009), ("ATL08", "007", 2018, None),
])
def test_mission_history_and_empty_plan_replay(tmp_path, monkeypatch, product, version, first, last):
    grid, store, path = tmp_path / "grid.parquet", tmp_path / "store", tmp_path / "plan.json"
    _write_grid(grid)
    config = create_collection(name="area", product=product, mgrs_grid=grid, tile_ids=["T1"], store=store)
    calls = []

    def empty_cmr(source, release, area, year):
        calls.append((source, release, year))
        return []

    monkeypatch.setattr(nasa_nsidc, "discover_granules", empty_cmr)
    plan = make_plan(store=store, collection_id=config["collection_id"], years=None, output=path,
                     project=None, auth_source="auto")
    years = list(range(first, (last or datetime.now(timezone.utc).year) + 1))
    assert plan["years"] == years
    assert calls == [(product, version, year) for year in years]
    result = sync_plan(store=store, plan_path=path, project=None, auth_source="auto")
    assert result["status"] == "complete" and result["planned_tasks"] == 0
