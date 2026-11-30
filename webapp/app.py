"""
Local web app around the JobSpy library.

Endpoints:
* ``GET  /``            -> serves the single-page UI.
* ``POST /search``      -> runs a search (Italy preset or remote-only) and returns JSON.
* ``POST /feedback``    -> stores a like/dislike for a job.
* ``GET  /export``      -> downloads the last search result as CSV or XLSX.

It is intentionally single-process and stateless except for:
* the SQLite feedback DB (see ``storage.py``), and
* the last search result kept in memory so ``/export`` can reuse it.

This is meant for local, personal use (run via Docker); it does no auth: Authentik guards the
web login. Every API route is also served as ``/mobile/<route>`` for the iOS app, behind
``X-Api-Key`` == ``MOBILE_API_KEY`` (see ``_MobileGate`` and docs/mobile-api.md).
"""

from __future__ import annotations

import datetime
import hmac
import io
import math
import os
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import pandas as pd
import requests
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, HttpUrl, StringConstraints, field_validator
from starlette.routing import Match, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from jobspy.freehire import (
    FreehireClient,
    check_city,
    FreehireError,
    fetch_postings,
    search_params,
    to_post,
    to_source_row,
)
from jobspy.presets import (
    ITALY_EXTRA_SITES,
    ITALY_LOCAL_SITES,
    REMOTE_ONLY_SITES,
    search_italy,
    search_remote,
    search_site,
)

import analyzer
import ats_liveness
import channel_filters
import cv_match
import cv_render
import cv_review
import gare
import pa
import storage

app = FastAPI(title="JobSpy Web", version="2.0.0")

# Columns we expose to the frontend (subset of JobSpy's DataFrame).
_DISPLAY_COLUMNS = [
    "site",
    "title",
    "company",
    "location",
    "is_remote",
    "job_type",
    "date_posted",
    "job_url",
]

# Columns needed for analysis (adds description on top of display columns).
_ANALYSIS_COLUMNS = _DISPLAY_COLUMNS + ["description"]

# Rich columns pulled straight from the JobSpy DataFrame (same name in DB).
_RICH_PASSTHROUGH = [
    "job_url_direct",
    "company_url",
    "company_industry",
    "company_logo",
    "banner_photo_url",
    "job_level",
    "job_function",
    "emails",
    "skills",
]
# DataFrame compensation columns -> DB salary columns.
_SALARY_MAP = {
    "min_amount": "salary_min",
    "max_amount": "salary_max",
    "currency": "salary_currency",
    "interval": "salary_interval",
}
# Full column set stored for a channel job (rich detail page + analysis).
_FULL_COLUMNS = _ANALYSIS_COLUMNS + _RICH_PASSTHROUGH + list(_SALARY_MAP.keys())

# Parallel DeepSeek calls while analyzing. Every job gets analyzed; this only
# bounds how many requests are in flight at once.
_ANALYSIS_WORKERS = int(os.environ.get("ANALYSIS_WORKERS", "5"))

# A job with no like/dislike leaves the feed this many days after it was first
# seen. It is archived, never deleted.
_FEED_DAYS = int(os.environ.get("FEED_DAYS", "7"))

# Default recency window (hours_old) for /maintenance/recency.
_RECENCY_DAYS = 14

# Hour of the day (local time, 0-23) at which channels refresh. Default 09:00.
_REFRESH_HOUR = int(os.environ.get("REFRESH_HOUR", "9"))
_REFRESH_MINUTE = int(os.environ.get("REFRESH_MINUTE", "0"))

# The most recent search result, reused by /export. Single-user local app.
_last_result: pd.DataFrame = pd.DataFrame()

# Serialize scraping so the scheduler and manual actions don't overlap.
_scrape_lock = threading.Lock()


class SearchRequest(BaseModel):
    mode: Literal["italy", "remote"] = "italy"
    search_term: str = Field(..., min_length=1)
    location: str = ""
    distance_km: int = Field(25, ge=1, le=500)
    results_wanted: int = Field(25, ge=1, le=500)
    hours_old: int | None = Field(None, ge=1)
    sites: list[str] | None = None
    include_linkedin: bool = True


class FeedbackRequest(BaseModel):
    job_url: str = Field(..., min_length=1)
    verdict: Literal["like", "dislike"] | None = None
    title: str = ""
    company: str = ""
    site: str = ""


# All sites that can back a channel.
_ALL_SITES = ITALY_LOCAL_SITES + ITALY_EXTRA_SITES + REMOTE_ONLY_SITES


Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
WorkMode = Literal["any", "remote", "remote_or_hybrid"]


class ChannelRequest(BaseModel):
    site: str = Field(..., min_length=1)
    search_term: str = Field(..., min_length=1)
    name: str = ""
    location: str = ""
    distance_km: int = Field(25, ge=1, le=500)
    results_wanted: int = Field(25, ge=1, le=500)
    hours_old: int | None = Field(None, ge=1)
    is_remote: bool = False
    include_keywords: list[Keyword] = Field(default_factory=list, max_length=30)
    exclude_keywords: list[Keyword] = Field(default_factory=list, max_length=30)
    exclude_companies: list[Keyword] = Field(default_factory=list, max_length=30)
    work_mode: WorkMode = "any"
    company_slug: str = Field("", max_length=200)


class ChannelUpdate(BaseModel):
    """Partial update: only the fields sent are changed."""
    site: str | None = Field(None, min_length=1)
    search_term: str | None = Field(None, min_length=1)
    name: str | None = None
    location: str | None = None
    distance_km: int | None = Field(None, ge=1, le=500)
    results_wanted: int | None = Field(None, ge=1, le=500)
    hours_old: int | None = Field(None, ge=1)
    is_remote: bool | None = None
    include_keywords: list[Keyword] | None = Field(None, max_length=30)
    exclude_keywords: list[Keyword] | None = Field(None, max_length=30)
    exclude_companies: list[Keyword] | None = Field(None, max_length=30)
    work_mode: WorkMode | None = None
    company_slug: str | None = Field(None, max_length=200)


def _check_company_slug(site: str, company_slug: str | None) -> None:
    if company_slug and site != "freehire":
        raise HTTPException(status_code=422, detail="company_slug vale solo per i canali freehire.")


