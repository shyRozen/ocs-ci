"""Tests for scanner run discovery over HTTPS directory listings."""

from datetime import datetime, timedelta, timezone
from unittest import mock

import requests

from ocs_ci.utility.log_analysis.integrations import scanner

BASE = "https://logs.example.com/artifacts"


def _listing(path, entries):
    """Build an nginx style directory listing."""
    links = "\n".join(f'<a href="{e}">{e}</a>   01-Jan-2026 00:00   -' for e in entries)
    return (
        f"<html><head><title>Index of {path}</title></head><body>"
        f'<h1>Index of {path}</h1><hr><pre><a href="../">../</a>\n{links}\n'
        "</pre><hr></body></html>"
    )


def _xml(failures, errors=0, build="4.21.0-12"):
    return (
        f'<?xml version="1.0"?><testsuites><testsuite name="x" '
        f'errors="{errors}" failures="{failures}" tests="3">'
        f'<properties><property name="rp_ocs_build" value="{build}"/>'
        "</properties></testsuite></testsuites>"
    )


class FakeResponse:
    def __init__(self, status=200, body=""):
        self.status_code = status
        self.text = body
        self._body = body.encode()
        self.ok = status < 400

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")

    def iter_content(self, size):
        yield self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeServer:
    """Serves a dict of URL -> body and records the requests made."""

    def __init__(self, files):
        self.files = files
        self.requests = []

    def get(self, url, headers=None, **kwargs):
        self.requests.append((url, headers))
        if url not in self.files:
            return FakeResponse(404)
        return FakeResponse(200, self.files[url])

    def head(self, url, **kwargs):
        return FakeResponse(200 if url in self.files else 404)

    def __enter__(self):
        self._patches = [
            mock.patch.object(
                requests.Session, "get", lambda _s, *a, **k: self.get(*a, **k)
            ),
            mock.patch.object(
                requests.Session, "head", lambda _s, *a, **k: self.head(*a, **k)
            ),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *args):
        for p in self._patches:
            p.stop()


def _stamp(days_ago):
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return when.strftime("%Y-%m-%dT%H-%M-%S")


def _server(*runs):
    """runs: (cluster, run_dir, {xml_name: xml_body})."""
    files = {}
    clusters = {}
    for cluster, run_dir, xmls in runs:
        clusters.setdefault(cluster, []).append(run_dir)
        logs = f"{BASE}/{cluster}/{run_dir}/logs/"
        files[f"{BASE}/{cluster}/{run_dir}/"] = _listing(
            f"/artifacts/{cluster}/{run_dir}/", ["logs/", "retention_metadata.yaml"]
        )
        files[logs] = _listing(
            f"/artifacts/{cluster}/{run_dir}/logs/",
            ["ocs-ci-logs-1/", "run-1-cl0-config.yaml", *xmls],
        )
        for name, body in xmls.items():
            files[logs + name] = body
    for cluster, run_dirs in clusters.items():
        files[f"{BASE}/{cluster}/"] = _listing(
            f"/artifacts/{cluster}/", [d + "/" for d in run_dirs]
        )
    files[f"{BASE}/"] = _listing(
        "/artifacts/", [c + "/" for c in clusters] + ["ignored-dir/", "x.txt"]
    )
    return FakeServer(files)


def _find(server, state=None, max_age_days=0):
    with server:
        return scanner.find_runs_to_analyze(
            BASE + "/", state or {}, max_age_days=max_age_days
        )


def test_finds_run_with_failures_and_builds_urls():
    run_dir = f"{_stamp(1)}_100"
    server = _server(("j001abc", run_dir, {"test_results_111.xml": _xml(2)}))

    runs = _find(server)

    logs = f"{BASE}/j001abc/{run_dir}/logs"
    assert runs == [
        {
            "logs_dir": logs,
            "xml_path": f"{logs}/test_results_111.xml",
            "version": "4_21",
            "run_id": "111",
        }
    ]


def test_run_without_failures_is_skipped():
    server = _server(("j001abc", f"{_stamp(1)}_1", {"test_results_1.xml": _xml(0)}))
    assert _find(server) == []


def test_errors_count_as_failures():
    server = _server(
        ("j001abc", f"{_stamp(1)}_1", {"test_results_1.xml": _xml(0, errors=1)})
    )
    assert len(_find(server)) == 1


def test_job_filter_applies():
    run_dir = f"{_stamp(1)}_1"
    server = _server(
        ("j001abc", run_dir, {"test_results_1.xml": _xml(1)}),
        ("other-job", run_dir, {"test_results_1.xml": _xml(1)}),
    )
    runs = _find(server)
    assert [r["logs_dir"].split("/")[4] for r in runs] == ["j001abc"]


