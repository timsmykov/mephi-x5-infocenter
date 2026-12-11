"""Render isolated access-test records from a verified corpus batch."""
import argparse
import csv
import hashlib
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ACCESS_DOCS = ROOT / "docs" / "corpus-access"
ROLE_GROUPS = {"buyer": "public", "staff": "staff", "management": "management-all"}
GROUPS_BY_MINIMUM_ROLE = {
    "buyer": ["public", "staff", "management-all"],
    "staff": ["staff", "management-all"],
    "management": ["management-all"],
}


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def prepare(corpus, output, runtime, batch, source, policy_path):
    policy = json.loads(policy_path.read_text())
    manifest = {row["id"][3:]: row for row in read_csv(ROOT / "docs/corpus-document-names.csv")}
    batch_ids = {row["document_id"][3:] for row in read_csv(ACCESS_DOCS / "batches.csv")
           if row["batch_id"] == batch}
    split = policy.get("split", {})
    excerpts = policy.get("excerpts", {})
    dispositions = [*policy["whole"], *split, *excerpts, *policy["manager_only_originals"]]
    if not batch_ids or set(dispositions) != batch_ids or len(dispositions) != len(batch_ids):
        raise ValueError(f"{batch}: the policy must cover each document exactly once.")
    if not set(policy["public"]) <= batch_ids:
        raise ValueError(f"{batch}: public candidates must belong to this batch.")

    if list(output.glob("*.md")):
        raise ValueError("Use an empty output directory.")
    records = []
    review = policy.get("review")
    if review is not None and set(review) != batch_ids:
        raise ValueError(f"{batch}: the review must cover each original.")

    for key in sorted(batch_ids):
        row = manifest[key]
        raw = (corpus / row["canonical_path"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != row["sha256"]:
            raise ValueError(f"{row['id']}: SHA-256 mismatch.")
        lines = raw.decode("utf-8-sig").splitlines()
        if review is not None:
            status, evidence, rationale = review[key]
            if status != row["status"] or not rationale.strip() or not evidence:
                raise ValueError(f"{row['id']}: missing rationale or incorrect status.")
            if any(not 1 <= start <= end <= len(lines) for start, end in evidence):
                raise ValueError(f"{row['id']}: invalid review evidence range.")
        title = next(line.lstrip("# ").strip() for line in lines if line.startswith("# "))
        records.append(write_record(output, row, "whole", title, policy["whole"].get(key, "management"),
                                    [[1, len(lines)]], raw.decode("utf-8-sig")))
        sections = split.get(key, excerpts.get(key, []))
        if sections:
            coverage = set()
            for _, _, _, spans in sections:
                for start, end in spans:
                    if not 1 <= start <= end <= len(lines):
                        raise ValueError(f"{row['id']}: invalid section range.")
                    numbers = set(range(start, end + 1))
                    if coverage.intersection(numbers):
                        raise ValueError(f"{row['id']}: overlapping section ranges.")
                    coverage.update(numbers)
            if key in split and len(coverage) != len(lines):
                raise ValueError(f"{row['id']}: section ranges must cover the original exactly once.")
            for suffix, section_title, role, spans in sections:
                text = "\n\n".join("\n".join(lines[start - 1:end]).strip() for start, end in spans)
                records.append(write_record(output, row, suffix, section_title, role, spans, text))
        if key in policy["public"]:
            public_title, spans, text = policy["public"][key]
            if any(not 1 <= start <= end <= len(lines) for start, end in spans):
                raise ValueError(f"{row['id']}: invalid public candidate source ranges.")
            records.append(write_record(output, row, "public", public_title, "buyer", spans, text))

    records_by_slug = {record["slug"]: record for record in records}
    if len(records_by_slug) != len(records):
        raise ValueError(f"{batch}: duplicate record slug.")
    semantic_cases = policy.get("semantic_cases", [])
    for role, question, target in semantic_cases:
        if role not in ROLE_GROUPS or not question.strip():
            raise ValueError(f"{batch}: invalid semantic case.")
        if target is not None and (
            target not in records_by_slug
            or ROLE_GROUPS[role] not in GROUPS_BY_MINIMUM_ROLE[records_by_slug[target]["minimum_role"]]
        ):
            raise ValueError(f"{batch}: semantic target is outside the expected role's access.")

    result = {
        "batch_id": batch,
        "source_id": source,
        "original_count": len(batch_ids),
        "records": records,
        "semantic_cases": semantic_cases,
    }
    runtime.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(f"{len(batch_ids)} originals verified, {len(records)} pilot entries.")


def write_record(output, row, suffix, title, role, spans, text):
    slug = row["id"].lower() + "-" + suffix
    groups = GROUPS_BY_MINIMUM_ROLE[role]
    historical = row["status"] == "неактуальная редакция"
    frontmatter = {
        "title": title,
        "type": "historical_edition" if historical else "note",
        "readable_by": [f"group:{group}" for group in groups],
        "original_id": row["id"],
        "original_sha256": row["sha256"],
        "original_lines": spans,
        "original_edition_status": row["status"],
        "pilot_only": True,
    }
    header = "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in frontmatter.items())
    marker = "aclb01" + slug.replace("-", "")
    (output / f"{slug}.md").write_text(f"---\n{header}\n---\n# {title}\n\n{marker}\n\n{text.strip()}\n")
    return {
        "slug": slug, "id": row["id"], "minimum_role": role, "marker": marker,
        "original_sha256": row["sha256"], "edition_status": row["status"],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("--batch", default="B01")
    parser.add_argument("--source", help="Target GBrain source. Defaults to b01-pilot for B01 and corpus-pilot otherwise.")
    parser.add_argument("--policy", type=Path, help="Override the tracked policy for the selected batch.")
    args = parser.parse_args(argv)
    batch = args.batch.upper()
    if batch not in {f"B{number:02d}" for number in range(1, 37)}:
        parser.error("--batch must be B01 through B36")
    source = args.source if args.source is not None else ("b01-pilot" if batch == "B01" else "corpus-pilot")
    policy = args.policy if args.policy is not None else ACCESS_DOCS / f"{batch}-policy.json"
    prepare(args.corpus, args.output, args.runtime, batch, source, policy)


if __name__ == "__main__":
    main()
