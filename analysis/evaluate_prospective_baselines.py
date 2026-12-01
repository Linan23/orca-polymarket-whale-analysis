"""Compare fixed price-only baselines on separately released prospective splits."""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import io
import json
import math
import os
from pathlib import Path
import random
import sys
import tempfile

if __package__:
    from .export_prospective_movement import FEATURES, HORIZONS, check_release, read_private, release_at, sha256, split_bounds
    from .build_recorded_availability_dataset import parse_time
else:
    from export_prospective_movement import FEATURES, HORIZONS, check_release, read_private, release_at, sha256, split_bounds
    from build_recorded_availability_dataset import parse_time


VERSION = "prospective_price_only_baselines_v1"
ALPHA = 1.0
SEED = 42
REPLICATES = 2000
MIN_MARKETS = 20


@dataclass(frozen=True)
class Row:
    condition: str
    token: str
    cutoff: datetime
    price: float
    age_hours: float
    target: float
    target_known: datetime


def fit_ridge(rows: list[Row]) -> dict:
    from sklearn.linear_model import Ridge
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    estimator = make_pipeline(StandardScaler(), Ridge(alpha=ALPHA, solver="svd"))
    estimator.fit([(row.price, row.age_hours) for row in rows], [row.target for row in rows])
    scaler, ridge = estimator.steps[0][1], estimator.steps[1][1]
    return {"alpha": ALPHA, "means": scaler.mean_.tolist(), "scales": scaler.scale_.tolist(),
            "coefficients": ridge.coef_.tolist(), "intercept": float(ridge.intercept_)}


def predict(ridge: dict, rows: list[Row]) -> list[float]:
    names = ("means", "scales", "coefficients")
    if any(len(ridge[name]) != len(FEATURES) for name in names) or ridge["alpha"] != ALPHA:
        raise ValueError("Frozen coefficients do not match the fixed model.")
    if not all(math.isfinite(ridge[key][i]) for key in names for i in range(len(FEATURES))) or (
        not math.isfinite(ridge["intercept"]) or any(value <= 0 for value in ridge["scales"])
    ):
        raise ValueError("Frozen coefficient values are invalid.")
    predictions = []
    for row in rows:
        delta = ridge["intercept"] + sum(
            coefficient * (value - mean) / scale for coefficient, value, mean, scale in zip(
                ridge["coefficients"], (row.price, row.age_hours), ridge["means"], ridge["scales"], strict=True
            )
        )
        predictions.append(max(-row.price, min(1 - row.price, delta)))
    return predictions


def metrics(targets, forecasts):
    pairs = list(zip(targets, forecasts, strict=True))
    mean = math.fsum(targets) / len(targets)
    total = math.fsum((observed - mean) ** 2 for observed in targets)
    squared = math.fsum((observed - expected) ** 2 for observed, expected in pairs)
    sign = lambda value: (value > 0) - (value < 0)
    return {
        "rmse": math.sqrt(squared / len(pairs)),
        "mae": math.fsum(abs(observed - expected) for observed, expected in pairs) / len(pairs),
        "directional_accuracy": sum(sign(observed) == sign(expected) for observed, expected in pairs) / len(pairs),
        "r2": 1 - squared / total if total else None,
    }


def paired_interval(rows, predictions, *, seed, replicates):
    grouped = defaultdict(list)
    for row, predicted in zip(rows, predictions, strict=True):
        grouped[row.condition].append((row.target ** 2, (row.target - predicted) ** 2))
    clusters = [
        (len(errors), math.fsum(x for x, _ in errors), math.fsum(y for _, y in errors))
        for _, errors in sorted(grouped.items())
    ]
    if len(clusters) < 2 or replicates < 1:
        return None
    rng = random.Random(seed)
    draws = []
    for _ in range(replicates):
        sampled = rng.choices(clusters, k=len(clusters))
        n = sum(count for count, _, _ in sampled)
        draws.append(math.sqrt(math.fsum(r for _, _, r in sampled) / n) -
                     math.sqrt(math.fsum(b for _, b, _ in sampled) / n))
    draws.sort()
    return [draws[math.floor(0.025 * (replicates - 1))], draws[math.ceil(0.975 * (replicates - 1))]]


