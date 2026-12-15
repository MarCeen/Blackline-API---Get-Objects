# BlackLine object and job exports

Use the object exporter for BlackLine configuration and the job exporter for
run history. The mapping script connects the two using local files.

| Goal | Entry point | Connection |
| --- | --- | --- |
| Export definitions, templates, Match Sets and Pass Rules | `Blackline_Export_Objects.py` | Public API credentials from `.env` |
| Collect Job Status records and histories | `blackline_jobs.py` | Manual SSO in visible Chromium |
| Resume the saved December export and rebuild mappings | `Resume_BlackLine.cmd` | Manual SSO, even if all histories exist |
| Rebuild job mappings from saved files | `job_links.py` | Offline |

Run the commands below in PowerShell from this folder. Use Python 3.10+ and
keep the existing `.env` beside the scripts. Keep credentials, logs and
exported data private. For a new environment, install the dependencies once.

```powershell
python -m pip install requests playwright python-dotenv
python -m playwright install chromium
```

## Job Status

### Resume or start a run

For the existing export, double-click `Resume_BlackLine.cmd` or run the
following command. The launcher uses the saved source CSV and folder.

```powershell
.\Resume_BlackLine.cmd
```

For a new export, supply a UTF-8 CSV with numeric `Task ID` and `Job name`
columns. Include `Job type` for mapping. Use a fresh output folder to get
a new snapshot. Replace the example paths with your own.

```powershell
python blackline_jobs.py "jobs.csv" --output "Output Files\Jobs_new" --map-jobs
```

1. Complete SSO in Chromium. The script opens `BLACKLINE_URL_HOME` and
   checks the tenant and `BLACKLINE_URL_SSO` host. It does not enter a password.
2. Playwright selects System Admin if necessary and opens System → Jobs →
   Job status. The script closes the application tabs and keeps a local
   progress page open. Leave that window open during extraction.
3. The script reads batches of 100 Task IDs. One Task ID can have many runs.
   The Profile ID identifies the run used for history and ERP metadata.
4. If interrupted or if HTTP 401 appears, rerun with the same input, order,
   output folder and flags. Completed grid batches and detail files are
   reused. The script replaces each checkpoint only after writing its JSON.

| Option | Effect |
| --- | --- |
| `--output` | Defaults to `Output Files/Jobs_<input filename without extension>`. |
| `--grid-only` | Collect the run list and write both summary CSVs. Skip detail downloads. |
| `--all-runs` | Download details for every run. The default takes the latest run per task. |
| `--map-jobs` | Build `job_links.csv` using the latest profile per task, even with `--all-runs`. Requires the three object inventories below. |
| `--report-only` | Rebuild `tasks.csv` and `runs.csv` offline from complete grid batches. Returns before mapping. |
| `--headed` | Accepted by the existing launcher. Live runs always use visible Chromium. |

### Files in the job folder

| File | Contents |
| --- | --- |
| `grid-*.json` | Cached Job Status batches. The number is the starting position in the list of distinct Task IDs. |
| `tasks.csv` | One row per distinct input Task ID, with run count and latest run. Zero means no matching run was returned. |
| `runs.csv` | All returned run summaries, sorted within each task by descending start time and then Profile ID. |
| `details/<group>/<task>-<profile>.json` | Run summary, history events and ERP metadata. The group is the integer part of Task ID divided by 10,000. |
| `job_links.csv` | One row per relationship or unresolved lookup for the three supported job types. |
| `requests.log` | UTC time, phase, guard decision, method and path. ALLOW records permission to attempt a request. It does not confirm success. |

The saved `source.csv` is a copy of the input. The dated checkpoint CSV
records an earlier pause. The scripts use the JSON files to resume.
The input copy, dated checkpoint CSV and ZIP archive were prepared separately.

### Rebuild and interpret mappings

The following command rewrites only the mapping report for the saved export.

```powershell
python job_links.py "Output Files\Jobs_074cf314\source.csv" "Output Files\Jobs_074cf314"
```

`job_links.py` selects the latest timestamped `Import_Definitions`, `AJD`
and `Match_Sets` JSON inventories independently from `Output Files`.
A later object export can therefore change the results of a mapping rerun.
The mapper reads Pass Rule references embedded in Match Sets.

| Job type | Evidence used |
| --- | --- |
| `ImportRequest` | History names matched to a unique Import Definition. The import number in the message identifies a run. |
| `CreateAutomatedJournalsRequest` | AJD names and numeric IDs recorded in history. A single run can reference several AJDs. |
| `MatchingEngineRequest` | Match Set IDs from history. A Pass Rule ID requires a unique rule name within a single identified Match Set. |

Check **Evidence** before relying on an ID. **History ID** comes directly
from the run. **Name candidate** means the mapper fell back to the job name.
**Ambiguous** lists possible IDs in **Candidate IDs**. **Unresolved** means
no inventory name matched. A rule can retain its history name without an ID.
**History available** indicates whether the selected detail file exists.

### Request safeguards

