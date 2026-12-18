"""Compare two evidence bundles: A is the reference, B the candidate."""

import json
import math
from pathlib import Path

from . import bundle


class CompareError(ValueError):
    pass


def _load(path):
    try:
        manifest = bundle.read_manifest(path)
        analysis = json.loads((Path(path) / "analysis.json").read_text(encoding="utf-8"))
        overall, recovery = analysis["metrics"]["overall"] or {}, analysis["metrics"]["recovery"]
        values = {key: overall.get(key) for key in ("throughput", "p99_ms", "error_rate_percent")}
        # Validate everything compare() dereferences, so a malformed or
        # hand-edited bundle is a CompareError (clean CLI exit), not a
        # KeyError/TypeError traceback partway through. Numbers must be
        # finite: json.loads accepts NaN/Infinity literals, and every
        # regression comparison against NaN is False, so a NaN metric
        # would otherwise report verdict "ok".
        def number(value):
            return value is None or (isinstance(value, (int, float))
                                     and not isinstance(value, bool)
                                     and math.isfinite(value))

        # Finite is not enough: a negative throughput/p99 or an error
        # rate outside 0-100 is not a measurement, and comparing against
        # one can verdict a nonsense bundle "ok" (e.g. p99 of -5 reads
        # as an improvement). Ranges match what the analyzer can emit.
        ranges = {"throughput": (0, None), "p99_ms": (0, None),
                  "error_rate_percent": (0, 100)}
        if not all(number(value) and (value is None or
                   ranges[key][0] <= value and
                   (ranges[key][1] is None or value <= ranges[key][1]))
                   for key, value in values.items()):
            raise ValueError("overall metrics must be finite numbers in "
                             "range (throughput/p99 >= 0, error rate "
                             "0-100) or null")
        if not isinstance(recovery, dict) or not isinstance(recovery.get("status"), str) \
                or not number(recovery.get("seconds")) or "seconds" not in recovery \
                or (recovery.get("seconds") is not None
                    and recovery["seconds"] < 0):
            raise ValueError("recovery must have a status and finite-or-null seconds")
        if not isinstance(manifest, dict) \
                or not all(isinstance(manifest.get(key), str)
                           for key in ("run_id", "status", "data_source")) \
                or not isinstance(manifest.get("simulated"), bool) \
                or not isinstance(manifest.get("scenario"), dict) \
                or not all(section in manifest["scenario"]
                           for section in ("workload", "fault", "cluster")) \
                or not (manifest.get("fault") is None
                        or (isinstance(manifest["fault"], dict)
                            and "executed" in manifest["fault"])):
            raise ValueError("manifest is missing fields compare needs")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CompareError(f"{path} is not a readable ClusterScope bundle "
                           f"({type(exc).__name__})") from None
    return manifest, values, recovery


def _delta(name, a, b, unit, regressed, limit):
    known = a is not None and b is not None
    return {
        "metric": name, "a": a, "b": b, "unit": unit,
        "delta": round(b - a, 4) if known else None,
        "delta_percent": round(100 * (b - a) / a, 2) if known and a else None,
        "limit": limit,
        "status": "inconclusive" if not known else "regression" if regressed(a, b) else "ok",
    }


def compare(path_a, path_b, throughput_drop=10.0, p99_rise=20.0, error_rise=0.5, recovery_rise=2.0):
    # Limits come from CLI floats, which accept nan/inf and negatives.
    # A NaN or infinite limit makes every regression comparison False,
    # so a real regression would report verdict "ok"; a negative limit
    # flags even an improvement. Reject them up front (the CLI turns
    # CompareError into exit 2). Zero is meaningful: any worsening counts.
    for flag, limit in (("--max-throughput-drop", throughput_drop),
                        ("--max-p99-rise", p99_rise),
                        ("--max-error-rise", error_rise),
                        ("--max-recovery-rise", recovery_rise)):
        if isinstance(limit, bool) or not isinstance(limit, (int, float)) \
                or not math.isfinite(limit) or limit < 0:
            raise CompareError(f"{flag} must be a finite number >= 0, got {limit!r}")
    man_a, a, rec_a = _load(path_a)
    man_b, b, rec_b = _load(path_b)

    warnings, blockers = [], []
    for label, path, manifest in (("A", path_a, man_a), ("B", path_b, man_b)):
        warnings += [f"{label} failed its integrity check: {p}" for p in bundle.verify(path)]
        if manifest["status"] != "completed":
            blockers.append(f"{label} was {manifest['status']}")
        fault = manifest.get("fault")
        if fault and not fault["executed"]:
            blockers.append(f"{label}'s declared fault was not executed")
        if manifest["simulated"]:
            warnings.append(f"{label} is SIMULATED; its numbers are not real measurements")
    if man_a["data_source"] != man_b["data_source"]:
        blockers.append(f"data sources differ: {man_a['data_source']} and {man_b['data_source']}")
    for section in ("workload", "fault", "cluster"):
        if man_a["scenario"][section] != man_b["scenario"][section]:
            warnings.append(f"the {section} sections of the scenarios differ")

    metrics = [
        _delta("throughput", a["throughput"], b["throughput"], "ops/s",
               lambda x, y: y < x * (1 - throughput_drop / 100), f"-{throughput_drop:g}%"),
        _delta("p99 latency", a["p99_ms"], b["p99_ms"], "ms",
               lambda x, y: y > x * (1 + p99_rise / 100), f"+{p99_rise:g}%"),
        _delta("error rate", a["error_rate_percent"], b["error_rate_percent"], "%",
               lambda x, y: y > x + error_rise, f"+{error_rise:g} points"),
        _delta("recovery", rec_a["seconds"], rec_b["seconds"], "s",
               lambda x, y: y > x + recovery_rise, f"+{recovery_rise:g} s"),
    ]
    states = (rec_a["status"], rec_b["status"])
    if states == ("recovered", "not_recovered"):
        metrics[3]["status"] = "regression"
    elif states == ("not_recovered", "recovered"):
        metrics[3]["status"] = "ok"
    elif states == ("not_applicable", "not_applicable"):
        metrics[3]["status"] = "not_applicable"

    found = {m["status"] for m in metrics}
    verdict = ("inconclusive" if blockers else "regression" if "regression" in found else
               "inconclusive" if "inconclusive" in found else "ok")
    return {"a": man_a["run_id"], "b": man_b["run_id"],
            "simulated": man_a["simulated"] or man_b["simulated"],
            "verdict": verdict, "not_comparable_because": blockers,
            "warnings": warnings, "metrics": metrics}


def to_text(result):
    def show(value):
        return "n/a" if value is None else f"{value:,.2f}"

    lines = [f"A (reference): {result['a']}", f"B (candidate): {result['b']}", "",
             f"{'metric':<14}{'A':>12}{'B':>12}{'delta':>12}{'delta %':>10}  {'limit':<12} status"]
    for m in result["metrics"]:
        lines.append(f"{m['metric']:<14}{show(m['a']):>12}{show(m['b']):>12}{show(m['delta']):>12}"
                     f"{show(m['delta_percent']):>10}  {m['limit']:<12} {m['status']}")
    lines.append("")
    lines += [f"warning: {w}" for w in result["warnings"]]
    lines += [f"not comparable: {b}" for b in result["not_comparable_because"]]
    lines.append(f"Verdict: {result['verdict'].upper()}" + (" (SIMULATED)" if result["simulated"] else ""))
    return "\n".join(lines)
