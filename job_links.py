"""Cross-reference saved Job Status runs to local BlackLine object snapshots."""
import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

OUT = Path(__file__).resolve().parent / "Output Files"
TYPES = {
    "ImportRequest": ("Import_Definitions", "importDefinitionId"),
    "MatchingEngineRequest": ("Match_Sets", "matchSetId"),
    "CreateAutomatedJournalsRequest": ("AJD", "id"),
}

AJD_ENTRY = re.compile(r"Creation of journals from AJD '(.+?)' \((\d+)\)")
# The number following "import #" identifies the run, not the definition.
IMPORT_ENTRY = re.compile(
    r"^(?:Starting|Successfully completed) import #\d+ (.+?)(?: for instance #\d+|\. Imported file count:)",
    re.MULTILINE,
)
MATCH_SET_ENTRY = re.compile(r"Acquiring information for Match Set: (\d+)")
RULE_ENTRY = re.compile(r"^Working on pass rule: (.+)$", re.MULTILINE)


def load_objects():
    """Index the latest snapshot of each type, retaining duplicate names."""
    names = defaultdict(list)
    objects = {}
    for kind, field in TYPES.values():
        snapshot = max(OUT.glob(kind + "_[0-9]*.json"))
        for obj in json.loads(snapshot.read_bytes())["records"]:
            key = str(obj[field])
            objects[kind, key] = obj
            names[kind, obj["name"].strip().casefold()].append(key)
    return objects, names


def name_link(kind, title, evidence, objects, names):
    """Only assign an ID when the normalized name identifies one object."""
    candidates = names[kind, title.casefold()]
    if len(candidates) == 1:
        key = candidates[0]
        return kind, key, objects[kind, key]["name"], evidence, "", ""
    reason = "Ambiguous" if candidates else "Unresolved"
    return kind, "", title, reason, "", "|".join(candidates)


def match_links(set_ids, messages, objects):
    """A rule name is meaningful only within its parent Match Set."""
    for key in set_ids:
        match_set = objects.get(("Match_Sets", key), {})
        yield "Match_Sets", key, match_set.get("name", ""), "History ID", "", ""

    rules = dict.fromkeys(RULE_ENTRY.findall(messages))
    if len(set_ids) > 1:
        for rule in rules:
            yield "Pass rule", "", rule, "Multiple possible match sets", "", "|".join(set_ids)
        return

    parent = set_ids[0]
    definitions = objects.get(("Match_Sets", parent), {}).get("passRules") or []
    for rule in rules:
        matches = [item for item in definitions if item["name"].strip() == rule.strip()]
        if len(matches) == 1:
            yield "Pass rule", matches[0]["passRuleId"], rule, "History name within match set", parent, ""
        else:
            yield "Pass rule", "", rule, "History name only", parent, ""


def links(row, messages, objects, names):
    """Prefer run history. Fall back to the schedule name when history gives no link."""
    kind, _ = TYPES[row["Job type"]]
    name = row["Job name"].strip()

    if kind == "AJD":
        journals = {key: title for title, key in AJD_ENTRY.findall(messages)}
        if journals:
            for key, title in journals.items():
                yield kind, key, title, "History ID", "", ""
            return

    elif kind == "Import_Definitions":
        imports = IMPORT_ENTRY.findall(messages)
        if imports:
            for title in dict.fromkeys(t.strip().casefold() for t in imports):
                yield name_link(kind, title, "Unique import history name", objects, names)
            return

    elif kind == "Match_Sets":
        set_ids = list(dict.fromkeys(MATCH_SET_ENTRY.findall(messages)))
        if set_ids:
            yield from match_links(set_ids, messages, objects)
            return
        name = re.sub("^Matching Schedule For ", "", name, flags=re.I)

    yield name_link(kind, name, "Name candidate", objects, names)


def main(source, folder):
    objects, names = load_objects()
    totals = Counter()
    with (folder / "tasks.csv").open(encoding="utf-8-sig", newline="") as stream:
        tasks = {r["Task ID"]: r for r in csv.DictReader(stream)}
    with source.open(encoding="utf-8-sig", newline="") as stream, (folder / "job_links.csv").open(
            "w", encoding="utf-8-sig", newline="") as output:
        writer = csv.writer(output)
        writer.writerow(["Task ID", "Job name", "Profile ID", "History available", "Object",
                         "Object ID", "Object name", "Evidence", "Parent match set ID", "Candidate IDs"])
        for row in csv.DictReader(stream):
            if row["Job type"] not in TYPES:
                continue
            task = row["Task ID"]
            profile = tasks[task]["jobProfileId"]
            file = folder / "details" / str(int(task) // 10000) / f"{task}-{profile}.json"
            available = file.is_file()
            history = json.loads(file.read_bytes())["history"] if available else []
            messages = "\n".join(x["trackingState"] or "" for x in history)
            for link in links(row, messages, objects, names):
                totals[link[0], link[3]] += 1
                writer.writerow([task, row["Job name"], profile, available, *link])
    print(totals)


if __name__ == "__main__":
    import sys
    main(Path(sys.argv[1]), Path(sys.argv[2]))