def evaluate(ridge, rows, *, seed=SEED, replicates=REPLICATES):
    if not rows:
        raise ValueError("Evaluation needs at least one labeled row.")
    predictions = predict(ridge, rows)
    targets = [row.target for row in rows]
    no_change = metrics(targets, [0.0] * len(rows))
    linear = metrics(targets, predictions)
    return {
        "rows": len(rows),
        "conditions": len({row.condition for row in rows}),
        "no_change": no_change,
        "regularized_linear": linear,
        "paired_rmse_difference": {
            "estimate": linear["rmse"] - no_change["rmse"],
            "interval_95": paired_interval(rows, predictions, seed=seed, replicates=replicates),
            "replicates": replicates,
            "seed": seed,
            "unit": "condition",
            "difference": "linear minus no-change",
        },
    }


def read_split(payload: bytes, start: datetime, end: datetime, label_deadline: datetime):
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8"), newline=""), strict=True)
    required = {"condition_ref", "token_id", "feature_cutoff_at", "source_data_cutoff_at",
                "price_effective_at", *FEATURES}
    required.update(field for h in HORIZONS for field in (
        f"probability_change_{h}h", f"target_observed_at_{h}h", f"target_available_at_{h}h",
    ))
    if not reader.fieldnames or not required.issubset(reader.fieldnames) or len(set(reader.fieldnames)) != len(reader.fieldnames):
        raise ValueError("Evaluation CSV columns do not match the frozen schema.")
    identity = set()
    token_groups = {}
    groups = set()
    by_horizon = {h: [] for h in HORIZONS}
    for raw in reader:
        if None in raw or None in raw.values():
            raise ValueError("Evaluation CSV has an incomplete row.")
        condition, token = raw["condition_ref"], raw["token_id"]
        cutoff = parse_time(raw["feature_cutoff_at"])
        feature_known = parse_time(raw["source_data_cutoff_at"])
        effective = parse_time(raw["price_effective_at"])
        key = (token, cutoff)
        price, age = float(raw["price_at_cutoff"]), float(raw["price_age_hours"])
        if (
            not condition or not token or token_groups.setdefault(token, condition) != condition or key in identity
            or not start <= cutoff < end or not effective <= feature_known < cutoff
            or cutoff.hour % 6 or cutoff.minute or cutoff.second or cutoff.microsecond
            or not 0 <= price <= 1 or not 0 <= age <= 24
            or abs(age - (cutoff - effective).total_seconds() / 3600) > 0.000001
        ):
            raise ValueError("Evaluation identity, feature values, or time bounds are invalid.")
        identity.add(key)
        groups.add(sha256(f"condition/{condition}".encode()))
        groups.add(sha256(f"token/{token}".encode()))
        for h in HORIZONS:
            target, observed, known = (raw[field] for field in (
                f"probability_change_{h}h", f"target_observed_at_{h}h", f"target_available_at_{h}h",
            ))
            if not (target or observed or known):
                continue
            if not (target and observed and known):
                raise ValueError("A label has incomplete provenance.")
            value, target_time, target_known = float(target), parse_time(observed), parse_time(known)
            target_start, target_end = cutoff + timedelta(hours=h), cutoff + timedelta(hours=h + 1)
            if (
                not target_start <= target_time <= target_end < label_deadline
                or not target_time <= target_known < label_deadline
                or not -price - 1e-9 <= value <= 1 - price + 1e-9
            ):
                raise ValueError("A target has invalid bounds or recorded availability.")
            by_horizon[h].append(Row(condition, token, cutoff, price, age, value, target_known))
    return by_horizon, groups, len(identity)


def check_coverage(rows, coverage, horizon, *, prospective=False):
    entry = coverage[f"{horizon}h"]
    n = len({row.condition for row in rows})
    if entry["rows"] != len(rows) or entry["conditions"] != n:
        raise ValueError("Label counts do not reconcile with the source manifest.")
    if prospective and entry["meets_floor"] is not (n >= MIN_MARKETS):
        raise ValueError("Label coverage does not reconcile with the feasibility floor.")
    return n


def private_directory(path: Path) -> Path:
    path = path.resolve()
    if not path.is_dir() or path.stat().st_mode & 0o077:
        raise ValueError("Inputs must be in owner-only local run directories.")
    return path


