from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import Any

from .collection import INDEX_ID


def initialize(project: str | None = None, auth_source: str = "auto") -> tuple[Any, dict[str, str]]:
    try:
        from aef_grits.earth_engine import initialize as initialize_earth_engine
    except ImportError as exc:
        raise RuntimeError("Install the GEE extra: pip install -e '.[gee]'") from exc
    ee, resolved = initialize_earth_engine(
        project=project,
        auth_source=auth_source,
        request_timeout_seconds=300,
        return_auth=True,
    )
    return ee, resolved.public_summary()


def _pages(
    ee: Any, expression: Any, *, page_size: int = 1000,
    event: Callable[[str, dict[str, Any]], None] | None = None,
) -> Iterator[list[dict[str, Any]]]:
    from aef_grits.earth_engine import RequestPolicy, execute_with_retry

    token = None
    while True:
        params: dict[str, Any] = {"expression": expression, "pageSize": page_size}
        if token:
            params["pageToken"] = token
        response = execute_with_retry(
            "GEDI computeFeatures",
            lambda: ee.data.computeFeatures(params),
            RequestPolicy(timeout_seconds=300, max_retries=4),
            event=event,
        )
        features = response.get("features", [])
        yield features
        token = response.get("nextPageToken")
        if not token:
            break


def _year_delta_seconds(year: int) -> tuple[float, float]:
    origin = datetime(2018, 1, 1, tzinfo=timezone.utc)
    start = (datetime(year, 1, 1, tzinfo=timezone.utc) - origin).total_seconds()
    end = (datetime(year + 1, 1, 1, tzinfo=timezone.utc) - origin).total_seconds()
    return start, end


def discover_tables(
    ee: Any, aoi_geojson: dict[str, Any], year: int,
    event: Callable[[str, dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    # The index stores UTC ISO strings with varying fractional precision. A bare
    # second boundary sorts before every representation of that same instant.
    start = datetime(year, 1, 1, tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    end = datetime(year + 1, 1, 1, tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    aoi = ee.Geometry(_geometry(aoi_geojson), geodesic=False)
    index = (
        ee.FeatureCollection(INDEX_ID)
        .filterBounds(aoi)
        .filter(ee.Filter.lt("time_start", end))
        .filter(ee.Filter.gte("time_end", start))
        .select(["table_id", "time_start", "time_end"])
    )
    features = [feature for page in _pages(ee, index, event=event) for feature in page]
    by_id = {}
    for feature in features:
        props = feature.get("properties", {})
        table_id = str(props["table_id"])
        by_id[table_id] = {
            "source_table_id": table_id,
            "time_start": props.get("time_start"),
            "time_end": props.get("time_end"),
        }
    return [by_id[key] for key in sorted(by_id)]


def table_pages(
    ee: Any,
    table_id: str,
    aoi_geojson: dict[str, Any],
    year: int,
    product_fields: list[str],
    event: Callable[[str, dict[str, Any]], None] | None = None,
) -> Iterator[list[dict[str, Any]]]:
    start, end = _year_delta_seconds(year)
    expression = (
        ee.FeatureCollection(table_id)
        .filterBounds(ee.Geometry(_geometry(aoi_geojson), geodesic=False))
        .filter(ee.Filter.gte("delta_time", start))
        .filter(ee.Filter.lt("delta_time", end))
        .select(product_fields)
    )
    yield from _pages(ee, expression, event=event)


def _geometry(aoi_geojson: dict[str, Any]) -> dict[str, Any]:
    if aoi_geojson.get("type") == "FeatureCollection":
        features = aoi_geojson.get("features", [])
        if len(features) != 1:
            raise ValueError("Expected one management geometry")
        return features[0]["geometry"]
    if aoi_geojson.get("type") == "Feature":
        return aoi_geojson["geometry"]
    return aoi_geojson

