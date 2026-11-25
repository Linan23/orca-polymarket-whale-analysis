"""Score a frozen, independently reviewed category validation wave."""

from __future__ import annotations

import argparse
from collections import Counter
import csv
from dataclasses import dataclass
import io
import json
from pathlib import Path
import random
import subprocess
import sys

if __package__:
    from . import adjudicate_category_review as adjudication
    from . import build_category_validation_sample as sampler
    from .lock_category_review import read_private_file
else:
    import adjudicate_category_review as adjudication
    import build_category_validation_sample as sampler
    from lock_category_review import read_private_file


CATEGORIES = sampler.RESEARCH_CATEGORIES
SUBSTANTIVE = (*CATEGORIES, "out_of_scope")
INSUFFICIENT = "insufficient_evidence"
HUMAN_LABELS = (*SUBSTANTIVE, INSUFFICIENT)
PREDICTIONS = (*SUBSTANTIVE, "abstain")
REFERENCE_NAME = "prediction_reference.csv"
REPORT_NAME = "category_quality_report.json"


@dataclass(frozen=True)
class Observation:
    reference: str
    prediction: str
    reviewer_a: str
    reviewer_b: str


def prediction_from_row(row):
    """Map classifier decisions to the frozen prediction vocabulary."""
    status = row["decision_status"]
    name = row["predicted_category"]
    if status == "classified" and name in CATEGORIES:
        expected = f"classified:{name}"
        prediction = name
    elif status == "excluded" and row["excluded_candidate"]:
        expected = f'excluded:{row["excluded_candidate"]}'
        prediction = "out_of_scope"
    elif status == "review" and row["review_path"] and row["top_candidate_category"] in (*CATEGORIES, "unassigned"):
        expected = "review:{review_path}:{top_candidate_category}".format_map(row)
        prediction = "abstain"
    elif status == "unmapped":
        expected = "unmapped"
        prediction = "abstain"
    else:
        raise ValueError("The classifier reference contains an invalid decision.")
    if row["sampling_stratum"] != expected:
        raise ValueError("The classifier decision does not match its sampling stratum.")
    return prediction


def load_reference(directory, manifest, final, labels_a, labels_b):
    """Verify the classifier artifact and reconstruct inverse-probability weights."""
    payload = read_private_file(directory / REFERENCE_NAME)
    digest = adjudication.sha256(payload)
    if digest != manifest["artifacts"][REFERENCE_NAME]["sha256"]:
        raise ValueError("The classifier reference checksum does not match the sample manifest.")

    strata = manifest["strata"]
    for stratum in strata.values():
        selected, population = stratum["selected"], stratum["population"]
        if type(selected) is not int or type(population) is not int or not 0 < selected <= population:
            raise ValueError("Every population stratum needs a positive sample count.")
        if (
            stratum["inclusion_probability_exact"] != f"{selected}/{population}"
            or stratum["inclusion_probability"] != round(selected / population, 8)
        ):
            raise ValueError("The manifest inclusion probabilities do not match its counts.")

    reader = csv.DictReader(io.StringIO(payload.decode("utf-8"), newline=""), strict=True)
    if reader.fieldnames != list(sampler.REFERENCE_FIELDS):
        raise ValueError("The classifier reference has invalid CSV columns.")
    grouped = {name: [] for name in sorted(strata)}
    seen = set()
    for row in reader:
        if None in row or None in row.values():
            raise ValueError("The classifier reference contains an incomplete row.")
        key, stratum_name = row["review_key"], row["sampling_stratum"]
        if key not in final or key in seen or stratum_name not in strata:
            raise ValueError("The classifier reference does not match sampled membership.")
        stratum = strata[stratum_name]
        if (
            row["selected_in_stratum"] != str(stratum["selected"])
            or row["population_in_stratum"] != str(stratum["population"])
            or row["inclusion_probability_exact"] != stratum["inclusion_probability_exact"]
            or row["inclusion_probability"] != f'{stratum["inclusion_probability"]:.8f}'
        ):
            raise ValueError("The classifier reference and manifest disagree about sampling weights.")
        prediction = prediction_from_row(row)
        grouped[stratum_name].append(Observation(final[key], prediction, labels_a[key], labels_b[key]))
        seen.add(key)
    if (
        seen != final.keys() or len(seen) != manifest["selected_event_count"]
        or sum(stratum["population"] for stratum in strata.values()) != manifest["source_event_count"]
        or any(len(rows) != strata[name]["selected"] for name, rows in grouped.items())
    ):
        raise ValueError("The observed sample counts do not match the manifest.")
    weights = {name: value["population"] / value["selected"] for name, value in strata.items()}
    return grouped, weights, digest


def rate(numerator, denominator):
    return (numerator / denominator if denominator else None, numerator, denominator)