@app.on_event("startup")
def _startup() -> None:
    storage.init_db()
    storage.mark_interrupted_logs()
    for area in _AREAS:
        area.store.init_tables()
    # Re-read the mounted CV at every start: a changed PDF becomes a new CV
    # version (older analyses stay linked to the CV they were made with).
    try:
        # The mounted PDF only seeds an empty CV library; afterwards the
        # default CV chosen in the UI drives the analyses.
        cv_text = analyzer.extract_pdf_text()
        if cv_text:
            storage.seed_cv_from_text(cv_text)
    except Exception:
        # CV is optional; never block startup on parsing issues.
        traceback.print_exc()

    # Apply the feed rule right away, then analyze whatever is still missing.
    storage.configure_analysis(analyzer.MODEL, analyzer.PROMPT_VERSION)
    _archive_stale(trigger="startup")
    _kick_analysis(trigger="startup")

    # Start the background scheduler that refreshes channels daily at a fixed hour.
    thread = threading.Thread(target=_scheduler_loop, daemon=True)
    thread.start()
    print(
        "[scheduler] started (daily at %02d:%02d local)"
        % (_REFRESH_HOUR, _REFRESH_MINUTE),
        flush=True,
    )


def _clean_records(
    df: pd.DataFrame, columns: list[str] | None = None
) -> list[dict[str, Any]]:
    """Turn a JobSpy DataFrame into JSON-safe records for the frontend."""
    if df is None or df.empty:
        return []

    subset = df.reindex(columns=columns or _DISPLAY_COLUMNS).copy()
    # date_posted may be datetime/date/NaT -> stringify safely.
    if "date_posted" in subset:
        subset["date_posted"] = subset["date_posted"].astype(str)

    records: list[dict[str, Any]] = []
    for row in subset.to_dict(orient="records"):
        clean: dict[str, Any] = {}
        for key, value in row.items():
            # Replace NaN/NaT/None with None so JSON stays valid.
            if value is None or (isinstance(value, float) and math.isnan(value)):
                clean[key] = None
            elif str(value) in ("NaT", "nan", "None"):
                clean[key] = None
            else:
                clean[key] = value
        # Rename compensation columns to the DB salary_* names.
        for src, dst in _SALARY_MAP.items():
            if src in clean:
                clean[dst] = clean.pop(src)
        records.append(clean)
    return records


