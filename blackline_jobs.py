"""Read the Job Status grid and the Details panel through Playwright."""
import argparse
import csv
import io
import json
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values
from playwright.sync_api import sync_playwright, Error, expect

ROOT = Path(__file__).resolve().parent
TENANT = "https://sapkering.eu3.blackline.com"
BASE = TENANT + "/api/dmp/jobs"
JOB_PATH = re.compile(r"/api/dmp/jobs(?:/[0-9]+/(?:history|erpmetadata))?")
BATCH_SIZE = 100
PAGE_SIZE = 500
MAX_ATTEMPTS = 5

FIELDS = ("isCancelable,status,displayName,jobProfileId,taskId,jobRequestType,"
          "numberOfRecords,trackingState,frequencyId,startTime,endTime,nextRun,userFullName,isDeleted")
HISTORY = "startTime,endTime,trackingState,statusType,executionCodeId,jobTrackingId"


def read_grid(fetch, path, fields, condition=""):
    """Job Status and history both use zero-based page numbers."""
    rows = {}
    key = "jobProfileId" if fields == FIELDS else "jobTrackingId"
    page_index = 0
    while True:
        page = fetch(path, dict(filter=condition, fields=fields, pageSize=PAGE_SIZE,
                                pageStartIndex=page_index, sort="", sortOrder=""))
        items = page["items"]
        if page["pageStartIndex"] != page_index:
            raise ValueError("Unexpected pagination")
        for item in items:
            rows[item[key]] = item
        page_index += 1
        if len(rows) >= page["totalItems"]:
            if len(rows) != page["totalItems"]:
                raise ValueError("Grid changed during pagination. Resume to retry.")
            return list(rows.values())
        if not items or page_index > page["totalItems"] // PAGE_SIZE + 1:
            raise ValueError("Incomplete page")


def grid_batches(folder, ids):
    """The batch filename records the position in the original Task ID list."""
    for start in range(0, len(ids), BATCH_SIZE):
        yield start, ids[start:start + BATCH_SIZE], folder / f"grid-{start:05}.json"


def collect(fetch, ids, folder):
    folder.mkdir(parents=True, exist_ok=True)
    for start, batch, file in grid_batches(folder, ids):
        if file.exists():
            continue
        condition = "taskId in (" + ",".join(f"'{i}'" for i in batch) + ")"
        rows = read_grid(fetch, "", FIELDS, condition)
        if any(int(row["taskId"]) not in batch for row in rows):
            raise ValueError("Unexpected Task ID")
        save(file, dict(ids=batch, rows=rows))
        if start % 1000 == 0:
            print(start + len(batch), "IDs checked", flush=True)


def save(file, data):
    """Only publish a checkpoint after the entire JSON document is written."""
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


class ReadGuard:
    """Guard DMP traffic during sign-in and every routed request after setup."""

    def __init__(self, log):
        self.log = log
        self.stopped = False
        self.locked = False

    def check(self, method, url, browser=False):
        path = urlsplit(url).path
        endpoint = JOB_PATH.fullmatch(path)
        # During interactive setup allow the job status type lookup as well.
        setup = browser and not self.locked
        allowed_path = endpoint or (setup and path == "/api/dmp/jobs/statustypes")
        expected_url = TENANT + path
        allowed_url = url == expected_url or (setup and url.startswith(expected_url + "?"))
        allowed = not self.stopped and method == "GET" and allowed_path and allowed_url
        self.stopped = not allowed
        safe_path = path if endpoint or path == "/api/dmp/jobs/statustypes" else "[unapproved]"
        state = "ALLOW" if allowed else "BLOCK"
        phase = "browser" if browser else "extract"
        print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), phase, state,
              method, safe_path, file=self.log, flush=True)
        if self.stopped:
            raise PermissionError("Unexpected job request blocked. Extraction stopped.")

    def route(self, route):
        req = route.request
        if self.locked or "/api/dmp/" in urlsplit(req.url).path.lower():
            try:
                self.check(req.method, req.url, browser=True)
            except Exception:
                self.stopped = True
                route.abort()
                return
        if self.stopped:
            route.abort()
        else:
            route.continue_()


