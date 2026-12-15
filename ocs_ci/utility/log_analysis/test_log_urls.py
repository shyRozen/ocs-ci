from ocs_ci.utility.log_analysis.analysis.failure_classifier import FailureClassifier
from ocs_ci.utility.log_analysis.parsers.junit_parser import (
    JUnitResultParser,
    build_log_subpath,
)

LOGS_DIR = "https://logs.example/artifacts/job/run/logs/ocs-ci-logs-1797325007865"


def _classifier(test_logs_dir=LOGS_DIR):
    classifier = FailureClassifier.__new__(FailureClassifier)
    classifier.test_logs_dir = test_logs_dir
    return classifier


def test_class_based_test():
    assert build_log_subpath(
        "tests.functional.object.mcg.test_bucket_replication.TestReplication",
        "test_basic",
    ) == (
        "tests/functional/object/mcg/test_bucket_replication.py"
        "/TestReplication/test_basic/logs"
    )


def test_module_level_test_gets_py_suffix():
    assert build_log_subpath(
        "tests.functional.monitoring.prometheus.alerts.test_alerting_works",
        "test_prometheus_rule_failures",
    ) == (
        "tests/functional/monitoring/prometheus/alerts/test_alerting_works.py"
        "/test_prometheus_rule_failures/logs"
    )


def test_parametrized_name_is_dashed():
    assert build_log_subpath(
        "tests.functional.test_mod", "test_update_strategy[csi-rbdplugin-2-2]"
    ) == ("tests/functional/test_mod.py/test_update_strategy-csi-rbdplugin-2-2/logs")


def test_empty_or_classname_without_module_returns_empty():
    assert build_log_subpath("", "test_x") == ""
    assert build_log_subpath("TestOnly", "test_x") == ""


def test_classifier_url_for_module_level_test():
    url = _classifier()._build_test_log_url(
        "test_monitoring_ip_connectivity",
        "tests.functional.monitoring.test_ip_connectivity",
    )
    assert url == (
        f"{LOGS_DIR}/tests/functional/monitoring/test_ip_connectivity.py"
        "/test_monitoring_ip_connectivity/logs"
    )


def test_classifier_url_for_class_based_test():
    url = _classifier()._build_test_log_url(
        "test_nfs_feature_enable[x]", "tests.functional.nfs.test_nfs.TestNfs"
    )
    assert url == (
        f"{LOGS_DIR}/tests/functional/nfs/test_nfs.py/TestNfs"
        "/test_nfs_feature_enable-x/logs"
    )


def test_classifier_url_empty_without_test_logs_dir():
    assert _classifier(test_logs_dir=None)._build_test_log_url("t", "a.b") == ""


def test_classifier_url_matches_junit_parser_log_path():
    xml = (
        '<testsuites><testsuite name="s"><properties>'
        '<property name="logs-url" value="https://logs.example/artifacts/job/run/logs/"/>'
        '<property name="run_id" value="1797325007865"/>'
        "</properties>"
        '<testcase classname="tests.functional.monitoring.test_alerting_works" '
        'name="test_prometheus_rule_failures" time="1"/>'
        '<testcase classname="tests.functional.nfs.test_nfs.TestNfs" '
        'name="test_x[a]" time="1"/>'
        "</testsuite></testsuites>"
    )
    classifier = _classifier()
    for result in JUnitResultParser().parse_from_string(xml):
        assert classifier._build_test_log_url(result.name, result.classname) == (
            result.log_path
        )