def _raw_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Every column JobSpy returned, row by row (same order as _clean_records)."""
    if df is None or df.empty:
        return []
    return _clean_records(df, list(df.columns))


def _with_raw(df: pd.DataFrame, columns: list[str]) -> list[dict[str, Any]]:
    """Records for storage, each carrying its full JobSpy row under ``_raw``."""
    records = _clean_records(df, columns)
    for rec, raw in zip(records, _raw_records(df)):
        rec["_raw"] = raw
    return records


# --------------------------------------------------------------------------- #
# AI analysis                                                                  #
# --------------------------------------------------------------------------- #
# Every job in the DB gets analyzed. A single background worker drains the
# backlog (jobs without an analysis); refreshes just "kick" it. Each attempt,
# failed ones included, is stored in analysis_runs.

_analysis_state = threading.Lock()
_analysis_running = False
_analysis_requested = False


def _analyze_one(rec: dict[str, Any], cv_text: str, cv_version_id: int | None, context_key: str) -> bool:
    """Analyze one job, store the attempt, return True on success."""
    base = {
        "context_key": context_key,
        "provider": analyzer.PROVIDER,
        "model": analyzer.MODEL,
        "prompt_version": analyzer.PROMPT_VERSION,
        "cv_version_id": cv_version_id,
    }
    try:
        out = analyzer.analyze_job(rec, cv_text)
    except Exception as exc:
        storage.add_analysis_run(
            rec["job_url"], {**base, "status": "error", "error": f"{type(exc).__name__}: {exc}"[:1000]}
        )
        return False
    storage.add_analysis_run(
        rec["job_url"],
        {
            **base,
            "status": "ok",
            "result": out["result"],
            "raw_response": out["raw"],
            "input_tokens": out["input_tokens"],
            "output_tokens": out["output_tokens"],
            "latency_ms": out["latency_ms"],
        },
    )
    storage.set_analysis(rec["job_url"], out["result"], context_key)
    return True


def _analyze_backlog(trigger: str) -> None:
    """Analyze every job still missing an analysis, logging one event per run."""
    if not analyzer.is_configured():
        return
    pending_total = storage.count_pending_analysis()
    if not pending_total:
        return
    log_id = storage.start_log({"kind": "analysis", "trigger": trigger, "found": pending_total})
    t0 = time.monotonic()
    ok = failed = 0
    try:
        cv_text = storage.get_cv_text()
        cv_version_id = storage.current_cv_version_id()
        context_key = storage.analysis_context()
        seen: set[str] = set()
        while True:
            batch = storage.jobs_pending_analysis(50, exclude=seen)
            if not batch:
                break
            seen.update(r["job_url"] for r in batch)
            with ThreadPoolExecutor(max_workers=_ANALYSIS_WORKERS) as pool:
                for success in pool.map(lambda r: _analyze_one(r, cv_text, cv_version_id, context_key), batch):
                    ok += success
                    failed += not success
    except Exception as exc:
        storage.finish_log(log_id, {
            "status": "error", "error": str(exc)[:500], "analyzed": ok,
            "analysis_failed": failed, "duration_ms": int((time.monotonic() - t0) * 1000),
        })
        raise
    storage.finish_log(log_id, {
        "status": "ok" if ok or not failed else "error",
        "error": None if ok or not failed else "Tutte le analisi sono fallite: vedi analysis_runs",
        "analyzed": ok, "analysis_failed": failed,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    })


def _analysis_worker(trigger: str) -> None:
    global _analysis_running, _analysis_requested
    while True:
        with _analysis_state:
            if not _analysis_requested:
                _analysis_running = False
                return
            _analysis_requested = False
        try:
            _analyze_backlog(trigger)
        except Exception:
            traceback.print_exc()


def _kick_analysis(trigger: str = "manual") -> None:
    """Make sure the backlog gets analyzed soon, without blocking the caller."""
    global _analysis_running, _analysis_requested
    with _analysis_state:
        _analysis_requested = True
        if _analysis_running:
            return
        _analysis_running = True
    threading.Thread(target=_analysis_worker, args=(trigger,), daemon=True).start()


def _refresh_channel(channel: dict[str, Any], trigger: str = "manual") -> int:
    """Scrape a channel's site+query and persist every job and sighting.

    Returns the number of jobs new to this channel. Scraping is serialized via
    ``_scrape_lock`` so the scheduler and manual triggers don't overlap. The
    run is logged; AI analysis of the new jobs happens in the background.
    """
    log_id = storage.start_log({
        "kind": "refresh",
        "trigger": trigger,
        "channel_id": channel["id"],
        "channel_name": channel.get("name") or channel["search_term"],
        "site": channel["site"],
    })
    t0 = time.monotonic()
    try:
        with _scrape_lock:
            df = search_site(
                channel["site"],
                channel["search_term"],
                location=channel.get("location") or "",
                distance_km=channel.get("distance_km") or 25,
                results_wanted=channel.get("results_wanted") or 25,
                hours_old=channel.get("hours_old"),
                is_remote=bool(channel.get("is_remote")),
                company_slug=channel.get("company_slug") or "",
            )
            # A scraper that called fail() may still return the pages it got:
            # keep them, but the run is an error, not a quiet "0 new".
            errors = df.attrs.get("errors") or {}
            scrape_error = "; ".join(f"{site}: {msg}" for site, msg in errors.items()) or None
            records = _with_raw(df, _FULL_COLUMNS)
            records, removed = channel_filters.filter_records(records, channel)
            new_count = storage.upsert_channel_jobs(channel["id"], records, run_id=log_id)
            kept = {r["job_url"] for r in records}
            storage.upsert_job_sources(
                [row for row in df.attrs.get("source_rows") or [] if row["job_url"] in kept]
            )
    except Exception as exc:
        storage.finish_log(log_id, {
            "status": "error", "error": str(exc)[:500],
            "duration_ms": int((time.monotonic() - t0) * 1000),
        })
        raise
    storage.finish_log(log_id, {
        "status": "error" if scrape_error else "ok", "error": (scrape_error or "")[:500] or None,
        "found": len(records) + removed, "new_count": new_count, "removed": removed,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    })
    return new_count


# The non-job areas (Concorsi PA, Gare P.IVA): own tables, API and pages.
_AREAS = (pa.AREA, gare.AREA)


def _refresh_areas(trigger: str) -> None:
    """Refresh and analyze each area; one failing area never stops the others (ADR 004)."""
    for area in _AREAS:
        try:
            area.refresh_all(trigger)
            area.analyze_pending(trigger)
        except Exception:
            print("[scheduler] area %s failed:" % area.store.p, flush=True)
            traceback.print_exc()


def _seconds_until_next_run() -> float:
    """Seconds from now until the next _REFRESH_HOUR:_REFRESH_MINUTE (local time)."""
    now = datetime.datetime.now()
    target = now.replace(
        hour=_REFRESH_HOUR, minute=_REFRESH_MINUTE, second=0, microsecond=0
    )
    if target <= now:
        target += datetime.timedelta(days=1)
    return (target - now).total_seconds()


def _refresh_all_channels() -> None:
    """Refresh every channel, analyze everything new, then clean the feed."""
    for channel in storage.list_channels():
        try:
            new_count = _refresh_channel(channel, trigger="scheduler")
            print(
                "[scheduler] channel %s (%s): %d new"
                % (channel["id"], channel["site"], new_count),
                flush=True,
            )
        except Exception:
            print("[scheduler] channel %s failed:" % channel.get("id"), flush=True)
            traceback.print_exc()
    _check_source_closures(trigger="scheduler")
    _check_ats_closures(trigger="scheduler")
    _kick_analysis(trigger="scheduler")
    _archive_stale(trigger="scheduler")
    _refresh_areas(trigger="scheduler")
    try:
        print("[scheduler] backup: %s" % storage.backup_db("daily"), flush=True)
    except Exception:
        traceback.print_exc()


def _archive_stale(days: int = _FEED_DAYS, trigger: str = "manual") -> int:
    """Archive jobs left without a verdict for ``days`` and log it."""
    t0 = time.monotonic()
    log_id = storage.start_log({"kind": "archive", "trigger": trigger})
    try:
        archived = storage.archive_stale_jobs(days)
    except Exception as exc:
        storage.finish_log(log_id, {"status": "error", "error": str(exc)[:500]})
        traceback.print_exc()
        return 0
    storage.finish_log(log_id, {
        "status": "ok", "removed": archived,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    })
    print("[scheduler] archived %d jobs without a verdict after %d days" % (archived, days), flush=True)
    return archived


def _check_source_closures(trigger: str = "manual", client: FreehireClient | None = None) -> int:
    """Ask freehire whether its jobs still in the feed have closed; archive the
    closed ones without a verdict or application. Unanswered checks change nothing."""
    jobs = storage.source_jobs_to_check()
    if not jobs:
        return 0
    client = client or FreehireClient()
    log_id = storage.start_log({"kind": "archive", "trigger": "source_closed", "found": len(jobs)})
    t0 = time.monotonic()
    archived = 0
    error = None
    for job in jobs:
        try:
            closed_at = client.job(job["slug"]).get("closed_at")
        except FreehireError as exc:
            if exc.status in (403, 429):
                error = str(exc)  # back off until tomorrow (ADR 004)
                break
            continue
        if closed_at != job["closed_at"]:
            archived += storage.set_source_closed(job["job_url"], closed_at)
    storage.finish_log(log_id, {
        "status": "error" if error else "ok", "error": error, "removed": archived,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    })
    print("[scheduler] %d jobs closed at the source archived (%s)" % (archived, trigger), flush=True)
    return archived


def _check_ats_closures(trigger: str = "manual", session: requests.Session | None = None) -> int:
    """Ask the ATS behind each job without a verdict or application whether the
    posting closed (ats_liveness); archive the clearly closed ones."""
    jobs = []
    for job in storage.ats_jobs_to_check():
        url = job["job_url_direct"] or job["job_url"]
        if ats_liveness.plan(url):
            jobs.append((job["job_url"], url))
    if not jobs:
        return 0
    log_id = storage.start_log({"kind": "archive", "trigger": "ats_closed", "found": len(jobs)})
    t0 = time.monotonic()
    archived = 0
    # shortcut: one request at a time, at most 8 s each; parallelize per host if the feed grows past a few hundred ATS jobs.
    http = session or requests.Session()
    for job_url, url in jobs:
        if ats_liveness.verdict(url, http) == ats_liveness.CLOSED:
            archived += storage.archive_closed_at_source(job_url)
    storage.finish_log(log_id, {"status": "ok", "removed": archived, "duration_ms": int((time.monotonic() - t0) * 1000)})
    print("[scheduler] %d ATS jobs closed at the source archived (%s)" % (archived, trigger), flush=True)
    return archived


def _scheduler_loop() -> None:
    """Sleep until the next daily run time, refresh all channels, repeat."""
    while True:
        delay = _seconds_until_next_run()
        print(
            "[scheduler] next run in %.0f min (at %02d:%02d local)"
            % (delay / 60, _REFRESH_HOUR, _REFRESH_MINUTE),
            flush=True,
        )
        time.sleep(delay)
        try:
            _refresh_all_channels()
        except Exception:
            traceback.print_exc()


@app.post("/search")
def run_search(req: SearchRequest) -> dict[str, Any]:
    global _last_result

    try:
        if req.mode == "remote":
            df = search_remote(
                req.search_term,
                results_wanted=req.results_wanted,
                sites=req.sites,
                hours_old=req.hours_old,
            )
        else:
            if not req.location.strip():
                raise HTTPException(
                    status_code=422,
                    detail="Per la ricerca in Italia serve una localita (es. 'Verona, Veneto').",
                )
            df = search_italy(
                req.search_term,
                req.location,
                distance_km=req.distance_km,
                results_wanted=req.results_wanted,
                hours_old=req.hours_old,
                include_linkedin=req.include_linkedin,
                sites=req.sites,
            )
    except HTTPException:
        raise
    except Exception as exc:  # scraping failures, network, etc.
        raise HTTPException(status_code=502, detail=f"Errore durante lo scraping: {exc}") from exc

    _last_result = df if df is not None else pd.DataFrame()

    # Persist raw jobs (with description + rich columns) and analyze new ones.
    storage.upsert_jobs(_with_raw(_last_result, _FULL_COLUMNS))
    _kick_analysis()

    return {
        "count": int(len(_last_result)),
        "jobs": _clean_records(_last_result),
        "feedback": storage.get_all_feedback(),
        "analysis": storage.get_all_analysis(),
        "analyzer_configured": analyzer.is_configured(),
    }


@app.post("/feedback")
def set_feedback(req: FeedbackRequest) -> dict[str, Any]:
    storage.set_feedback(
        req.job_url,
        req.verdict,
        title=req.title,
        company=req.company,
        site=req.site,
    )
    return {"ok": True, "job_url": req.job_url, "verdict": req.verdict}


@app.get("/export")
def export(format: Literal["csv", "xlsx"] = "csv") -> StreamingResponse:
    # Prefer the last in-memory search; otherwise fall back to all stored jobs
    # so export still works after a page refresh / container restart.
    if _last_result is not None and not _last_result.empty:
        source = _last_result
    else:
        source = pd.DataFrame(storage.get_all_jobs(include_archived=True))
    if source is None or source.empty:
        raise HTTPException(status_code=404, detail="Nessun risultato da esportare: fai prima una ricerca.")

    df = source.reindex(columns=_DISPLAY_COLUMNS).copy()
    # Attach the stored verdict as a column so the export reflects likes/dislikes.
    feedback = storage.get_all_feedback()
    df["feedback"] = df["job_url"].map(feedback).fillna("")

    # Enrich with DeepSeek analysis (tags / summary / relevance score).
    analysis = storage.get_all_analysis()
    df["relevance_score"] = df["job_url"].map(
        lambda u: analysis.get(u, {}).get("relevance_score")
    )
    df["tags"] = df["job_url"].map(
        lambda u: ", ".join(analysis.get(u, {}).get("tags", []))
    )
    df["summary"] = df["job_url"].map(
        lambda u: analysis.get(u, {}).get("summary", "")
    )

    if format == "csv":
        buffer = io.StringIO()
        df.to_csv(buffer, index=False)
        data = buffer.getvalue().encode("utf-8")
        media = "text/csv"
        filename = "jobs.csv"
    else:
        bio = io.BytesIO()
        with pd.ExcelWriter(bio, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="jobs")
        data = bio.getvalue()
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = "jobs.xlsx"

    return StreamingResponse(
        io.BytesIO(data),
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _jobs_envelope(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """Jobs plus the feedback/analysis of those jobs only (not the whole DB,
    which made per-channel responses huge for MCP clients)."""
    urls: set[str] = set()
    for j in jobs:
        urls.add(j["job_url"])
        urls.update(j.get("duplicate_urls") or [])
    feedback = storage.get_all_feedback()
    analysis = storage.get_all_analysis()
    return {
        "applications": {u: a for u, a in storage.get_applications().items() if u in urls},
        "count": len(jobs),
        "jobs": jobs,
        "feedback": {u: v for u, v in feedback.items() if u in urls},
        "analysis": {u: v for u, v in analysis.items() if u in urls},
        "analyzer_configured": analyzer.is_configured(),
    }


@app.get("/jobs")
def list_jobs(archived: bool = False) -> dict[str, Any]:
    """
    Return all previously stored jobs (with feedback + analysis) without
    scraping. Used to repopulate the UI on page load / refresh so we don't
    re-run the scrape and AI analysis every time.
    """
    return _jobs_envelope(storage.get_all_jobs(archived_only=archived))


@app.get("/channels")
def get_channels() -> dict[str, Any]:
    """List all channels with their per-channel job counts."""
    return {"channels": storage.list_channels(), "sites": _ALL_SITES}


@app.post("/channels")
def create_channel(req: ChannelRequest) -> dict[str, Any]:
    """Create a channel and do an immediate first refresh."""
    site = req.site.strip().lower()
    if site not in _ALL_SITES:
        raise HTTPException(status_code=422, detail=f"Sito non supportato: {site}")
    _check_company_slug(site, req.company_slug)

    channel_id = storage.create_channel(
        site=site,
        search_term=req.search_term,
        name=req.name,
        location=req.location,
        distance_km=req.distance_km,
        results_wanted=req.results_wanted,
        hours_old=req.hours_old,
        is_remote=req.is_remote,
        include_keywords=req.include_keywords,
        exclude_keywords=req.exclude_keywords,
        exclude_companies=req.exclude_companies,
        work_mode=req.work_mode,
        company_slug=req.company_slug,
    )
    channel = storage.get_channel(channel_id)
    try:
        new_count = _refresh_channel(channel, trigger="create") if channel else 0
        _kick_analysis(trigger="create")
    except Exception as exc:
        raise HTTPException(
            status_code=502, detail=f"Canale creato ma scraping fallito: {exc}"
        ) from exc

    return {
        "channel": storage.get_channel(channel_id),
        "new_count": new_count,
    }


@app.put("/channels/{channel_id}")
def update_channel(channel_id: int, req: ChannelUpdate) -> dict[str, Any]:
    """Change a channel's name/filters. The new filters apply from the next refresh."""
    if storage.get_channel(channel_id) is None:
        raise HTTPException(status_code=404, detail="Canale non trovato.")
    fields = req.model_dump(exclude_unset=True)
    # hours_old may be cleared with null; the other fields may not.
    fields = {k: v for k, v in fields.items() if v is not None or k == "hours_old"}
    if "site" in fields:
        fields["site"] = fields["site"].strip().lower()
        if fields["site"] not in _ALL_SITES:
            raise HTTPException(status_code=422, detail=f"Sito non supportato: {fields['site']}")
    if fields.get("company_slug"):
        site = fields.get("site") or storage.get_channel(channel_id)["site"]
        _check_company_slug(site, fields["company_slug"])
    return {"channel": storage.update_channel(channel_id, fields)}


