"""Validate and lock one blinded category review without reading classifier results."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

if __package__:
    from . import build_category_validation_sample as sampler
else:
    import build_category_validation_sample as sampler


EDITABLE_FIELDS = ("reviewed_label", "reviewer_confidence", "uncertainty_reason", "rationale")
EVIDENCE_FIELDS = tuple(field for field in sampler.REVIEW_FIELDS if field not in EDITABLE_FIELDS)
REVIEWER_SLOTS = ("reviewer_a", "reviewer_b")


def read_private_file(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
            raise ValueError("Review inputs must be owner-only regular files.")
        return source.read()


def read_rows(payload: bytes) -> dict[str, dict[str, str]]:
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
    if reader.fieldnames != list(sampler.REVIEW_FIELDS):
        raise ValueError("Review CSV headers do not match the blinded template.")
    rows = {}
    for row in reader:
        key = row["review_key"]
        if None in row or None in row.values() or not key or key in rows:
            raise ValueError("Review CSV has missing or duplicated fields or keys.")
        rows[key] = row
    return rows


def lock_review(directory: Path, reviewer: str) -> dict:
    if reviewer not in REVIEWER_SLOTS:
        raise ValueError("Unknown reviewer slot.")
    directory = sampler.validate_output_dir(directory)
    if directory.stat().st_mode & 0o077:
        raise ValueError("The review directory must be owner-only.")
    template_name = f"{reviewer}.csv"
    locked = directory / f"{reviewer}.locked.csv"
    manifest_bytes = read_private_file(directory / "manifest.json")
    manifest = json.loads(manifest_bytes)
    config_hash = hashlib.sha256(sampler.DEFAULT_CONFIG_PATH.read_bytes()).hexdigest()
    if manifest["schema_version"] != 1 or manifest["category_validation_config_sha256"] != config_hash:
        raise ValueError("The sample manifest does not match the frozen review configuration.")
    template_bytes = read_private_file(directory / template_name)
    if hashlib.sha256(template_bytes).hexdigest() != manifest["artifacts"][template_name]["sha256"]:
        raise ValueError("The pristine reviewer template checksum does not match the manifest.")
    template = read_rows(template_bytes)
    submission = read_private_file(directory / f"{reviewer}.submitted.csv")
    reviewed = read_rows(submission)
    if not template or len(template) != manifest["selected_event_count"] or reviewed.keys() != template.keys():
        raise ValueError("The submission must contain every sampled event exactly once.")

    config = sampler.load_validation_config()["review_export"]
    for key, row in reviewed.items():
        if any(row[field] != template[key][field] for field in EVIDENCE_FIELDS):
            raise ValueError("The submission changed blinded source evidence.")
        if row["reviewed_label"] not in config["allowed_labels"] or not row["rationale"].strip():
            raise ValueError("Every sampled event needs an allowed label and a rationale.")
        if row["reviewer_confidence"] and row["reviewer_confidence"] not in config["allowed_reviewer_confidence"]:
            raise ValueError("A reviewer confidence value is invalid.")
        if row["uncertainty_reason"] and row["uncertainty_reason"] not in config["allowed_uncertainty_reasons"]:
            raise ValueError("An uncertainty reason is invalid.")

    with tempfile.NamedTemporaryFile(dir=directory, prefix=f".{reviewer}.") as pending:
        pending.write(submission)
        pending.flush()
        os.fsync(pending.fileno())
        os.link(pending.name, locked)
    return {
        "reviewer": reviewer,
        "completed_reviews": len(reviewed),
        "artifact": locked.name,
        "sample_manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "sha256": hashlib.sha256(submission).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--reviewer", choices=REVIEWER_SLOTS, required=True)
    args = parser.parse_args()
    try:
        summary = lock_review(args.directory, args.reviewer)
    except FileExistsError:
        print("The reviewer lock already exists.", file=sys.stderr)
        return 1
    except (OSError, UnicodeError, csv.Error, json.JSONDecodeError, KeyError, TypeError):
        print("The review inputs could not be read or verified.", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
