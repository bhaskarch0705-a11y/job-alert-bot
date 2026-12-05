#!/usr/bin/env python3
"""
Job alert bot.

Checks company career feeds (Greenhouse, Lever, Ashby, Workday, Oracle), keeps only
fresh postings that fit your titles and experience and do not say "no
sponsorship", gives each one a fit score out of 100, and sorts it into a tier:

  Tier 1  your domain (banking, insurance, healthcare) + your tools: emailed right away
  Tier 2  finance / operations / revenue / pricing work, or a strong tools match
          in another domain: sent in a digest at the times set in config.json
  Tier 3  weak fit: dropped

Usage:
  python job_bot.py              normal run
  python job_bot.py --check      test every company feed, print job counts
  python job_bot.py --dry-run    score every live job, print tiers, send no email
"""
import html
import json
import os
import random
import threading
import re
import smtplib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.error import HTTPError
from urllib.request import Request, urlopen, build_opener, HTTPCookieProcessor
from http.cookiejar import CookieJar
from urllib.parse import unquote
from zoneinfo import ZoneInfo

ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "config.json").read_text())
SEEN_PATH = ROOT / "seen.json"
DIGEST_PATH = ROOT / "digest.json"
HEALTH_PATH = ROOT / "health.json"
H1B_PATH = ROOT / "h1b.json"
ADZUNA_PATH = ROOT / "adzuna.json"
DOCS = ROOT / "docs"
MATCHES_PATH = DOCS / "matches.json"
STATS_PATH = DOCS / "stats.json"
H1B = json.loads(H1B_PATH.read_text()) if H1B_PATH.exists() else {}
HEADERS = {"User-Agent": "Mozilla/5.0 (personal job alert bot)", "Accept": "application/json"}
WORKERS = 12
WORKDAY_LOCK = threading.Lock()  # GitHub's shared IPs get throttled: one Workday call at a time
WORKDAY_LAST = [0.0]
NOW = datetime.now(timezone.utc)
LOCAL_TZ = ZoneInfo(CONFIG.get("timezone", "America/Chicago"))

# ---------- fetching ----------

def fetch_json(url, payload=None):
    data = None
    headers = dict(HEADERS)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers)
    # Workday throttles GitHub's shared runner IPs hard (HTTP 429). Workday calls go
    # one at a time, spaced out, and a 429 gets one short retry; after that the company
    # is skipped until its next turn instead of burning the whole run.
    workday = "myworkdayjobs.com" in url
    tries = 2 if workday else 3
    for attempt in range(tries):
        try:
            if workday:
                with WORKDAY_LOCK:
                    gap = float(CONFIG.get("workday_spacing_sec", 1.0)) - (time.time() - WORKDAY_LAST[0])
                    if gap > 0:
                        time.sleep(gap)
                    try:
                        with urlopen(req, timeout=30) as r:
                            return json.loads(r.read().decode("utf-8"))
                    finally:
                        WORKDAY_LAST[0] = time.time()
            with urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == tries - 1:
                raise
            retry_after = e.headers.get("Retry-After") if e.headers else None
            wait = float(retry_after) if retry_after and retry_after.isdigit() else 10 * 2 ** attempt
        time.sleep(min(wait, 20 if workday else 60) + random.random() * 3)


def strip_html(s):
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def ms_to_text(ms):
    if not ms:
        return ""
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ms / 1000))