@app.delete("/channels/{channel_id}")
def remove_channel(channel_id: int) -> dict[str, Any]:
    if storage.get_channel(channel_id) is None:
        raise HTTPException(status_code=404, detail="Canale non trovato.")
    storage.delete_channel(channel_id)
    return {"ok": True, "id": channel_id}


@app.post("/channels/{channel_id}/refresh")
def refresh_channel(channel_id: int) -> dict[str, Any]:
    channel = storage.get_channel(channel_id)
    if channel is None:
        raise HTTPException(status_code=404, detail="Canale non trovato.")
    try:
        new_count = _refresh_channel(channel)
        _kick_analysis()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Errore durante lo scraping: {exc}") from exc
    return {"ok": True, "id": channel_id, "new_count": new_count}


@app.get("/channels/{channel_id}/jobs")
def channel_jobs(channel_id: int) -> dict[str, Any]:
    if storage.get_channel(channel_id) is None:
        raise HTTPException(status_code=404, detail="Canale non trovato.")
    return _jobs_envelope(storage.get_channel_jobs(channel_id))


@app.get("/job")
def get_job(url: str) -> dict[str, Any]:
    """Return a single job with ALL stored fields + analysis + feedback (detail page)."""
    job = storage.get_job(url)
    if job is None:
        raise HTTPException(status_code=404, detail="Lavoro non trovato.")
    analysis = storage.get_all_analysis().get(url)
    feedback = storage.get_all_feedback().get(url)
    return {"job": job, "analysis": analysis, "feedback": feedback}


