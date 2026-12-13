"""Offline replay of frozen sentence manifests. Never invokes a provider."""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from .content_safety import candidate_content_reason
from .models import TextUnit, TranslationGroup
from .sentence_protocol import content_reason


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def index(rows):
    result = {}
    for row in rows:
        key = row["id"]
        if not isinstance(key, str) or not key.strip() or key in result:
            raise ValueError(f"Invalid or duplicate ID: {key!r}")
        result[key] = row
    return result


def evaluate(group, record):
    units = index(group["units"])
    if not units:
        raise ValueError("Empty group")
    if record is None:
        return {"protocol": "missing", "review": "unrated", "issues": [], "fallback": False}
    sources = [u["source_text"] for u in units.values()]
    targets = record["new"]
    statuses = record["status"]
    if (
        record["id"] != group["id"]
        or record["source"] != sources
        or not isinstance(targets, dict)
        or targets.keys() - units.keys()
        or not all(isinstance(v, str) for v in targets.values())
        or not isinstance(statuses, list)
        or len(statuses) != len(units)
    ):
        raise ValueError(f"Manifest mismatch: {group['id']}")
    if "rejected" in statuses:
        protocol = "rejected"
    elif len(targets) != len(units):
        protocol = "incomplete"
    elif all(value == "verified" for value in statuses):
        protocol = "verified"
    elif all(value in {"legacy", "legacy_segments"} for value in statuses):
        protocol = "legacy"
    else:
        protocol = "unknown"
    review = record.get("independent_review", "unrated")
    if review not in {"better", "worse", "tie", "unrated", "undecided"}:
        raise ValueError("Invalid review")
    digest = hashlib.sha256(json.dumps(targets, sort_keys=True).encode()).hexdigest()
    result = {
        "target_sha256": digest,
        "protocol": protocol,
        "review": review,
        "fallback": record.get("fallback", protocol == "rejected" and bool(targets)),
        "issues": [reason for key, unit in units.items() if key in targets and (reason := candidate_content_reason(unit["source_text"], targets[key]))],
    }
    # Historical manifests retain component locators. Reconstruct the same
    # display boundaries without granting the evaluator any write access.
    if len(targets) == len(units) and all("locator" in u for u in units.values()):
        members = [
            TextUnit(u["id"], u["source_text"], group["file_path"], group["format"], u["locator"], metadata=u.get("metadata", {})) for u in units.values()
        ]
        original = TranslationGroup(group["id"], group["file_path"], group["format"], group["context"], members, container_type=group["container_type"])
        reason = content_reason(original, targets)
        if reason and reason not in result["issues"]:
            result["issues"].append(reason)
    for name in ("grouped", "adopted", "reread", "fallback"):
        if name in record:
            if type(record[name]) is not bool:
                raise ValueError(f"Expected boolean for {name}")
            result[name] = record[name]
    if result.get("adopted") and (protocol != "verified" or result["fallback"]):
        raise ValueError("Only complete non-fallback protocol results count as adopted")
    if "reread" in result and not result.get("adopted"):
        raise ValueError("Re-read requires adoption")
    if record.get("reason"):
        result["reason"] = str(record["reason"])
    return result


def summarize(rows):
    counts = Counter(row["protocol"] for row in rows)
    counts["fallback"] = sum(row["fallback"] for row in rows)
    result = {
        "total": len(rows),
        "counts": dict(counts),
        "reviews": dict(Counter(row["review"] for row in rows)),
        "reasons": dict(Counter(reason for row in rows for reason in row["issues"] + ([row["reason"]] if "reason" in row else []))),
    }
    for name in ("grouped", "adopted", "reread"):
        expected = [r for r in rows if name != "reread" or r.get("adopted")]
        known = [r[name] for r in expected if name in r]
        result[name] = {
            "passed": sum(known),
            "denominator": len(expected),
            "unknown": len(expected) - len(known),
            "rate": sum(known) / len(expected) if expected and len(known) == len(expected) else None,
        }
    return result


def replay(manifests, directory):
    rows = []
    buckets = defaultdict(list)
    fingerprints = {}
    files = list(directory.glob("*.json"))
    for path in sorted(manifests):
        label = path.stem.removeprefix("manifest-")
        if not label or label in fingerprints:
            raise ValueError("Missing or duplicate map ID")
        groups = index(read(path))
        fingerprints[label] = hashlib.sha256(path.read_bytes()).hexdigest()
        records = {}
        for file in files:
            if file.name.startswith(label + "-"):
                record = read(file)
                if "map" in record and str(record["map"]) != label:
                    raise ValueError(f"Wrong map: {file.name}")
                key = record["id"]
                if key not in groups or file.name != f"{label}-{key}.json" or key in records:
                    raise ValueError(f"Unexpected result: {file.name}")
                records[key] = record
        for key, group in groups.items():
            row = {"map": label, "carrier": group["container_type"], "id": key, **evaluate(group, records.get(key))}
            rows.append(row)
            buckets[label, row["carrier"]].append(row)
    return {
        "manifests": fingerprints,
        "total": summarize(rows),
        "groups": rows,
        "by_carrier": [{"map": k[0], "carrier": k[1], **summarize(v)} for k, v in sorted(buckets.items())],
        "by_map": {m: summarize([r for r in rows if r["map"] == m]) for m in fingerprints},
    }


def compare(before, after):
    if before["manifests"] != after["manifests"]:
        raise ValueError("Different sample manifests")
    return [{"before": a, "after": b} for a, b in zip(before["groups"], after["groups"], strict=True) if a != b]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--manifest-dir", type=Path)
    parser.add_argument("--before", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    paths = list((args.manifest_dir or args.directory).glob("manifest-*.json"))
    if not paths:
        parser.error("No manifests found")
    report = replay(paths, args.directory)
    if args.before:
        report["changes"] = compare(read(args.before), report)
    with args.out.open("x", encoding="utf-8") as out:
        json.dump(report, out, ensure_ascii=False, indent=2)
    print(json.dumps(report["total"], ensure_ascii=False))


if __name__ == "__main__":
    main()