def reader(context, hdr, guard):
    """Playwright API calls bypass browser routes. Check each GET before sending it."""
    def fetch(path, params=None):
        for attempt in range(MAX_ATTEMPTS):
            guard.check("GET", BASE + path)
            try:
                response = context.request.get(
                    BASE + path, headers=hdr, params=params, max_redirects=0, timeout=60000
                )
            except Error:
                if attempt == MAX_ATTEMPTS - 1:
                    raise
                time.sleep(2 ** attempt)
                continue
            try:
                if response.status == 200:
                    return response.json()
                if response.status not in (429, 500, 502, 503, 504) or attempt == MAX_ATTEMPTS - 1:
                    raise RuntimeError(f"Job Status HTTP {response.status}. Resume with a fresh session.")
                wait = response.headers.get("retry-after", "")
                time.sleep(max(int(wait) if wait.isdigit() else 0, 2 ** (attempt + 1)))
            finally:
                response.dispose()
    return fetch


def open_jobs(browser, cfg, guard):
    home = cfg["BLACKLINE_URL_HOME"]
    auth = urlsplit(cfg["BLACKLINE_URL_SSO"])
    origin = urlsplit(home)
    if home.rstrip("/") != TENANT or auth.hostname != "eu.auth.blackline.com":
        raise ValueError("Check BlackLine URLs")
    context = browser.new_context(locale="en-US", service_workers="block",
                                  extra_http_headers={"Accept-Language": "en-US,en;q=0.9"})
    context.route("**/*", guard.route)
    page = context.new_page()
    print("Chromium locale", page.evaluate("navigator.language"), flush=True)
    page.set_default_timeout(60000)
    page.bring_to_front()
    page.goto(home, wait_until="domcontentloaded")
    role = page.locator(".user-role")
    print("Waiting for manual SSO in Chromium", flush=True)
    role.wait_for(timeout=0)
    print("Signed in", flush=True)
    if urlsplit(page.url)[:2] != origin[:2]:
        raise ValueError("Unexpected tenant")

    headers = navigate_to_jobs(page, role)
    if not headers.get("authorization") or guard.stopped:
        raise PermissionError("Cannot start guarded extraction")
    status = open_progress_page(context, guard)
    return reader(context, headers, guard), status


def navigate_to_jobs(page, role):
    """Select System Admin and retain the two session headers from the grid request."""
    def menu(label):
        return page.get_by_text(label, exact=True).filter(visible=True).last

    def is_jobs_response(response):
        return (response.url.split("?")[0] == BASE
                and response.request.method == "GET"
                and response.status == 200)

    admin = re.compile(r"^(System Admin|Administrateur (du )?syst\u00e8me|Admin[.]? syst\u00e8me)$", re.I)
    print("Current role", role.text_content(), flush=True)
    if not admin.fullmatch(role.text_content().strip()):
        role.click()
        page.get_by_text(admin).filter(visible=True).last.click()
        expect(role).to_have_text(admin, timeout=60000)
        page.wait_for_timeout(2200)
    print("Active profile", role.text_content(), flush=True)
    page.locator('.gh-ant-menu-submenu-title[data-menu-id$="-system"]').click()
    print("System menu open", flush=True)
    menu("Jobs").click()
    print("Jobs menu open", flush=True)

    with page.expect_response(is_jobs_response) as event:
        menu("Job status").click()
    page.locator("#col-filter-input-taskId").wait_for()
    print("Job status open", flush=True)
    headers = {k: v for k, v in event.value.request.headers.items()
               if k in ("authorization", "bl-instanceguid")}
    return headers


def open_progress_page(context, guard):
    """Close the application tabs while retaining the authenticated request context."""
    status = context.new_page()
    status.set_content("<title>BlackLine export</title><h2>Read-only job extraction</h2>"
                       "<p>BlackLine tabs closed. Keep this local window open.</p><pre>Starting...</pre>")
    for tab in context.pages:
        if tab != status:
            tab.close()
    guard.locked = True
    if context.pages != [status] or guard.stopped:
        raise PermissionError("Could not isolate extraction")
    print("Application tabs closed. GET-only extraction started.", flush=True)
    return status


