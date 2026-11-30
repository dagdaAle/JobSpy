"""Auto-apply worker: fills a company's ATS form with AIHawk driving a real Firefox, one run at a time.

The webapp calls it over HTTP; it never touches the JobSpy DB. State lives in /data/apply (runs.jsonl, accounts.json).
aihawk is imported lazily so the helpers here can be tested without it.
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import shutil
import traceback
import uuid
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

DATA = Path(os.environ.get("APPLY_DATA", "/data/apply"))
CV_PDF = Path(os.environ.get("APPLY_CV", "/data/cv.pdf"))
# Read once and removed from the environment: aihawk passes the environment to the browser process.
LLM_BASE_URL = os.environ.get("APPLY_BASE_URL") or os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com"
LLM_API_KEY = os.environ.pop("APPLY_API_KEY", "") or os.environ.pop("DEEPSEEK_API_KEY", "")
os.environ.pop("DEEPSEEK_API_KEY", None)

app = FastAPI(title="JobSpy apply worker")
RUNS: dict[str, dict[str, Any]] = {}
_current: asyncio.Task | None = None


class ApplyRequest(BaseModel):
    job_id: str = Field(..., min_length=1)
    url: str = Field(..., min_length=1)
    title: str = ""
    company: str = ""
    location: str = ""
    description: str = ""
    dry_run: bool = True


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def compose_guidance(plugin: Any, everywhere: tuple[Any, ...]) -> str:
    """Same text as aihawk.session._guidance (private): the site's plugin, then the ones that hold on every site."""
    held = "\n\n".join(extra.instructions for extra in everywhere)
    return "\n\n".join([*([plugin.instructions] if plugin else []),
                        *([f"On every site, not only this one:\n\n{held}"] if held else [])])


def load_accounts() -> dict[str, list[str]]:
    path = DATA / "accounts.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_account(host: str, email: str) -> None:
    accounts = load_accounts()
    accounts[host] = [email, _now()]
    (DATA / "accounts.json").write_text(json.dumps(accounts, indent=2), encoding="utf-8")


def answers_email(answers: str) -> str:
    try:
        data = yaml.safe_load(answers)
    except yaml.YAMLError:
        return ""
    return str(data.get("email") or "") if isinstance(data, dict) else ""


def _load_runs() -> None:
    path = DATA / "runs.jsonl"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                run = json.loads(line)
                RUNS[run["run_id"]] = run


def _finish(run: dict[str, Any]) -> None:
    run["ended_at"] = _now()
    DATA.mkdir(parents=True, exist_ok=True)
    with (DATA / "runs.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(run, ensure_ascii=False) + "\n")


def hide_screenshots() -> None:
    """Text-only models (DeepSeek) may reject image content: hide every screenshot tool from the model.
    The proof screenshot is taken by aihawk's code, not the model, so it still works."""
    from aihawk import apply

    class _NoScreenshots(set):
        def __contains__(self, name: object) -> bool:
            return "screenshot" in str(name) or super().__contains__(name)

    apply.OURS = _NoScreenshots(apply.OURS)


async def _apply(run: dict[str, Any], req: ApplyRequest) -> None:
    try:
        from openai import AsyncOpenAI
        from pypdf import PdfReader
        from aihawk import apply, liveness
        from aihawk.database import Job
        from aihawk.plugins import always_plugins, load_plugins, plugin_for

        if await liveness.posting_is_closed(req.url):
            run.update(status="blocked", reason="closed", summary="The posting is closed.")
            return
        plugins = load_plugins()
        plugin = plugin_for(req.url, plugins)
        apply_url = plugin.form_url(req.url) if plugin else req.url
        # aihawk lets the browser upload only from cv_file's folder: keep the CV alone in its own.
        cv_file = DATA / "cv" / "cv.pdf"
        cv_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(CV_PDF, cv_file)
        cv_text = "\n".join(page.extract_text() or "" for page in PdfReader(cv_file).pages)
        answers = (DATA / "answers.yaml").read_text(encoding="utf-8")
        host = apply.site_of(apply_url)
        account = load_accounts().get(host)
        client = AsyncOpenAI(base_url=LLM_BASE_URL, api_key=LLM_API_KEY)
        job = Job(id=run["run_id"], company=req.company, title=req.title, location=req.location,
                  url=req.url, apply_url=apply_url, description=req.description)
        # aihawk reads the dry-run flag at call time; runs are one at a time, so the process env is safe to flip.
        if req.dry_run:
            os.environ["AIHAWK_DRY_RUN"] = "1"
        else:
            os.environ.pop("AIHAWK_DRY_RUN", None)
        outcome = await apply.apply_to_job(
            client, os.environ.get("APPLY_MODEL", "deepseek-chat"), job, cv_text, answers, cv_file,
            DATA, DATA / "profile", compose_guidance(plugin, always_plugins(plugins)),
            tuple(account) if account else None,
        )
        if outcome.made_account and (email := answers_email(answers)):
            save_account(host, email)
        run.update(status=outcome.status, summary=outcome.summary, reason=outcome.reason, steps=outcome.steps,
                   evidence=outcome.proof.evidence, screenshot=outcome.proof.screenshot)
    except Exception as exc:  # never crash the worker: the run reports the error
        traceback.print_exc()
        run.update(status="failed", reason="error", summary=f"{type(exc).__name__}: {exc}")
    finally:
        _finish(run)


def _public(run: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in run.items() if k != "screenshot"}
    out["proof_url"] = f"/proofs/{run['run_id']}.png" if run.get("screenshot") else ""
    return out


@app.on_event("startup")
def _startup() -> None:
    _load_runs()
    if os.environ.get("APPLY_VISION", "0") != "1":
        try:
            hide_screenshots()
        except ImportError:
            pass


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "busy": bool(_current and not _current.done())}


@app.post("/apply", status_code=202)
async def start(req: ApplyRequest) -> dict[str, str]:
    global _current
    if _current and not _current.done():
        raise HTTPException(status_code=409, detail="A run is already in progress.")
    run_id = uuid.uuid4().hex
    RUNS[run_id] = run = dict(run_id=run_id, job_id=req.job_id, status="running", dry_run=req.dry_run,
                              summary="", reason="", steps=0, started_at=_now(), ended_at=None, evidence="")
    _current = asyncio.create_task(_apply(run, req))
    return {"run_id": run_id}


@app.get("/apply/{run_id}")
def get_run(run_id: str) -> dict[str, Any]:
    if run_id not in RUNS:
        raise HTTPException(status_code=404, detail="Unknown run.")
    return _public(RUNS[run_id])


@app.get("/proofs/{run_id}.png")
def proof(run_id: str) -> FileResponse:
    shot = RUNS.get(run_id, {}).get("screenshot")
    if not shot or not Path(shot).is_file():
        raise HTTPException(status_code=404, detail="No proof for this run.")
    return FileResponse(shot, media_type="image/png")
