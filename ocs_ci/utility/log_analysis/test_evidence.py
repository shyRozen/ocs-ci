"""Tests for publishing the must-gather files quoted as evidence."""

import os
from unittest import mock

import pytest

from ocs_ci.utility.log_analysis.analysis import evidence as evidence_module

from ocs_ci.utility.log_analysis.analysis.evidence import (
    evidence_source_path,
    publish_cache_file,
    publish_evidence,
)
from ocs_ci.utility.log_analysis.analysis.failure_classifier import FailureClassifier
from ocs_ci.utility.log_analysis.models import (
    RunAnalysis,
    RunMetadata,
    TestResult,
    TestStatus,
)
from ocs_ci.utility.log_analysis.reporting.report_builder import ReportBuilder


def _entry(path, text="boom"):
    return f"Ceph is unhealthy — {path}: '{text}'"


@pytest.mark.parametrize(
    "entry, expected",
    [
        (_entry("ceph/ceph_health_detail"), "ceph/ceph_health_detail"),
        (_entry("ceph_status"), "ceph_status"),
        (_entry("pod.log"), "pod.log"),
        (_entry("events.yaml"), "events.yaml"),
        (_entry("tests/functional/test_x.py"), ""),
        (_entry("ocs_ci/ocs/x.py"), ""),
        (_entry("a/b.py"), ""),
        (_entry("some file/with space"), ""),
        (_entry("plainname"), ""),
        ("no separator ceph/x: 'q'", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_evidence_source_path_rule(entry, expected):
    assert evidence_source_path(entry) == expected


def test_last_part_of_the_entry_is_the_source():
    entry = "a — b — ceph/ceph_status: 'HEALTH_OK'"
    assert evidence_source_path(entry) == "ceph/ceph_status"


@pytest.fixture
def mg(tmp_path):
    root = tmp_path / "mg"
    (root / "ceph").mkdir(parents=True)
    (root / "ceph" / "ceph_health_detail").write_text("HEALTH_WARN\n")
    (root / "ceph" / "dir.log").mkdir()
    (tmp_path / "secret.txt").write_text("outside")
    return root


def test_publish_copies_files_with_relative_layout(mg, tmp_path):
    dest = tmp_path / "evidence" / "test_a"

    copied = publish_evidence(str(mg), [_entry("ceph/ceph_health_detail")], str(dest))

    assert copied == 1
    assert (dest / "ceph" / "ceph_health_detail").read_text() == "HEALTH_WARN\n"


def test_publish_skips_missing_and_directory_paths(mg, tmp_path):
    dest = tmp_path / "evidence"
    entries = [_entry("ceph/missing.log"), _entry("ceph/dir.log"), "no path"]

    assert publish_evidence(str(mg), entries, str(dest)) == 0
    assert not dest.exists()


def test_publish_does_not_leave_the_must_gather(mg, tmp_path):
    dest = tmp_path / "evidence"
    link = mg / "ceph" / "link.log"
    link.symlink_to(tmp_path / "secret.txt")
    entries = [
        _entry("../secret.txt"),
        _entry(str(tmp_path / "secret.txt")),
        _entry("ceph/link.log"),
    ]

    assert publish_evidence(str(mg), entries, str(dest)) == 0
    assert not dest.exists()


def test_publish_cuts_large_files_and_adds_a_note(mg, tmp_path):
    (mg / "ceph" / "big.log").write_text("x" * 100)
    dest = tmp_path / "evidence"

    publish_evidence(str(mg), [_entry("ceph/big.log")], str(dest), max_bytes=10)

    text = (dest / "ceph" / "big.log").read_text()
    assert text.startswith("x" * 10 + "\n[truncated")
    assert "file is 100 bytes" in text


class FakeBackend:
    requires_budget_limit = False
    total_cost_usd = 0

    def __init__(self, evidence_entries):
        self.evidence_entries = evidence_entries

    def classify_failure(self, **kwargs):
        return {
            "category": "product_bug",
            "confidence": 0.9,
            "root_cause_summary": "ceph unhealthy",
            "evidence": self.evidence_entries,
        }


def _classify(tmp_path, entries, evidence_dir, monkeypatch):
    monkeypatch.setenv("OCSCI_LOG_ANALYSIS_HOSTED_ROOT", str(tmp_path / "hosted"))
    monkeypatch.setenv("OCSCI_LOG_ANALYSIS_HOSTED_URL", "https://reports.example.com")
    failed = tmp_path / "failed"
    ocs = failed / "test_a_ocs_logs" / "cluster1" / "ocs_must_gather" / "quay-io-x"
    (ocs / "ceph").mkdir(parents=True)
    (ocs / "ceph" / "ceph_health_detail").write_text("HEALTH_WARN\n")
    classifier = FailureClassifier(
        ai_backend=FakeBackend(entries),
        failed_logs_dir=str(failed),
        evidence_dir=evidence_dir,
    )
    failure = TestResult(
        classname="tests.test_mod",
        name="test_a",
        status=TestStatus.FAILED,
        duration=1.0,
        traceback="Traceback: something unusual happened",
    )
    return classifier.classify_failures([failure])


def test_classifier_publishes_evidence_and_links_to_hosted_copy(tmp_path, monkeypatch):
    evidence_dir = str(tmp_path / "hosted" / "j1" / "42" / "evidence")

    results = _classify(
        tmp_path, [_entry("ceph/ceph_health_detail")], evidence_dir, monkeypatch
    )

    assert results[0].mg_data_url == (
        "https://reports.example.com/j1/42/evidence/test_a"
    )
    published = os.path.join(evidence_dir, "test_a", "ceph", "ceph_health_detail")
    assert open(published).read() == "HEALTH_WARN\n"


def test_classifier_without_evidence_dir_publishes_nothing(tmp_path, monkeypatch):
    results = _classify(
        tmp_path, [_entry("ceph/ceph_health_detail")], None, monkeypatch
    )
    assert results[0].mg_data_url == ""
    assert not (tmp_path / "hosted").exists()


def test_classifier_links_nothing_when_no_file_was_published(tmp_path, monkeypatch):
    evidence_dir = str(tmp_path / "hosted" / "j1" / "42" / "evidence")
    results = _classify(tmp_path, [_entry("ceph/missing")], evidence_dir, monkeypatch)
    assert results[0].mg_data_url == ""


def test_html_report_links_evidence_to_the_published_copy(tmp_path, monkeypatch):
    evidence_dir = str(tmp_path / "hosted" / "j1" / "42" / "evidence")
    results = _classify(
        tmp_path,
        [_entry("ceph/ceph_health_detail"), _entry("tests/x.py")],
        evidence_dir,
        monkeypatch,
    )
    run = RunAnalysis(
        run_url="u", run_metadata=RunMetadata(), failure_analyses=results, failed=1
    )

    html = ReportBuilder().build(run, fmt="html")

    link = (
        'href="https://reports.example.com/j1/42/evidence/test_a'
        '/ceph/ceph_health_detail"'
    )
    assert link in html
    assert html.count("evidence/test_a/") == 1


def test_publish_cache_file_copies_the_record(tmp_path):
    src = tmp_path / "state" / "cache_dir" / "abc.json"
    src.parent.mkdir(parents=True)
    src.write_text('{"a": 1}')

    copy = publish_cache_file(str(src), str(tmp_path / "out" / "cache"))

    assert copy == str(tmp_path / "out" / "cache" / "abc.json")
    assert open(copy).read() == '{"a": 1}'


def test_publish_cache_file_returns_empty_when_source_is_missing(tmp_path):
    with mock.patch.object(evidence_module, "logger"):
        assert (
            publish_cache_file(str(tmp_path / "nope.json"), str(tmp_path / "c")) == ""
        )


def test_cache_link_points_to_the_published_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("OCSCI_LOG_ANALYSIS_HOSTED_ROOT", str(tmp_path / "hosted"))
    monkeypatch.setenv("OCSCI_LOG_ANALYSIS_HOSTED_URL", "https://reports.example.com")
    record = tmp_path / "state" / "cache_dir" / "abc.json"
    record.parent.mkdir(parents=True)
    record.write_text("{}")
    classifier = FailureClassifier(
        ai_backend=FakeBackend([]),
        evidence_dir=str(tmp_path / "hosted" / "j1" / "42" / "evidence"),
    )

    assert classifier._cache_path_to_url(str(record)) == (
        "https://reports.example.com/j1/42/cache/abc.json"
    )
    assert (tmp_path / "hosted" / "j1" / "42" / "cache" / "abc.json").exists()


def test_cache_link_without_evidence_dir_is_the_local_path(tmp_path, monkeypatch):
    monkeypatch.setenv("OCSCI_LOG_ANALYSIS_HOSTED_ROOT", str(tmp_path / "hosted"))
    monkeypatch.setenv("OCSCI_LOG_ANALYSIS_HOSTED_URL", "https://reports.example.com")
    record = tmp_path / "state" / "abc.json"
    record.parent.mkdir()
    record.write_text("{}")
    classifier = FailureClassifier(ai_backend=FakeBackend([]))

    assert classifier._cache_path_to_url(str(record)) == str(record)
    assert not (tmp_path / "hosted").exists()


def test_classifier_cleans_must_gather_when_classification_fails():
    classifier = FailureClassifier(ai_backend=FakeBackend([]))

    with (
        mock.patch.object(
            classifier, "_classify_failures", side_effect=RuntimeError("killed")
        ),
        mock.patch.object(classifier, "cleanup_must_gather") as cleanup,
    ):
        with pytest.raises(RuntimeError):
            classifier.classify_failures([])

    cleanup.assert_called_once_with()