def load_training(run, approval, validation_start):
    run = private_directory(run)
    source = read_private(run / "manifest.json")
    approval_bytes = read_private(approval)
    manifest, receipt = json.loads(source), json.loads(approval_bytes)
    digest = sha256(source)
    approved = receipt["approved_horizons"]
    if (
        receipt["training_manifest_sha256"] != digest or receipt["decision"] != "approved"
        or not isinstance(receipt["reviewer"], str) or not receipt["reviewer"].strip()
        or not isinstance(approved, list) or not approved or not set(approved) <= {"12h", "24h"}
        or manifest["dataset_version"] != "pooled_recorded_availability_v1"
        or tuple(manifest["feature_columns"]) != FEATURES
    ):
        raise ValueError("Historical training lacks a matching independent approval.")
    entry = manifest["partitions"]["train"]
    start, end = map(parse_time, entry["cutoff_range"])
    if not start < end <= validation_start:
        raise ValueError("Training must end before prospective validation.")
    payload = read_private(run / "train.csv")
    if sha256(payload) != entry["sha256"]:
        raise ValueError("Historical training checksum mismatch.")
    data, groups, total_rows = read_split(payload, start, end, end)
    if total_rows != entry["rows"]:
        raise ValueError("Historical training row count mismatch.")
    for h, rows in data.items():
        check_coverage(rows, entry["coverage"], h)
    return data, groups, digest, approved, sha256(approval_bytes)


def prospective_metadata(args):
    protocol_bytes = read_private(args.protocol)
    protocol = json.loads(protocol_bytes)
    now = datetime.now(timezone.utc)
    release = check_release(protocol, args.stage, now,
                            getattr(args, "release_holdout", False))
    if args.stage == "validation" and now >= release_at(protocol, "holdout"):
        raise PermissionError("Validation models freeze before the final release.")
    run = private_directory(args.evaluation_run)
    if args.protocol.name != "protocol.json" or run.parent != private_directory(args.protocol.resolve().parent):
        raise ValueError("Evaluation exports must belong to the frozen protocol directory.")
    raw = read_private(run / "manifest.json")
    manifest = json.loads(raw)
    digest = sha256(raw)
    if (
        digest != args.evaluation_manifest_sha256 or manifest["dataset_version"] != "prospective_pooled_price_v1"
        or manifest["split"] != args.stage or parse_time(manifest["release_utc"]) != release
        or manifest["protocol_sha256"] != sha256(protocol_bytes)
        or manifest["minimum_target_markets"] != MIN_MARKETS or tuple(manifest["feature_columns"]) != FEATURES
    ):
        raise ValueError("The prospective evaluation manifest is inconsistent or unpinned.")
    return protocol, release, run, manifest, digest


def load_prospective(run, manifest, protocol, stage, release):
    payload = read_private(run / "movement.csv")
    if sha256(payload) != manifest["movement_csv_sha256"]:
        raise ValueError("Prospective movement checksum mismatch.")
    data, groups, total_rows = read_split(payload, *split_bounds(protocol, stage), release)
    if total_rows != manifest["rows"]:
        raise ValueError("Prospective movement row count mismatch.")
    for h, rows in data.items():
        check_coverage(rows, manifest["target_coverage"], h, prospective=True)
    return data, groups