def iso_age(s):
    """Days since an ISO timestamp, or None if it cannot be read."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (NOW - dt).total_seconds() / 86400


def workday_age(s):
    """Workday shows 'Posted Today', 'Posted Yesterday', 'Posted 3 Days Ago', 'Posted 30+ Days Ago'."""
    s = (s or "").lower()
    if "today" in s:
        return 0
    if "yesterday" in s:
        return 1
    m = re.search(r"(\d+)\+?\s*days?", s)
    return int(m.group(1)) if m else None


def from_greenhouse(c):
    slug = c["slug"]
    data = fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
    for j in data.get("jobs", []):
        yield {
            "id": f"gh:{slug}:{j['id']}",
            "title": j.get("title", ""),
            "url": j.get("absolute_url", ""),
            "location": (j.get("location") or {}).get("name", ""),
            "age": iso_age(j.get("first_published") or j.get("updated_at")),
            "text": strip_html(j.get("content", "")),
            "pay": "",
        }


def from_lever(c):
    slug = c["slug"]
    data = fetch_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    for j in data:
        parts = [j.get("descriptionPlain", ""), j.get("additionalPlain", "")]
        for block in j.get("lists", []):
            parts.append(block.get("text", ""))
            parts.append(strip_html(block.get("content", "")))
        pay = ""
        sr = j.get("salaryRange")
        if sr and sr.get("min"):
            pay = f"${sr['min']:,} - ${sr.get('max', sr['min']):,}"
        created = j.get("createdAt")
        yield {
            "id": f"lv:{slug}:{j['id']}",
            "title": j.get("text", ""),
            "url": j.get("hostedUrl", ""),
            "location": (j.get("categories") or {}).get("location", ""),
            "age": (time.time() * 1000 - created) / 86400000 if created else None,
            "text": " ".join(p for p in parts if p),
            "pay": pay,
        }


def from_ashby(c):
    slug = c["slug"]
    data = fetch_json(
        f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true"
    )
    for j in data.get("jobs", []):
        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
        yield {
            "id": f"ab:{slug}:{j['id']}",
            "title": j.get("title", ""),
            "url": j.get("jobUrl", ""),
            "location": j.get("location", ""),
            "age": iso_age(j.get("publishedAt")),
            "text": j.get("descriptionPlain") or strip_html(j.get("descriptionHtml", "")),
            "pay": comp,
        }


UNSORTED_WARNED = set()
WORKDAY_BACKUP_TURN = [True]


def workday_turn(companies):
    """Workday companies are split into groups that take turns (one group per run),
    so each run sends far fewer Workday calls. Returns the companies to check now."""
    groups = max(1, int(CONFIG.get("workday_groups", 2)))
    slot = int(NOW.timestamp() // 600)  # one slot per 10 minutes
    turn = slot // groups
    every = max(1, int(CONFIG.get("workday_backup_every_min", 60)) // (10 * groups))
    WORKDAY_BACKUP_TURN[0] = turn % every == 0
    wd = [c for c in companies if c["ats"] == "workday"]
    mine = {c["name"] for i, c in enumerate(wd) if i % groups == slot % groups}
    return [c for c in companies if c["ats"] != "workday" or c["name"] in mine]


def from_workday(c):
    """Workday career sites. An empty search term returns the newest postings
    overall (any title), so oddly-titled roles are not missed; the broad
    title filter in config then decides locally. Full descriptions load
    later, only for jobs that already pass the cheap checks."""
    host, tenant, site = c["host"], c["tenant"], c["site"]
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    terms = CONFIG.get("workday_search_terms", ["data analyst", "data engineer"])
    pages = int(CONFIG.get("workday_pages_per_term", 3))
    top_terms = set(CONFIG.get("workday_top_terms", []))
    top_pages = int(CONFIG.get("workday_top_pages_per_term", pages))
    found = {}
    for term in terms:
        if term and not WORKDAY_BACKUP_TURN[0]:
            continue  # keyword backup search runs about once an hour, not every turn
        for page in range(top_pages if term in top_terms else pages):
            data = fetch_json(f"{base}/jobs", {
                "appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": term,
            })
            postings = data.get("jobPostings") or []
            for p in postings:
                path = p.get("externalPath")
                if path and path not in found:
                    found[path] = p
            if len(postings) < 20:
                break
            if term:
                continue  # keyword results come by relevance, not date: no early stop
            # Empty search = newest postings first. Once a whole page is older than
            # yesterday, later pages hold nothing fresh. Only trusted when the page
            # really is in date order; otherwise keep paging and warn once.
            ages = [workday_age(p.get("postedOn")) for p in postings]
            known = [a for a in ages if a is not None]
            if known != sorted(known):
                if tenant not in UNSORTED_WARNED:
                    UNSORTED_WARNED.add(tenant)
                    print(f"Workday {c['name']}: newest-first order not confirmed; early stop off.")
                continue
            if ages and all(a is not None and a > 1 for a in ages):
                break
    for path, p in found.items():
        req_id = (p.get("bulletFields") or [path])[0]
        yield {
            "id": f"wd:{tenant}:{req_id}",
            "title": p.get("title", ""),
            "url": f"https://{host}/{site}{path}",
            "location": p.get("locationsText", ""),
            "age": workday_age(p.get("postedOn")),
            "text": "",
            "pay": "",
            "detail_url": f"{base}{path}",
        }


def from_oracle(c):
    """Oracle Recruiting Cloud career sites (JPMorgan Chase and others). Results come
    newest first, so paging stops once postings get older than max_age_days."""
    host, site = c["host"], c["site"]
    base = f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    terms = CONFIG.get("oracle_search_terms") or CONFIG.get("workday_search_terms", ["data analyst"])
    pages = int(CONFIG.get("oracle_pages_per_term", 4))
    max_age = float(CONFIG["filters"].get("max_age_days", 2))
    found = {}
    for term in terms:
        for page in range(pages):
            url = (f"{base}?onlyData=true&expand=requisitionList.secondaryLocations"
                   f"&finder=findReqs;siteNumber={site},limit=25,offset={page * 25},"
                   f"keyword={quote(chr(34) + term + chr(34))},sortBy=POSTING_DATES_DESC")
            items = fetch_json(url).get("items") or [{}]
            reqs = items[0].get("requisitionList") or []
            for r in reqs:
                found.setdefault(r["Id"], r)
            ages = [iso_age(r.get("PostedDate")) for r in reqs]
            if len(reqs) < 25 or all(a is not None and a > max_age for a in ages):
                break
    for rid, r in found.items():
        if r.get("PrimaryLocationCountry") not in (None, "", "US"):
            continue
        text = " ".join(strip_html(r.get(k) or "") for k in
                        ("ShortDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr"))
        yield {
            "id": f"or:{host.split('.')[0]}:{rid}",
            "title": r.get("Title", ""),
            "url": f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{rid}",
            "location": r.get("PrimaryLocation", "") + (" (" + str(r["WorkplaceType"]) + ")" if r.get("WorkplaceType") else ""),
            "age": iso_age(r.get("PostedDate")),
            "text": text,
            "pay": "",
        }


def from_smartrecruiters(c):
    """SmartRecruiters public postings API (Experian and others). Searches a few role
    keywords; the description is loaded later, only for jobs that pass the cheap checks."""
    company = c["slug"]
    base = f"https://api.smartrecruiters.com/v1/companies/{quote(company)}/postings"
    terms = CONFIG.get("smartrecruiters_search_terms") or CONFIG.get("oracle_search_terms", ["data"])
    found = {}
    for term in terms:
        for page in range(3):
            data = fetch_json(f"{base}?" + urlencode({"q": term, "country": "us", "limit": 100,
                                                       "offset": page * 100}))
            items = data.get("content") or []
            for p in items:
                found.setdefault(str(p["id"]), p)
            if len(items) < 100:
                break
    for pid, p in found.items():
        loc = p.get("location") or {}
        where = loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("region")) if x)
        if loc.get("remote"):
            where += " (Remote)"
        elif loc.get("hybrid"):
            where += " (Hybrid)"
        yield {
            "id": f"sr:{company}:{pid}",
            "title": p.get("name", ""),
            "url": f"https://jobs.smartrecruiters.com/{company}/{pid}",
            "location": where,
            "age": iso_age(p.get("releasedDate")),
            "text": "",
            "pay": "",
            "detail_url": f"{base}/{pid}",
        }


def norm_company(s):
    s = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower().split("/")[0].split("(")[0])
    s = re.sub(r"\b(the|inc|llc|corp|corporation|company|co|group|holdings|na)\b", " ", s)
    return " ".join(s.split())


SKIPPED = set()  # feeds that skipped this run on purpose (Adzuna quota slots)


def from_adzuna(c):
    """Adzuna job search API: new postings from thousands of US employers in one feed.
    The free key has a small monthly quota, so Adzuna is only called at the
    local times in times_local (twice a day by default)."""
    app_id, app_key = os.environ.get("ADZUNA_APP_ID"), os.environ.get("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        raise RuntimeError("ADZUNA_APP_ID / ADZUNA_APP_KEY secrets are not set")
    local = NOW.astimezone(LOCAL_TZ)
    # Called only at the times in "times_local" (default 8 AM and 4 PM): the run
    # after each time makes the call, every other run skips on purpose.
    times = sorted(int(h) for h in c.get("times_local", [8, 16]))
    past = [h for h in times if h <= local.hour]
    if not past:
        SKIPPED.add(c["name"])  # before the first call time today
        return
    slot = f"{local.date().isoformat()}-{past[-1]:02d}"
    state = json.loads(ADZUNA_PATH.read_text()) if ADZUNA_PATH.exists() else {}
    if state.get("last_slot") == slot:
        SKIPPED.add(c["name"])  # already called for this time today
        return
    queries = c.get("queries", ["data engineer", "data analyst", "business intelligence"])
    found = {}
    for q in queries:
        params = {"app_id": app_id, "app_key": app_key, "what_phrase": q,
                  "max_days_old": int(c.get("max_days_old", 1)), "sort_by": "date",
                  "results_per_page": 50, "content-type": "application/json"}
        data = fetch_json("https://api.adzuna.com/v1/api/jobs/us/search/1?" + urlencode(params))
        for j in data.get("results", []):
            found.setdefault(str(j.get("id")), j)
    month = local.strftime("%Y-%m")
    calls = state.get("calls", {})
    calls[month] = calls.get(month, 0) + len(queries)
    ADZUNA_PATH.write_text(json.dumps({"last_slot": slot, "calls": calls}, indent=0))
    known = {norm_company(x["name"]) for x in CONFIG["companies"]}
    for jid, j in found.items():
        co = ((j.get("company") or {}).get("display_name") or "").strip()
        if co and norm_company(co) in known:
            continue  # that company's own career feed already covers it
        pay = ""
        if j.get("salary_min") and str(j.get("salary_is_predicted", "0")) != "1":
            pay = f"${int(j['salary_min']):,}"
            if j.get("salary_max") and j["salary_max"] != j["salary_min"]:
                pay += f" - ${int(j['salary_max']):,}"
        yield {
            "id": f"az:{jid}",
            "company": co or "Unknown (via Adzuna)",
            "title": strip_html(j.get("title", "")),
            "url": j.get("redirect_url", ""),
            "location": (j.get("location") or {}).get("display_name", ""),
            "age": iso_age(j.get("created")),
            "text": strip_html(j.get("description", "")),
            "pay": pay,
        }


def fetch_text(url):
    req = Request(url, headers={**HEADERS, "Accept": "text/html"})
    with urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def portal_terms():
    """Search terms for iCIMS and Taleo portals. Big hospital systems post far
    more than a couple of pages of jobs a day, so a newest-first listing with
    no keyword buries data roles under clinical posts."""
    return (CONFIG.get("portal_search_terms")
            or CONFIG.get("smartrecruiters_search_terms") or ["data"])


def from_icims(c):
    """iCIMS career portals (many hospital systems and insurers). Server-rendered
    HTML listings, one keyword search per term. The listing snippet is only
    part of the description, so the full text loads later via detail_url for
    jobs that pass the cheap checks."""
    host = c["host"]
    seen_ids = set()
    pages = int(CONFIG.get("icims_pages", 1))
    for term in portal_terms():
        for page in range(pages):
            url = (f"https://{host}/jobs/search?ss=1&in_iframe=1"
                   f"&searchKeyword={quote(term)}&pr={page}")
            page_html = fetch_text(url)
            cards = re.split(r"iCIMS_JobCardItem", page_html)[1:]
            if not cards:
                break
            for card in cards:
                m = re.search(r'href="([^"]*/jobs/(\d+)/[^"]*/job[^"]*)"', card)
                t = re.search(r"<h3[^>]*>(.*?)</h3>", card, re.S)
                if not m or not t or m.group(2) in seen_ids:
                    continue
                seen_ids.add(m.group(2))
                d = re.search(r'class="col-xs-12 description">(.*?)</div>', card, re.S)
                job_url = html.unescape(m.group(1)).split("?")[0]
                yield {
                    "id": f"ic:{host.split('.')[0]}:{m.group(2)}",
                    "title": strip_html(t.group(1)),
                    "url": job_url,
                    "location": "",
                    "age": None,
                    "text": "",
                    "pay": "",
                    "detail_url": job_url + "?in_iframe=1",
                    "_snippet": strip_html(d.group(1)) if d else "",
                }
    if not seen_ids:
        print(f"warning: iCIMS {c['name']} ({host}) returned no jobs for any "
              f"search term; check the host if this repeats")


def taleo_location(raw):
    """Taleo location cells are JSON-ish strings like '["Austin-TX","Remote"]'."""
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        parsed = str(raw).strip('[]"')
    if isinstance(parsed, list):
        parsed = ", ".join(str(x) for x in parsed)
    return strip_html(str(parsed))


def from_taleo(c):
    """Oracle Taleo Enterprise portals. Needs a session cookie from the search
    page plus timezone headers, then a JSON POST per search term, newest
    first."""
    host, section, portal = c["host"], c["section"], c["portal"]
    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    opener.open(Request(
        f"https://{host}/careersection/{section}/jobsearch.ftl?lang=en",
        headers=HEADERS), timeout=30).read()
    headers = {**HEADERS, "Content-Type": "application/json",
               "tz": "GMT-06:00", "tzname": "America/Chicago"}
    pages = int(CONFIG.get("taleo_pages", 1))
    seen = set()
    for term in portal_terms():
        body = {
            "multilineEnabled": False,
            "sortingSelection": {"sortBySelectionParam": "3",
                                 "ascendingSortingOrder": "false"},
            "fieldData": {"fields": {"KEYWORD": term, "LOCATION": ""},
                          "valid": True},
            "filterSelectionParam": {"searchFilterSelections": [
                {"id": "POSTING_DATE", "selectedValues": []}]},
            "advancedSearchFiltersSelectionParam": {"searchFilterSelections": [
                {"id": "ORGANIZATION", "selectedValues": []},
                {"id": "LOCATION", "selectedValues": []},
                {"id": "JOB_FIELD", "selectedValues": []}]},
            "pageNo": 1,
        }
        for page in range(1, pages + 1):
            body["pageNo"] = page
            req = Request(
                f"https://{host}/careersection/rest/jobboard/searchjobs"
                f"?lang=en&portal={portal}",
                data=json.dumps(body).encode(), headers=headers)
            with opener.open(req, timeout=30) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            reqs = data.get("requisitionList") or []
            if not reqs:
                break
            for r in reqs:
                contest = r.get("contestNo") or r.get("jobId")
                if not contest or str(contest) in seen:
                    continue
                contest = str(contest)
                seen.add(contest)
                cols = r.get("column") or []
                ti = r.get("linkedColumn", 0)
                title = cols[ti] if ti < len(cols) else ""
                loc = ""
                for li in r.get("locationsColumns") or []:
                    if li < len(cols):
                        loc = taleo_location(cols[li])
                        break
                age = None
                for col in cols:
                    try:
                        dt = datetime.strptime(str(col).strip(), "%b %d, %Y")
                        age = (NOW - dt.replace(tzinfo=timezone.utc)).days
                        break
                    except (ValueError, TypeError):
                        continue
                job_url = (f"https://{host}/careersection/{section}"
                           f"/jobdetail.ftl?job={quote(contest)}&lang=en")
                yield {
                    "id": f"ta:{host.split('.')[0]}:{contest}",
                    "title": strip_html(title),
                    "url": job_url,
                    "location": loc,
                    "age": age,
                    "text": "",
                    "pay": "",
                    "detail_url": job_url,
                }
    if not seen:
        print(f"warning: Taleo {c['name']} ({host}) returned no jobs for any "
              f"search term; check section and portal if this repeats")


SOURCES = {
    "adzuna": from_adzuna,
    "oracle": from_oracle,
    "greenhouse": from_greenhouse,
    "lever": from_lever,
    "ashby": from_ashby,
    "workday": from_workday,
    "smartrecruiters": from_smartrecruiters,
    "icims": from_icims,
    "taleo": from_taleo,
}


def fetch_company(company):
    jobs = []
    for job in SOURCES[company["ats"]](company):
        job.setdefault("company", company["name"])
        job["priority_company"] = bool(company.get("priority"))
        job["gem"] = bool(company.get("gem"))
        jobs.append(job)
    return jobs


def load_detail(job):
    """Fill in the description for feeds (Workday) that list jobs without it."""
    if job.get("text") or not job.get("detail_url"):
        return
    for attempt in range(2):
        try:
            if "icims.com" in job["detail_url"] or "taleo.net" in job["detail_url"]:
                page = fetch_text(job["detail_url"])
                if "taleo.net" in job["detail_url"]:
                    # Taleo keeps the description URL-encoded in a hidden
                    # field that its JavaScript renders, so decode it first.
                    page = unquote(page)
                job["text"] = strip_html(page) or job.get("_snippet", "")
                return
            if "smartrecruiters.com" in job["detail_url"]:
                d = fetch_json(job["detail_url"])
                sections = ((d.get("jobAd") or {}).get("sections") or {}).values()
                job["text"] = " ".join(strip_html(s.get("text", "")) for s in sections if isinstance(s, dict))
                if d.get("postingUrl"):
                    job["url"] = d["postingUrl"]
                return
            info = fetch_json(job["detail_url"]).get("jobPostingInfo") or {}
            job["text"] = strip_html(info.get("jobDescription", ""))
            if info.get("location"):
                job["location"] = info["location"]
            if info.get("externalUrl"):
                job["url"] = info["externalUrl"]
            return
        except Exception:
            job["text"] = job.get("_snippet", "")
            time.sleep(2)

# ---------- filtering and scoring ----------

F = CONFIG["filters"]
S = CONFIG["scoring"]
TITLE_INCLUDE = re.compile(F["title_include"], re.I)
TITLE_EXCLUDE = re.compile(F["title_exclude"], re.I)
LOCATION_EXCLUDE = re.compile(F["location_exclude"], re.I) if F.get("location_exclude") else None
NO_SPONSOR = re.compile("|".join(F["no_sponsorship_phrases"]), re.I)
MAX_AGE = float(F.get("max_age_days", 2))
YEARS = re.compile(r"(\d{1,2})\s*\+?\s*(?:-|to|–)?\s*(?:\d{1,2})?\s*\+?\s*years", re.I)
YEARS_EXP = re.compile(r"(\d{1,2})\s*\+?\s*(?:-|to|–)?\s*(?:\d{1,2})?\s*\+?\s*years?\b[^.;\n]{0,60}?\bexperience", re.I)
PAY = re.compile(
    r"\$\s?\d{2,3}(?:,\d{3})+(?:\.\d{2})?(?:\s*(?:-|–|to)\s*\$?\s?\d{2,3}(?:,\d{3})+(?:\.\d{2})?)?"
)


def kw_regex(words):
    return re.compile(r"\b(?:" + "|".join(words) + r")\b", re.I)


CORE_DOMAIN = kw_regex(S["core_domain_keywords"])
CORE_TITLE = kw_regex(S["core_title_only_keywords"])
SECOND_DOMAIN = kw_regex(S["second_domain_keywords"])
SECOND_TITLE = kw_regex(S["second_title_only_keywords"])
TOOLS = kw_regex(S["tools"])
AVOID = kw_regex(S["avoid_keywords"]) if S.get("avoid_keywords") else None
TITLE_CORE = re.compile(S["title_core"], re.I)
TITLE_TOP = re.compile(S["title_top"], re.I) if S.get("title_top") else None
TOOL_NAMES = {"powerbi": "Power BI", "pyspark": "Spark", "elt": "ETL", "datamodeling": "Data modeling",
              "datamodelling": "Data modeling", "bigquery": "BigQuery", "dbt": "dbt"}


def min_years(text):
    # Prefer "N years ... experience" phrases and take the highest one,
    # so "3+ yrs Python, 8+ years of experience" counts as 8.
    nums = [int(n) for n in YEARS_EXP.findall(text) if 0 < int(n) <= 15]
    if nums:
        return max(nums)
    nums = [int(n) for n in YEARS.findall(text) if 0 < int(n) <= 15]
    return min(nums) if nums else None


def tool_name(s):
    k = s.lower().replace(" ", "")
    return TOOL_NAMES.get(k, k.upper() if len(k) <= 4 else k.title())


def distinct(regex, text):
    return sorted({m.group(0).lower() for m in regex.finditer(text)})


EXCLUDE_WORDS = re.compile(r"\b(exclud\w*|not (?:able|eligible|open)|unable|cannot|can't|do not|does not|"
                           r"not currently|must not|may not|except|exception|outside of|restrict\w*|prohibit\w*)", re.I)
ONLY_STATES = re.compile(r"\b(?:only|currently)\b[^.]{0,40}\b(?:hire|hiring|employ|accept\w*|consider\w*|"
                         r"located|reside|residents?)\b[^.]{0,80}\bstates?\b", re.I)
STATE_CODE = re.compile(r"\b[A-Z]{2}\b")
MISSOURI = re.compile(r"\bMissouri\b|\bMO\b")
TEXAS = re.compile(r"\bTexas\b|\bTX\b")


def state_note(job):
    """For remote jobs: warn when Missouri is excluded, and say whether Texas works."""
    if job.get("mode") != "Remote":
        return ""
    mo_out = tx_out = False
    for s in re.split(r"(?<=[.!?;])\s+", job["text"]):
        listed = len(STATE_CODE.findall(s)) >= 3 or re.search(r"\b(?:Alabama|Arizona|Colorado|Texas|"
                                                               r"Florida|Missouri|Kansas)\b", s)
        if not listed:
            continue
        if EXCLUDE_WORDS.search(s) and MISSOURI.search(s):
            mo_out = True
            tx_out = tx_out or bool(TEXAS.search(s))
        elif ONLY_STATES.search(s) and not MISSOURI.search(s):
            mo_out = True
            tx_out = tx_out or not TEXAS.search(s)
    if not mo_out:
        return ""
    if tx_out:
        return "Remote, but Missouri and Texas look excluded: check the state list"
    return "Remote, but Missouri looks excluded: apply with your Texas address"


def h1b_label(company):
    info = (H1B.get("companies") or {}).get(company)
    if info is None:
        return ""
    period = H1B.get("period", "")
    if not info.get("data_roles"):
        return f"H-1B: no data-role filings found ({period})"
    return f"H-1B: {info['data_roles']} data-role filings, {info['all_roles']} total ({period})"


def title_key(job):
    t = re.sub(r"[^a-z0-9 ]", " ", job["title"].lower())
    t = re.sub(r"\b(?:req|r|id)\s*\d+\b|\b\d{4,}\b", " ", t)
    return "t:" + job["company"].lower() + "|" + " ".join(t.split())


REMOTE_TEXT = re.compile(r"\b(fully remote|100% remote|remote[- ]first|remote position|remote role|"
                         r"work from home|work from anywhere)\b", re.I)


def work_mode(job):
    where = (job.get("location") or "") + " " + job["title"]
    if re.search(r"\bhybrid\b", where, re.I):
        return "Hybrid"
    if re.search(r"\bremote\b", where, re.I):
        return "Remote"
    if re.search(r"\bhybrid\b", job["text"], re.I):
        return "Hybrid"
    if REMOTE_TEXT.search(job["text"]):
        return "Remote"
    return "On-site"


def score_job(job):
    """Fill job['score'], job['tier'] and job['why'] (a short explanation)."""
    title, text = job["title"], job["text"]
    why = []

    # Words like "insurance" or "healthcare" show up in almost every benefits section,
    # so they only count in the title; the job text needs 2+ specific domain terms.
    core_title = distinct(CORE_DOMAIN, title) or distinct(CORE_TITLE, title)
    core_text = distinct(CORE_DOMAIN, text)
    second_text = distinct(SECOND_DOMAIN, text)
    second = (distinct(SECOND_DOMAIN, title) or distinct(SECOND_TITLE, title)
              or (second_text if len(second_text) >= 2 else []))
    if job["priority_company"] or core_title or len(core_text) >= 2:
        domain, dpts = "core", S["points"]["core_domain"]
        label = "domain company" if job["priority_company"] else ", ".join((core_title or core_text)[:3])
        why.append(f"Domain +{dpts} ({label})")
    elif second:
        domain, dpts = "second", S["points"]["second_domain"]
        why.append(f"Fin/ops/revenue +{dpts} ({', '.join(second[:3])})")
    else:
        domain, dpts = "other", 0

    tools = sorted({tool_name(t) for t in distinct(TOOLS, title + " " + text)})
    tpts = min(len(tools) * S["points"]["per_tool"], S["points"]["tools_max"])
    if tools:
        why.append(f"Tools +{tpts} ({', '.join(tools[:6])})")

    top_title = bool(TITLE_TOP and TITLE_TOP.search(title))
    if top_title:
        tl = S["points"].get("title_top", S["points"]["title_core"])
        why.append(f"Top title +{tl}")
    else:
        tl = S["points"]["title_core"] if TITLE_CORE.search(title) else S["points"]["title_other"]
        why.append(f"Title +{tl}")

    yrs = job.get("years")
    if yrs is None:
        epts = S["points"]["exp_unstated"]
        why.append(f"Exp +{epts} (not stated)")
    else:
        epts = S["points"]["exp_fit"]
        why.append(f"Exp +{epts} (asks {yrs} yrs)")

    score = dpts + tpts + tl + epts
    # Domains you chose to avoid for now (trading/IBOR, hospital EHR builds, manufacturing):
    # one hit in the title or 2+ in the description costs points instead of dropping the job.
    if AVOID:
        avoid = distinct(AVOID, title) or (distinct(AVOID, text) if len(distinct(AVOID, text)) >= 2 else [])
        if avoid:
            pen = S["points"].get("avoid_domain", 25)
            score -= pen
            why.append(f"Avoid domain -{pen} ({', '.join(avoid[:3])})")
    if job.get("gem"):
        score += S["points"].get("hidden_gem", 10)
        why.append(f"Hidden gem +{S['points'].get('hidden_gem', 10)}")
    job["mode"] = work_mode(job)
    job["note"] = state_note(job)
    job["h1b"] = h1b_label(job["company"])
    # Tier 1: your domain, or a top title (data engineer / data analyst / analytics engineer)
    # anywhere, as long as the tools match and the score clears the bar.
    # Skills path: a strong stack match (tools + title + experience, domain ignored)
    # also goes to Tier 1, with a label saying what is different about it.
    stack = tpts + tl + epts
    sp = S.get("stack_path", {})
    stack_match = tpts >= sp.get("min_tool_points", 25) and stack >= sp.get("min_stack_score", 50)
    labels = []
    if stack_match and not top_title:
        labels.append("different title")
    if stack_match and domain != "core":
        labels.append("outside your domains")
    job["match_label"] = ("Good stack match, " + " and ".join(labels)) if labels else ""
    job["stack"] = stack
    if (domain == "core" or top_title) and tpts >= S["tier1_min_tool_points"] and score >= S["tier1_min_score"]:
        tier = 1
    elif stack_match:
        tier = 1
        why.append(f"Stack match {stack}/70")
    elif score >= S["tier2_min_score"]:
        tier = 2
    else:
        tier = 3
    job.update(score=score, tier=tier, domain=domain, tools=tools, why=" | ".join(why))


def check_job(job):
    """Return (keep: bool, reason: str). Cheap checks first, description last."""
    if not TITLE_INCLUDE.search(job["title"]):
        return False, "title"
    if TITLE_EXCLUDE.search(job["title"]):
        return False, "seniority"
    if job.get("age") is not None and job["age"] > MAX_AGE:
        return False, "old posting"
    if LOCATION_EXCLUDE and LOCATION_EXCLUDE.search(job["location"] or ""):
        return False, "location"
    load_detail(job)
    if LOCATION_EXCLUDE and LOCATION_EXCLUDE.search(job["location"] or ""):
        return False, "location"
    if job.get("detail_url") and not job["text"]:
        # Description did not load, so the sponsorship check cannot run. Retry next round.
        return False, "no description"
    m = NO_SPONSOR.search(job["text"])
    if m:
        return False, f"no sponsorship: '{m.group(0)}'"
    yrs = min_years(job["text"])
    job["years"] = yrs
    if yrs is not None and yrs > F["max_min_years"]:
        return False, f"asks {yrs}+ years"
    if not job["pay"]:
        p = PAY.search(job["text"])
        job["pay"] = p.group(0) if p else ""
    score_job(job)
    if job["tier"] == 3 and job["score"] < S.get("lower_fit_min", 30):
        return False, f"low fit ({job['score']})"
    return True, "ok"

# ---------- state ----------

def load_seen():
    if SEEN_PATH.exists():
        return json.loads(SEEN_PATH.read_text())
    return None


def save_seen(seen):
    cutoff = (NOW - timedelta(days=120)).date().isoformat()
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    SEEN_PATH.write_text(json.dumps(seen, indent=0, sort_keys=True))


def load_digest():
    if DIGEST_PATH.exists():
        return json.loads(DIGEST_PATH.read_text())
    return {"pending": [], "last_slot": ""}


def save_digest(d):
    DIGEST_PATH.write_text(json.dumps(d, indent=0))


def current_slot():
    """Latest digest time (local) that has already passed, as 'YYYY-MM-DD-HH'."""
    local = NOW.astimezone(LOCAL_TZ)
    hours = sorted(int(h) for h in CONFIG.get("digest_hours_local", [8, 16]))
    past = [h for h in hours if h <= local.hour]
    if past:
        return f"{local.date().isoformat()}-{past[-1]:02d}"
    return f"{(local.date() - timedelta(days=1)).isoformat()}-{hours[-1]:02d}"

# ---------- email ----------

def age_text(a):
    if a is None:
        return ""
    return "within 24h" if a < 1 else f"{int(a)} day(s) ago"


BANDS = [(90, "90+"), (80, "80-89"), (70, "70-79"), (60, "60-69"), (50, "50-59"), (0, "under 50")]


def band(score):
    return next(label for low, label in BANDS if score >= low)


def job_html(j):
    color = "#b00020" if j["tier"] == 1 else "#555"
    gem = " <b style='color:#00796b'>HIDDEN GEM</b>" if j.get("gem") else ""
    bits = [f"<span style='color:{color}'><b>[{j['score']}]</b></span> "
            f"<b><a href='{html.escape(j['url'])}'>{html.escape(j['title'])}</a></b>{gem}",
            f"{html.escape(j['company'])} | {html.escape(j['location'] or 'Location not listed')}"
            + f" | {j.get('mode', 'On-site')}"
            + (f" | Posted {age_text(j.get('age'))}" if j.get("age") is not None else "")
            + (f" | Pay: {html.escape(j['pay'])}" if j.get("pay") else ""),
            f"<span style='color:#777'>{html.escape(j['why'])}</span>"]
    if j.get("match_label") and j.get("tier") == 1:
        bits.append(f"<b style='color:#1565c0'>{html.escape(j['match_label'])}</b>")
    if j.get("h1b"):
        bits.append(f"<span style='color:#1565c0'>{html.escape(j['h1b'])}</span>")
    if j.get("note"):
        bits.append(f"<b style='color:#e65100'>{html.escape(j['note'])}</b>")
    rs = j.get("resume")
    if rs:
        bits.append(f"<b style='color:#2e7d32'>Tailored resume attached ({html.escape(rs['track'])}): "
                    f"ATS ~{rs['ats']}% | {html.escape(rs['file'])}</b>")
        for label, key, color in (("Knockout", "knockouts", "#b00020"),
                                  ("Built story, prep it", "built", "#6a1b9a"),
                                  ("New metric, confirm it", "metrics", "#6a1b9a"),
                                  ("Gap", "gaps", "#e65100"), ("Note", "flags", "#555")):
            for x in rs.get(key, [])[:4]:
                bits.append(f"<span style='color:{color}'>{label}: {html.escape(x)}</span>")
    return "<p>" + "<br>".join(bits) + "</p>"


def send_email(subject, jobs, intro, extra_note="", low_jobs=None, attachments=None, tag=None):
    body = f"<p>{intro}</p>"
    for _, label in BANDS:
        group = [j for j in jobs if band(j["score"]) == label]
        if group:
            body += f"<h3>Score {label} ({len(group)})</h3>" + "".join(job_html(j) for j in group)
    if extra_note:
        body += f"<p><i>{extra_note}</i></p>"
    if low_jobs:
        body += ("<h3 style='color:#777'>Lower fit: good title, fewer tools or outside your "
                 "domains</h3>") + "".join(job_html(j) for j in low_jobs)
    body += ("<p style='color:#777'>Score = domain (40 core, 20 finance/ops/revenue/pricing) + "
             "tools (5 each, max 30) + title (20 core, 10 other) + experience fit (10, or 5 if "
             "not stated), +10 for a hidden gem. Postings saying no sponsorship were skipped; "
             "still confirm with the "
             "recruiter.</p>")
    best = max(j["score"] for j in (jobs or low_jobs))
    deliver(f"[{tag or band(best)}] {subject}", body, attachments)


DOCX_TYPE = ("application", "vnd.openxmlformats-officedocument.wordprocessingml.document")


def deliver(subject, body, attachments=None):
    user = os.environ["EMAIL_USER"]
    pwd = os.environ["EMAIL_APP_PASSWORD"]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = os.environ.get("EMAIL_TO", user)
    msg.set_content("Open this email in HTML view.")
    msg.add_alternative(body, subtype="html")
    for path in attachments or []:
        msg.add_attachment(Path(path).read_bytes(), maintype=DOCX_TYPE[0], subtype=DOCX_TYPE[1],
                           filename=Path(path).name)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(user, pwd)
        s.send_message(msg)


def slim(jobs):
    """Drop the long description before saving jobs that wait for the digest."""
    return [{k: v for k, v in j.items() if k not in ("text", "detail_url", "_snippet")} for j in jobs]


def top(jobs, n):
    """Best n jobs, at most max_per_company_per_email from any one company, so one big
    employer (CVS, Centene...) cannot fill the whole email. The rest is returned."""
    per = int(CONFIG.get("max_per_company_per_email", 4))
    picked, rest, count = [], [], {}
    for j in sorted(jobs, key=lambda j: (-j["score"], j["company"])):
        if len(picked) < n and count.get(j["company"], 0) < per:
            picked.append(j)
            count[j["company"]] = count.get(j["company"], 0) + 1
        else:
            rest.append(j)
    return picked, rest


def short_names(jobs):
    return ", ".join(dict.fromkeys(j["company"] for j in jobs))[:100]

# ---------- tailored resumes ----------

def add_resumes(jobs, health):
    """Build a tailored .docx for the strongest new matches. Returns attachment paths.
    Off unless ANTHROPIC_API_KEY is set and config.json has "resume": {"enabled": true}."""
    rc = CONFIG.get("resume", {})
    if not (rc.get("enabled") and os.environ.get("ANTHROPIC_API_KEY")):
        return []
    if not (os.environ.get("RESUME_PROFILE") or (ROOT / "resume_profile.md").exists()):
        print("Resume: RESUME_PROFILE secret is not set; skipping.")
        return []
    from resume_maker import make_resume
    start, end = rc.get("hours_local", [7, 19])
    if not (start <= NOW.astimezone(LOCAL_TZ).hour < end):
        return []  # resumes only during the day; alerts still go out
    today = NOW.astimezone(LOCAL_TZ).date().isoformat()
    made = health.setdefault("resumes_by_day", {})
    left = int(rc.get("max_per_day", 15)) - made.get(today, 0)
    pick = [j for j in sorted(jobs, key=lambda j: -j["score"])
            if (j["score"] >= int(rc.get("min_score", 90))
                or j.get("stack", 0) >= int(rc.get("min_stack_score", 60))) and j.get("text")
            and not (rc.get("skip_adzuna", True) and j["id"].startswith("az:"))]
    pick = pick[:max(0, min(left, int(rc.get("max_per_run", 3))))]

    def one(j):
        try:
            r = make_resume(j)
            j["resume"] = {"ats": r["ats"], "track": r["track"], "file": r["path"].name,
                           **{k: r[k] for k in ("knockouts", "built", "metrics", "gaps", "flags")}}
            return r["path"]
        except Exception as e:  # a failed resume must never block the alert
            print(f"Resume failed for {j['company']} / {j['title']}: {e}")
            return None

    with ThreadPoolExecutor(3) as pool:
        paths = [p for p in pool.map(one, pick) if p]
    made[today] = made.get(today, 0) + len(paths)
    for d in [d for d in made if d < (NOW - timedelta(days=7)).date().isoformat()]:
        del made[d]
    if pick:
        print(f"Resume: built {len(paths)} of {len(pick)} tailored resume(s).")
    return paths

# ---------- dashboard data (served by GitHub Pages from docs/) ----------

SOURCE_NAMES = {"gh": "Greenhouse", "lv": "Lever", "ab": "Ashby", "wd": "Workday", "or": "Oracle",
                "sr": "SmartRecruiters", "az": "Adzuna"}


def record_dashboard(matches, drops, n_checked, reposts, errors):
    """Append this run's matches and counts to docs/ so the dashboard stays live.
    Keeps 45 days. Only public posting data goes here; resumes stay in email."""
    DOCS.mkdir(exist_ok=True)
    try:
        log = json.loads(MATCHES_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        log = []
    known = {j["id"] for j in log}
    stamp = NOW.isoformat(timespec="seconds")
    for j in matches:
        if j["id"] in known:
            continue
        rs = j.get("resume") or {}
        log.append({
            "id": j["id"], "found": stamp, "title": j["title"], "company": j["company"],
            "url": j["url"], "location": j.get("location", ""), "mode": j.get("mode", ""),
            "score": j["score"], "tier": j["tier"], "domain": j.get("domain", ""),
            "stack": j.get("stack"), "label": j.get("match_label", ""),
            "tools": j.get("tools", [])[:10], "pay": j.get("pay", ""), "years": j.get("years"),
            "source": SOURCE_NAMES.get(j["id"].split(":")[0], "Other"),
            "resume_ats": rs.get("ats"), "h1b": j.get("h1b", ""), "note": j.get("note", ""),
        })
    cutoff = (NOW - timedelta(days=45)).isoformat()
    log = [j for j in log if j["found"] >= cutoff][-3000:]
    MATCHES_PATH.write_text(json.dumps(log, separators=(",", ":")))

    try:
        stats = json.loads(STATS_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        stats = {"days": {}}
    day = NOW.astimezone(LOCAL_TZ).date().isoformat()
    d = stats["days"].setdefault(day, {"runs": 0, "checked": 0, "tier1": 0, "tier2": 0, "lower": 0,
                                       "resumes": 0, "reposts": 0, "drops": {}})
    d["runs"] += 1
    d["checked"] += n_checked
    d["reposts"] += reposts
    for j in matches:
        d[{1: "tier1", 2: "tier2"}.get(j["tier"], "lower")] += 1
        d["resumes"] += 1 if j.get("resume") else 0
    for k, v in drops.items():
        bump(d["drops"], k, v)
    keep = sorted(stats["days"])[-45:]
    stats["days"] = {k: stats["days"][k] for k in keep}
    stats["updated"] = stamp
    stats["feed_errors"] = [e[:160] for e in errors]
    STATS_PATH.write_text(json.dumps(stats, indent=0, sort_keys=True))

# ---------- weekly health report ----------

def week_key():
    y, w, _ = NOW.astimezone(LOCAL_TZ).isocalendar()
    return f"{y}-W{w:02d}"


def new_health():
    return {"week": week_key(), "runs": 0, "errors": {}, "empty": {}, "alerts": {},
            "tier1": 0, "tier2": 0, "lower": 0, "reposts": 0}


def load_health():
    if HEALTH_PATH.exists():
        return json.loads(HEALTH_PATH.read_text())
    return new_health()


def bump(d, k, n=1):
    d[k] = d.get(k, 0) + n


def drop_reason(why):
    """Group check_job reasons: 'asks 8+ years' -> 'asks too many years', etc."""
    if why.startswith("asks"):
        return "asks too many years"
    if why.startswith("low fit"):
        return "low fit"
    return why.split(":")[0]


def health_report(h, n_companies):
    runs = max(h["runs"], 1)
    top_cos = sorted(h["alerts"].items(), key=lambda kv: -kv[1])[:15]
    broken = sorted(h["errors"].items(), key=lambda kv: -kv[1])
    empty = sorted(c for c, n in h["empty"].items() if n >= runs)
    total = h["tier1"] + h["tier2"] + h["lower"]

    def li(rows):
        return "<ul>" + "".join(f"<li>{html.escape(str(r))}</li>" for r in rows) + "</ul>"

    body = (f"<h3>Week {h['week']}</h3><p>{h['runs']} runs across {n_companies} companies. "
            f"{total} matches: {h['tier1']} Tier 1, {h['tier2']} Tier 2, {h['lower']} lower fit. "
            f"{h['reposts']} reposts skipped.</p>")
    body += "<h4>Most matches by company</h4>"
    body += li(f"{c}: {n}" for c, n in top_cos) if top_cos else "<p>None.</p>"
    if h.get("drops"):
        body += "<h4>Why new jobs were dropped</h4>"
        body += li(f"{k}: {v}" for k, v in sorted(h["drops"].items(), key=lambda kv: -kv[1]))
    body += "<h4>Feeds that failed</h4>"
    body += (li(f"{c}: failed {n} of {h['runs']} runs" for c, n in broken) if broken
             else "<p>None. Every feed worked on every run.</p>")
    if empty:
        body += ("<h4>Feeds that returned 0 jobs all week</h4><p>Could be a hiring freeze or a "
                 "changed job board.</p>" + li(empty))
    if H1B.get("period"):
        body += (f"<p style='color:#777'>H-1B data: {html.escape(H1B['period'])}, "
                 f"updated {html.escape(H1B.get('updated', ''))}.</p>")
    deliver(f"[Weekly] Job bot health: {total} matches, {len(broken)} feed problem(s)", body)


# ---------- main ----------

def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    companies = CONFIG["companies"]
    cap = int(CONFIG.get("max_jobs_per_email", 15))
    all_jobs, errors = [], []

    def grab(c):
        try:
            return c, fetch_company(c), None
        except Exception as e:  # one broken feed must not stop the rest
            return c, [], e

    to_fetch = companies if mode == "--check" else workday_turn(companies)
    print(f"Workday this run: {sum(c['ats'] == 'workday' for c in to_fetch)} of "
          f"{sum(c['ats'] == 'workday' for c in companies)} companies"
          + (" (with keyword backup search)" if WORKDAY_BACKUP_TURN[0] else ""))
    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(grab, to_fetch))
    health = load_health()
    for c, jobs, err in results:
        label = c.get("slug") or c.get("site", "")
        if err is None:
            all_jobs.extend(jobs)
            if not jobs and c["name"] not in SKIPPED:
                bump(health["empty"], c["name"])
            if mode == "--check":
                print(f"OK   {c['name']:<32} {c['ats']:<10} {len(jobs)} jobs")
        else:
            errors.append(f"{c['name']} ({c['ats']}:{label}): {err}")
            bump(health["errors"], c["name"])
            if mode == "--check":
                print(f"FAIL {c['name']:<32} {c['ats']:<10} {err} (wrong slug or site down?)")
    if mode == "--check":
        return

    seen = load_seen() or {}
    if mode == "--dry-run":
        to_check = all_jobs
    else:
        to_check = [j for j in all_jobs if j["id"] not in seen]

    with ThreadPoolExecutor(WORKERS) as pool:
        verdicts = list(pool.map(check_job, to_check))
    matches = [j for j, (keep, _) in zip(to_check, verdicts) if keep]
    reposts = 0
    if mode != "--dry-run":
        # Same company + same title seen live in the last 30 days = a repost, not a new job.
        cutoff = (NOW - timedelta(days=int(CONFIG.get("repost_days", 30)))).date().isoformat()
        kept, this_run = [], set()
        for j in sorted(matches, key=lambda j: -j["score"]):
            k = title_key(j)
            if seen.get(k, "") >= cutoff or k in this_run:
                reposts += 1
                continue
            this_run.add(k)
            kept.append(j)
        matches = kept
    # Adzuna jobs (short snippets, many staffing firms) get their own email twice a
    # day and stay out of PRIORITY alerts and digests.
    az = [j for j in matches if j["id"].startswith("az:")]
    main_matches = [j for j in matches if not j["id"].startswith("az:")]
    t1 = [j for j in main_matches if j["tier"] == 1]
    t2 = [j for j in main_matches if j["tier"] == 2]
    t3 = [j for j in main_matches if j["tier"] == 3]
    dropped = sum(1 for _, why in verdicts if why.startswith("low fit"))
    drops = {}
    for _, why in verdicts:
        if why != "ok":
            bump(drops, drop_reason(why))

    print(f"Fetched {len(all_jobs)} jobs from {len(to_fetch) - len(errors)} companies; "
          f"checked {len(to_check)} unseen; tier 1: {len(t1)}, tier 2: {len(t2)}, lower fit: {len(t3)}, "
          f"dropped as low fit: {dropped}, reposts skipped: {reposts}.")
    if drops:
        print("Dropped by filter: " + ", ".join(f"{k} {v}" for k, v in sorted(drops.items(), key=lambda kv: -kv[1])))
    for e in errors:
        print("Feed error:", e)

    if mode == "--dry-run":
        for j in sorted(matches, key=lambda j: -j["score"]):
            print(f"- T{j['tier']} [{j['score']}] {j['title']} | {j['company']} | "
                  f"{j['location']} | {j['why']} | {j['url']}")
        return

    today = NOW.date().isoformat()
    retry = {j["id"] for j, (_, why) in zip(to_check, verdicts) if why == "no description"}
    for j in all_jobs:  # record every live job with today's date (old ones get pruned later)
        if j["id"] in retry:
            continue  # description failed to load: check it again next round
        seen[j["id"]] = today
        seen[title_key(j)] = today

    if az and mode != "--dry-run":
        az_now, az_rest = top(az, int(CONFIG.get("max_adzuna_per_email", 40)))
        note = f"+{len(az_rest)} more not shown." if az_rest else ""
        send_email(f"{len(az)} new job(s) | {short_names(az_now)}", az_now,
                   "New jobs from Adzuna (many employers, short job snippets: sponsorship and "
                   "years could not be checked, so read the posting), best fit first:", note,
                   tag="Adzuna")
        print(f"Emailed {len(az_now)} Adzuna job(s).")

    digest = load_digest()
    if t1:
        send_now, overflow = top(t1, cap)
        files = add_resumes(send_now, health)
        tag = f" | {len(files)} resume(s)" if files else ""
        send_email(f"PRIORITY {len(t1)} new{tag} | top: {send_now[0]['company']} "
                   f"[{send_now[0]['score']}] | {short_names(send_now)}",
                   send_now, "New Tier 1 postings (your domain and your tools), best fit first:",
                   attachments=files)
        digest["pending"].extend(slim(overflow))
        print(f"Emailed {len(send_now)} tier 1 job(s); {len(overflow)} overflow to digest.")
    digest["pending"].extend(slim(t2))
    digest.setdefault("pending_low", []).extend(slim(t3))

    slot = current_slot()
    if not digest.get("last_slot"):
        digest["last_slot"] = slot  # first run: start the digest clock without sending
    elif (digest["pending"] or digest["pending_low"]) and digest["last_slot"] != slot:
        send_now, rest = top(digest["pending"], cap)
        low_now, low_rest = top(digest["pending_low"], int(CONFIG.get("max_lower_fit_per_digest", 10)))
        note = f"+{len(rest)} more role(s) held for the next digest." if rest else ""
        send_email(f"Digest: {len(digest['pending'])} role(s) + {len(digest['pending_low'])} lower fit"
                   f" | {short_names(send_now or low_now)}",
                   send_now,
                   "Tier 2 since the last digest (finance, operations, revenue or pricing "
                   "roles, and strong tool matches in other domains), best fit first:", note, low_now)
        print(f"Sent digest with {len(send_now)} job(s) + {len(low_now)} lower fit.")
        digest = {"pending": rest[:int(CONFIG.get("digest_carryover", 40))], "pending_low": [], "last_slot": slot}
    save_digest(digest)
    save_seen(seen)
    record_dashboard(matches, drops, len(to_check), reposts, errors)

    health["runs"] += 1
    health["tier1"] += len(t1)
    health["tier2"] += len(t2)
    health["lower"] += len(t3)
    health["reposts"] += reposts
    for k, v in drops.items():
        bump(health.setdefault("drops", {}), k, v)
    for j in matches:
        bump(health["alerts"], j["company"])
    local = NOW.astimezone(LOCAL_TZ)
    if health["week"] != week_key() and local.weekday() == 0 and local.hour >= 7:
        health_report(health, len(companies))
        print("Sent weekly health report.")
        health = {**new_health(), "resumes_by_day": health.get("resumes_by_day", {})}
    HEALTH_PATH.write_text(json.dumps(health, indent=0, sort_keys=True))


if __name__ == "__main__":
    main()
