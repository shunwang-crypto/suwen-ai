from eval.benchmark_reporting import container_memory, correct_record, summarize_chat


def test_error_and_success_latencies_have_separate_matched_cohorts():
    summary = summarize_chat([{"id": "a", "ttft_ms": 10, "total_ms": 20, "error": None},
                              {"id": "b", "ttft_ms": 30, "total_ms": 40, "error": None},
                              {"id": "c", "ttft_ms": None, "total_ms": 1, "error": "HARNESS_PROTOCOL_ERROR"}])
    assert summary["failed"] == 1
    assert summary["paired_success_cohort"]["ttft"]["samples"] == 2
    assert summary["paired_success_cohort"]["total"]["p50_ms"] == 30
    assert summary["failed_total_latency"]["samples"] == 1
    assert summary["evidence_support"]["accuracy"] is None


def test_resolvable_chapter_citation_is_not_evidence_support():
    sample = {"id": "a", "ttft_ms": 1, "total_ms": 2, "citation_accurate": True,
              "answer_sha256": "new-answer", "citation_ids": ["chunk"]}
    stale = {"a": {"answer_sha256": "old-answer", "citation_ids": ["chunk"], "supports_answer": True}}
    assert summarize_chat([sample], support_annotations=stale)["evidence_support"]["accuracy"] is None
    current = {"a": {"answer_sha256": "new-answer", "citation_ids": ["chunk"], "supports_answer": False}}
    assert summarize_chat([sample], support_annotations=current)["evidence_support"]["accuracy"] == 0


def test_container_measurement_reads_identified_cgroup_and_labels_lifetime_peak(tmp_path):
    (tmp_path / "memory.current").write_text(str(2 * 1024**2))
    (tmp_path / "memory.peak").write_text(str(3 * 1024**2))
    assert container_memory(tmp_path)["lifetime_peak_mib"] == 3
    assert container_memory(tmp_path)["current_mib"] == 2
    assert container_memory(None)["status"] == "not_mounted"


def test_historical_rss_sum_is_not_relabelled_as_true_container_peak():
    original = {"dim1_2_parsing_quality_latency_memory": {"page": {
        "new_tiered_mineru_basic": {"mineru_service_peak_mib": 2100.93}}}}
    corrected = correct_record(original)
    page = corrected["dim1_2_parsing_quality_latency_memory"]["page"]["new_tiered_mineru_basic"]
    assert page["historical_process_name_sum_peak_mib"] == 2100.93
    assert page["mineru_container_peak_mib"] is None
    assert original["dim1_2_parsing_quality_latency_memory"]["page"]["new_tiered_mineru_basic"]["mineru_service_peak_mib"] == 2100.93
