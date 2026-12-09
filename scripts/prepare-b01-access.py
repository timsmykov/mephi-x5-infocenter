"""Render isolated B01 test records from the verified corpus."""
import argparse
import csv
import hashlib
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
GROUPS_BY_MINIMUM_ROLE = {
    "buyer": ["public", "staff", "management-all"],
    "staff": ["staff", "management-all"],
    "management": ["management-all"],
}


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def prepare(corpus, output, runtime):
    policy = json.loads((ROOT / "docs/corpus-access-b01-policy.json").read_text())
    manifest = {row["id"][3:]: row for row in read_csv(ROOT / "docs/corpus-document-names.csv")}
    b01 = {row["document_id"][3:] for row in read_csv(ROOT / "docs/corpus-access-batches.csv")
           if row["batch_id"] == "B01"}
    dispositions = [*policy["whole"], *policy["split"], *policy["manager_only_originals"]]
    if set(dispositions) != b01 or len(dispositions) != len(b01):
        raise ValueError("The access policy must cover each B01 document exactly once.")

    if list(output.glob("*.md")):
        raise ValueError("Use an empty output directory.")
    records = []

    for key in sorted(b01):
        row = manifest[key]
        raw = (corpus / row["canonical_path"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != row["sha256"]:
            raise ValueError(f"{row['id']}: SHA-256 mismatch.")
        lines = raw.decode("utf-8-sig").splitlines()
        title = next(line.lstrip("# ").strip() for line in lines if line.startswith("# "))
        records.append(write_record(output, row, "whole", title, policy["whole"].get(key, "management"),
                                    [[1, len(lines)]], raw.decode("utf-8-sig")))
        if key in policy["split"]:
            sections = policy["split"][key]
            coverage = [number for _, _, _, spans in sections
                        for start, end in spans for number in range(start, end + 1)]
            if sorted(coverage) != list(range(1, len(lines) + 1)):
                raise ValueError(f"{row['id']}: section ranges must cover the original exactly once.")
            for suffix, section_title, role, spans in sections:
                text = "\n\n".join("\n".join(lines[start - 1:end]).strip() for start, end in spans)
                records.append(write_record(output, row, suffix, section_title, role, spans, text))
        if key in policy["public"]:
            public_title, spans, text = policy["public"][key]
            if any(not 1 <= start <= end <= len(lines) for start, end in spans):
                raise ValueError(f"{row['id']}: invalid public candidate source ranges.")
            records.append(write_record(output, row, "public", public_title, "buyer", spans, text))

    result = {"source_id": "b01-pilot", "records": records}
    runtime.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(f"{len(b01)} originals verified, {len(records)} pilot entries.")


def write_record(output, row, suffix, title, role, spans, text):
    slug = row["id"].lower() + "-" + suffix
    groups = GROUPS_BY_MINIMUM_ROLE[role]
    frontmatter = {
        "title": title,
        "type": "note",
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
    return {"slug": slug, "id": row["id"], "minimum_role": role, "marker": marker}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("runtime", type=Path)
    args = parser.parse_args()
    prepare(args.corpus, args.output, args.runtime)
