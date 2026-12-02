"""Exercise the string filters given to EE using timestamps like those in the saved GBA index."""

from unittest.mock import MagicMock

import pytest

from gedi_grits import ee_source


@pytest.mark.parametrize(
    "timestamp, comparison, expected",
    [
        ("2021-01-01T00:00:00.000Z", "gte", True),
        ("2021-01-01T00:00:00.123Z", "gte", True),
        ("2022-01-01T00:00:00.000Z", "lt", False),
        ("2022-01-01T00:00:00Z", "lt", False),
        ("2021-12-31T23:59:59.999Z", "lt", True),
    ],
)
def test_index_overlap_bounds(monkeypatch, timestamp, comparison, expected):
    ee = MagicMock()
    monkeypatch.setattr(ee_source, "_pages", lambda *args, **kwargs: [])
    aoi = {"type": "Polygon", "coordinates": [[[0, 0], [0, 1], [1, 1], [0, 0]]]}
    ee_source.discover_tables(ee, aoi, 2021)
    if comparison == "gte":
        field, bound = ee.Filter.gte.call_args.args
        assert field == "time_end"
        included = timestamp >= bound
    else:
        field, bound = ee.Filter.lt.call_args.args
        assert field == "time_start"
        included = timestamp < bound
    assert included == expected, (timestamp, comparison, bound)
