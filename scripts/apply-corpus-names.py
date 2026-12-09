#!/usr/bin/env python3
"""Build a copy of the X5 Markdown corpus using the canonical naming manifest."""

import argparse
import csv
import hashlib
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile


MANIFEST = Path(__file__).resolve().parents[1] / "docs" / "corpus-document-names.csv"


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_manifest(path):
    targets = {}
    seen_paths = set()
    seen_ids = set()
    with path.open(encoding="utf-8-sig", newline="") as source:
        for row in csv.DictReader(source):
            name = PurePosixPath(row["canonical_path"])
            checksum = row["sha256"]
            document_id = row["id"]
            if (
                name.is_absolute()
                or ".." in name.parts
                or name.suffix != ".md"
                or name in seen_paths
                or not re.fullmatch(r"[a-f0-9]{64}", checksum)
                or checksum in targets
                or document_id in seen_ids
            ):
                raise ValueError(f"Invalid or duplicate manifest row {document_id}")
            seen_ids.add(document_id)
            seen_paths.add(name)
            targets[checksum] = (document_id, name)
    if not targets:
        raise ValueError("The manifest has no documents")
    return targets


def build_corpus(source, destination, manifest):
    if not source.is_dir():
        raise ValueError(f"Source directory does not exist: {source}")
    if destination.exists() or destination.is_symlink() or destination.is_relative_to(source):
        raise ValueError("Choose a new destination outside the source directory")

    targets = read_manifest(manifest)
    available = {}
    for path in sorted(source.rglob("*")):
        if path.is_file() and not path.is_symlink() and path.suffix.lower() == ".md":
            digest = sha256(path)
            if digest in targets:
                available.setdefault(digest, path)

    missing = [document_id for digest, (document_id, _) in targets.items() if digest not in available]
    if missing:
        sample = ", ".join(missing[:12])
        raise ValueError(f"{len(missing)} source documents are missing or changed: {sample}")

    with tempfile.TemporaryDirectory(prefix=".x5-corpus-", dir=destination.parent) as temp:
        staged = Path(temp) / "corpus"
        for digest, (document_id, relative_path) in targets.items():
            target = staged / relative_path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(available[digest], target)
            if sha256(target) != digest:
                raise ValueError(f"Source changed during copy: {document_id}")
        if destination.exists() or destination.is_symlink():
            raise ValueError(f"Destination was created during the copy: {destination}")
        staged.rename(destination)

    return len(targets)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="directory with the original Markdown files")
    parser.add_argument("destination", type=Path, help="new directory for the renamed corpus")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    args = parser.parse_args()
    try:
        if args.destination.is_symlink():
            raise ValueError("Destination must not be a symbolic link")
        count = build_corpus(args.source.resolve(), args.destination.resolve(), args.manifest)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Copied and verified {count} documents")


if __name__ == "__main__":
    main()
