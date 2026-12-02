from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
from itertools import islice
import json
from pathlib import Path
import time
from threading import Lock, local
import uuid
from typing import Callable

from . import __version__
from . import nasa_gedi
from .catalog import (
    begin_task, completed_task, commit_task, fail_task, finish_run, record_year_scans, start_run,
)
from .collection import MISSION_YEARS, PRODUCT, read_collection
from .ee_source import discover_tables, initialize, table_pages
from .schema import collection_schema
from .store import geojson, write_task


def make_plan(
    *, store: Path, collection_id: str, years: list[int] | None, output: Path,
    project: str | None, auth_source: str,
) -> dict[str, object]:
    config, collection_dir = read_collection(store, collection_id)
    product = config["product"]
    first, last = MISSION_YEARS[product]
    if years is None:
        years = list(range(first, (last or datetime.now(timezone.utc).year) + 1))
    earliest = 2018 if product == PRODUCT else first
    if not years or len(years) != len(set(years)) or any(
        type(year) is not int or not earliest <= year <= (last or 2100) for year in years
    ):
        raise ValueError(f"Years for {product} must be unique integers from {earliest} through {last or 2100}")
    aoi = geojson(collection_dir / "management_aoi.geojson")
    nasa = config["backend"] == "earthdata"
    ee, auth_summary = (None, {"source": "public-cmr"}) if nasa else initialize(project, auth_source)
    metrics = {"request_attempts": 0, "request_retries": 0, "request_seconds": 0.0}

    def request_event(name: str, payload: dict[str, object]) -> None:
        if name == "request_started":
            metrics["request_attempts"] += 1
        elif name == "request_retry":
            metrics["request_retries"] += 1
        if name in {"request_succeeded", "request_retry", "request_failed", "request_timeout"}:
            metrics["request_seconds"] += float(payload["elapsed_seconds"])

    sources = {}
    scan_times = {}
    for year in sorted(years):
        if product != PRODUCT:
            from .nasa_nsidc import discover_granules

            sources[str(year)] = discover_granules(product, str(config["product_version"]), aoi, year)
        elif nasa:
            sources[str(year)] = nasa_gedi.discover_granules(str(config["product_version"]), aoi, year)
        else:
            sources[str(year)] = discover_tables(ee, aoi, year, event=request_event)
        scan_times[str(year)] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    plan_id = uuid.uuid4().hex
    plan = {
        "protocol": "gedi-grits-plan-v1",
        "plan_id": plan_id,
        "gedi_grits_version": __version__,
        "created_at_utc": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "collection_id": collection_id,
        "collection_identity_sha256": config["identity_sha256"],
        "index_id": config["index_id"],
        "product": product,
        "backend": config["backend"],
        "years": sorted(years),
        "source_discovered_at_utc": scan_times,
        "auth_summary": auth_summary,
        "source_tasks": sources,
        "request_metrics": None if nasa else metrics,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    record_year_scans(
        store, collection_id,
        {year: [task["source_table_id"] for task in sources[str(year)]] for year in sorted(years)},
        {int(year): discovered_at for year, discovered_at in scan_times.items()},
        plan_id,
        _source_revisions(sources) if nasa else None,
    )
    return plan


def sync_plan(
    *, store: Path, plan_path: Path, project: str | None, auth_source: str,
    refresh: bool = False, progress: Callable[[str], None] | None = None, workers: int = 1,
    harmony_jobs: Path | None = None,
) -> dict[str, object]:
    store = store.expanduser().resolve()
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    _validate_plan(plan)
    collection_id = str(plan["collection_id"])
    config, collection_dir = read_collection(store, collection_id)
    if config["identity_sha256"] != plan.get("collection_identity_sha256"):
        raise ValueError("Plan belongs to a different collection definition")
    years = [int(year) for year in plan["years"]]
    nasa = config["backend"] == "earthdata"
    if type(workers) is not int or workers < 1 or (not nasa and workers != 1):
        raise ValueError("Workers must be a positive integer; parallel sync is available only for NASA Earthdata")
    product = config["product"]
    if plan.get("product", PRODUCT) != product:
        raise ValueError("Plan belongs to a different product")
    version = str(config["product_version"])
    revisions = _source_revisions(plan["source_tasks"]) if nasa else None
    if nasa and any((task.get("product_version") != version or task.get("product", PRODUCT) != product) for tasks in plan["source_tasks"].values()
                    for task in tasks):
        raise ValueError("Earthdata plan has a granule from a different product version")
    recovery_jobs = {}
    if harmony_jobs is not None:
        if not nasa or product != PRODUCT:
            raise ValueError("Harmony jobs apply only to NASA Earthdata GEDI collections")
        supplied = json.loads(harmony_jobs.read_bytes())
        concept_ids = {t["concept_id"] for tasks in plan["source_tasks"].values() for t in tasks}
        if not isinstance(supplied, dict) or set(supplied) - concept_ids:
            raise ValueError("Harmony jobs must map granule concept IDs from this plan to job UUIDs")
        for concept_id, value in supplied.items():
            if not isinstance(value, str):
                raise ValueError(f"Harmony job ID for {concept_id} must be a UUID")
            recovery_jobs[concept_id] = str(uuid.UUID(value))
    discovered_at = {
        str(year): datetime.fromisoformat(
            plan["source_discovered_at_utc"][str(year)].replace("Z", "+00:00")
        ).astimezone(timezone.utc).isoformat(timespec="microseconds")
        for year in years
    }
    record_year_scans(
        store,
        collection_id,
        {year: [task["source_table_id"] for task in plan["source_tasks"][str(year)]] for year in years},
        {year: discovered_at[str(year)] for year in years},
        str(plan["plan_id"]),
        revisions,
    )
    aoi = geojson(collection_dir / "management_aoi.geojson")
    ee, auth_summary = (None, {"source": "earthdata-login"}) if nasa else initialize(project, auth_source)
    nasa_session = None
    schema = collection_schema(list(config["product_fields"]), version, product)
    run_id = start_run(store, collection_id, years)
    run_dir = store / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    started = time.perf_counter()
    metrics = {"request_attempts": 0, "request_retries": 0, "request_seconds": 0.0}

    def request_event(name: str, payload: dict[str, object]) -> None:
        if name == "request_started":
            metrics["request_attempts"] += 1
        elif name == "request_retry":
            metrics["request_retries"] += 1
        if name in {"request_succeeded", "request_retry", "request_failed", "request_timeout"}:
            metrics["request_seconds"] += float(payload["elapsed_seconds"])

    report: dict[str, object] = {
        "run_id": run_id,
        "backend": config["backend"],
        "collection_id": collection_id,
        "years": years,
        "refresh": refresh,
        "workers": workers,
        "auth_summary": auth_summary,
        "planned_tasks": 0,
        "completed_tasks": 0,
        "skipped_tasks": 0,
        "failed_tasks": [],
        "interrupted_tasks": [],
        "empty_tasks": 0,
        "records": 0,
        "reused_records": 0,
        "written_parquet_bytes": 0,
        "downloaded_bytes": None if nasa else 0,
        "reused_bytes": 0,
        "pages": 0,
        "request_attempts": 0,
        "request_retries": 0,
        "request_seconds": 0.0,
        "run_dir": str(run_dir),
    }
    if nasa:
        # Earth Engine counters do not measure Harmony jobs or HDF5 transfers.
        metrics = dict.fromkeys(metrics)
        report["http_transfer_bytes"] = None
    if recovery_jobs:
        report["requested_harmony_jobs"] = recovery_jobs
    jobs = [(year, task) for year in years for task in plan["source_tasks"][str(year)]]
    report["planned_tasks"] = len(jobs)
    state_lock = Lock()
    worker_state = local()
    sessions = ExitStack()
    fields = list(config["product_fields"])

    def sync_one(year, task):
        nonlocal nasa_session
        table_id = task["source_table_id"]
        revision = revisions[year][table_id] if nasa else None
        with state_lock:
            previous = completed_task(store, collection_id, table_id, year, schema)
            if previous is not None and not refresh and previous["revision_id"] == revision:
                report["skipped_tasks"] += 1
                report["reused_records"] += int(previous["row_count"])
                report["reused_bytes"] += int(previous["size_bytes"])
                return
            if nasa and nasa_session is None:
                nasa_session = nasa_gedi.authenticated_session()
            session = nasa_session
            if workers > 1:
                # earthaccess caches its Session. Copy its auth hooks, cookies and adapters
                # into a separate session/connection pool for each worker.
                if not hasattr(worker_state, "session"):
                    worker_state.session = sessions.enter_context(deepcopy(nasa_session))
                session = worker_state.session
            if progress:
                progress(f"start year={year} source={table_id}")
            generation = begin_task(store, collection_id, table_id, year, run_id)

        def report_pages():
            if product != PRODUCT:
                from .nasa_nsidc import granule_pages

                pages = granule_pages(task, aoi, year, fields, session=session)
            elif nasa:
                job_id = recovery_jobs.get(task.get("concept_id"))
                options = {"harmony_job_id": job_id} if job_id else {}
                pages = nasa_gedi.granule_pages(task, aoi, year, fields, session=session, **options)
            else:
                pages = table_pages(ee, table_id, aoi, year, fields, event=request_event)
            for page_number, page in enumerate(pages, start=1):
                with state_lock:
                    report["pages"] += 1
                    if progress:
                        progress(f"page year={year} source={table_id} page={page_number} rows={len(page)}")
                yield page

        try:
            relative, row_count, size_bytes, digest, extent = write_task(
                store=store, collection_id=collection_id, table_id=table_id, year=year,
                generation=generation, run_id=run_id, product_fields=fields,
                version=version, product=product, aoi_geojson=aoi, pages=report_pages(),
            )
            with state_lock:
                commit_task(
                    store, collection_id=collection_id, table_id=table_id, year=year,
                    generation=generation, relative_path=relative, row_count=row_count,
                    size_bytes=size_bytes, sha256=digest, extent=extent, revision_id=revision,
                )
                report["completed_tasks"] += 1
                report["records"] += row_count
                report["written_parquet_bytes"] += size_bytes
                if not nasa:
                    report["downloaded_bytes"] = report["written_parquet_bytes"]
                if row_count == 0:
                    report["empty_tasks"] += 1
                if progress:
                    progress(f"complete year={year} source={table_id} rows={row_count} bytes={size_bytes}")
        except KeyboardInterrupt as exc:
            message = f"{type(exc).__name__}: download interrupted"
            with state_lock:
                fail_task(store, collection_id, table_id, year, message, status="interrupted")
                report["interrupted_tasks"].append({"source_table_id": table_id, "year": year, "error": message})
            raise
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            with state_lock:
                fail_task(store, collection_id, table_id, year, message)
                report["failed_tasks"].append({"source_table_id": table_id, "year": year, "error": message})
                if progress:
                    progress(f"failed year={year} source={table_id} error={type(exc).__name__}")

    try:
        with sessions:
            if workers == 1:
                for year, task in jobs:
                    sync_one(year, task)
            else:
                _run_parallel(jobs, sync_one, workers)
        status = "partial" if report["failed_tasks"] else "complete"
        report.update(metrics)
        report["elapsed_seconds"] = time.perf_counter() - started
        report["status"] = status
        (run_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        finish_run(store, run_id, status, report)
        return report
    except KeyboardInterrupt as exc:
        report.update(metrics)
        report["elapsed_seconds"] = time.perf_counter() - started
        report["fatal_error"] = f"{type(exc).__name__}: interrupted"
        report["status"] = "interrupted"
        (run_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        finish_run(store, run_id, "interrupted", report)
        raise
    except Exception as exc:
        report.update(metrics)
        report["elapsed_seconds"] = time.perf_counter() - started
        report["fatal_error"] = f"{type(exc).__name__}: {exc}"
        (run_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        finish_run(store, run_id, "failed", report)
        raise


def _run_parallel(jobs, sync_one, workers: int) -> None:
    remaining = iter(jobs)
    executor = ThreadPoolExecutor(max_workers=workers)
    try:
        pending = {executor.submit(sync_one, *job) for job in islice(remaining, workers)}
        while pending:
            finished, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in finished:
                future.result()
            # Submit new downloads only after the previous outcomes are known.
            pending.update(executor.submit(sync_one, *job) for job in islice(remaining, len(finished)))
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


def _source_revisions(sources: dict) -> dict[int, dict[str, int]]:
    return {int(year): {task["source_table_id"]: int(task["revision_id"]) for task in tasks}
            for year, tasks in sources.items()}


def _validate_plan(plan: object) -> None:
    if not isinstance(plan, dict) or plan.get("protocol") != "gedi-grits-plan-v1":
        raise ValueError("Unsupported or malformed GEDI plan")
    years = plan.get("years")
    source_tasks = plan.get("source_tasks")
    discovered_at = plan.get("source_discovered_at_utc")
    if (
        not isinstance(years, list)
        or not years
        or any(type(year) is not int or year < 2003 or year > 2100 for year in years)
        or len(years) != len(set(years))
        or not isinstance(source_tasks, dict)
        or set(source_tasks) != {str(year) for year in years}
        or not isinstance(discovered_at, dict)
        or set(discovered_at) != {str(year) for year in years}
        or not isinstance(plan.get("plan_id"), str)
        or not plan["plan_id"]
        or not isinstance(plan.get("collection_id"), str)
        or not plan["collection_id"]
        or not isinstance(plan.get("collection_identity_sha256"), str)
        or not plan["collection_identity_sha256"]
    ):
        raise ValueError("GEDI plan must list each requested year and its complete source table set")
    for year in years:
        try:
            timestamp = datetime.fromisoformat(discovered_at[str(year)].replace("Z", "+00:00"))
        except (AttributeError, ValueError):
            raise ValueError(f"GEDI plan has an invalid discovery timestamp for {year}") from None
        if timestamp.tzinfo is None:
            raise ValueError(f"GEDI plan discovery timestamp for {year} must include a timezone")
        tasks = source_tasks[str(year)]
        if not isinstance(tasks, list):
            raise ValueError(f"GEDI plan source list for {year} must be a list")
        ids = [task.get("source_table_id") for task in tasks if isinstance(task, dict)]
        if len(ids) != len(tasks) or any(not isinstance(source_id, str) or not source_id for source_id in ids):
            raise ValueError(f"GEDI plan has an invalid source table entry for {year}")
        if len(ids) != len(set(ids)):
            raise ValueError(f"GEDI plan repeats a source table ID for {year}")

