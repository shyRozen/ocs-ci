import glob
import os

from ocs_ci.utility.log_analysis.analysis.failure_classifier import FailureClassifier
from ocs_ci.utility.log_analysis.parsers.artifact_fetcher import ArtifactFetcher

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "ai", "prompt_templates")


def test_artifact_fetcher_session_verifies_certificates():
    assert ArtifactFetcher("https://logs.example/a/").session.verify is True


def test_classifier_http_session_verifies_certificates():
    classifier = FailureClassifier.__new__(FailureClassifier)
    classifier._http_session = None
    assert classifier.http_session.verify is True


def test_prompt_templates_do_not_disable_certificate_checks():
    templates = glob.glob(os.path.join(TEMPLATES_DIR, "*.j2"))
    assert templates
    for path in templates:
        with open(path) as f:
            content = f.read()
        assert "curl -sk" not in content, path
        assert "--insecure" not in content, path
