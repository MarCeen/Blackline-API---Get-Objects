"""Download Pass Rule details and write one text report in Match Set order."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

from blackline_client import ApiError, BlackLineClient, Record

PASS_RULE_DETAIL = "/v2/matching/match-sets/{matchSetId}/pass-rules/{passRuleId}"


def rule_references(sets: list[Record]):
    """Keep the first occurrence of each (Match Set ID, Pass Rule ID) pair."""
    refs = {}
    missing_sets = []
    for item in sets:
        if item.get("detail_error") or "passRules" not in item:
            missing_sets.append(item["matchSetId"])
        for rule in item.get("passRules") or []:
            refs.setdefault((item["matchSetId"], rule["passRuleId"]), (item, rule))

    return refs, missing_sets


def fetch_rule(client: BlackLineClient, key: tuple[int, int]) -> tuple[Record | None, str | None]:
    """A failed request leaves a summary in the report and lets the next rule proceed."""
    set_id, rule_id = key
    path = PASS_RULE_DETAIL.format(matchSetId=int(set_id), passRuleId=int(rule_id))
    try:
        detail, _ = client.request_json("GET", path)
        if not isinstance(detail, dict) or str(detail.get("passRuleId")) != str(rule_id):
            return None, "Missing response or unexpected passRuleId"
        return detail, None
    except ApiError as exc:
        return None, f"HTTP {exc.status}"
    except requests.RequestException as exc:
        status = exc.response.status_code if exc.response is not None else None
        return None, f"HTTP {status}" if status else type(exc).__name__


def fetch_rules(client, keys, workers):
    """Download concurrently. executor.map yields results in the same order as keys."""
    if workers == 1:
        for key in keys:
            yield fetch_rule(client, key)
        return

    local = threading.local()
    sessions = []

    def fetch(key):
        if not hasattr(local, "client"):
            local.client = client.for_worker()
            sessions.append(local.client.session)
        return fetch_rule(local.client, key)

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            yield from pool.map(fetch, keys)
    finally:
        for session in sessions:
            session.close()


def write_rule(report, rule_id, summary, detail, error):
    rule = detail or summary
    print("\n" + "-" * 78, file=report)
    print(f"Pass Rule [{rule_id}]  {rule.get('name', '')}", file=report)
    if error:
        print(f"ERROR: {error} | Summary only", file=report)
    else:
        print(
            f"Priority: {rule.get('order')} | Active: {rule.get('active')} | "
            f"Type: {rule.get('passRuleType')} | Match: {rule.get('matchType')}",
            file=report,
        )
    print(json.dumps(rule, ensure_ascii=False, indent=2), file=report)


def export_pass_rules(
    client: BlackLineClient, match_file: Path, timestamp: str, workers: int = 2
) -> Path:
    """Only use references from the Match Set file produced by this run."""
    sets = json.loads(match_file.read_text(encoding="utf-8"))["records"]
    refs, missing_sets = rule_references(sets)
    output = match_file.parent / f"Pass_Rules_{timestamp}.txt"
    total = len(refs)
    failed = 0
    print(f"Fetching {total} Pass Rules...", flush=True)

    with output.open("w", encoding="utf-8") as report:
        print("BLACKLINE PASS RULES", f"Source: {match_file.name}", f"GET {PASS_RULE_DETAIL}",
              f"Distinct references: {total}", sep="\n", file=report)
        if missing_sets:
            print("WARNING - Match Sets with incomplete detail:", missing_sets, file=report)

        current = None
        results = fetch_rules(client, refs, workers)
        for index, (key, result) in enumerate(zip(refs, results), 1):
            item, summary = refs[key]
            set_id, rule_id = key
            if current != set_id:
                current = set_id
                print("\n" + "=" * 78, file=report)
                print(f"Match Set [{set_id}]  {item.get('name', '')}", file=report)

            detail, error = result
            write_rule(report, rule_id, summary, detail, error)
            if error:
                failed += 1
            if index % 100 == 0 or index == total:
                report.flush()
                print(f"Pass Rules: {index}/{total} processed, {failed} failed", flush=True)

        print(f"\nDetails retrieved: {total - failed}/{total} | Failed: {failed}", file=report)
    print(f"Saved {total - failed}/{total} Pass Rule details -> {output}")
    return output
