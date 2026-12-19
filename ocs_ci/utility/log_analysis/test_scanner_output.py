"""Tests for where the scanner writes its output."""

import os
from argparse import Namespace

import pytest

from ocs_ci.utility.log_analysis import cli
from ocs_ci.utility.log_analysis.integrations import scanner

LOGS = "https://logs.example.com/artifacts/j001abc/2026-12-15T07-43-55_24419/logs"
XML = f"{LOGS}/test_results_1797320635.xml"


def _xml(run_id=None):
    prop = f'<property name="run_id" value="{run_id}" />' if run_id else ""
    return (
        '<?xml version="1.0"?><testsuites><testsuite failures="1">'
        f"<properties>{prop}</properties></testsuite></testsuites>"
    )


@pytest.fixture
def roots(tmp_path, monkeypatch):
    monkeypatch.setenv("OCSCI_LOG_ANALYSIS_HOSTED_ROOT", str(tmp_path / "hosted"))
    monkeypatch.setenv("OCSCI_LOG_ANALYSIS_HOSTED_URL", "https://reports.example.com")
    return tmp_path


def _run(run_id="1797325007865"):
    return {"logs_dir": LOGS, "xml_path": XML, "version": "4_21", "run_id": run_id}


def _args(tmp_path):
    return Namespace(
        history_base=str(tmp_path / "state" / "history_dir"),
        cache_base=str(tmp_path / "state" / "cache_dir"),
        max_budget=2.0,
        max_failures=70,
        jira_config=None,
    )


def test_run_id_is_read_from_junit_property(tmp_path):
    xml = tmp_path / "test_results_5.xml"
    xml.write_text(_xml("1797325007865"))
    assert scanner.detect_run_id(str(xml)) == "1797325007865"


def test_run_id_falls_back_to_xml_file_number(tmp_path):
    xml = tmp_path / "test_results_5.xml"
    xml.write_text(_xml())
    assert scanner.detect_run_id(str(xml)) == "5"


def test_run_id_unsafe_value_cannot_escape_the_output_directory(tmp_path):
    xml = tmp_path / "test_results_5.xml"
    xml.write_text(_xml("../../etc/passwd"))
    run_id = scanner.detect_run_id(str(xml))
    assert "/" not in run_id
    assert not run_id.startswith(".")


def test_output_goes_under_hosted_root_by_cluster_and_run_id(roots):
    output_dir, report, log_path, sessions = scanner._output_paths(_run())

    base = str(roots / "hosted" / "j001abc" / "1797325007865")
    assert output_dir == base
    assert report == os.path.join(base, "ai_analysis_report_1797320635.html")
    assert log_path == os.path.join(base, "ai_analysis_1797320635.log")
    assert sessions == os.path.join(base, "sessions")


def test_upgrade_xml_names_carry_the_upgrade_prefix(roots):
    run = dict(_run(), xml_path=f"{LOGS}/upgrade_test_results_1797320635.xml")
    _, report, log_path, _ = scanner._output_paths(run)

    assert os.path.basename(report) == "ai_analysis_report_upgrade_1797320635.html"
    assert os.path.basename(log_path) == "ai_analysis_upgrade_1797320635.log"


def test_command_writes_to_hosted_dir_and_has_no_jslave(roots):
    cmd, output_path = scanner._build_analysis_cmd(_run(), _args(roots))

    assert "--jslave" not in cmd
    assert output_path == str(
        roots
        / "hosted"
        / "j001abc"
        / "1797325007865"
        / "ai_analysis_report_1797320635.html"
    )
    assert cmd[cmd.index("-o") + 1] == output_path
    assert cmd[cmd.index("--json-output") + 1] == str(
        roots
        / "hosted"
        / "j001abc"
        / "1797325007865"
        / "ai_analysis_report_1797320635.json"
    )
    assert cmd[cmd.index("--sessions-dir") + 1] == str(
        roots / "hosted" / "j001abc" / "1797325007865" / "sessions"
    )
    assert cmd[cmd.index("--history-dir") + 1] == str(
        roots / "state" / "history_dir" / "4_21_history_dir"
    )
    assert cmd[cmd.index("--junit-xml") + 1] == XML
    assert cmd[cmd.index("--cache-ttl") + 1] == str(scanner.CACHE_TTL_HOURS)
    # the log server is only read, never used as an output location
    assert not any(a.startswith(LOGS) and a != XML and a != LOGS for a in cmd)


def test_state_defaults_are_not_under_the_hosted_root(roots, monkeypatch):
    monkeypatch.setenv("OCSCI_LOG_ANALYSIS_STATE_ROOT", str(roots / "state"))
    from importlib import reload

    reload(scanner)
    hosted = str(roots / "hosted")
    for path in (
        scanner.DEFAULT_STATE_FILE,
        scanner.DEFAULT_LOCK_FILE,
        scanner.DEFAULT_HISTORY_BASE,
        scanner.DEFAULT_CACHE_BASE,
    ):
        assert path.startswith(str(roots / "state"))
        assert not path.startswith(hosted)


def test_cli_has_no_jslave_option(capsys):
    with pytest.raises(SystemExit):
        cli.main(["somewhere", "--jslave"])
    assert "--jslave" in capsys.readouterr().err


@pytest.mark.parametrize(
    "name, scanned",
    [
        ("j001abc", True),
        ("j-mdr-iyu1-ah51", True),
        ("j-rdr-i1-a3", True),
        ("my-ANZ-cluster", True),
        ("anajain-5may-anyz", False),
        ("akrai-fastr", False),
    ],
)
def test_scan_dir_filter(name, scanned):
    assert bool(scanner._SCAN_DIR_RE.search(name)) is scanned