@app.get("/status")
def status() -> dict[str, Any]:
    """Report AI analysis state (key, CV, backlog) and the feed rule."""
    cv_text = storage.get_cv_text()
    return {
        "analyzer_configured": analyzer.is_configured(),
        "cv_loaded": bool(cv_text),
        "cv_chars": len(cv_text),
        "analysis_pending": storage.count_pending_analysis(),
        "analysis_running": _analysis_running,
        "feed_days": _FEED_DAYS,
    }


@app.get("/analytics")
def analytics() -> dict[str, Any]:
    """Aggregated KPIs + market-intelligence breakdowns over the stored data."""
    return storage.analytics_summary()


@app.post("/maintenance/recency")
def set_recency(hours: int = Query(_RECENCY_DAYS * 24, ge=1)) -> dict[str, Any]:
    """Set the recency window (hours_old) on every channel."""
    changed = storage.set_hours_old_all(hours)
    return {"ok": True, "channels_updated": changed, "hours_old": hours}


@app.post("/maintenance/archive")
def archive(days: int = Query(_FEED_DAYS, ge=1)) -> dict[str, Any]:
    """Archive jobs left without a verdict for N days (nothing is deleted)."""
    archived = _archive_stale(days)
    return {"ok": True, "archived": archived, "days": days}


@app.post("/maintenance/analyze")
def analyze_backlog() -> dict[str, Any]:
    """Start analyzing every job that has no AI analysis yet (background)."""
    _kick_analysis()
    return {"ok": True, "pending": storage.count_pending_analysis()}


@app.get("/logs")
def logs(limit: int = 200) -> dict[str, Any]:
    """Recent update events (channel refreshes, purges), newest first."""
    return {"logs": storage.list_logs(max(1, min(limit, 1000)))}


class ApplicationRequest(BaseModel):
    job_url: str = Field(..., min_length=1)
    status: Literal["to_apply", "applied", "contacted", "interview", "rejected", "offer", "withdrawn"]
    applied_on: datetime.date | None = None
    notes: str = Field("", max_length=10000)
    next_step: str = Field("", max_length=2000)
    follow_up_on: datetime.date | None = None
    cv_label: str = Field("", max_length=300)
    contact: str = Field("", max_length=500)
    cv_id: int | None = None


class ManualApplicationRequest(ApplicationRequest):
    job_url: str = ""  # Ignored: server derives identity from url or a UUID.
    title: str = Field(..., min_length=1, max_length=300)
    company: str = Field(..., min_length=1, max_length=300)
    url: HttpUrl | None = None
    location: str = Field("", max_length=300)

    @field_validator('title', 'company')
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError('Il campo non può essere vuoto')
        return value.strip()


class ApplicationNoteRequest(BaseModel):
    job_url: str = Field(..., min_length=1)
    text: str = Field(..., min_length=1, max_length=5000)
    occurred_on: datetime.date

    @field_validator('text')
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError('Scrivi un aggiornamento')
        return value.strip()


@app.post("/applications/manual", status_code=201)
def create_manual_application(req: ManualApplicationRequest) -> dict[str, Any]:
    data = req.model_dump(mode='json', exclude={'job_url'})
    try:
        url = storage.create_manual_application(**data)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {'ok': True, 'job_url': url}


@app.get("/applications/history")
def application_history(url: str) -> dict[str, Any]:
    if url not in storage.get_applications():
        raise HTTPException(status_code=404, detail='Candidatura non trovata')
    return {'events': storage.application_events(url)}


@app.post("/applications/notes", status_code=201)
def add_application_note(req: ApplicationNoteRequest) -> dict[str, Any]:
    try:
        storage.add_application_note(req.job_url, req.text, req.occurred_on.isoformat())
    except KeyError:
        raise HTTPException(status_code=404, detail='Candidatura non trovata')
    return {'ok': True}


@app.get("/applications")
def applications() -> dict[str, Any]:
    tracked = storage.get_applications()
    return _jobs_envelope([j for j in storage.get_all_jobs(include_archived=True)
                           if j["job_url"] in tracked or any(u in tracked for u in j.get("duplicate_urls", []))])


@app.post("/applications")
def save_application(req: ApplicationRequest) -> dict[str, Any]:
    data = req.model_dump(mode="json")
    try:
        storage.set_application(**data)
    except KeyError:
        raise HTTPException(status_code=404, detail="Offerta non trovata")
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Auto-apply: the apply/ worker fills the ATS form; JobSpy keeps the record.   #
# --------------------------------------------------------------------------- #
_AGGREGATORS = ("linkedin.", "indeed.", "glassdoor.", "google.")
_AUTO_RUNS: dict[str, str] = {}  # job_url -> latest run_id (lost on restart: the history keeps the outcome)
_AUTO_POLL_S = 10
_AUTO_POLL_MAX = 270  # ~45 minutes


class AutoApplyRequest(BaseModel):
    job_url: str = Field(..., min_length=1)
    dry_run: bool = True


def _worker_url() -> str:
    return os.environ.get("APPLY_WORKER_URL", "http://jobspy-apply:8001").rstrip("/")


def _auto_note(job_url: str, text: str) -> None:
    if job_url not in storage.get_applications():
        storage.set_application(job_url, "to_apply")
    storage.add_application_note(job_url, text, datetime.date.today().isoformat())


