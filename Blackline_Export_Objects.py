"""Export BlackLine configuration. Start with main() and run_exports() below.

The API client handles requests and paging. The Pass Rule report has its own
module because it makes many independent requests and writes a text file.
"""

from __future__ import annotations

import csv
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from blackline_client import (
    AJD_CONFIG_ENDPOINT,
    MAX_PAGES,
    ApiError,
    BlackLineClient,
    PaginationError,
    Record,
    extract_id,
    get_base_url,
    get_role_id,
    load_env_file,
)
from pass_rules import export_pass_rules

MATCH_SET_DETAIL = "/v3/matching/match-sets/{id}"
AJD_IDS = ["automatedJournalDefinitionId", "ajdId", "ajdDefinitionId", "id"]
EXPORT_ERRORS = (ApiError, PaginationError, requests.RequestException)


def enabled(name: str, default: bool = True) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes")


def main() -> None:
    """Load settings beside this script and give all files one run timestamp."""
    script_dir = Path(__file__).resolve().parent
    load_env_file(script_dir / ".env")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    client = BlackLineClient(
        base_url=get_base_url(),
        role_id=get_role_id(),
        timeout=int(os.getenv("REQUEST_TIMEOUT_SECONDS", "30")),
        max_retries=int(os.getenv("MAX_RETRIES", "3")),
    )
    try:
        print(f"Authenticating against {client.base_url} (role id {client.role_id})...")
        client.authenticate()
        if enabled("LIST_ROLES", default=False):
            list_roles(client)
        run_exports(client, script_dir / "Output Files", timestamp, int(os.getenv("PAGE_SIZE", "100")))
    finally:
        client.session.close()


def run_exports(client: BlackLineClient, output_dir: Path, timestamp: str, page_size: int) -> None:
    """Independent stages can continue if one API is unavailable."""
    # 1. Import Definitions use the same endpoint for the list and /{id} details.
    export_object(
        client, title="Import Definitions", prefix="Import_Definitions", label="import_definition",
        endpoint=os.getenv("IMPORT_DEFS_ENDPOINT", "/v2/matching/import-definitions").strip(),
        id_keys=["importDefinitionId", "id"],
        output_dir=output_dir, timestamp=timestamp, page_size=page_size,
    )

    # 2. AJD inventory uses numeric IDs. Configurations have separate external IDs.
    export_object(
        client, title="AJDs", prefix="AJD", label="automated_journal_definition",
        endpoint=os.getenv("AJD_ENDPOINT", "/v1/journals/automated-journal-definitions").strip(),
        id_keys=AJD_IDS, fetch_details=False,  # Appending /{id} here returns HTTP 404.
        post_process=enrich_ajd_last_activity if enabled("ENRICH_AJD_LAST_ACTIVITY") else None,
        output_dir=output_dir, timestamp=timestamp, page_size=page_size,
    )
    config_file = None
    try:
        config_file = export_ajd_configurations(client, output_dir, timestamp, page_size)
    except EXPORT_ERRORS as exc:
        print(f"FAILED AJD configurations: {exc}")

    # Template exports can run without the optional AJD-to-template cross-reference.
    try:
        export_journal_templates(client, output_dir, timestamp, config_file)
    except (ApiError, PaginationError, requests.RequestException, KeyError, ValueError) as exc:
        print(f"FAILED Journal Templates: {exc}")

    # 3. V2 lists Match Sets. V3 provides details even for IDs missing from V2.
    match_file = export_object(
        client, title="Match Sets", prefix="Match_Sets", label="match_set",
        endpoint=os.getenv("MATCH_SETS_ENDPOINT", "/v2/matching/match-sets").strip(),
        id_keys=["matchSetId", "id"], detail_endpoint=MATCH_SET_DETAIL,
        base_params={"ShowAll": str(enabled("MATCH_SETS_SHOW_ALL")).lower()},
        output_dir=output_dir, timestamp=timestamp, page_size=page_size,
    )

    # 4. Never substitute a stale Match Set file if the current export failed.
    if match_file:
        export_pass_rules(client, match_file, timestamp)

    print("Export finished. Check Saved, FAILED and Skipping messages above.")