def write_once(path: Path, report: dict) -> str:
    payload = (json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.") as pending:
        pending.write(payload)
        pending.flush()
        os.fsync(pending.fileno())
        os.link(pending.name, path)
    return sha256(payload)


def model_context(manifest, evaluation_sha):
    return {
        "version": VERSION, "protocol_sha256": manifest["protocol_sha256"],
        "enrollment_sha256": manifest["enrollment_sha256"],
        "evaluation_manifest_sha256": evaluation_sha,
        "evaluator_sha256": sha256(Path(__file__).read_bytes()),
        "feature_columns": FEATURES, "minimum_target_markets": MIN_MARKETS,
        "interpretation": "price-only baseline comparison",
        "claims_approved": False,
    }


def validate(args, protocol, release, run, manifest, evaluation_sha):
    target = run / "baseline_validation.json"
    if target.exists():
        raise FileExistsError("Validation results already exist.")
    training, train_groups, training_sha, approved, approval_sha = load_training(
        args.train_run, args.training_approval, split_bounds(protocol, "validation")[0]
    )
    validation, validation_groups = load_prospective(run, manifest, protocol, "validation", release)
    if train_groups & validation_groups:
        raise ValueError("A historical training market or token crosses into prospective validation.")
    results = {}
    models = {}
    for h in HORIZONS:
        key = f"{h}h"
        n_train = len({row.condition for row in training[h]})
        n_validation = len({row.condition for row in validation[h]})
        coverage = {"training_conditions": n_train, "validation_conditions": n_validation}
        if key not in approved or min(n_train, n_validation) < MIN_MARKETS:
            results[key] = {"status": "insufficient_or_unapproved_coverage", **coverage}
            continue
        models[key] = fit_ridge(training[h])
        results[key] = {"status": "evaluated", **coverage, **evaluate(models[key], validation[h])}
    frozen_at = datetime.now(timezone.utc)
    if frozen_at >= release_at(protocol, "holdout"):
        raise PermissionError("Validation completed after the final release.")
    report = {**model_context(manifest, evaluation_sha), "stage": "validation", "results": results,
              "frozen_at_utc": frozen_at.isoformat(), "training_approval_sha256": approval_sha,
              "training_manifest_sha256": training_sha, "frozen_models": models,
              "training_and_validation_group_digests": sorted(train_groups | validation_groups)}
    return {"artifact": str(target), "sha256": write_once(target, report),
            "evaluated_horizons": sorted(models), "claims_approved": False}


def holdout(args, protocol, release, run, manifest, evaluation_sha):
    state_path = args.frozen_validation.resolve()
    cohort_dir = args.protocol.resolve().parent
    if private_directory(state_path.parent).parent != cohort_dir:
        raise ValueError("The frozen validation model belongs to a different cohort directory.")
    raw = read_private(state_path)
    frozen = json.loads(raw)
    if (
        sha256(raw) != args.frozen_validation_sha256 or frozen["version"] != VERSION or frozen["stage"] != "validation"
        or frozen["evaluator_sha256"] != sha256(Path(__file__).read_bytes())
        or not release_at(protocol, "validation") <= parse_time(frozen["frozen_at_utc"]) < release
        or tuple(frozen["feature_columns"]) != FEATURES
        or any(frozen[key] != manifest[key] for key in ("protocol_sha256", "enrollment_sha256"))
        or not frozen["frozen_models"]
    ):
        raise ValueError("A matching frozen validation model is required.")
    target = cohort_dir / "baseline_holdout.json"
    lock = target.with_suffix(".lock")
    descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as guard:
        fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if target.exists():
            raise FileExistsError("The final evaluation already exists.")
        data, groups = load_prospective(run, manifest, protocol, "holdout", release)
        if groups.intersection(frozen["training_and_validation_group_digests"]):
            raise ValueError("A training or validation market or token crosses into holdout.")
        results = {}
        for h in HORIZONS:
            key = f"{h}h"
            n = len({row.condition for row in data[h]})
            if key not in frozen["frozen_models"] or n < MIN_MARKETS:
                results[key] = {"status": "insufficient_or_unapproved_coverage", "conditions": n}
                continue
            results[key] = {"status": "evaluated", **evaluate(frozen["frozen_models"][key], data[h])}
        report = {**model_context(manifest, evaluation_sha), "stage": "holdout", "results": results,
                  "frozen_validation_sha256": args.frozen_validation_sha256}
        evaluated = sorted(key for key, result in results.items() if result["status"] == "evaluated")
        return {"artifact": str(target), "sha256": write_once(target, report),
                "evaluated_horizons": evaluated, "claims_approved": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    stages = parser.add_subparsers(dest="stage", required=True)
    for stage in ("validation", "holdout"):
        sub = stages.add_parser(stage)
        sub.add_argument("--protocol", required=True, type=Path)
        sub.add_argument("--evaluation-run", required=True, type=Path)
        sub.add_argument("--evaluation-manifest-sha256", required=True)
        if stage == "validation":
            sub.add_argument("--train-run", required=True, type=Path)
            sub.add_argument("--training-approval", required=True, type=Path)
        else:
            sub.add_argument("--frozen-validation", required=True, type=Path)
            sub.add_argument("--frozen-validation-sha256", required=True)
            sub.add_argument("--release-holdout", action="store_true")
    args = parser.parse_args()
    try:
        inputs = prospective_metadata(args)
        result = (validate if args.stage == "validation" else holdout)(args, *inputs)
    except (OSError, ValueError, KeyError, TypeError, csv.Error, ArithmeticError) as exc:
        print(f"Baseline evaluation stopped ({type(exc).__name__}).", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
