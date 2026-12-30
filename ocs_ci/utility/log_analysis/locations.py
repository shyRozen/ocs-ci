"""
Central locations for the log analysis output that is hosted over HTTP.

Analysis output (reports, session transcripts, evidence files) is written to
a local directory (the "hosted root") and served over HTTP by the host that
runs the analysis. This module converts a local path under the hosted root to
the URL it is served at.

Settings (environment variables):
    OCSCI_LOG_ANALYSIS_HOSTED_ROOT  Local directory that is served over HTTP
                                    (default: ~/.ocs-ci/log_analysis/hosted)
    OCSCI_LOG_ANALYSIS_HOSTED_URL   Base URL the hosted root is served at.
                                    If unset, no URLs are produced.
    OCSCI_LOG_ANALYSIS_STATE_ROOT   Local directory for scanner state, lock, history
                                    and cache. It is not served over HTTP.
                                    (default: ~/.ocs-ci/log_analysis/state)
    OCSCI_LOG_ANALYSIS_LOGS_URL     Base URL of the Jenkins log server's
                                    artifacts (read-only), the parent of the
                                    per-cluster job directories.
"""

import os
from urllib.parse import quote

ENV_HOSTED_ROOT = "OCSCI_LOG_ANALYSIS_HOSTED_ROOT"
ENV_HOSTED_URL = "OCSCI_LOG_ANALYSIS_HOSTED_URL"
ENV_STATE_ROOT = "OCSCI_LOG_ANALYSIS_STATE_ROOT"
ENV_LOGS_URL = "OCSCI_LOG_ANALYSIS_LOGS_URL"
DEFAULT_HOSTED_ROOT = "~/.ocs-ci/log_analysis/hosted"
DEFAULT_STATE_ROOT = "~/.ocs-ci/log_analysis/state"
DEFAULT_LOGS_URL = (
    "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3."
    "itup.redhat.com/artifacts"
)


def hosted_root() -> str:
    """Return the local directory that is served over HTTP."""
    root = os.environ.get(ENV_HOSTED_ROOT) or DEFAULT_HOSTED_ROOT
    return os.path.abspath(os.path.expanduser(root))


def state_root() -> str:
    """Return the local directory for scanner state (not served over HTTP)."""
    root = os.environ.get(ENV_STATE_ROOT) or DEFAULT_STATE_ROOT
    return os.path.abspath(os.path.expanduser(root))


def claude_tmp_dir() -> str:
    """Return the local directory for Claude Code temp files (not served)."""
    return os.path.join(state_root(), "claude_tmp")


def hosted_base_url() -> str:
    """Return the base URL the hosted root is served at, or '' if not set."""
    return os.environ.get(ENV_HOSTED_URL, "").rstrip("/")


def logs_base_url() -> str:
    """Return the base URL of the log server's artifacts."""
    return (os.environ.get(ENV_LOGS_URL) or DEFAULT_LOGS_URL).rstrip("/")


def hosted_path_to_url(local_path: str) -> str:
    """
    Convert a local path under the hosted root to its HTTP URL.

    Args:
        local_path: Local file or directory path

    Returns:
        The URL, or '' if the path is empty, is outside the hosted root, or
        the hosted base URL is not configured.
    """
    base_url = hosted_base_url()
    if not local_path or not base_url:
        return ""

    root = hosted_root()
    path = os.path.abspath(os.path.expanduser(local_path))
    if path != root and not path.startswith(root + os.sep):
        return ""

    rel = os.path.relpath(path, root)
    if rel == ".":
        return base_url + "/"
    return f"{base_url}/{quote(rel.replace(os.sep, '/'), safe='/')}"
