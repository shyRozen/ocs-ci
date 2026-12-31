"""Tests for the hosted report index and its search page."""

import json
import os
import shutil
import subprocess
import threading
from datetime import datetime, timezone
from unittest import mock

import pytest

from ocs_ci.utility.log_analysis.models import (
    FailureAnalysis,
    FailureCategory,
    RunAnalysis,
    RunMetadata,
    TestResult,
    TestStatus,
)
from ocs_ci.utility.log_analysis.reporting import index

SOURCE = "https://logs.example.com/artifacts/j1/2026-12-15T07-43-55_24419/logs"


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("OCSCI_LOG_ANALYSIS_HOSTED_ROOT", str(tmp_path / "hosted"))
    return str(tmp_path / "hosted")


def _run(failed=2):
    tr = TestResult(classname="c", name="t", status=TestStatus.FAILED, duration=1.0)
    return RunAnalysis(
        run_url="u",
        run_metadata=RunMetadata(
            platform="vsphere",
            ocp_version="4.21.0",
            ocs_build="4.21.1-5",
            run_timestamp="2026-12-15T08:51:19.170127",
        ),
        total_tests=100,
        failed=failed,
        error=1,
        failure_analyses=[
            FailureAnalysis(test_result=tr, category=FailureCategory.PRODUCT_BUG),
            FailureAnalysis(test_result=tr, category=FailureCategory.TEST_BUG),
            FailureAnalysis(test_result=tr, category=FailureCategory.TEST_BUG),
        ],
    )


def _entry(root, cluster="j1", run_id="42", **run_kwargs):
    out = os.path.join(root, cluster, run_id, "ai_analysis_report_1.html")
    return index.build_entry(_run(**run_kwargs), out, SOURCE)


def _write_report(root, entry):
    report_dir = os.path.join(root, os.path.dirname(entry["report"]))
    os.makedirs(report_dir, exist_ok=True)
    open(os.path.join(root, entry["report"]), "w").write("<html></html>")


def test_entry_fields(root):
    entry = _entry(root)

    assert entry["cluster"] == "j1"
    assert entry["run_id"] == "42"
    assert entry["build"] == "24419"
    assert entry["run_date"] == "2026-12-15T08:51:19.170127"
    assert entry["ocs_version"] == "4.21.1-5"
    assert entry["ocp_version"] == "4.21.0"
    assert entry["platform"] == "vsphere"
    assert (entry["total"], entry["failed"], entry["errors"]) == (100, 2, 1)
    assert entry["categories"] == {"product_bug": 1, "test_bug": 2}
    assert entry["report"] == "j1/42/ai_analysis_report_1.html"


def test_entry_for_report_outside_hosted_layout_is_rejected(root, tmp_path):
    with pytest.raises(ValueError):
        index.build_entry(_run(), str(tmp_path / "elsewhere" / "r.html"))
    with pytest.raises(ValueError):
        index.build_entry(_run(), os.path.join(root, "only-one-level.html"))


def test_update_adds_entry_meta_and_page(root):
    entry = _entry(root)

    index.update_index(root, entry)

    assert json.load(open(os.path.join(root, index.INDEX_NAME))) == [entry]
    assert (
        json.load(open(os.path.join(root, "j1", "42", "report_meta_1.json"))) == entry
    )
    assert os.path.isfile(os.path.join(root, index.PAGE_NAME))


def test_same_report_replaces_its_entry(root):
    index.update_index(root, _entry(root, failed=2))
    index.update_index(root, _entry(root, failed=5))
    index.update_index(root, _entry(root, run_id="43"))

    entries = json.load(open(os.path.join(root, index.INDEX_NAME)))
    assert sorted(e["run_id"] for e in entries) == ["42", "43"]
    assert [e["failed"] for e in entries if e["run_id"] == "42"] == [5]