def test_multiple_xmls_in_one_run_and_upgrade_xml():
    run_dir = f"{_stamp(1)}_1"
    server = _server(
        (
            "j001abc",
            run_dir,
            {
                "test_results_2.xml": _xml(1),
                "upgrade_test_results_1.xml": _xml(1),
                "test_results_1.xml": _xml(1),
            },
        )
    )
    names = [r["xml_path"].rsplit("/", 1)[1] for r in _find(server)]
    assert names == [
        "test_results_1.xml",
        "test_results_2.xml",
        "upgrade_test_results_1.xml",
    ]


def test_processed_pending_and_in_progress_are_skipped():
    run_dir = f"{_stamp(1)}_1"
    logs = f"{BASE}/j001abc/{run_dir}/logs"
    server = _server(
        (
            "j001abc",
            run_dir,
            {
                "test_results_1.xml": _xml(1),
                "test_results_2.xml": _xml(1),
                "test_results_3.xml": _xml(1),
                "test_results_4.xml": _xml(1),
            },
        )
    )
    state = {
        "processed": {f"{logs}/test_results_1.xml": {}},
        "pending": [{"xml_path": f"{logs}/test_results_2.xml"}],
        "in_progress": [{"xml_path": f"{logs}/test_results_3.xml"}],
    }
    runs = _find(server, state)
    assert [r["xml_path"] for r in runs] == [f"{logs}/test_results_4.xml"]


def test_max_age_uses_run_directory_timestamp_and_skips_listing_old_runs():
    old = f"{_stamp(10)}_1"
    new = f"{_stamp(1)}_2"
    server = _server(
        ("j001abc", old, {"test_results_1.xml": _xml(1)}),
        ("j001abc", new, {"test_results_2.xml": _xml(1)}),
    )

    runs = _find(server, max_age_days=7)

    assert [r["logs_dir"] for r in runs] == [f"{BASE}/j001abc/{new}/logs"]
    assert not any(old in url for url, _ in server.requests)


def test_non_run_directories_are_ignored():
    server = _server(("j001abc", f"{_stamp(1)}_1", {"test_results_1.xml": _xml(1)}))
    server.files[f"{BASE}/j001abc/"] = _listing(
        "/artifacts/j001abc/", ["notes/", "latest/", f"{_stamp(1)}_1/"]
    )
    assert len(_find(server)) == 1


def test_version_is_read_from_xml_build_property():
    server = _server(
        (
            "j001abc",
            f"{_stamp(1)}_1",
            {"test_results_1.xml": _xml(1, build="4.19.3-7")},
        )
    )
    assert _find(server)[0]["version"] == "4_19"


def test_xml_head_is_read_with_ranged_request():
    server = _server(("j001abc", f"{_stamp(1)}_1", {"test_results_1.xml": _xml(1)}))
    _find(server)
    ranged = [h for url, h in server.requests if url.endswith(".xml")]
    assert ranged
    assert all(h and h["Range"].startswith("bytes=0-") for h in ranged)


def test_unreachable_scan_url_returns_no_runs():
    with mock.patch.object(scanner, "log"):
        assert _find(FakeServer({})) == []


def test_run_without_logs_directory_is_skipped():
    server = _server(("j001abc", f"{_stamp(1)}_1", {"test_results_1.xml": _xml(1)}))
    del server.files[f"{BASE}/j001abc/{_stamp(1)}_1/logs/"]
    assert _find(server) == []


def test_sort_key_orders_oldest_first():
    a = {"logs_dir": f"{BASE}/j1/2026-11-16T07-32-54_5/logs"}
    b = {"logs_dir": f"{BASE}/j2/2026-12-15T07-43-55_9/logs"}
    c = {"logs_dir": "/no/timestamp/logs"}
    assert sorted([b, a, c], key=scanner._get_run_sort_key) == [c, a, b]


def test_file_exists_for_url():
    server = FakeServer({f"{BASE}/a.xml": "x"})
    with server:
        assert scanner._file_exists(f"{BASE}/a.xml")
        assert not scanner._file_exists(f"{BASE}/missing.xml")


def test_local_directory_layout_still_works(tmp_path):
    run = tmp_path / "j001abc" / f"{_stamp(1)}_1" / "logs"
    run.mkdir(parents=True)
    (run / "test_results_1.xml").write_text(_xml(1))
    (tmp_path / "other").mkdir()

    runs = scanner.find_runs_to_analyze(str(tmp_path), {})

    assert [r["xml_path"] for r in runs] == [str(run / "test_results_1.xml")]