def classifier_rates(matrix):
    reference_totals = {
        category: sum(matrix[category, prediction] for prediction in PREDICTIONS)
        for category in HUMAN_LABELS
    }
    prediction_totals = {
        prediction: sum(matrix[category, prediction] for category in SUBSTANTIVE)
        for prediction in PREDICTIONS
    }
    scored_total = sum(reference_totals[category] for category in SUBSTANTIVE)
    all_total = sum(reference_totals.values())
    total_abstain = prediction_totals["abstain"] + matrix[INSUFFICIENT, "abstain"]
    metrics = {
        "accuracy": rate(sum(matrix[category, category] for category in SUBSTANTIVE), scored_total),
        "automatic_decision_coverage": rate(all_total - total_abstain, all_total),
        "abstention_rate": rate(total_abstain, all_total),
        "insufficient_evidence_rate": rate(reference_totals[INSUFFICIENT], all_total),
        "false_in_scope_rate": rate(
            sum(matrix["out_of_scope", category] for category in CATEGORIES),
            reference_totals["out_of_scope"],
        ),
        "false_exclusion_rate": rate(
            sum(matrix[category, "out_of_scope"] for category in CATEGORIES),
            sum(reference_totals[category] for category in CATEGORIES),
        ),
    }
    for category in HUMAN_LABELS:
        ref_count = reference_totals[category]
        abstain_count = matrix[category, "abstain"]
        metrics[f"{category}.automatic_decision_coverage"] = rate(ref_count - abstain_count, ref_count)
        metrics[f"{category}.abstention_rate"] = rate(abstain_count, ref_count)
    for category in SUBSTANTIVE:
        true_positive = matrix[category, category]
        ref_count, prediction_count = reference_totals[category], prediction_totals[category]
        metrics[f"{category}.precision"] = rate(true_positive, prediction_count)
        metrics[f"{category}.recall"] = rate(true_positive, ref_count)
        metrics[f"{category}.f1"] = (
            rate(2 * true_positive, ref_count + prediction_count)
            if ref_count and prediction_count else (None, 2 * true_positive, ref_count + prediction_count)
        )
    f1_values = [metrics[f"{category}.f1"][0] for category in CATEGORIES]
    metrics["macro_f1"] = (
        rate(sum(f1_values), len(CATEGORIES))
        if None not in f1_values else (None, None, len(CATEGORIES))
    )
    return metrics


def reviewer_rates(matrix):
    total = sum(matrix.values())
    observed = sum(matrix[label, label] for label in HUMAN_LABELS)
    expected_pairs = sum(
        sum(matrix[label, other] for other in HUMAN_LABELS)
        * sum(matrix[other, label] for other in HUMAN_LABELS)
        for label in HUMAN_LABELS
    )
    return {
        "raw_agreement": rate(observed, total),
        "cohens_kappa": rate(total * observed - expected_pairs, total * total - expected_pairs),
    }


def count_matrices(grouped, weights, rng=None):
    """Resample jointly within each stratum and keep its original expansion weight."""
    raw, weighted, reviewers = Counter(), Counter(), Counter()
    for name, observations in grouped.items():
        draws = observations if rng is None else rng.choices(observations, k=len(observations))
        weight = weights[name]
        for row in draws:
            cell = (row.reference, row.prediction)
            raw[cell] += 1
            weighted[cell] += weight
            reviewers[row.reviewer_a, row.reviewer_b] += 1
    return raw, weighted, reviewers


def percentile_range(values):
    """Compute the percentile interval with linear interpolation."""
    if not values:
        return None
    ordered = sorted(values)

    def percentile(probability):
        index = (len(ordered) - 1) * probability
        lower = int(index)
        fraction = index - lower
        return ordered[lower] + fraction * (ordered[min(lower + 1, len(ordered) - 1)] - ordered[lower])

    return [percentile(0.025), percentile(0.975)]


def metric_summary(point, bootstrap):
    estimate, numerator, denominator = point
    return {
        "status": "estimated" if estimate is not None else "not_estimable",
        "estimate": estimate,
        "numerator": numerator,
        "denominator": denominator,
        "interval_95": percentile_range(bootstrap) if estimate is not None else None,
        "estimable_bootstrap_replicates": len(bootstrap),
    }