def index_runs(folder, ids):
    """Keep unmatched tasks and sort each task's runs newest first."""
    runs = {i: [] for i in ids}
    for _, expected_ids, file in grid_batches(folder, ids):
        batch = json.loads(file.read_text(encoding="utf-8"))
        if batch["ids"] != expected_ids:
            raise ValueError("CSV changed. Choose a new output folder.")
        for row in batch["rows"]:
            runs[int(row["taskId"])].append(row)
    for items in runs.values():
        items.sort(key=lambda x: (x["startTime"] or "", x["jobProfileId"]), reverse=True)
    return runs


def report(folder, source, runs):
    columns = FIELDS.split(",")
    with (folder / "tasks.csv").open("w", encoding="utf-8-sig", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["Task ID", "CSV job name", "Runs", *columns])
        for i, rows in runs.items():
            item = rows[0] if rows else {}
            writer.writerow([i, source[i], len(rows), *(item.get(k) for k in columns)])
    with (folder / "runs.csv").open("w", encoding="utf-8-sig", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for rows in runs.values():
            writer.writerows(rows)
    print(sum(bool(x) for x in runs.values()), "matched tasks,",
          sum(map(len, runs.values())), "runs", flush=True)


def details(fetch, folder, runs, all_runs=False, status=None):
    """Skip completed task/profile pairs. A task may have many run profiles."""
    total = sum(len(rows) if all_runs else bool(rows) for rows in runs.values())
    done = 0
    for n, (task, rows) in enumerate(runs.items()):
        selected = rows if all_runs else rows[:1]
        for row in selected:
            profile = int(row["jobProfileId"])
            file = folder / "details" / str(task // 10000) / f"{task}-{profile}.json"
            done += 1
            if file.exists():
                continue
            file.parent.mkdir(parents=True, exist_ok=True)
            history = read_grid(fetch, f"/{profile}/history", HISTORY)
            metadata = fetch(f"/{profile}/erpmetadata")
            save(file, dict(run=row, history=history, erpMetadata=metadata))
            if status and (done % 10 == 0 or done == total):
                status.locator("pre").evaluate("(el, text) => el.textContent = text",
                                               f"{done:,} / {total:,} histories saved")
        if n % 100 == 0:
            print(n + 1, "tasks processed", flush=True)


def load_job_settings():
    """Read the UI URLs from the section before the public API settings."""
    with (ROOT / ".env").open(encoding="utf-8-sig") as settings:
        env = "".join(line for line in settings if line.startswith(
            ("BLACKLINE_URL_", "BLACKLINE_TOKEN_PATH=")))
    return dotenv_values(stream=io.StringIO(env.split("BLACKLINE_TOKEN_PATH")[0]), interpolate=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--map-jobs", action="store_true", help="Build job_links.csv using local object exports")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--grid-only", action="store_true")
    parser.add_argument("--all-runs", action="store_true")
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args()
    with args.csv.open(encoding="utf-8-sig", newline="") as stream:
        source = {int(row["Task ID"]): row["Job name"] for row in csv.DictReader(stream)}
    ids = list(source)
    if not ids:
        raise ValueError("Empty Task ID list")
    folder = args.output or ROOT / "Output Files" / ("Jobs_" + args.csv.stem)
    if args.report_only:
        report(folder, source, index_runs(folder, ids))
        return
    cfg = load_job_settings()
    folder.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw, (folder / "requests.log").open("a", encoding="utf-8") as log:
        browser = pw.chromium.launch(headless=False, args=["--lang=en-US"])
        try:
            fetch, status = open_jobs(browser, cfg, ReadGuard(log))
            collect(fetch, ids, folder)
            runs = index_runs(folder, ids)
            report(folder, source, runs)
            if not args.grid_only:
                details(fetch, folder, runs, args.all_runs, status)
            if args.map_jobs:
                import job_links
                job_links.main(args.csv, folder)
            print("Finished", flush=True)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