def _auto_poll(job_url: str, run_id: str, dry_run: bool) -> None:
    run: dict[str, Any] = {"status": "running"}
    for _ in range(_AUTO_POLL_MAX):
        time.sleep(_AUTO_POLL_S)
        try:
            resp = requests.get(f"{_worker_url()}/apply/{run_id}", timeout=10)
        except requests.RequestException:
            continue
        if resp.status_code == 404:
            run = {"status": "failed", "summary": "", "reason": "run lost (worker restarted)"}
            break
        if resp.ok:
            run = resp.json()
            if run["status"] != "running":
                break
    else:
        run = {"status": "failed", "summary": "", "reason": "timeout"}
    summary = (run.get("summary") or "")[:500]
    reason = f" ({run['reason']})" if run.get("reason") else ""
    _auto_note(job_url, f"auto_apply {run['status']}{reason}" + (f": {summary}" if summary else ""))
    if run["status"] == "submitted" and not dry_run:
        current = storage.get_applications()[job_url]
        storage.set_application(job_url, "applied", applied_on=datetime.date.today().isoformat(),
                                **{k: current[k] for k in ("notes", "next_step", "follow_up_on", "cv_label",
                                                           "contact", "cv_id")})


@app.post("/applications/auto", status_code=202)
def start_auto_apply(req: AutoApplyRequest) -> dict[str, Any]:
    job = storage.get_job(req.job_url)
    if job is None:
        raise HTTPException(status_code=404, detail="Offerta non trovata")
    target = job.get("job_url_direct") or job["job_url"]
    parts = urlsplit(target)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or any(a in host for a in _AGGREGATORS):
        raise HTTPException(status_code=422, detail="Serve l'indirizzo diretto dell'ATS dell'azienda, "
                                                    "non quello di LinkedIn, Indeed, Glassdoor o Google.")
    body = {"job_id": req.job_url, "url": target, "title": job.get("title") or "",
            "company": job.get("company") or "", "location": job.get("location") or "",
            "description": job.get("description") or "", "dry_run": req.dry_run}
    try:
        resp = requests.post(f"{_worker_url()}/apply", json=body, timeout=10)
    except requests.RequestException as exc:
        raise HTTPException(status_code=503, detail="Servizio di candidatura automatica non raggiungibile") from exc
    if resp.status_code == 409:
        raise HTTPException(status_code=409, detail="Una candidatura automatica è già in corso: riprova dopo.")
    if not resp.ok:
        raise HTTPException(status_code=502, detail=f"Errore del servizio di candidatura: {resp.status_code}")
    run_id = resp.json()["run_id"]
    _AUTO_RUNS[req.job_url] = run_id
    _auto_note(req.job_url, f"auto_apply started ({'dry run' if req.dry_run else 'real'})")
    threading.Thread(target=_auto_poll, args=(req.job_url, run_id, req.dry_run), daemon=True).start()
    return {"run_id": run_id, "status": "running"}


def _auto_run_id(url: str) -> str:
    if url not in _AUTO_RUNS:
        raise HTTPException(status_code=404, detail="Nessuna candidatura automatica per questa offerta")
    return _AUTO_RUNS[url]


@app.get("/applications/auto")
def get_auto_apply(url: str) -> dict[str, Any]:
    try:
        resp = requests.get(f"{_worker_url()}/apply/{_auto_run_id(url)}", timeout=10)
    except requests.RequestException as exc:
        raise HTTPException(status_code=503, detail="Servizio di candidatura automatica non raggiungibile") from exc
    if not resp.ok:
        raise HTTPException(status_code=resp.status_code, detail="Esecuzione non trovata sul servizio")
    return {**resp.json(), "vnc_url": os.environ.get("APPLY_VNC_URL", "")}


@app.get("/applications/auto/proof")
def get_auto_apply_proof(url: str) -> Response:
    try:
        resp = requests.get(f"{_worker_url()}/proofs/{_auto_run_id(url)}.png", timeout=10)
    except requests.RequestException as exc:
        raise HTTPException(status_code=503, detail="Servizio di candidatura automatica non raggiungibile") from exc
    if not resp.ok:
        raise HTTPException(status_code=404, detail="Nessuno screenshot per questa esecuzione")
    return Response(content=resp.content, media_type="image/png")


@app.post("/jobs/analyze")
def analyze_job_now(url: str) -> dict[str, Any]:
    """Analyze one job right away, even one kept out of the automatic queue."""
    job = storage.get_job(url)
    if job is None:
        raise HTTPException(status_code=404, detail="Offerta non trovata")
    cv_text = storage.get_cv_text()
    if not cv_text or not analyzer.is_configured():
        raise HTTPException(status_code=409, detail="CV o analizzatore non configurati.")
    if not _analyze_one(job, cv_text, storage.current_cv_version_id(), storage.analysis_context()):
        raise HTTPException(status_code=502, detail="Analisi fallita, vedi /logs.")
    return {"ok": True, "analysis": storage.get_all_analysis().get(url)}


# ---------------------------------------------------------------------------
# freehire: company search, on-the-fly search, save one result
# ---------------------------------------------------------------------------

def _freehire_call(fn: Any) -> Any:
    try:
        return fn()
    except FreehireError as exc:
        if exc.status == 404:
            raise HTTPException(status_code=404, detail="Non trovato su freehire.") from exc
        if exc.status is None and ("ignored a filter" in str(exc) or "does not know the city" in str(exc)):
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/freehire/companies")
def freehire_companies(q: str = Query(..., min_length=1), limit: int = Query(10, ge=1, le=50)) -> dict[str, Any]:
    items = _freehire_call(lambda: FreehireClient().companies(q, limit))
    return {"companies": [
        {"slug": c.get("slug"), "name": c.get("name"), "job_count": c.get("job_count"), "tagline": c.get("tagline")}
        for c in items
    ]}


@app.get("/freehire/search")
def freehire_search(
    q: str = "",
    location: str = "",
    remote: bool = False,
    days: int | None = Query(None, ge=1, le=60),
    company_slug: str = "",
    limit: int = Query(25, ge=1, le=100),
) -> dict[str, Any]:
    """Search freehire without saving anything; marks results already stored."""
    if not q and not company_slug:
        raise HTTPException(status_code=422, detail="Serve q o company_slug.")
    params = search_params(q, location, remote, days * 24 if days else None, company_slug)
    client = FreehireClient()
    postings = _freehire_call(lambda: fetch_postings(client, params, limit, location))
    if not postings:
        _freehire_call(lambda: check_city(client, params))
    results = []
    for raw in postings:
        post = to_post(raw)
        if post is None:
            continue
        src = to_source_row(raw, post.job_url)
        results.append({
            "slug": src["slug"], "job_url": post.job_url, "title": post.title, "company": post.company,
            "location": post.location.display_location() if post.location else "",
            "is_remote": post.is_remote, "origin": src["origin"],
            "posted_at": post.date_posted.isoformat() if post.date_posted else None,
            "salary_min": src["salary_min"], "salary_max": src["salary_max"],
            "salary_currency": src["salary_currency"], "skills": src["skills"], "suspect": src["suspect"],
            "in_db": storage.get_job(post.job_url) is not None,
        })
    return {"results": results}