def summarize(grouped, weights, *, seed, replicates):
    raw, weighted, reviewers = count_matrices(grouped, weights)
    methods = {
        "unweighted": (classifier_rates, raw),
        "design_weighted": (classifier_rates, weighted),
        "reviewers": (reviewer_rates, reviewers),
    }
    points = {name: rates(matrix) for name, (rates, matrix) in methods.items()}
    bootstrap = {name: {metric: [] for metric in rates} for name, rates in points.items()}
    rng = random.Random(seed)
    for _ in range(replicates):
        matrices = count_matrices(grouped, weights, rng)
        for (name, (rates, _)), matrix in zip(methods.items(), matrices):
            for metric, (estimate, _, _) in rates(matrix).items():
                if estimate is not None:
                    bootstrap[name][metric].append(estimate)
    summaries = {
        name: {
            metric: metric_summary(point, bootstrap[name][metric])
            for metric, point in rates.items()
        }
        for name, rates in points.items()
    }
    diagnostics = {
        "confusion_matrix": {
            name: {
                label: {prediction: matrix[label, prediction] for prediction in PREDICTIONS}
                for label in SUBSTANTIVE
            }
            for name, matrix in (("unweighted", raw), ("design_weighted", weighted))
        },
        "reviewer_per_label": {
            label: {
                "agreements": reviewers[label, label],
                "disagreements_involving_label": sum(
                    reviewers[label, other] + reviewers[other, label]
                    for other in HUMAN_LABELS if other != label
                ),
            }
            for label in HUMAN_LABELS
        },
    }
    classifier = {
        metric: {method: summaries[method][metric] for method in ("design_weighted", "unweighted")}
        for metric in points["design_weighted"]
    }
    return classifier, summaries["reviewers"], diagnostics


def quality_gate(metrics, reviewers, audit, thresholds, classifier_counts):
    """Apply the frozen quality checks without approving a new modelling scope."""
    def at_least(value, threshold):
        return value is not None and value >= thresholds[threshold]

    def weighted(metric):
        return metrics[metric]["design_weighted"]["estimate"]

    categories = {}
    for name in CATEGORIES:
        precision = metrics[f"{name}.precision"]
        recall = metrics[f"{name}.recall"]
        prediction_count = classifier_counts[name]
        reference_count = recall["unweighted"]["denominator"]
        precision_interval = precision["design_weighted"]["interval_95"]
        recall_interval = recall["design_weighted"]["interval_95"]
        checks = {
            "classifier_positive_support": at_least(
                prediction_count, "minimum_classifier_positive_support"
            ),
            "reference_positive_support": at_least(
                reference_count, "minimum_reference_positive_support"
            ),
            "weighted_precision": at_least(weighted(f"{name}.precision"), "minimum_per_category_precision"),
            "weighted_recall": at_least(weighted(f"{name}.recall"), "minimum_per_category_recall"),
            "precision_interval_lower": at_least(
                precision_interval[0] if precision_interval else None, "minimum_per_category_precision_95ci_lower"
            ),
            "recall_interval_lower": at_least(
                recall_interval[0] if recall_interval else None, "minimum_per_category_recall_95ci_lower"
            ),
        }
        if not (checks["classifier_positive_support"] and checks["reference_positive_support"]):
            status = "insufficient_support"
        else:
            status = "passed" if all(checks.values()) else "failed"
        categories[name] = {
            "status": status,
            "classifier_positive_events": prediction_count,
            "precision_evaluable_events": precision["unweighted"]["denominator"],
            "reference_positive_events": reference_count,
            "checks": checks,
        }

    audit_change = rate(audit["changed_audited_agreements"], audit["audited_agreements"])[0]
    false_in_scope = weighted("false_in_scope_rate")
    overall = {
        "raw_agreement": at_least(reviewers["raw_agreement"]["estimate"], "minimum_inter_reviewer_agreement"),
        "cohens_kappa": at_least(reviewers["cohens_kappa"]["estimate"], "minimum_cohens_kappa"),
        "out_of_scope_precision": at_least(weighted("out_of_scope.precision"), "minimum_out_of_scope_precision"),
        "out_of_scope_recall": at_least(weighted("out_of_scope.recall"), "minimum_out_of_scope_recall"),
        "macro_f1": at_least(weighted("macro_f1"), "minimum_macro_f1"),
        "false_in_scope_rate": false_in_scope is not None
        and false_in_scope <= thresholds["maximum_false_in_scope_rate"],
        "audited_agreement_change_rate": audit_change is not None
        and audit_change <= thresholds["maximum_audited_agreement_change_rate"],
    }
    return {
        "checks_passed": all(overall.values()) and all(
            category["status"] == "passed" for category in categories.values()
        ),
        "overall_checks": overall,
        "research_categories": categories,
        "category_modelling_approved": False,
        "independent_decision": "pending",
    }


def insufficient_by_stratum(grouped, weights):
    summary = {}
    for name, observations in grouped.items():
        count = sum(row.reference == INSUFFICIENT for row in observations)
        summary[name] = {
            "count": count,
            "selected_count": len(observations),
            "estimated_population_count": count * weights[name],
        }
    return summary