def test_parallel_updates_lose_no_entry(root):
    entries = [_entry(root, run_id=str(i)) for i in range(20)]
    threads = [
        threading.Thread(target=index.update_index, args=(root, e)) for e in entries
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    stored = json.load(open(os.path.join(root, index.INDEX_NAME)))
    assert len(stored) == 20
    assert not [f for f in os.listdir(root) if f.endswith(".tmp")]


def test_rebuild_uses_meta_files_of_existing_reports(root):
    kept = _entry(root, run_id="1")
    gone = _entry(root, run_id="2")
    for entry in (kept, gone):
        index.update_index(root, entry)
    _write_report(root, kept)  # the report of "2" was deleted
    open(os.path.join(root, index.INDEX_NAME), "w").write("not json")

    count = index.rebuild_index(root)

    assert count == 1
    assert json.load(open(os.path.join(root, index.INDEX_NAME))) == [kept]


def test_run_with_two_reports_keeps_both_in_the_index(root):
    first = _entry(root)
    second = dict(first, report="j1/42/ai_analysis_report_2.html", failed=7)
    for entry in (first, second):
        index.update_index(root, entry)
        _write_report(root, entry)

    assert index.rebuild_index(root) == 2
    assert sorted(_reports(root)) == [first["report"], second["report"]]


def test_unreadable_index_does_not_stop_an_update(root):
    os.makedirs(root)
    open(os.path.join(root, index.INDEX_NAME), "w").write("{broken")
    index.update_index(root, _entry(root))
    assert len(json.load(open(os.path.join(root, index.INDEX_NAME)))) == 1


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
class TestSearchPage:
    """Run the page's filter functions with node, as they are in the page."""

    @staticmethod
    def _js(tmp_path, body):
        page = open(index.PAGE_SOURCE).read()
        script = page.split("<script>")[1].split("</script>")[0]
        test = tmp_path / "t.js"
        test.write_text(script + "\n" + body)
        out = subprocess.run(
            ["node", str(test)], capture_output=True, text=True, check=True
        )
        return json.loads(out.stdout)

    def test_filters_by_cluster_run_and_text(self, tmp_path):
        entries = [
            dict(
                cluster="j-aaa",
                run_id="111",
                platform="vsphere",
                ocs_version="4.20.1",
                run_date="2026-12-01T00:00:00",
            ),
            dict(
                cluster="j-bbb",
                run_id="222",
                platform="aws",
                ocs_version="4.21.0",
                run_date="2026-12-03T00:00:00",
            ),
            dict(
                cluster="j-aab",
                run_id="112",
                platform="aws",
                ocs_version="4.21.0",
                run_date="2026-12-02T00:00:00",
            ),
        ]
        body = f"""
        var all = sortEntries({json.dumps(entries)});
        all.forEach(function (e) {{ e._h = haystack(e); }});
        var ids = function (c, r, t) {{
          return filterEntries(all, c, r, t).map(function (e) {{ return e.run_id; }});
        }};
        console.log(JSON.stringify({{
          order: ids("", "", ""),
          cluster: ids("AA", "", ""),
          run: ids("", "11", ""),
          both: ids("j-aa", "112", ""),
          text: ids("", "", "aws 4.21"),
          date: ids("", "", "2026-12-01"),
          none: ids("zzz", "", ""),
        }}));
        """
        got = self._js(tmp_path, body)
        assert got == {
            "order": ["222", "112", "111"],
            "cluster": ["112", "111"],
            "run": ["112", "111"],
            "both": ["112"],
            "text": ["222", "112"],
            "date": ["111"],
            "none": [],
        }

    def test_dates_are_shown_as_day_month_year_and_searchable_both_ways(self, tmp_path):
        body = """
        var e = {run_date: "2026-12-15T08:51:19.170127", cluster: "j1"};
        console.log(JSON.stringify({
          shown: [formatDate(e.run_date), formatDate("bad"), formatDate("")],
          dmy: haystack(e).indexOf("15/12/2026") >= 0,
          iso: haystack(e).indexOf("2026-12-15") >= 0,
        }));
        """
        assert self._js(tmp_path, body) == {
            "shown": ["15/12/2026 08:51:19", "bad", ""],
            "dmy": True,
            "iso": True,
        }

    def test_rows_are_added_while_scrolling(self, tmp_path):
        page = open(index.PAGE_SOURCE).read()
        script = page.split("<script>")[1].split("</script>")[0]
        stub = """
        function el() { return {
          children: [], value: "", className: "",
          set textContent(v) { this.text = v; if (v === "") { this.children = []; } },
          get textContent() { return this.text; },
          appendChild(c) { this.children.push.apply(this.children, c.frag ? c.children : [c]); },
          addEventListener() {} }; }
        var els = {};
        ["cluster", "run", "text", "rows", "count", "error", "more",
         "f-cluster", "f-run", "f-text", "reports-rows", "reports-count",
         "reports-error", "header-stats"]
          .forEach(function (i) { els[i] = el(); });
        var document = {
          getElementById: function (i) { return els[i]; },
          createElement: el,
          createDocumentFragment: function () { var f = el(); f.frag = true; return f; },
          querySelectorAll: function () { return []; },
          querySelector: function () { return null; } };
        var observer;
        function IntersectionObserver(cb) { observer = this; this.cb = cb; this.on = false; }
        IntersectionObserver.prototype.observe = function () { this.on = true; };
        IntersectionObserver.prototype.unobserve = function () { this.on = false; };
        var data = [];
        for (var i = 0; i < 450; i++) {
          data.push({cluster: "c", run_id: String(i), run_date: "2026-01-01T00:00:" + i});
        }
        function fetch() {
          return Promise.resolve({ok: true, json: function () { return Promise.resolve(data); }});
        }
        """
        body = """
        setTimeout(function () {
          var r = els["reports-rows"];
          var steps = [r.children.length];
          while (observer.on) {
            observer.cb([{isIntersecting: true}]);
            steps.push(r.children.length);
          }
          console.log(JSON.stringify({steps: steps, text: els["reports-count"].textContent}));
        }, 10);
        """
        test = tmp_path / "t.js"
        test.write_text(stub + script + body)
        out = subprocess.run(
            ["node", str(test)], capture_output=True, text=True, check=True
        )
        got = json.loads(out.stdout)
        assert got["steps"] == [200, 400, 450]
        assert got["text"] == "450 of 450 reports"

    def test_report_link_must_be_a_plain_relative_path(self, tmp_path):
        body = """
        console.log(JSON.stringify([
          reportHref({report: "j1/42/ai_analysis_report.html"}),
          reportHref({report: "javascript:alert(1)"}),
          reportHref({report: "../x/y/z"}),
          reportHref({}),
        ]));
        """
        assert self._js(tmp_path, body) == [
            "j1/42/ai_analysis_report.html",
            "",
            "",
            "",
        ]


def test_cli_adds_report_to_index(root, monkeypatch):
    from ocs_ci.utility.log_analysis import cli

    out = os.path.join(root, "j1", "42", "ai_analysis_report_1.html")
    os.makedirs(os.path.dirname(out))
    cli._update_report_index(_run(), out, SOURCE)
    assert json.load(open(os.path.join(root, index.INDEX_NAME)))[0]["build"] == "24419"


def test_cli_index_failure_only_warns(root, tmp_path):
    from ocs_ci.utility.log_analysis import cli

    with mock.patch.object(cli, "logger") as logger:
        cli._update_report_index(_run(), str(tmp_path / "x.html"), SOURCE)
    assert logger.warning.called
    assert not os.path.exists(os.path.join(root, index.INDEX_NAME))


NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _publish(root, cluster, run_id, run_date):
    """Create a hosted run directory with a report, evidence and index entry."""
    entry = _entry(root, cluster=cluster, run_id=run_id)
    entry["run_date"] = run_date
    index.update_index(root, entry)
    _write_report(root, entry)
    evidence = os.path.join(root, cluster, run_id, "evidence", "t", "ceph")
    os.makedirs(evidence)
    open(os.path.join(evidence, "ceph_status"), "w").write("x")
    return entry


def _reports(root):
    return sorted(
        e["report"] for e in json.load(open(os.path.join(root, index.INDEX_NAME)))
    )


def test_cleanup_removes_runs_older_than_retention_from_the_run_date(root):
    _publish(root, "j1", "old", "2026-09-01T10:00:00.123456")  # 105 days
    _publish(root, "j1", "edge", "2026-09-16T12:00:01")  # just under 90 days
    _publish(root, "j2", "new", "2026-12-10T10:00:00")

    removed = index.cleanup_expired(root, 90, now=NOW)

    assert removed == 1
    assert not os.path.exists(os.path.join(root, "j1", "old"))
    assert os.path.isdir(os.path.join(root, "j1", "edge", "evidence"))
    assert _reports(root) == [
        "j1/edge/ai_analysis_report_1.html",
        "j2/new/ai_analysis_report_1.html",
    ]


def test_cleanup_uses_run_date_not_analysis_time(root):
    # analysed just now, but the run itself is from January
    _publish(root, "j1", "old", "2026-01-01T00:00:00")

    assert index.cleanup_expired(root, 90, now=NOW) == 1


def test_cleanup_removes_empty_cluster_directory_only(root):
    _publish(root, "j1", "old", "2026-01-01T00:00:00")
    _publish(root, "j2", "old", "2026-01-01T00:00:00")
    _publish(root, "j2", "new", "2026-12-14T00:00:00")

    index.cleanup_expired(root, 90, now=NOW)

    assert not os.path.exists(os.path.join(root, "j1"))
    assert os.listdir(os.path.join(root, "j2")) == ["new"]


def test_cleanup_keeps_page_index_and_unrelated_directories(root):
    _publish(root, "j1", "old", "2026-01-01T00:00:00")
    stranger = os.path.join(root, "photos", "2020")
    os.makedirs(stranger)
    open(os.path.join(stranger, "a.jpg"), "w").write("x")
    os.utime(stranger, (0, 0))

    index.cleanup_expired(root, 90, now=NOW)

    for name in (index.PAGE_NAME, index.INDEX_NAME, f".{index.INDEX_NAME}.lock"):
        assert os.path.exists(os.path.join(root, name))
    assert os.path.exists(os.path.join(stranger, "a.jpg"))


def test_cleanup_dir_without_meta_uses_modified_time(root):
    failed = os.path.join(root, "j1", "failed-run")
    fresh = os.path.join(root, "j1", "running")
    for path in (failed, fresh):
        os.makedirs(path)
        open(os.path.join(path, "ai_analysis.log"), "w").write("x")
    os.utime(failed, (0, 0))

    assert index.cleanup_expired(root, 90, now=datetime.now(timezone.utc)) == 1
    assert not os.path.exists(failed)
    assert os.path.exists(fresh)


def test_cleanup_disabled_with_zero_days(root):
    _publish(root, "j1", "old", "2020-01-01T00:00:00")
    assert index.cleanup_expired(root, 0, now=NOW) == 0
    assert os.path.isdir(os.path.join(root, "j1", "old"))


def test_cleanup_on_missing_root_does_nothing(tmp_path):
    assert index.cleanup_expired(str(tmp_path / "none"), 90, now=NOW) == 0