class FreehireSaveRequest(BaseModel):
    slug: str = Field(..., min_length=1, max_length=300)


@app.post("/freehire/save")
def freehire_save(req: FreehireSaveRequest) -> dict[str, Any]:
    """Store one freehire posting picked from an on-the-fly search."""
    raw = _freehire_call(lambda: FreehireClient().job(req.slug))
    if raw.get("closed_at"):
        raise HTTPException(status_code=409, detail="Offerta chiusa alla fonte.")
    post = to_post(raw)
    if post is None:
        raise HTTPException(status_code=502, detail="Offerta freehire senza titolo o link.")
    site = "linkedin" if raw.get("source") == "linkedin" else "freehire"
    created = storage.get_job(post.job_url) is None
    df = pd.DataFrame([post.model_copy(update={"site": site}).model_dump()])
    storage.upsert_jobs(_with_raw(df, _FULL_COLUMNS))
    storage.upsert_job_sources([to_source_row(raw, post.job_url)])
    _kick_analysis(trigger="freehire_save")
    return {"job_url": post.job_url, "created": created}


@app.post("/jobs/restore")
def restore_job(url: str) -> dict[str, Any]:
    if storage.get_job(url) is None:
        raise HTTPException(status_code=404, detail="Offerta non trovata")
    storage.restore_job(url)
    return {"ok": True}


# ---------------------------------------------------------------------------
# CV library
# ---------------------------------------------------------------------------

_MAX_CV_UPLOAD = 5 * 1024 * 1024


class CvCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    markdown: str = Field(..., min_length=1, max_length=50000)


class CvUpdateRequest(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    markdown: str | None = Field(None, min_length=1, max_length=50000)
    template: Literal["europass", "classic"] | None = None


class CvPatch(BaseModel):
    before: str = Field(..., min_length=1, max_length=500)
    after: str = Field(..., min_length=1, max_length=750)
    reason: str = Field("Correzione selezionata", max_length=600)


class CvTailorProposalRequest(BaseModel):
    job_url: str = Field(..., min_length=1)
    attested: list[Keyword] = Field(default_factory=list, max_length=30)


class CvTailorRequest(CvTailorProposalRequest):
    base_cv_id: int | None = None  # None -> default CV
    patches: list[CvPatch] | None = Field(None, max_length=cv_match.MAX_PATCHES)
    source_hash: str | None = Field(None, min_length=64, max_length=64)


class CvReviewRequest(BaseModel):
    confirmed_facts: str = Field("", max_length=3000)
    job_url: str | None = Field(None, max_length=3000)


class CvRevisionRequest(BaseModel):
    source_hash: str = Field(..., min_length=64, max_length=64)
    patches: list[CvPatch] = Field(..., min_length=1, max_length=6)


def _cv_or_404(cv_id: int) -> dict[str, Any]:
    cv = storage.get_cv(cv_id)
    if cv is None:
        raise HTTPException(status_code=404, detail="CV non trovato")
    return cv


@app.get("/cvs")
def list_cvs() -> dict[str, Any]:
    return {"cvs": storage.list_cvs()}


@app.get("/cvs/{cv_id}")
def get_cv(cv_id: int) -> dict[str, Any]:
    return {"cv": _cv_or_404(cv_id)}


@app.post("/cvs", status_code=201)
def create_cv(req: CvCreateRequest) -> dict[str, Any]:
    return {"id": storage.create_cv(req.name.strip(), req.markdown)}


@app.post("/cvs/upload", status_code=201)
async def upload_cv(request: Request, name: str = Query(..., min_length=1, max_length=200)) -> dict[str, Any]:
    """Raw PDF body (Content-Type: application/pdf) -> text -> new base CV."""
    body = await request.body()
    if not body.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="Carica un file PDF")
    if len(body) > _MAX_CV_UPLOAD:
        raise HTTPException(status_code=413, detail="PDF troppo grande (max 5 MB)")
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
        tmp.write(body)
        tmp.flush()
        try:
            text = analyzer.extract_pdf_text(tmp.name)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="PDF illeggibile") from exc
    if not text:
        raise HTTPException(status_code=400, detail="Nessun testo nel PDF (è una scansione?)")
    return {"id": storage.create_cv(name.strip(), text)}


@app.patch("/cvs/{cv_id}")
def update_cv(cv_id: int, req: CvUpdateRequest) -> dict[str, Any]:
    _cv_or_404(cv_id)
    storage.update_cv(cv_id, req.name.strip() if req.name else None, req.markdown, req.template)
    if storage.get_cv(cv_id)["is_default"] and req.markdown is not None:
        _kick_analysis(trigger="cv")
    return {"ok": True}