def scoring_commit():
    """Record the checkout revision when running from a Git workspace."""
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=sampler.REPO_ROOT, stderr=subprocess.DEVNULL, text=True
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def score_review(directory, reviewer_a_sha256, reviewer_b_sha256, adjudication_sha256):
    directory = adjudication.review_directory(directory)
    manifest, final, labels_a, labels_b, audit = adjudication.load_adjudicated_review(
        directory, reviewer_a_sha256, reviewer_b_sha256
    )
    if audit["adjudication_sha256"] != adjudication_sha256:
        raise ValueError("The frozen adjudication checksum does not match the recorded checksum.")
    roles = manifest["review_roles"]

    grouped, weights, prediction_hash = load_reference(directory, manifest, final, labels_a, labels_b)
    config = sampler.load_validation_config()
    gate_thresholds = config["gate"]
    replicates = gate_thresholds["bootstrap_replicates"]
    seed = config["sample"]["seed"]
    metrics, reviewers, diagnostics = summarize(grouped, weights, seed=seed, replicates=replicates)
    classifier_counts = Counter(row.prediction for rows in grouped.values() for row in rows)
    gate = quality_gate(metrics, reviewers, audit, gate_thresholds, classifier_counts)
    audit_count, changed_count = audit["audited_agreements"], audit["changed_audited_agreements"]
    audit_rate = rate(changed_count, audit_count)[0]
    report = {
        "schema_version": 1,
        "validation_run_id": manifest["run_id"],
        "source_snapshot_sha256": manifest["source_snapshot_sha256"],
        "source_frame": (
            "bounded, tag-enriched public catalog"
            if manifest.get("source_frame") == "bounded, tag-enriched public catalog" else None
        ),
        "source_event_count": manifest["source_event_count"],
        "selected_event_count": manifest["selected_event_count"],
        "reviewer_count": 2,
        "review_roles": {slot: roles[slot] for slot in ("reviewer_a", "reviewer_b", "adjudicator")},
        "provenance": {
            "sample_manifest_sha256": audit["sample_manifest_sha256"],
            "adjudication_sha256": audit["adjudication_sha256"],
            "prediction_reference_sha256": prediction_hash,
            "reviewer_a_sha256": reviewer_a_sha256,
            "reviewer_b_sha256": reviewer_b_sha256,
            "scorer_sha256": adjudication.sha256(Path(__file__).read_bytes()),
            "adjudication_code_sha256": adjudication.sha256(Path(adjudication.__file__).read_bytes()),
            "guide_sha256": manifest.get("guide_sha256"),
            "category_rules_sha256": manifest.get("category_rules_sha256"),
            "classifier_sha256": manifest.get("classifier_sha256"),
            "scoring_code_commit": scoring_commit(),
            "sampling_config_sha256": manifest["category_validation_config_sha256"],
            "sample_code_commit": manifest.get("tracked_code_commit"),
        },
        "adjudication": {
            "required": audit["adjudication_required"],
            "agreement_audit_change_rate": {
                "estimate": audit_rate,
                "status": "estimated" if audit_rate is not None else "not_estimable",
                "numerator": changed_count,
                "denominator": audit_count,
            },
        },
        "bootstrap": {
            "method": "stratified_percentile_with_replacement",
            "seed": seed,
            "replicates": replicates,
            "confidence_level": 0.95,
            "undefined_replicates_excluded_from_percentiles": True,
        },
        "strata": {
            name: {key: stratum[key] for key in (
                "population", "selected", "inclusion_probability", "inclusion_probability_exact",
            )}
            for name, stratum in manifest["strata"].items()
        },
        "insufficient_evidence_by_stratum": insufficient_by_stratum(grouped, weights),
        "reviewer_metrics": reviewers,
        "metrics": metrics,
        **diagnostics,
        "quality_gate": gate,
    }
    contents = (json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")
    target = directory / REPORT_NAME
    try:
        adjudication.write_once(target, contents)
    except FileExistsError:
        if read_private_file(target) != contents:
            raise ValueError("The existing score report differs from the computed report.") from None
    return {
        "artifact": REPORT_NAME,
        "sha256": adjudication.sha256(contents),
        "selected_event_count": manifest["selected_event_count"],
        "quality_checks_passed": gate["checks_passed"],
        "category_modelling_approved": gate["category_modelling_approved"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--reviewer-a-sha256", required=True)
    parser.add_argument("--reviewer-b-sha256", required=True)
    parser.add_argument("--adjudication-sha256", required=True)
    args = parser.parse_args()
    try:
        result = score_review(
            args.directory, args.reviewer_a_sha256, args.reviewer_b_sha256, args.adjudication_sha256
        )
    except (OSError, ValueError, csv.Error, KeyError, TypeError):
        print("Category scoring could not verify its inputs or write the aggregate report.", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