The job exporter uses the web application's internal endpoints. During
setup, the browser guard checks `/api/dmp/` requests and allows the additional
GET lookup for job status types. Sign-in, profile selection and other
browser setup traffic can still create session or audit activity.

After setup, `ReadGuard` checks each extraction attempt against the configured
tenant and these GET paths. The extractor disables redirects and stops on a
blocked request. The log omits query strings, cookies and authorization headers.

- `/api/dmp/jobs`
- `/api/dmp/jobs/{jobProfileId}/history`
- `/api/dmp/jobs/{jobProfileId}/erpmetadata`

`probe_ui.py` is a separate exploratory SSO diagnostic. Neither exporter
calls it. It opens a headless browser and prints a page text sample.

## Object export

The object exporter authenticates with a token POST and uses GET for data.
It needs `requests` and the existing API settings in `.env`.

```powershell
python Blackline_Export_Objects.py
```

All files from a run share a local timestamp in `Output Files`. JSON files
also contain a UTC export time, the endpoint, the role, `record_count` and
the `records` array. The exporter requests a token and reads BlackLine data.
It does not edit BlackLine objects. Keep credentials and exported data private.

### Object exporter code

1. Open `Blackline_Export_Objects.py` and start at `main()`. It loads settings,
   authenticates once and closes the session at the end.
2. Read `run_exports()` for the sequence. A returned file path is passed to the
   next stage only when that stage needs the earlier result.
3. Follow `export_object()` for the common pattern. It collects pages, enriches
   each record if applicable and writes JSON. Detail fields take precedence
   when a summary and detail use the same key. The original detail is also
   available under `detail_record`.
4. Open `blackline_client.py` for token renewal, role headers, retries and
   pagination. Open `pass_rules.py` for concurrent downloads and text formatting.

### Object files

| Filename prefix | What to look for |
| --- | --- |
| Import_Definitions | Import definitions and their individual details. |
| AJD | Automated Journal Definition inventory with numeric IDs and last-run information. |
| AJD_Configurations | Full configurations with external IDs, mappings, filters and line definitions. |
| Journal_Templates | Template inventories, configurations and separate header and line layouts. |
| Journal_Column_Fields | Shared dictionary of journal fields. |
| Journal_Template_Fields | CSV with one row per field placement. A false flag means the layout and configuration disagree about the header. |
| AJD_Template_Links | Template IDs resolved by exact template name for each AJD and journal line. An unresolved ID is null. |
| Match_Sets | V2 inventory enriched with V3 details, including groups and Pass Rule references. |
| Pass_Rules | Text report grouped by Match Set, with priorities and the full JSON for each referenced rule. |

**Example.** To trace a rule, find its `matchSetId` and `passRuleId` in
`Match_Sets`. Search the text report for `Match Set [123]` and then
`Pass Rule [456]`, substituting your IDs. The two workers download rules
concurrently. The report retains the order of the source references.

### Object API conventions

- Most lists use a zero-based **page number** called `pageStartIndex`.
  With 100 rows per page, the first three requests use 0, 1 and 2.
  Console messages count from 1. Templates use a separate one-based
  `PageNumber`. A short page alone does not establish completeness.
- AJD inventory and configuration are separate endpoints. Their identifiers
  differ and AJD names can repeat. The exporter keeps both files separate.
- `extracted_metadata.date_and_run_fields` is a convenience index. It samples
  the first ten elements of nested lists. The raw records retain all elements.
  Inferred journal activity is stored separately from BlackLine's last-run date.
- Pass Rules require the current Match Set file. Template links require the
  current AJD configuration file. A missing input never triggers a search
  for an older file.

### Object exporter settings and checks

Values in `.env` override shell variables. Leave the existing authentication,
role and endpoint settings in place unless your environment changes.

| Setting | Default | Effect |
| --- | --- | --- |
| PAGE_SIZE | 100 | Requested rows per page. AJD configurations cap this at 100. |
| REQUEST_TIMEOUT_SECONDS | 30 | Timeout passed to each HTTP request. |
| MAX_RETRIES | 3 | Maximum attempts per API request, including the first. |
| MATCH_SETS_SHOW_ALL | true | Include child Match Sets in the inventory. |
| ENRICH_AJD_LAST_ACTIVITY | true | Check a journal summary when a run date is missing. Only scan the selected period if the summary includes an AJD reference. |
| JOURNAL_PERIOD_ID | Current period | Optional numeric period for the journal lookup. A blank lastRunDate does not prove that the AJD never ran. |
| LIST_ROLES | false | Print the roles returned by the roles endpoint. |

Check the console for `FAILED`, `WARNING` and `Skipping` even if the run
finishes. A failed detail request can leave a summary with `detail_error`.
An incomplete list can prevent that export from being written. For Pass Rules,
check both the missing-set warning near the top and the totals at the end.
The denominator counts only references present in the Match Set file.
HTTP 429 means the client pauses before retrying.

## Offline checks

Run the offline checks after editing the code. These use simulated responses
and temporary files without logging in to BlackLine.

```powershell
python -B -m unittest discover -v
```
