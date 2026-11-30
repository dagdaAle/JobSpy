"""Whether a posting on an applicant tracking system is still open, asked with one plain request.

Adapted from AIHawk's ``liveness.py`` (https://github.com/feder-cr/Jobs_Applier_AI_Agent, MIT), made
synchronous on ``requests``. Each vendor is read by the signal the site itself gives for a closed job:

- Lever: the posting answers 404.
- Ashby: 404 with a page titled "Jobs" (the board's own page).
- Greenhouse: a redirect to the board with ``error=true``; else the public board API answers 404.
- Workable: a redirect to ``apply.workable.com/oops``.
- BambooHR: the job's JSON ``/careers/<id>/detail`` answers 404 or redirects to the list of jobs.
- Paylocity: a redirect to ``/Recruiting/Jobs/JobNotFound``.
- Workday: the JSON the page reads answers 403 with error code S22.

Only a clear sign counts. Any other vendor, a wall, a 429, a timeout or an error is "unclear" and
changes nothing (ADR 004: no captcha, no proxy).
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

import requests

OPEN, CLOSED, UNCLEAR = "open", "closed", "unclear"

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
HEADERS = {"User-Agent": USER_AGENT, "Accept": "text/html,application/json;q=0.9,*/*;q=0.5", "Accept-Language": "en-US,en;q=0.9"}
TIMEOUT = 8.0
LOOKED_AT = 20000

VENDORS = (
    ("myworkdayjobs.com", "workday"), ("greenhouse.io", "greenhouse"), ("lever.co", "lever"),
    ("ashbyhq.com", "ashby"), ("workable.com", "workable"), ("bamboohr.com", "bamboohr"), ("paylocity.com", "paylocity"),
)  # fmt: skip
# The European Greenhouse boards have an API of their own, where this one answers 404 for an open job.
GREENHOUSE_BOARDS = ("boards.greenhouse.io", "job-boards.greenhouse.io")
WORKDAY_PATH = re.compile(r"^/(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)/job/(.+)$")
WORKDAY_APPLY = re.compile(r"/(?:apply|applyManually)/?$")


def vendor_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return next((vendor for fragment, vendor in VENDORS if fragment in host), "")


def title_of(text: str) -> str:
    found = re.search(r"<title[^>]*>(.*?)</title>", text, flags=re.DOTALL | re.IGNORECASE)
    return found.group(1).strip() if found else ""


def workday_api(url: str) -> str:
    """``https://<tenant>.<..>.myworkdayjobs.com/[locale/]<site>/job/<path>`` -> the JSON the page reads, or ''."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host.endswith(".myworkdayjobs.com"):
        return ""
    found = WORKDAY_PATH.match(WORKDAY_APPLY.sub("", parts.path))
    if not found:
        return ""
    return f"https://{host}/wday/cxs/{host.split('.')[0]}/{found.group(1)}/job/{found.group(2)}"


def bamboohr_api(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    found = re.match(r"^/careers/(\d+)", parts.path)
    if not found or host == "www.bamboohr.com" or not host.endswith(".bamboohr.com"):
        return ""
    return f"https://{host}/careers/{found.group(1)}/detail"


def greenhouse_api(url: str) -> str:
    parts = urlsplit(url)
    found = re.match(r"^/([^/]+)/jobs/(\d+)", parts.path)
    if not found or (parts.hostname or "").lower() not in GREENHOUSE_BOARDS:
        return ""
    return f"https://boards-api.greenhouse.io/v1/boards/{found.group(1)}/jobs/{found.group(2)}"


def _workday_error(text: str) -> str:
    try:
        body = json.loads(text)
    except ValueError:
        return ""
    return str(body.get("errorCode", "")) if isinstance(body, dict) else ""


def classify(check: str, status: int, final_url: str, text: str = "") -> str:
    """What one answer says: CLOSED or OPEN on a clear sign, UNCLEAR otherwise."""
    final = final_url.split("#")[0]
    path = urlsplit(final).path.rstrip("/")
    if check == "lever":
        return CLOSED if status == 404 else OPEN if status == 200 else UNCLEAR
    if check == "ashby":
        if status == 404:
            return CLOSED if title_of(text) == "Jobs" else UNCLEAR
        return OPEN if status == 200 else UNCLEAR
    if check == "greenhouse":
        if "error=true" in final:
            return CLOSED
        # A page still holding its template placeholder was not drawn for a real job: ask the API.
        return OPEN if status == 200 and "page_title" not in text else UNCLEAR
    if check == "greenhouse_api":
        return CLOSED if status == 404 else OPEN if status == 200 else UNCLEAR
    if check == "workable":
        if urlsplit(final).hostname == "apply.workable.com" and path == "/oops":
            return CLOSED
        return OPEN if status == 200 else UNCLEAR
    if check == "bamboohr":
        if status == 404 or urlsplit(final).hostname == "www.bamboohr.com" or path == "/careers":
            return CLOSED
        return OPEN if status == 200 and '"jobOpening"' in text else UNCLEAR
    if check == "paylocity":
        if "/recruiting/jobs/jobnotfound" in final.lower():
            return CLOSED
        return OPEN if status == 200 else UNCLEAR
    if check == "workday":
        if status == 200 and "jobPostingInfo" in text:
            return OPEN
        return CLOSED if status == 403 and _workday_error(text) == "S22" else UNCLEAR
    return UNCLEAR


def plan(url: str) -> tuple[str, str] | None:
    """The request to make for a posting (check, address), or None for a vendor with no sure sign."""
    if urlsplit(url).scheme not in ("http", "https"):
        return None
    vendor = vendor_of(url)
    if vendor == "workday":
        return ("workday", api) if (api := workday_api(url)) else None
    if vendor == "bamboohr":
        return ("bamboohr", api) if (api := bamboohr_api(url)) else None
    return (vendor, url) if vendor else None


def _ask(session: requests.Session, check: str, target: str) -> str:
    answer = session.get(target, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
    return classify(check, answer.status_code, answer.url, answer.text[:LOOKED_AT])


def verdict(url: str, session: requests.Session) -> str:
    """OPEN, CLOSED or UNCLEAR for one posting; never raises."""
    made = plan(url)
    if made is None:
        return UNCLEAR
    check, target = made
    try:
        result = _ask(session, check, target)
        if check == "greenhouse" and result == UNCLEAR and (api := greenhouse_api(url)):
            result = _ask(session, "greenhouse_api", api)
    except Exception:  # noqa: BLE001  A check that fails is not an answer.
        return UNCLEAR
    return result
