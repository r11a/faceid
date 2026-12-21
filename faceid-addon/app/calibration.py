"""Event-level calibration: no frame leakage, explicit FAR/FRR trade-offs."""
from collections import defaultdict
from datetime import datetime


UNKNOWN_LABEL = "__unknown__"


def _predict(observations, threshold: float, margin: float, confirmations: int):
    """7.6.19: decides as DecisionAccumulator does: in the order of the pictures, and the first person
    with enough matching ones is the answer, whatever came later. An ignored face ends it too."""
    matches, ignored = defaultdict(int), 0
    for observation in observations:
        status, person = observation.get("status"), observation.get("person")
        if status == "duplicate":
            continue
        if status in ("ignored", "ignored_candidate"):
            ignored += 1
            if ignored >= confirmations:
                return None
        elif (person and float(observation.get("score") or 0.0) >= threshold
                and float(observation.get("margin") or 0.0) >= margin):
            matches[person] += 1
            if matches[person] >= confirmations:
                return person
    return None


def _evaluable(row, confirmations: int) -> bool:
    """7.6.17: enough pictures with a compared face to name somebody under some setting. Low scores
    count; an event without them tells nothing about a setting."""
    return sum(1 for item in row["observations"] if item.get("person") and item.get("status") != "duplicate"
               and float(item.get("score") or 0.0) > 0) >= confirmations


def _metrics(rows, threshold: float, margin: float, confirmations: int):
    known = unknown = correct = false_accept = false_reject = rejected_unknown = 0
    false_identification = 0
    per_camera = defaultdict(lambda: {
        "events": 0, "correct": 0, "false_accept": 0,
        "false_identification": 0,
    })
    per_person = defaultdict(lambda: {
        "events": 0, "correct": 0, "false_reject": 0,
        "false_identification": 0,
    })
    per_period = defaultdict(lambda: {
        "events": 0, "correct": 0, "false_accept": 0,
        "false_identification": 0,
    })
    for row in rows:
        event = row["event"]
        truth = event["ground_truth"]
        predicted = _predict(row["observations"], threshold, margin, confirmations)
        camera = event["camera"]
        hour = datetime.fromtimestamp(
            float(event.get("start_ts") or event.get("updated_ts") or 0)
        ).hour
        period = "day" if 6 <= hour < 19 else "night"
        per_camera[camera]["events"] += 1
        per_period[period]["events"] += 1
        if truth == UNKNOWN_LABEL:
            unknown += 1
            if predicted is None:
                rejected_unknown += 1
            else:
                false_accept += 1
                per_camera[camera]["false_accept"] += 1
                per_period[period]["false_accept"] += 1
        else:
            known += 1
            per_person[truth]["events"] += 1
            if predicted == truth:
                correct += 1
                per_camera[camera]["correct"] += 1
                per_person[truth]["correct"] += 1
                per_period[period]["correct"] += 1
            else:
                false_reject += 1
                per_person[truth]["false_reject"] += 1
                if predicted is not None:
                    false_identification += 1
                    per_camera[camera]["false_identification"] += 1
                    per_person[truth]["false_identification"] += 1
                    per_period[period]["false_identification"] += 1
    return {
        "threshold": round(threshold, 3),
        "margin": round(margin, 3),
        "events": known + unknown,
        "known_events": known,
        "unknown_events": unknown,
        "tar": round(correct / max(1, known), 4),
        "frr": round(false_reject / max(1, known), 4),
        # FAR is an impostor-trial metric. Dividing by all events makes a busy
        # household appear safer without improving stranger rejection.
        "far": round(false_accept / max(1, unknown), 4),
        "false_identification_rate": round(
            false_identification / max(1, known), 4
        ),
        "unknown_rejection": round(rejected_unknown / max(1, unknown), 4),
        "false_accepts": false_accept,
        "false_rejects": false_reject,
        "false_identifications": false_identification,
        "per_camera": dict(per_camera),
        "per_person": dict(per_person),
        "per_period": dict(per_period),
    }


def build_calibration_report(
    rows, *, current_threshold: float, current_margin: float,
    confirmations: int, target_far: float = 0.01, unknown_threshold: float = 0.0,
):
    """Compare settings on the labeled events. 7.6.16: a setting is recommended only when it is
    safe (the stranger target is met, no more wrong names or accepted strangers than now, and none
    at all when it is weaker than now) and better than the present one; otherwise the present one stays."""
    labeled = rows
    rows = [row for row in labeled if _evaluable(row, confirmations)]
    counts = {"labeled_events": len(labeled), "unusable_events": len(labeled) - len(rows)}
    current = _metrics(rows, current_threshold, current_margin, confirmations)
    if not rows:
        return {
            "ready": False,
            "sample_warning": (
                "Label completed events in Activity before calibration can recommend "
                "safe settings."
            ),
            **counts,
            "target_far": target_far,
            "current": current,
            "recommended": None,
        }
    candidates = []
    for step in range(20, 81, 2):
        threshold = step / 100.0
        if threshold <= unknown_threshold:
            continue        # the settings do not allow it
        for margin_step in range(0, 21, 2):
            candidates.append(
                _metrics(rows, threshold, margin_step / 100.0, confirmations)
            )
    def quality(item):
        return item["tar"], item["unknown_rejection"], -item["far"]

    def safe(item):
        weaker = item["threshold"] < current["threshold"] or item["margin"] < current["margin"]
        wrong, strangers = item["false_identifications"], item["false_accepts"]
        return (item["far"] <= target_far and wrong <= current["false_identifications"]
                and strangers <= current["false_accepts"] and not (weaker and (wrong or strangers)))

    better = [item for item in candidates if safe(item)
              and (current["far"] > target_far or quality(item) > quality(current)
                   or item["false_identifications"] < current["false_identifications"]
                   and quality(item) == quality(current))]
    recommended = max(better, key=lambda item: (*quality(item), item["threshold"], item["margin"]), default=None)
    ready = (len(rows) >= 20 and current["known_events"] >= 5
             and current["unknown_events"] >= 5)
    # A small balanced set is enough for a preliminary household tuning, but
    # not enough to claim security-grade error rates. Keep that distinction
    # explicit so a lucky handful of stranger events cannot imply safety.
    security_ready = (
        len(rows) >= 100 and current["known_events"] >= 30
        and current["unknown_events"] >= 30
    )
    missing = []
    if len(rows) < 20:
        missing.append(f"{20 - len(rows)} more completed events")
    if current["known_events"] < 5:
        missing.append(f"{5 - current['known_events']} more known-person events")
    if current["unknown_events"] < 5:
        missing.append(f"{5 - current['unknown_events']} more stranger events")
    return {
        "ready": ready,
        **counts,
        "security_ready": security_ready,
        "sample_warning": None if ready else "Label " + ", ".join(missing) + ".",
        "security_warning": (
            None if security_ready else
            "Security validation needs at least 100 independent events, including "
            "30 known-person and 30 stranger events across real cameras and lighting."
        ),
        "target_far": target_far,
        "current": current,
        "recommended": recommended,
    }