def extract_date_candidates(obj: Record) -> Record:
    """Index date-like fields for review. Only this index samples the first ten list entries."""
    interesting_tokens = (
        "date", "run", "executed", "execution", "last", "modified", "updated",
        "created", "schedule", "posted", "sync", "timestamp", "time",
    )
    found: Record = {}

    def walk(node: Any, prefix: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                full_key = f"{prefix}.{k}" if prefix else str(k)
                kl = str(k).lower()
                if any(tok in kl for tok in interesting_tokens) and not isinstance(v, (dict, list)):
                    found[full_key] = v
                if isinstance(v, (dict, list)):
                    walk(v, full_key)
        elif isinstance(node, list):
            for idx, elem in enumerate(node[:10]):
                walk(elem, f"{prefix}[{idx}]")

    walk(obj)
    return found


def enrich_with_details(
    client: BlackLineClient,
    items: list[Record],
    detail_path_template: str | None,
    id_keys: list[str],
    label: str,
) -> list[Record]:
    """Keep summary fields on failure and attach the complete detail response on success."""
    enriched: list[Record] = []
    for idx, item in enumerate(items, start=1):
        obj_id = extract_id(item, id_keys)
        merged: Record = dict(item)
        detail_payload: Any = None

        if obj_id is not None and detail_path_template:
            detail_path = detail_path_template.format(id=obj_id)
            try:
                detail_payload, _ = client.request_json("GET", detail_path)
            except (ApiError, requests.RequestException) as e:
                merged["detail_error"] = str(e)
            if not isinstance(detail_payload, dict) or not detail_payload:
                merged.setdefault("detail_error", f"No detail returned from {detail_path}")
            elif label == "match_set" and str(detail_payload.get("matchSetId")) != str(obj_id):
                merged["detail_error"] = f"Unexpected Match Set ID from {detail_path}"
            else:
                # If both responses define a field, the more specific detail wins.
                merged = {**item, **detail_payload, "detail_record": detail_payload}

        merged["extracted_metadata"] = {
            "object_type": label,
            "record_index": idx,
            "extracted_id": obj_id,
            "date_and_run_fields": extract_date_candidates(merged),
        }
        if label == "match_set":
            merged["extracted_metadata"]["detail_endpoint"] = detail_path_template
            if idx % 50 == 0 or idx == len(items):
                print(f"Match Set detail requests processed: {idx}/{len(items)}", flush=True)
        enriched.append(merged)
    return enriched


JOURNAL_AJD_KEYS = ("automatedJournalDefinitionId", "ajdId", "ajdDefinitionId", "definitionId")


def journal_period(client: BlackLineClient) -> int:
    """Use a configured accounting period or ask BlackLine which one is current."""
    configured = os.getenv("JOURNAL_PERIOD_ID", "").strip()
    if configured:
        return int(configured)

    data, _ = client.request_json(
        "GET", "/v1/periods",
        params={"isCurrent": "true", "pageStartIndex": 0, "pageSize": 2},
    )
    periods, meta = client._extract_items(data)
    if len(periods) != 1 or int(meta.get("totalItems", 1)) != 1 or not periods[0].get("isCurrent"):
        raise ValueError("No unique current period. Set JOURNAL_PERIOD_ID in .env.")
    return int(periods[0]["id"])


def enrich_ajd_last_activity(client: BlackLineClient, ajds: list[Record]) -> list[Record]:
    """If AJD items do not already expose a last-run/last-execution field, check recent journals."""
    journals_endpoint = os.getenv("JOURNALS_ENDPOINT", "/v1/journals").strip()
    page_size = int(os.getenv("PAGE_SIZE", "100"))

    def has_run_date(ajd):
        fields = ajd.get("extracted_metadata", {}).get("date_and_run_fields", {})
        for key, value in fields.items():
            name = key.lower().replace("_", "")
            # lastRunBy identifies a user and does not establish a date.
            if value and "by" not in name and ("lastrun" in name or "lastexecution" in name):
                return True
        return False

    if all(has_run_date(ajd) for ajd in ajds):
        return ajds
    try:
        params = {}
        if journals_endpoint.rstrip("/") == "/v1/journals" or os.getenv("JOURNAL_PERIOD_ID"):
            params["periodId"] = journal_period(client)

        # A template can serve many AJDs. Only a direct definition ID is usable.
        # Check the response shape before downloading an entire period of journals.
        sample, _ = client.request_json(
            "GET", journals_endpoint, params={**params, "pageStartIndex": 0, "pageSize": 1}
        )
        rows, _ = client._extract_items(sample)
        if not rows:
            print("Skipping AJD activity lookup: no journal summaries returned.")
            return ajds
        if not any(key in rows[0] for key in JOURNAL_AJD_KEYS):
            print("Skipping AJD activity lookup: journal summary has no AJD ID. "
                  "BlackLine lastRunDate values are preserved.")
            return ajds

        journal_list = client.fetch_all_paginated(
            journals_endpoint, base_params=params, page_size=page_size, id_keys=["journalId", "id"]
        )
    except (ApiError, PaginationError, requests.RequestException, KeyError, ValueError, TypeError) as e:
        print(f"Skipping AJD last-activity enrichment: {e}")
        return ajds

    latest_by_ajd: dict[str, Record] = {}
    for j in journal_list:
        ajd_ref = extract_id(j, list(JOURNAL_AJD_KEYS))
        if ajd_ref is None:
            continue
        key = str(ajd_ref)
        candidate_ts = (
            j.get("createdDate")
            or j.get("updatedDate")
            or j.get("postingDate")
            or j.get("periodDate")
            or ""
        )
        prev = latest_by_ajd.get(key)
        if not prev or str(candidate_ts) > str(prev.get("observed_timestamp") or ""):
            latest_by_ajd[key] = {
                "observed_timestamp": candidate_ts,
                "journal_id": j.get("journalId") or j.get("id"),
                "status": j.get("status") or j.get("journalStatus"),
                "source": journals_endpoint,
            }

    for ajd in ajds:
        ajd_id = extract_id(ajd, AJD_IDS)
        meta = ajd.setdefault("extracted_metadata", {})
        if not has_run_date(ajd) and ajd_id is not None and str(ajd_id) in latest_by_ajd:
            meta["inferred_last_activity_from_journals"] = latest_by_ajd[str(ajd_id)]

    return ajds


def write_output_json(
    output_dir: Path,
    prefix: str,
    timestamp: str,
    records: list[Record],
    endpoint_used: str,
    base_url: str,
    role_id: int | None = None,
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    file_path = output_dir / f"{prefix}_{timestamp}.json"

    document = {
        "exported_at_utc": datetime.now(timezone.utc).isoformat(),
        "export_timestamp": timestamp,
        "base_url": base_url,
        "role_id": role_id,
        "endpoint": endpoint_used,
        "record_count": len(records),
        "records": records,
    }
    file_path.write_text(json.dumps(document, indent=2, default=str), encoding="utf-8")
    return file_path


def list_roles(client: BlackLineClient) -> None:
    """Optional helper (set LIST_ROLES=true in .env): prints roles from GET /v1/roles."""
    try:
        data, _ = client.request_json("GET", "/v1/roles")
    except ApiError as e:
        print(f"Could not list roles: {e}")
        return
    items, _ = client._extract_items(data)
    for it in items:
        rid = it.get("roleId") or it.get("id")
        name = it.get("name") or it.get("roleName") or it.get("description")
        print("ROLE", rid, "|", name)
    if not items:
        print(json.dumps(data, indent=2)[:2000])


def export_object(
    client: BlackLineClient,
    title: str,
    endpoint: str,
    prefix: str,
    id_keys: list[str],
    label: str,
    output_dir: Path,
    timestamp: str,
    page_size: int,
    base_params: Record | None = None,
    post_process=None,
    fetch_details: bool = True,
    detail_endpoint: str | None = None,
) -> Path | None:
    """Export one object type. A failure here is reported but does not stop the other exports."""
    print(f"Fetching {title} from {endpoint}...")
    try:
        raw = client.fetch_all_paginated(
            endpoint, base_params=base_params, page_size=page_size, id_keys=id_keys
        )
        detail_path = detail_endpoint or f"{endpoint.rstrip('/')}/{{id}}"
        detailed = enrich_with_details(
            client=client,
            items=raw,
            detail_path_template=detail_path if fetch_details else None,
            id_keys=id_keys,
            label=label,
        )
        if fetch_details:
            count = sum("detail_record" in item for item in detailed)
            print(f"{title} details: {count}/{len(detailed)}")
            if count < len(detailed):
                print(f"WARNING: {len(detailed) - count} records have summary data only")
        if post_process and detailed:
            detailed = post_process(client, detailed)
        out_file = write_output_json(
            output_dir=output_dir,
            prefix=prefix,
            timestamp=timestamp,
            records=detailed,
            endpoint_used=endpoint,
            base_url=client.base_url,
            role_id=client.role_id,
        )
        print(f"Saved {len(detailed)} {title} -> {out_file}")
        return out_file
    except EXPORT_ERRORS as e:
        print(f"FAILED {title}: {e}")


def export_ajd_configurations(client: BlackLineClient, output_dir: Path,
                              timestamp: str, page_size: int) -> Path:
    """Preserve the complete nested configuration independently of the AJD inventory."""
    records = client.fetch_all_paginated(
        AJD_CONFIG_ENDPOINT, page_size=page_size, id_keys=["externalId"]
    )
    if any(not row.get("externalId") for row in records):
        raise PaginationError("Missing externalId in AJD configuration response")
    output = write_output_json(output_dir, "AJD_Configurations", timestamp, records,
                               AJD_CONFIG_ENDPOINT, client.base_url, client.role_id)
    print(f"Saved {len(records)} AJD configurations -> {output}")
    return output


def template_field_rows(template: Record, columns: list[str]):
    """Match by section, position and name. BlackLine's layout header flag can disagree."""
    inventory = template["inventory"]
    for field in template["configuration"]["fields"] or []:
        header = field["headerField"]
        layout = template["headerColumns" if header else "lineColumns"]
        matches = [
            column for column in layout
            if column["orderNumber"] == field["orderNumber"] and column["fieldName"] == field["fieldName"]
        ]
        flag_matches = "Unresolved"
        if len(matches) == 1:
            flag_matches = matches[0].get("headerField") == header

        row = {key: field.get(key) for key in columns}
        row.update(
            templateId=inventory["templateId"],
            templateName=inventory["name"],
            section="Header" if header else "Line",
            conditionalValidations=len(field.get("conditionalValidations") or []),
            layoutHeaderFlagMatches=flag_matches,
        )
        yield row


def write_template_fields(templates: list[Record], output_dir: Path, timestamp: str) -> Path:
    """Write one CSV row per field placement. The JSON retains all validation details."""
    columns = [
        "templateId", "templateName", "section", "orderNumber", "fieldName",
        "aliasName", "required", "readOnly", "isHidden", "validateField",
        "validateDependentField", "conditionalValidations", "layoutHeaderFlagMatches",
    ]
    path = output_dir / f"Journal_Template_Fields_{timestamp}.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        for template in templates:
            writer.writerows(template_field_rows(template, columns))
    return path


def export_journal_templates(client: BlackLineClient, output_dir: Path, timestamp: str,
                             ajd_file: Path | None = None) -> Path:
    """Export the template inventory, portable rules, layouts and shared column dictionary."""
    root = "/v1/journaltemplates"

    def read_rows(path, params=None):
        data, _ = client.request_json("GET", path, params=params)
        if isinstance(data, list):
            return data, {}
        if isinstance(data, dict):
            rows = data.get("items", data.get("data"))
            if isinstance(rows, list):
                if "totalItems" in data and len(rows) != int(data["totalItems"]):
                    raise PaginationError(f"Incomplete response from {path}")
                return rows, data
        raise PaginationError(f"Unexpected template response from {path}")

    # This API uses one-based PageNumber instead of the usual zero-based pageStartIndex.
    inventory = []
    for page in range(1, MAX_PAGES + 1):
        rows, meta = read_rows(root, {"PageNumber": page, "PageSize": 100})
        inventory.extend(rows)
        if page >= int(meta.get("numberOfPages", 1)):
            break
    else:
        raise PaginationError("Journal template page limit reached")
    if (len(inventory) != int(meta.get("numberOfRecords", len(inventory)))
            or len({row["templateId"] for row in inventory}) != len(inventory)):
        raise PaginationError("Missing or repeated journal templates")

    configs, _ = read_rows(root + "/configurations")
    columns, _ = read_rows("/v1/journalcolumns/fields")
    by_name = {row["name"]: row for row in configs}
    ids = {row["name"]: row["templateId"] for row in inventory}
    if len(by_name) != len(configs) or len(ids) != len(inventory) or ids.keys() != by_name.keys():
        raise PaginationError("Template names are ambiguous or inconsistent between API responses")

    templates = []
    for row in inventory:
        path = f"{root}/{row['templateId']}/columns"
        header, _ = read_rows(path, {"headerFields": "true"})
        lines, _ = read_rows(path, {"headerFields": "false"})
        templates.append({"inventory": row, "configuration": by_name[row["name"]],
                          "headerColumns": header, "lineColumns": lines})

    output = write_output_json(output_dir, "Journal_Templates", timestamp, templates,
                               root, client.base_url, client.role_id)
    write_output_json(output_dir, "Journal_Column_Fields", timestamp, columns,
                      "/v1/journalcolumns/fields", client.base_url, client.role_id)
    write_template_fields(templates, output_dir, timestamp)
    print(f"Saved {len(templates)} templates and {len(columns)} journal column definitions")
    if ajd_file:
        ajds = json.loads(ajd_file.read_text(encoding="utf-8"))["records"]
        links = [template_link(ajd, ids) for ajd in ajds]
        write_output_json(output_dir, "AJD_Template_Links", timestamp, links,
                          AJD_CONFIG_ENDPOINT, client.base_url, client.role_id)
        matched = sum(link["templateId"] is not None for link in links)
        print(f"Matched {matched} of {len(links)} AJDs by exact template name")
    return output


def template_link(ajd: Record, ids: dict[str, int]) -> Record:
    """Template names have already been checked for uniqueness. Keep unresolved IDs null."""
    name = ajd.get("templateName")
    return {
        "externalId": ajd["externalId"],
        "name": ajd["name"],
        "templateName": name,
        "templateId": ids.get(name),
        "lines": [
            {
                "lineNumber": line.get("lineNumber"),
                "templateName": line.get("templateName"),
                "templateId": ids.get(line.get("templateName")),
            }
            for line in ajd.get("lineDefinitions") or []
        ],
    }


if __name__ == "__main__":
    main()
