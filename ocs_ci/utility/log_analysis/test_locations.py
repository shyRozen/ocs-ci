import os

from ocs_ci.utility.log_analysis import locations


def test_hosted_path_to_url_maps_path_under_root(monkeypatch, tmp_path):
    monkeypatch.setenv(locations.ENV_HOSTED_ROOT, str(tmp_path))
    monkeypatch.setenv(locations.ENV_HOSTED_URL, "https://host.example/reports/")
    path = os.path.join(str(tmp_path), "job1", "run1", "report.html")
    assert (
        locations.hosted_path_to_url(path)
        == "https://host.example/reports/job1/run1/report.html"
    )


def test_hosted_path_to_url_root_itself(monkeypatch, tmp_path):
    monkeypatch.setenv(locations.ENV_HOSTED_ROOT, str(tmp_path))
    monkeypatch.setenv(locations.ENV_HOSTED_URL, "https://host.example/reports")
    assert (
        locations.hosted_path_to_url(str(tmp_path)) == "https://host.example/reports/"
    )


def test_hosted_path_to_url_quotes_special_characters(monkeypatch, tmp_path):
    monkeypatch.setenv(locations.ENV_HOSTED_ROOT, str(tmp_path))
    monkeypatch.setenv(locations.ENV_HOSTED_URL, "https://host.example")
    path = os.path.join(str(tmp_path), "test_x[a b]", "f.log")
    assert (
        locations.hosted_path_to_url(path)
        == "https://host.example/test_x%5Ba%20b%5D/f.log"
    )


def test_hosted_path_to_url_outside_root_returns_empty(monkeypatch, tmp_path):
    root = tmp_path / "hosted"
    root.mkdir()
    monkeypatch.setenv(locations.ENV_HOSTED_ROOT, str(root))
    monkeypatch.setenv(locations.ENV_HOSTED_URL, "https://host.example")
    # sibling directory sharing the root name as a prefix must not match
    assert locations.hosted_path_to_url(str(tmp_path / "hosted-other" / "f")) == ""
    assert locations.hosted_path_to_url("/etc/passwd") == ""


def test_hosted_path_to_url_without_base_url_returns_empty(monkeypatch, tmp_path):
    monkeypatch.setenv(locations.ENV_HOSTED_ROOT, str(tmp_path))
    monkeypatch.delenv(locations.ENV_HOSTED_URL, raising=False)
    assert locations.hosted_path_to_url(os.path.join(str(tmp_path), "f")) == ""


def test_hosted_path_to_url_empty_path_returns_empty(monkeypatch, tmp_path):
    monkeypatch.setenv(locations.ENV_HOSTED_ROOT, str(tmp_path))
    monkeypatch.setenv(locations.ENV_HOSTED_URL, "https://host.example")
    assert locations.hosted_path_to_url("") == ""


def test_hosted_root_default_is_expanded(monkeypatch):
    monkeypatch.delenv(locations.ENV_HOSTED_ROOT, raising=False)
    assert locations.hosted_root() == os.path.expanduser(
        "~/.ocs-ci/log_analysis/hosted"
    )