@app.post("/cvs/{cv_id}/default")
def set_default_cv(cv_id: int) -> dict[str, Any]:
    _cv_or_404(cv_id)
    try:
        storage.set_default_cv(cv_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _kick_analysis(trigger="cv")
    return {"ok": True}


@app.delete("/cvs/{cv_id}")
def delete_cv(cv_id: int) -> dict[str, Any]:
    _cv_or_404(cv_id)
    try:
        storage.delete_cv(cv_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


@app.get("/cvs/{cv_id}/pdf")
def cv_pdf(cv_id: int) -> Response:
    cv = _cv_or_404(cv_id)
    pdf = cv_render.markdown_to_pdf(cv["markdown"], cv["template"])
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in cv["name"])[:80] or "cv"
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{safe}.pdf"'})


@app.post("/cvs/{cv_id}/review")
def review_cv(cv_id: int, req: CvReviewRequest) -> dict[str, Any]:
    cv = _cv_or_404(cv_id)
    job = storage.get_job(req.job_url) if req.job_url else None
    if req.job_url and job is None:
        raise HTTPException(status_code=404, detail="Offerta non trovata")
    try:
        return analyzer.review_cv(cv["markdown"], req.confirmed_facts, job)
    except analyzer.AnalyzerNotConfigured as exc:
        raise HTTPException(status_code=503, detail="Manca la chiave API DeepSeek") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Revisione non disponibile: riprova") from exc


@app.get("/cvs/{cv_id}/preview")
def cv_preview_info(cv_id: int) -> dict[str, Any]:
    cv = _cv_or_404(cv_id)
    try:
        return cv_render.preview_info(cv["markdown"], cv["template"])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/cvs/{cv_id}/preview/{page_number}")
def cv_preview_page(cv_id: int, page_number: int) -> Response:
    cv = _cv_or_404(cv_id)
    try:
        image = cv_render.preview_page(cv["markdown"], cv["template"], page_number)
    except IndexError as exc:
        raise HTTPException(status_code=404, detail="Pagina non trovata") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return Response(image, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.post("/cvs/{cv_id}/revision", status_code=201)
def save_cv_revision(cv_id: int, req: CvRevisionRequest) -> dict[str, Any]:
    source = _cv_or_404(cv_id)
    if req.source_hash != cv_review.source_hash(source["markdown"]):
        raise HTTPException(status_code=409, detail="Il CV è cambiato: esegui di nuovo la revisione")
    patches = [p.model_dump() for p in req.patches]
    try:
        markdown = cv_review.apply_patches(source["markdown"], patches)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if len(markdown) > 50000:
        raise HTTPException(status_code=422, detail="CV troppo lungo")
    new_id = storage.create_cv((source["name"][:180] + " · revisione"), markdown,
                               kind=source["kind"], parent_id=cv_id, job_url=source["job_url"],
                               changes=[p["reason"] for p in patches], template=source["template"])
    return {"cv": storage.get_cv(new_id)}


@app.post("/cvs/{cv_id}/check")
def check_cv_pdf(cv_id: int) -> dict[str, Any]:
    cv = _cv_or_404(cv_id)
    try:
        return cv_render.check_pdf(cv["markdown"], cv["template"])
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Impossibile verificare il PDF esportato") from exc


def _job_or_404(job_url: str) -> dict[str, Any]:
    job = storage.get_job(job_url)
    if job is None:
        raise HTTPException(status_code=404, detail="Offerta non trovata")
    return job


def _llm(fn, *args):
    try:
        return fn(*args)
    except analyzer.AnalyzerNotConfigured as exc:
        raise HTTPException(status_code=503, detail="Manca la chiave API DeepSeek") from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="Risposta del modello non valida: riprova") from exc


def _job_keywords(job: dict[str, Any], refresh: bool = False) -> dict[str, Any]:
    """Requirements of a job: extracted once with DeepSeek, then read from job_keywords."""
    cached = None if refresh else storage.get_job_keywords(job["job_url"])
    if cached is None:
        cached = _llm(cv_match.extract_job_keywords, job)
        storage.set_job_keywords(job["job_url"], cached)
    return cached


def _proposal(job: dict[str, Any], cv: dict[str, Any], attested: list[str]) -> dict[str, Any]:
    if not cv["markdown"].strip() or len(cv["markdown"]) > 16000:
        raise HTTPException(status_code=422, detail="L'adattamento richiede un CV non vuoto di massimo 16.000 caratteri")
    return _llm(cv_match.propose_tailoring, job, cv["markdown"], _job_keywords(job), attested)


@app.get("/cvs/{cv_id}/match")
def cv_match_report(cv_id: int, job_url: str = Query(..., min_length=1), refresh: bool = False) -> dict[str, Any]:
    cv = _cv_or_404(cv_id)
    job = _job_or_404(job_url)
    keywords = _job_keywords(job, refresh)
    return {"cv_id": cv_id, "job_url": job_url, **cv_match.match_report(cv["markdown"], keywords), "job": keywords}


@app.post("/cvs/{cv_id}/tailor-proposal")
def cv_tailor_proposal(cv_id: int, req: CvTailorProposalRequest) -> dict[str, Any]:
    cv = _cv_or_404(cv_id)
    return _proposal(_job_or_404(req.job_url), cv, req.attested)


@app.post("/cvs/tailor", status_code=201)
def tailor_cv(req: CvTailorRequest) -> dict[str, Any]:
    """Store a 'tailored' CV: the chosen patches, or (old clients) every verified patch."""
    job = _job_or_404(req.job_url)
    if req.base_cv_id is not None:
        base = _cv_or_404(req.base_cv_id)
    else:
        default = next((c for c in storage.list_cvs() if c["is_default"]), None)
        if default is None:
            raise HTTPException(status_code=400, detail="Nessun CV caricato")
        base = storage.get_cv(default["id"])
    if req.patches is None:
        proposal = _proposal(job, base, req.attested)
        patches, before, after = proposal["patches"], proposal["score_before"], proposal["score_after"]
    else:
        if req.source_hash is None:
            raise HTTPException(status_code=422, detail="Manca source_hash")
        if req.source_hash != cv_review.source_hash(base["markdown"]):
            raise HTTPException(status_code=409, detail="Il CV è cambiato: genera di nuovo la proposta")
        keywords = _job_keywords(job)
        chosen = [p.model_dump() for p in req.patches]
        patches, rejected = cv_match.check_patches(base["markdown"], chosen, keywords, req.attested)
        if rejected or not patches:
            raise HTTPException(status_code=422, detail="Modifiche non valide: genera di nuovo la proposta")
        before = cv_match.match_report(base["markdown"], keywords)["overall"]
        after = cv_match.score_after(base["markdown"], patches, keywords)
    markdown = cv_review.apply_patches(base["markdown"], patches, cv_match.MAX_PATCHES) if patches else base["markdown"]
    if len(markdown) > 50000:
        raise HTTPException(status_code=422, detail="CV troppo lungo")
    name = f"{base['name']} → {job.get('company') or ''} {job.get('title') or ''}".strip()[:200]
    cv_id = storage.create_cv(name, markdown, kind="tailored", parent_id=base["id"], job_url=req.job_url,
                              changes=[p["reason"] for p in patches], template=base["template"])
    return {"cv": storage.get_cv(cv_id), "score_before": before, "score_after": after}


app.include_router(pa.router)
app.include_router(gare.router)


class _MobileGate:
    """
    The iOS app can't do the Authentik web login, so ``^/mobile/`` is exempted
    there and guarded here by ``X-Api-Key`` == ``MOBILE_API_KEY``. On success the
    prefix is stripped and the request reaches the normal API routes (never the SPA).
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/mobile/"):
            return await self.app(scope, receive, send)
        expected = os.environ.get("MOBILE_API_KEY", "")
        given = dict(scope["headers"]).get(b"x-api-key", b"")
        if not expected:
            status, detail = 503, "accesso mobile non configurato"
        elif not hmac.compare_digest(given, expected.encode()):
            status, detail = 401, "chiave API non valida"
        else:
            scope = dict(scope, path=scope["path"][len("/mobile"):])
            if scope.get("raw_path"):
                scope["raw_path"] = scope["raw_path"][len(b"/mobile"):]
            # Routes only (API + /openapi.json): an unknown path must not fall through to the static mount.
            if any(r.matches(scope)[0] != Match.NONE for r in app.router.routes if isinstance(r, Route)):
                return await self.app(scope, receive, send)
            status, detail = 404, "Not Found"
        await JSONResponse({"detail": detail}, status_code=status)(scope, receive, send)


app.add_middleware(_MobileGate)

# Serve the SPA. Mounted last so API routes take precedence.
app.mount("/", StaticFiles(directory="static", html=True), name="static")
