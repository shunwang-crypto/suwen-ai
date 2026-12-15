"""Offline benchmark validation: distinguish latency, errors and evidence support."""

from __future__ import annotations

import copy
import math
from collections import Counter
from pathlib import Path


def percentile(values, quantile):
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * quantile
    lo = int(position)
    hi = min(lo + 1, len(ordered) - 1)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (position - lo), 2)


def distribution(values):
    return {"samples": len(values), "p50_ms": percentile(values, .5),
            "p95_ms": percentile(values, .95)}


def valid_latency(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value >= 0


def summarize_chat(samples, *, support_annotations=None):
    successful = [s for s in samples if not s.get("error")]
    paired = [s for s in successful if valid_latency(s.get("ttft_ms"))
              and valid_latency(s.get("total_ms")) and s["ttft_ms"] <= s["total_ms"]]
    annotated = []
    for sample in successful:
        annotation = (support_annotations or {}).get(sample["id"])
        # An annotation for another answer or citation set is not evidence.
        if (annotation and sample.get("answer_sha256")
                and annotation.get("answer_sha256") == sample["answer_sha256"]
                and sorted(annotation.get("citation_ids", [])) == sorted(sample.get("citation_ids", []))
                and type(annotation.get("supports_answer")) is bool):
            annotated.append(annotation["supports_answer"])
    return {
        "attempts": len(samples), "successful": len(successful),
        "failed": len(samples) - len(successful),
        "error_codes": dict(Counter(s["error"] for s in samples if s.get("error"))),
        "paired_success_cohort": {
            "samples": len(paired), "ttft": distribution([s["ttft_ms"] for s in paired]),
            "total": distribution([s["total_ms"] for s in paired]),
        },
        "failed_total_latency": distribution([s["total_ms"] for s in samples
                                               if s.get("error") and valid_latency(s.get("total_ms"))]),
        "missing_or_invalid_paired_latencies": len(successful) - len(paired),
        "historical_source_or_refusal_proxy_passed": sum(bool(s.get("citation_accurate")) for s in samples),
        "evidence_support": {"annotated_answers": len(annotated),
                             "passed": sum(annotated),
                             "accuracy": sum(annotated) / len(annotated) if annotated else None},
        "error_attribution": "unverified; protocol error codes alone do not identify the upstream cause",
    }


def correct_record(record):
    result = copy.deepcopy(record)
    result["reporting_version"] = 2
    for scheme in ("dim5_online_latency_old", "dim5_online_latency_new"):
        for phase in ("idle", "during_background_ingestion"):
            row = result.get(scheme, {}).get(phase)
            if row:
                row["validated_chat_summary"] = summarize_chat(row.get("chat_samples", []))
                row["historical_citation_metric_kind"] = "source resolution / chapter match / refusal proxy"
    for case in result.get("dim1_2_parsing_quality_latency_memory", {}).values():
        row = case.get("new_tiered_mineru_basic", {})
        if "mineru_service_peak_mib" in row:
            row["historical_process_name_sum_peak_mib"] = row.pop("mineru_service_peak_mib")
            row["mineru_container_peak_mib"] = None
            row["memory_measurement_status"] = "historical proc-name sum; container peak not measured"
    result["limits"] = ["Keyword hits and formula markers are parsing proxies, not complete OCR/table/formula quality.",
                        "Chapter/source checks are not answer-support accuracy.",
                        "Historical old/new background workloads differ; small sample percentiles are descriptive."]
    return result


def container_memory(cgroup_dir):
    """Read one explicitly identified cgroup, never match arbitrary process names."""
    if not cgroup_dir:
        return {"current_mib": None, "lifetime_peak_mib": None, "status": "not_mounted"}
    root = Path(cgroup_dir)
    try:
        current = int((root / "memory.current").read_text()) / 1024**2
        peak = int((root / "memory.peak").read_text()) / 1024**2
    except (OSError, ValueError):
        return {"current_mib": None, "lifetime_peak_mib": None, "status": "unavailable"}
    return {"current_mib": round(current, 2), "lifetime_peak_mib": round(peak, 2),
            "status": "cgroup_v2", "scope": "identified container; peak is lifetime, not per page"}
