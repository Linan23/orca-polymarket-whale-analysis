"""Prepare and freeze blinded category adjudication independently of predictions."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
import random
import sys
import tempfile

if __package__:
    from . import build_category_validation_sample as sampler
    from . import lock_category_review as intake
else:
    import build_category_validation_sample as sampler
    import lock_category_review as intake


EDITABLE = ("final_label", "adjudicator_rationale")
FIELDS = (*intake.EVIDENCE_FIELDS, "selection_reason", "reviewer_a_label",
          "reviewer_a_rationale", "reviewer_b_label", "reviewer_b_rationale", *EDITABLE)
INSUFFICIENT = "insufficient_evidence"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def review_directory(path: Path) -> Path:
    directory = sampler.validate_output_dir(path)
    if not directory.is_dir() or directory.stat().st_mode & 0o077:
        raise ValueError("The review run must be an owner-only directory.")
    return directory


def write_once(path: Path, payload: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.") as pending:
        pending.write(payload)
        pending.flush()
        os.fsync(pending.fileno())
        os.link(pending.name, path)


def read_adjudication(payload: bytes) -> dict[str, dict[str, str]]:
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig"), newline=""), strict=True)
    if reader.fieldnames != list(FIELDS):
        raise ValueError("Adjudication columns do not match the blinded export.")
    rows = {}
    for row in reader:
        key = row["review_key"]
        if None in row or None in row.values() or not key or key in rows:
            raise ValueError("Adjudication contains missing or duplicate fields or keys.")
        rows[key] = row
    return rows


def load_locked_reviews(directory: Path, hashes: tuple[str, str]):
    manifest_bytes = intake.read_private_file(directory / "manifest.json")
    manifest = json.loads(manifest_bytes)
    config = sampler.load_validation_config()
    if (
        manifest["schema_version"] != 1
        or manifest["category_validation_config_sha256"] != sha256(sampler.DEFAULT_CONFIG_PATH.read_bytes())
        or manifest["sample_seed"] != config["sample"]["seed"]
    ):
        raise ValueError("The sample manifest does not match the frozen configuration.")
    roles = manifest["review_roles"]
    identities = [roles[slot] for slot in (*intake.REVIEWER_SLOTS, "adjudicator")]
    if not all(isinstance(name, str) and name.strip() for name in identities) or (
        len({name.strip().casefold() for name in identities}) != len(identities)
    ):
        raise ValueError("Two distinct reviewers and a separate adjudicator are required.")
    labels = config["review_export"]["allowed_labels"]
    reviews = []
    for slot, digest in zip(intake.REVIEWER_SLOTS, hashes, strict=True):
        template_name = f"{slot}.csv"
        template = intake.read_private_file(directory / template_name)
        locked = intake.read_private_file(directory / f"{slot}.locked.csv")
        if sha256(locked) != digest or sha256(template) != manifest["artifacts"][template_name]["sha256"]:
            raise ValueError("A reviewer lock or template checksum does not match.")
        source, completed = intake.read_rows(template), intake.read_rows(locked)
        if not source or len(source) != manifest["selected_event_count"] or source.keys() != completed.keys():
            raise ValueError("A locked review does not cover the frozen sample.")
        for key, row in completed.items():
            if (
                row["reviewed_label"] not in labels or not row["rationale"].strip()
                or any(row[field] != source[key][field] for field in intake.EVIDENCE_FIELDS)
            ):
                raise ValueError("A locked review has invalid labels or changed source evidence.")
        reviews.append(completed)
    a, b = reviews
    if a.keys() != b.keys() or any(
        a[key][field] != b[key][field] for key in a for field in intake.EVIDENCE_FIELDS
    ):
        raise ValueError("The reviewers' blinded evidence differs.")
    return manifest, config, sha256(manifest_bytes), a, b


def select_adjudication(a, b, *, seed: int, fraction: float) -> dict[str, str]:
    required = {}
    agreements = []
    for key in sorted(a):
        labels = a[key]["reviewed_label"], b[key]["reviewed_label"]
        if INSUFFICIENT in labels:
            required[key] = "insufficient_evidence"
        elif labels[0] != labels[1]:
            required[key] = "disagreement"
        else:
            agreements.append(key)
    audited = random.Random(seed).sample(agreements, math.ceil(len(agreements) * fraction))
    required.update(dict.fromkeys(audited, "agreement_audit"))
    return required


def build_adjudication(directory: Path, hashes: tuple[str, str]):
    manifest, config, manifest_digest, a, b = load_locked_reviews(directory, hashes)
    required = select_adjudication(
        a, b, seed=manifest["sample_seed"], fraction=config["gate"]["adjudication_agreement_audit_fraction"],
    )
    rows = []
    for key, reason in sorted(required.items()):
        rows.append({
            **{field: a[key][field] for field in intake.EVIDENCE_FIELDS},
            "selection_reason": reason,
            "reviewer_a_label": a[key]["reviewed_label"],
            "reviewer_a_rationale": sampler._spreadsheet_safe(a[key]["rationale"]),
            "reviewer_b_label": b[key]["reviewed_label"],
            "reviewer_b_rationale": sampler._spreadsheet_safe(b[key]["rationale"]),
            "final_label": "",
            "adjudicator_rationale": "",
        })
    expected = sampler._csv_text(rows, FIELDS).encode()
    audit = {
        "adjudication_required": len(required),
        "audited_agreements": sum(reason == "agreement_audit" for reason in required.values()),
        "sample_manifest_sha256": manifest_digest,
        "reviewer_a_sha256": hashes[0],
        "reviewer_b_sha256": hashes[1],
    }
    return manifest, config, a, b, expected, audit


def validate_completed(expected: bytes, submitted: bytes, allowed_labels: list[str]) -> dict[str, str]:
    originals, completed = read_adjudication(expected), read_adjudication(submitted)
    if completed.keys() != originals.keys():
        raise ValueError("Every required adjudication must be present exactly once.")
    finals = {}
    for key, row in completed.items():
        if any(row[field] != originals[key][field] for field in FIELDS if field not in EDITABLE):
            raise ValueError("Adjudication changed the blinded evidence or reviewer answers.")
        if row["final_label"] not in allowed_labels or not row["adjudicator_rationale"].strip():
            raise ValueError("Every adjudication needs an allowed final label and rationale.")
        finals[key] = row["final_label"]
    return finals


def verified_export(directory: Path, expected: bytes) -> None:
    if intake.read_private_file(directory / "adjudication.csv") != expected:
        raise ValueError("The original adjudication export does not match the locked reviews.")


def load_adjudicated_review(directory: Path, reviewer_a_sha256: str, reviewer_b_sha256: str):
    directory = review_directory(directory)
    manifest, config, a, b, expected, audit = build_adjudication(directory, (reviewer_a_sha256, reviewer_b_sha256))
    verified_export(directory, expected)
    locked = intake.read_private_file(directory / "adjudication.locked.csv")
    adjudicated = validate_completed(expected, locked, config["review_export"]["allowed_labels"])
    a_labels = {key: row["reviewed_label"] for key, row in a.items()}
    b_labels = {key: row["reviewed_label"] for key, row in b.items()}
    audit["changed_audited_agreements"] = sum(
        adjudicated[key] != a_labels[key] for key, row in read_adjudication(expected).items()
        if row["selection_reason"] == "agreement_audit"
    )
    audit["adjudication_sha256"] = sha256(locked)
    return manifest, a_labels | adjudicated, a_labels, b_labels, audit


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--reviewer-a-sha256", required=True)
    parser.add_argument("--reviewer-b-sha256", required=True)
    parser.add_argument("--freeze", action="store_true", help="Validate and freeze the completed adjudication.")
    args = parser.parse_args()
    try:
        directory = review_directory(args.directory)
        _, config, _, _, expected, audit = build_adjudication(directory, (args.reviewer_a_sha256, args.reviewer_b_sha256))
        if args.freeze:
            verified_export(directory, expected)
            payload = intake.read_private_file(directory / "adjudication.submitted.csv")
            validate_completed(expected, payload, config["review_export"]["allowed_labels"])
            name = "adjudication.locked.csv"
        else:
            name, payload = "adjudication.csv", expected
        write_once(directory / name, payload)
    except FileExistsError:
        print("The output already exists.", file=sys.stderr)
        return 1
    except (OSError, UnicodeError, csv.Error, KeyError, TypeError, ValueError):
        print("The review or adjudication inputs could not be verified.", file=sys.stderr)
        return 1
    print(json.dumps({**audit, "artifact": name, "sha256": sha256(payload)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
