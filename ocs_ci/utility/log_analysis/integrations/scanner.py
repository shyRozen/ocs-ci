"""
Periodic scanner for completed OCS-CI test runs with failures.

Scans the log server's artifacts URL (read-only, over HTTPS) for j-prefixed
job directories containing JUnit XML results with failures, and triggers log
analysis via the CLI for each unprocessed run. A local directory path can be
given as the scan base instead (for example a mounted copy of the logs).

Nothing is written to the log server. Reports, AI logs and session transcripts
go to <hosted root>/<cluster>/<run_id>/. State, lock, history and cache go to
the state root, which is not served over HTTP (see locations.py).

Designed to run as a cron job (crontab -e):
    OCSCI_LOG_ANALYSIS_HOSTED_ROOT=/srv/log_analysis/hosted
    OCSCI_LOG_ANALYSIS_STATE_ROOT=/srv/log_analysis/state
    CLAUDE_CODE_USE_VERTEX=1
    ANTHROPIC_VERTEX_PROJECT_ID=itpc-gcp-core-pe-eng-claude
    CLOUD_ML_REGION=global
    GOOGLE_APPLICATION_CREDENTIALS=/opt/claude/auth/gcp-auth.json
    PATH=/home/jenkins/.local/bin:/usr/local/bin:/usr/bin:/bin

    */5 * * * * cd /home/jenkins/ocs-ci-analysis/ocs-ci && /home/jenkins/ocs-ci-analysis/venv/bin/python -m ocs_ci.utility.log_analysis.integrations.scanner --ocs-ci-path /home/jenkins/ocs-ci-analysis/ocs-ci --no-git-pull >> /srv/log_analysis/state/scanner.log 2>&1
"""

import argparse
import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import unquote

import requests

from ocs_ci.utility.log_analysis.exceptions import ArtifactFetchError
from ocs_ci.utility.log_analysis.locations import (
    claude_tmp_dir,
    hosted_path_to_url,
    hosted_root,
    logs_base_url,
    state_root,
)
from ocs_ci.utility.log_analysis.parsers.artifact_fetcher import ArtifactFetcher
from ocs_ci.utility.log_analysis.reporting.index import cleanup_expired

log = logging.getLogger(__name__)

DEFAULT_SCAN_DIR = logs_base_url()
HTTP_TIMEOUT = 30
SCAN_THREADS = 16
DEFAULT_STATE_FILE = os.path.join(state_root(), "scanner_state.json")
DEFAULT_OCS_CI_PATH = "/opt/ocs-ci-analysis/ocs-ci"
DEFAULT_HISTORY_BASE = os.path.join(state_root(), "history_dir")
DEFAULT_CACHE_BASE = os.path.join(state_root(), "cache_dir")
DEFAULT_MAX_BUDGET = 2.00
DEFAULT_MAX_FAILURES = 70
DEFAULT_MAX_AGE_DAYS = 7
DEFAULT_RETENTION_DAYS = 90
DEFAULT_MAX_RUNS_PER_CYCLE = 5
DEFAULT_PARALLEL = 3
DEFAULT_LONG_RUN_HOURS = 3
# Cache records effectively never expire (100 years, in hours)
CACHE_TTL_HOURS = 876000
DEFAULT_LOCK_FILE = os.path.join(state_root(), "scanner.lock")
DEFAULT_VERSION_FALLBACK = "4_21"
# Claude Code working files (CLAUDE_CODE_TMPDIR): files older than this are
# removed, and the oldest ones go first when the directory grows over the cap
CLAUDE_TMP_MAX_AGE_HOURS = 24
CLAUDE_TMP_MAX_BYTES = 5 * 1024**3
# Files younger than this are never removed (a worker may still use them)
CLAUDE_TMP_MIN_AGE_SECONDS = 3600

# Directories to scan: j+digit, j-mdr, j-rdr, or containing "anyz" or "anz"
_SCAN_DIR_RE = re.compile(r"^j\d|^j-[mr]dr|anyz|anz", re.IGNORECASE)
# Regex to detect failures/errors in JUnit XML without full parsing
_FAILURES_RE = re.compile(r'failures="(\d+)"')
_ERRORS_RE = re.compile(r'errors="(\d+)"')
# Run directory names look like 2026-12-15T07-43-55_24419 (timestamp_build)
_RUN_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})_\d+$")
# Same timestamp inside a longer path (logs_dir)
_DIR_TIMESTAMP_RE = re.compile(r"/(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})_\d+(?:/|$)")
# Extract rp_ocs_build property value
_OCS_BUILD_RE = re.compile(
    r'<property\s+name="rp_ocs_build"\s+value="([^"]*)"', re.IGNORECASE
)
# Extract run_id property value
_RUN_ID_RE = re.compile(r'<property\s+name="run_id"\s+value="([^"]*)"', re.IGNORECASE)


def load_state(state_file: str) -> dict:
    """Load the scanner state file."""
    if os.path.exists(state_file):
        with open(state_file) as f:
            state = json.load(f)
        if "pending" not in state:
            state["pending"] = []
        if "in_progress" not in state:
            state["in_progress"] = []
        if "long_run" not in state:
            state["long_run"] = []
        return state
    return {"processed": {}, "pending": [], "in_progress": [], "long_run": []}


def save_state(state_file: str, state: dict):
    """Save the scanner state file atomically."""
    os.makedirs(os.path.dirname(state_file), exist_ok=True)
    tmp = state_file + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, state_file)


_http = requests.Session()


def _is_url(path: str) -> bool:
    return path.startswith(("http://", "https://"))


def _read_head(path: str, size: int) -> str:
    """Read the first `size` bytes of a local file or a URL as text.

    URLs are read with a ranged GET and only the first chunk is consumed.
    Raises OSError (requests exceptions are OSError subclasses) on failure.
    """
    if not _is_url(path):
        with open(path) as f:
            return f.read(size)
    with _http.get(
        path,
        headers={"Range": f"bytes=0-{size - 1}"},
        stream=True,
        timeout=HTTP_TIMEOUT,
    ) as resp:
        resp.raise_for_status()
        data = next(resp.iter_content(size), b"")
    return data[:size].decode("utf-8", errors="replace")


def _file_exists(path: str) -> bool:
    """Check that a local file or URL exists."""
    if not _is_url(path):
        return os.path.isfile(path)
    try:
        return _http.head(path, timeout=HTTP_TIMEOUT, allow_redirects=True).ok
    except requests.RequestException:
        return False


def _list_entries(fetcher: ArtifactFetcher, path: str) -> list[tuple[str, str, bool]]:
    """List a directory (local or URL) as (name, path, is_dir) tuples.

    Returns an empty list if the directory cannot be listed.
    """
    try:
        items = fetcher.list_dir(path)
    except (ArtifactFetchError, OSError) as e:
        log.debug(f"Cannot list {path}: {e}")
        return []
    entries = []
    for item in items:
        child = item.rstrip("/")
        is_dir = item.endswith("/") if _is_url(item) else os.path.isdir(item)
        entries.append((unquote(os.path.basename(child)), child, is_dir))
    return entries


def has_failures(xml_path: str) -> bool:
    """Quick check if a JUnit XML has failures or errors > 0.

    Reads only the first 4KB (the <testsuite> header) to avoid
    parsing the entire file.
    """
    try:
        header = _read_head(xml_path, 4096)
    except OSError:
        return False

    for match in _FAILURES_RE.finditer(header):
        if int(match.group(1)) > 0:
            return True
    for match in _ERRORS_RE.finditer(header):
        if int(match.group(1)) > 0:
            return True
    return False


def detect_odf_version(xml_path: str) -> str:
    """Extract ODF version from rp_ocs_build in JUnit XML properties.

    Returns version string like '4_17' for use in directory names.
    Falls back to DEFAULT_VERSION_FALLBACK if not found.
    """
    try:
        # Properties are near the top; read enough to find them
        content = _read_head(xml_path, 8192)
    except OSError:
        return DEFAULT_VERSION_FALLBACK

    match = _OCS_BUILD_RE.search(content)
    if not match:
        return DEFAULT_VERSION_FALLBACK

    build_str = match.group(1)  # e.g. "4.17.0-85"
    parts = build_str.split(".")
    if len(parts) >= 2:
        return f"{parts[0]}_{parts[1]}"

    return DEFAULT_VERSION_FALLBACK


def _safe_name(value: str) -> str:
    """Make a value from the logs or the JUnit XML safe as one path component."""
    return re.sub(r"[^\w.\-]", "_", value).strip(".") or "unknown"


def detect_run_id(xml_path: str) -> str:
    """Extract the run id from the run_id property in the JUnit XML.

    Falls back to the numeric suffix of the XML file name. The result is safe
    to use as a directory name.
    """
    try:
        match = _RUN_ID_RE.search(_read_head(xml_path, 8192))
    except OSError:
        match = None
    if match and match.group(1):
        return _safe_name(match.group(1))
    return _safe_name(_xml_suffix(xml_path).lstrip("_"))


def _get_run_sort_key(run: dict) -> str:
    """Extract timestamp from logs_dir path for oldest-first sorting.

    Parses timestamps like '2026-12-15T07-43-55' from run directory names.
    Falls back to '0' so runs without timestamps sort first.
    """
    match = _DIR_TIMESTAMP_RE.search(run["logs_dir"])
    return match.group(1) if match else "0"


def _run_dir_epoch(timestamp: str) -> float:
    """Convert a run directory timestamp (taken as UTC) to epoch seconds."""
    return (
        datetime.strptime(timestamp, "%Y-%m-%dT%H-%M-%S")
        .replace(tzinfo=timezone.utc)
        .timestamp()
    )


def find_runs_to_analyze(
    scan_dir: str, state: dict, max_age_days: int = 0
) -> list[dict]:
    """Scan for completed test runs with failures that haven't been processed.

    scan_dir is the artifacts URL (or a local directory with the same layout):
        scan_dir/j-*/YYYY-MM-DDTHH-MM-SS_BUILD/logs/test_results_*.xml

    Each XML file with failures becomes a separate entry.
    Returns list of dicts with keys: logs_dir, xml_path, version
    """
    runs = []
    processed = state.get("processed", {})
    pending_xmls = {r["xml_path"] for r in state.get("pending", [])}
    in_progress_xmls = {r["xml_path"] for r in state.get("in_progress", [])}
    cutoff_time = 0.0
    if max_age_days > 0:
        cutoff_time = time.time() - (max_age_days * 86400)

    fetcher = ArtifactFetcher(scan_dir)
    try:
        top_entries = fetcher.list_dir(scan_dir)
    except (ArtifactFetchError, OSError) as e:
        log.error(f"Cannot list scan directory {scan_dir}: {e}")
        return runs

    def scan_cluster(cluster_path: str) -> list[dict]:
        cluster_runs = []
        for run_dir_name, run_path, is_dir in _list_entries(fetcher, cluster_path):
            run_match = _RUN_DIR_RE.match(run_dir_name)
            if not is_dir or not run_match:
                continue

            # Skip old runs (age is taken from the run directory name)
            if cutoff_time > 0 and _run_dir_epoch(run_match.group(1)) < cutoff_time:
                continue

            logs_dir = run_path + "/logs"

            # Find all test_results XML files
            for xml_path in _find_all_xmls(logs_dir, fetcher):
                # Already processed or pending?
                if (
                    xml_path in processed
                    or xml_path in pending_xmls
                    or xml_path in in_progress_xmls
                ):
                    continue

                if not has_failures(xml_path):
                    continue

                cluster_runs.append(
                    {
                        "logs_dir": logs_dir,
                        "xml_path": xml_path,
                        "version": detect_odf_version(xml_path),
                        "run_id": detect_run_id(xml_path),
                    }
                )
        return cluster_runs

    cluster_paths = [
        entry.rstrip("/")
        for entry in top_entries
        if _SCAN_DIR_RE.search(unquote(os.path.basename(entry.rstrip("/"))))
    ]
    # Listings are independent HTTP requests, so scan the jobs in parallel
    with ThreadPoolExecutor(max_workers=SCAN_THREADS) as pool:
        for cluster_runs in pool.map(scan_cluster, cluster_paths):
            runs.extend(cluster_runs)

    return runs


def _find_all_xmls(logs_dir: str, fetcher: ArtifactFetcher) -> list[str]:
    """Find all *test_results_*.xml files in a logs directory.

    Matches both test_results_*.xml and upgrade_test_results_*.xml.
    Returns file paths (URLs for a remote logs directory), sorted by name.
    """
    candidates = [
        (name, path)
        for name, path, is_dir in _list_entries(fetcher, logs_dir)
        if not is_dir and "test_results" in name and name.endswith(".xml")
    ]
    return [path for _, path in sorted(candidates)]


def _xml_suffix(xml_path: str) -> str:
    """Extract suffix from XML filename for use in output naming.

    e.g. test_results_1774030457.xml -> _1774030457
         upgrade_test_results_1774030457.xml -> _upgrade_1774030457
    """
    basename = os.path.basename(xml_path)
    stem = basename.removesuffix(".xml")
    # Extract the numeric ID after the last underscore in test_results names
    idx = stem.find("test_results")
    if idx >= 0:
        prefix = stem[:idx].rstrip("_")  # e.g. "upgrade" or ""
        after = stem[idx + len("test_results") :]  # e.g. "_1774030457"
        if prefix:
            return f"_{prefix}{after}"
        return after
    return f"_{stem}"


def git_pull(ocs_ci_path: str):
    """Update the persistent ocs-ci clone."""
    log.info(f"Updating ocs-ci clone at {ocs_ci_path}")
    try:
        result = subprocess.run(
            ["git", "pull", "--ff-only"],
            cwd=ocs_ci_path,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            log.warning(f"git pull failed: {result.stderr.strip()}")
        else:
            log.info(f"git pull: {result.stdout.strip()}")
    except subprocess.TimeoutExpired:
        log.warning("git pull timed out")
    except FileNotFoundError:
        log.warning(f"ocs-ci path does not exist: {ocs_ci_path}")


def _output_paths(run: dict) -> tuple[str, str, str, str]:
    """Return (output_dir, report_path, log_path, sessions_dir) for a run.

    Output goes to <hosted root>/<cluster>/<run_id>/, never to the log server.
    <cluster> is the job directory name in the logs location, which is
    <scan base>/<cluster>/<run directory>/logs. File names carry the number from the
    JUnit XML file name: ai_analysis_report_<n>.html and ai_analysis_<n>.log
    (upgrade runs: ..._upgrade_<n>...).
    """
    suffix = _xml_suffix(run["xml_path"])
    cluster = _safe_name(unquote(run["logs_dir"].rstrip("/").split("/")[-3]))
    output_dir = os.path.join(hosted_root(), cluster, run["run_id"])
    return (
        output_dir,
        os.path.join(output_dir, f"ai_analysis_report{suffix}.html"),
        os.path.join(output_dir, f"ai_analysis{suffix}.log"),
        os.path.join(output_dir, "sessions"),
    )


def _build_analysis_cmd(run: dict, args) -> tuple[list[str], str]:
    """Build the CLI command for a run. Returns (cmd, output_path)."""
    logs_dir = run["logs_dir"]
    xml_path = run["xml_path"]
    version = run["version"]

    history_dir = os.path.join(args.history_base, f"{version}_history_dir")
    cache_dir = os.path.join(args.cache_base, f"{version}_cache_dir")
    output_dir, output_path, _, sessions_dir = _output_paths(run)

    cmd = [
        sys.executable,
        "-m",
        "ocs_ci.utility.log_analysis.cli",
        logs_dir,
        "--junit-xml",
        xml_path,
        "--model",
        "sonnet",
        "--record-history",
        "-v",
        "-f",
        "html",
        "-o",
        output_path,
        "--json-output",
        os.path.splitext(output_path)[0] + ".json",
        "--history-dir",
        history_dir,
        "--cache-dir",
        cache_dir,
        "--cache-ttl",
        str(CACHE_TTL_HOURS),
        "--sessions-dir",
        sessions_dir,
        "--evidence-dir",
        os.path.join(output_dir, "evidence"),
        "--update-index",
        "--max-budget-usd",
        str(args.max_budget),
        "--max-failures",
        str(args.max_failures),
    ]

    if args.jira_config:
        cmd.extend(["--jira-config", args.jira_config])

    return cmd, output_path


def _log_process_result(proc, run: dict, output_path: str, log_path: str):
    """Log the result of a completed analysis subprocess."""
    logs_dir = run["logs_dir"]
    if proc.returncode == 0:
        log.info(f"  Analysis complete: {output_path} (log: {log_path})")
    else:
        log.error(
            f"  [{logs_dir}] Analysis failed (exit {proc.returncode}), see {log_path}"
        )


def _file_bugs_for_completed(completed_entries: list, args):
    """Run bug filing for each successfully completed run."""
    from ocs_ci.utility.log_analysis.integrations.bug_filer import BugFiler

    filer = BugFiler(
        jira_config_path=args.jira_config,
        hosted_root=hosted_root(),
        hosted_url=os.environ.get("OCSCI_LOG_ANALYSIS_HOSTED_URL", ""),
        state_dir=state_root(),
        dry_run=getattr(args, "bug_filing_dry_run", False),
        min_hits=getattr(args, "bug_filing_min_hits", 2),
    )

    for entry in completed_entries:
        output_path = entry.get("output_path", "")
        json_path = os.path.splitext(output_path)[0] + ".json"
        if not os.path.isfile(json_path):
            continue
        try:
            result = filer.process_run(json_path)
            if result["filed"]:
                log.info(
                    f"  Bug filing: filed {', '.join(result['filed'])} "
                    f"for {entry.get('logs_dir', '')}"
                )
            if result["duplicates"]:
                log.info(
                    f"  Bug filing: duplicates {', '.join(result['duplicates'])} "
                    f"for {entry.get('logs_dir', '')}"
                )
            if result["rejected"]:
                log.info(
                    f"  Bug filing: {result['rejected']} rejected "
                    f"for {entry.get('logs_dir', '')}"
                )
        except Exception as e:
            log.error(f"  Bug filing failed for {entry.get('logs_dir', '')}: {e}")


def _is_pid_alive(pid: int) -> bool:
    """Check if a process with the given PID is still running."""
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _reap_workers(
    state: dict, now_str: str, long_run_hours: float = DEFAULT_LONG_RUN_HOURS
):
    """Check in_progress workers: reap dead ones, flag long-running ones.

    - Dead PIDs: moved from in_progress to processed (status based on output file).
    - Workers running > long_run_hours: added to long_run list (stay in in_progress).

    Returns list of successfully completed entries (for bug filing) and total reaped count.
    """
    reaped = []
    reaped_count = 0
    still_active = []
    long_run_xmls = {r["xml_path"] for r in state.get("long_run", [])}

    for entry in state.get("in_progress", []):
        pid = entry.get("pid")
        if pid is None or not _is_pid_alive(pid):
            # Worker finished or crashed — move to processed
            xml_path = entry["xml_path"]
            output_path = entry.get("output_path", "")
            success = os.path.isfile(output_path) if output_path else False
            state["processed"][xml_path] = {
                "timestamp": now_str,
                "status": "done" if success else "failed",
                "version": entry.get("version", ""),
                "logs_dir": entry.get("logs_dir", ""),
            }
            # Also remove from long_run if present
            state["long_run"] = [
                r for r in state.get("long_run", []) if r["xml_path"] != xml_path
            ]
            status = "done" if success else "failed"
            log.info(
                f"  Worker PID {pid} finished ({status}): "
                f"{entry.get('logs_dir', '')}"
            )
            if success:
                reaped.append(entry)
            reaped_count += 1
        else:
            still_active.append(entry)

    state["in_progress"] = still_active

    # Flag long-running workers
    for entry in state["in_progress"]:
        started = entry.get("started_at", "")
        if not started or entry["xml_path"] in long_run_xmls:
            continue
        try:
            started_dt = datetime.fromisoformat(started)
            elapsed_hours = (
                datetime.now().astimezone() - started_dt
            ).total_seconds() / 3600
            if elapsed_hours >= long_run_hours:
                state["long_run"].append(
                    {
                        "xml_path": entry["xml_path"],
                        "logs_dir": entry.get("logs_dir", ""),
                        "pid": entry.get("pid"),
                        "started_at": started,
                        "flagged_at": now_str,
                    }
                )
                log.info(
                    f"  Worker PID {entry.get('pid')} flagged as long_run "
                    f"({elapsed_hours:.1f}h): {entry.get('logs_dir', '')}"
                )
        except (ValueError, TypeError):
            pass

    return reaped, reaped_count


def cleanup_claude_tmp(
    root: str,
    max_age_hours: float = CLAUDE_TMP_MAX_AGE_HOURS,
    max_bytes: int = CLAUDE_TMP_MAX_BYTES,
    min_age_seconds: float = CLAUDE_TMP_MIN_AGE_SECONDS,
    now: float = None,
) -> int:
    """Remove leftover Claude Code working files under root.

    Removes files older than max_age_hours. If the rest is still larger than
    max_bytes, removes the oldest files until it fits. Files younger than
    min_age_seconds are kept. Empty directories are removed. root itself is
    kept. Returns the number of files removed.
    """
    if not os.path.isdir(root):
        return 0
    now = time.time() if now is None else now
    files = []
    for dirpath, _, names in os.walk(root):
        for name in names:
            path = os.path.join(dirpath, name)
            try:
                st = os.lstat(path)
            except OSError:
                continue
            files.append((st.st_mtime, st.st_size, path))
    files.sort()

    total = sum(size for _, size, _ in files)
    removed = 0
    for mtime, size, path in files:
        age = now - mtime
        if age < min_age_seconds:
            break
        if age <= max_age_hours * 3600 and total <= max_bytes:
            break
        try:
            os.remove(path)
        except OSError:
            continue
        total -= size
        removed += 1

    # Remove old directories that are now empty (deepest first)
    for dirpath, _, _ in os.walk(root, topdown=False):
        if dirpath == root:
            continue
        try:
            if now - os.stat(dirpath).st_mtime >= min_age_seconds:
                os.rmdir(dirpath)
        except OSError:
            pass
    return removed


def _backup_state(state_file: str, max_backups: int = 7):
    """Create a daily backup of the state file.

    Backs up to a backup_scanner_state/ directory next to the state file.
    Skips if today's backup already exists. Removes backups older than max_backups days.
    """
    import shutil

    if not os.path.exists(state_file):
        return

    backup_dir = os.path.join(os.path.dirname(state_file), "backup_scanner_state")
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    backup_path = os.path.join(backup_dir, f"scanner_state.json.{today}")

    if os.path.exists(backup_path):
        return

    try:
        os.makedirs(backup_dir, exist_ok=True)
        shutil.copy2(state_file, backup_path)
        log.info(f"State backup created: {backup_path}")

        # Clean old backups
        for f in os.listdir(backup_dir):
            fp = os.path.join(backup_dir, f)
            if os.path.isfile(fp) and f.startswith("scanner_state.json."):
                age_days = (time.time() - os.path.getmtime(fp)) / 86400
                if age_days > max_backups:
                    os.remove(fp)
                    log.info(f"Removed old backup: {f}")
    except OSError as e:
        log.warning(f"State backup failed: {e}")


def scan(args):
    """Main scan cycle.

    Non-blocking architecture:
    - Reap dead workers from in_progress (move to processed)
    - Flag workers exceeding long_run threshold
    - Discover new runs and merge into pending
    - Launch new workers up to available slots (parallel - in_progress)
    - Save state and exit immediately (don't wait for workers)
    """
    _scan_start_time = time.monotonic()
    now = datetime.now().astimezone().isoformat()

    # Step 0: Daily state backup
    _backup_state(args.state_file)

    # Remove hosted reports older than the retention period (from the run date)
    if not args.dry_run:
        removed = cleanup_expired(hosted_root(), args.retention_days)
        if removed:
            log.info(f"Removed {removed} expired report directory(ies)")

    # Remove leftover Claude Code working files
    if not args.dry_run:
        removed = cleanup_claude_tmp(claude_tmp_dir())
        if removed:
            log.info(f"Removed {removed} leftover Claude Code temp file(s)")

    # Step 1: Update ocs-ci clone
    if not args.no_git_pull:
        git_pull(args.ocs_ci_path)

    # Step 2: Load state and reap finished workers
    state = load_state(args.state_file)
    completed_entries, reaped_count = _reap_workers(state, now, args.long_run_hours)
    if reaped_count:
        log.info(f"Reaped {reaped_count} finished worker(s)")

    # Step 2b: Bug filing for completed runs
    if (
        completed_entries
        and not args.no_bug_filing
        and args.jira_config
        and not args.dry_run
    ):
        _file_bugs_for_completed(completed_entries, args)

    active_count = len(state["in_progress"])
    long_run_count = len(state.get("long_run", []))
    if active_count:
        log.info(
            f"Active workers: {active_count}"
            + (f" ({long_run_count} long_run)" if long_run_count else "")
        )

    # Step 3: Discover new runs and merge into pending queue
    # Also exclude in_progress XMLs from discovery
    in_progress_xmls = {r["xml_path"] for r in state["in_progress"]}
    new_runs = find_runs_to_analyze(
        args.scan_dir, state, max_age_days=args.max_age_days
    )
    # Filter out any runs already in_progress
    new_runs = [r for r in new_runs if r["xml_path"] not in in_progress_xmls]

    # Drop pending entries whose XML files no longer exist
    valid_pending = [r for r in state["pending"] if _file_exists(r["xml_path"])]
    if len(valid_pending) < len(state["pending"]):
        dropped = len(state["pending"]) - len(valid_pending)
        log.info(
            f"Dropped {dropped} pending entry(ies) whose XML files no longer exist"
        )

    # Merge new discoveries into pending
    if new_runs:
        log.info(f"Discovered {len(new_runs)} new run(s) with failures")
        valid_pending.extend(new_runs)

    # Sort oldest first by timestamp in directory name
    valid_pending.sort(key=_get_run_sort_key)
    state["pending"] = valid_pending
    save_state(args.state_file, state)

    if args.dry_run:
        if active_count:
            print(f"\nActive workers: {active_count}")
            for entry in state["in_progress"]:
                is_long = entry["xml_path"] in {
                    r["xml_path"] for r in state.get("long_run", [])
                }
                flag = " [LONG_RUN]" if is_long else ""
                print(f"  PID {entry.get('pid')}: {entry.get('logs_dir', '')}{flag}")
        if valid_pending:
            print(f"\nPending: {len(valid_pending)}")
            for run in valid_pending:
                version = run["version"]
                history_dir = os.path.join(args.history_base, f"{version}_history_dir")
                cache_dir = os.path.join(args.cache_base, f"{version}_cache_dir")
                output_dir, report_path, _, sessions_dir = _output_paths(run)
                print(f"  {run['logs_dir']}")
                print(f"    XML:           {os.path.basename(run['xml_path'])}")
                print(f"    ODF version:   {version}")
                print(f"    run id:        {run['run_id']}")
                print(f"    output-dir:    {output_dir}")
                print(f"    report URL:    {hosted_path_to_url(report_path) or '-'}")
                print(f"    history-dir:   {history_dir}")
                print(f"    cache-dir:     {cache_dir}")
                print(f"    sessions-dir:  {sessions_dir}")
        else:
            print("\nNo pending runs")
        return

    # Step 4: Launch workers up to available slots
    parallel = max(1, args.parallel)
    available_slots = parallel - active_count
    if available_slots <= 0:
        log.info(
            f"All {parallel} worker slots occupied, " f"{len(valid_pending)} pending"
        )
        return

    if not valid_pending:
        if not active_count:
            log.info("No pending runs to analyze")
        return

    log.info(f"{len(valid_pending)} pending run(s) in queue")

    # Respect max_runs_per_cycle as a limit on NEW launches this cycle
    limit = args.max_runs_per_cycle
    to_launch = min(available_slots, len(valid_pending))
    if limit > 0:
        to_launch = min(to_launch, limit)

    launched = 0
    for run in valid_pending[:to_launch]:
        cmd, output_path = _build_analysis_cmd(run, args)
        output_dir, _, log_path, _ = _output_paths(run)
        xml_name = os.path.basename(run["xml_path"])
        log.info(
            f"Launching [{launched + 1}/{to_launch}]: "
            f"{run['logs_dir']} [{xml_name}] (ODF {run['version']})"
        )
        log.info(f"  Live log: {log_path}")
        log.info(f"  Report URL: {hosted_path_to_url(output_path) or output_path}")
        os.makedirs(output_dir, exist_ok=True)
        # Claude Code temp files go to the state root, not to /tmp (often a
        # small RAM disk). A setting made by the user is kept.
        env = dict(os.environ)
        env.setdefault("CLAUDE_CODE_TMPDIR", claude_tmp_dir())
        os.makedirs(env["CLAUDE_CODE_TMPDIR"], exist_ok=True)
        log_fd = open(log_path, "w")
        proc = subprocess.Popen(
            cmd,
            cwd=args.ocs_ci_path,
            env=env,
            stdout=log_fd,
            stderr=log_fd,
            start_new_session=True,  # Detach from scanner process
        )
        log_fd.close()  # Scanner doesn't need the fd, worker owns it

        # Add to in_progress with PID and start time
        state["in_progress"].append(
            {
                "logs_dir": run["logs_dir"],
                "xml_path": run["xml_path"],
                "version": run["version"],
                "pid": proc.pid,
                "started_at": now,
                "output_path": output_path,
            }
        )
        # Remove from pending
        state["pending"] = [
            r for r in state["pending"] if r["xml_path"] != run["xml_path"]
        ]
        launched += 1

    save_state(args.state_file, state)
    remaining = len(state["pending"])
    total_active = len(state["in_progress"])
    log.info(
        f"Launched {launched} worker(s), " f"{total_active} active, {remaining} pending"
    )

    # Write dashboard data files
    if not args.dry_run:
        try:
            from ocs_ci.utility.log_analysis.reporting.index import (
                rebuild_cache_summary,
                rebuild_bug_summary,
                write_scanner_status,
            )

            hr = hosted_root()
            sr = state_root()
            scan_elapsed = time.monotonic() - _scan_start_time
            write_scanner_status(state, hr, scan_elapsed)
            rebuild_cache_summary(sr, hr)
            rebuild_bug_summary(sr, hr)
        except Exception as e:
            log.debug(f"Dashboard data generation failed (non-fatal): {e}")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="scanner",
        description="Periodic scanner for OCS-CI test runs with failures",
    )
    parser.add_argument(
        "--scan-dir",
        default=DEFAULT_SCAN_DIR,
        help=(
            "Log server artifacts URL (or a local directory) to scan "
            f"(default: {DEFAULT_SCAN_DIR}; env OCSCI_LOG_ANALYSIS_LOGS_URL)"
        ),
    )
    parser.add_argument(
        "--state-file",
        default=DEFAULT_STATE_FILE,
        help=f"Path to state JSON (default: {DEFAULT_STATE_FILE})",
    )
    parser.add_argument(
        "--ocs-ci-path",
        default=DEFAULT_OCS_CI_PATH,
        help=f"Path to persistent ocs-ci clone (default: {DEFAULT_OCS_CI_PATH})",
    )
    parser.add_argument(
        "--history-base",
        default=DEFAULT_HISTORY_BASE,
        help=f"Base dir for version-specific history (default: {DEFAULT_HISTORY_BASE})",
    )
    parser.add_argument(
        "--cache-base",
        default=DEFAULT_CACHE_BASE,
        help=f"Base dir for version-specific cache (default: {DEFAULT_CACHE_BASE})",
    )
    parser.add_argument(
        "--max-age-days",
        type=int,
        default=DEFAULT_MAX_AGE_DAYS,
        help=f"Only process runs newer than N days (0=no limit, default: {DEFAULT_MAX_AGE_DAYS})",
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=DEFAULT_RETENTION_DAYS,
        help=(
            "Delete hosted reports whose run date is older than N days "
            f"(0=keep forever, default: {DEFAULT_RETENTION_DAYS})"
        ),
    )
    parser.add_argument(
        "--max-runs-per-cycle",
        type=int,
        default=DEFAULT_MAX_RUNS_PER_CYCLE,
        help=f"Max runs to analyze per cycle (0=no limit, default: {DEFAULT_MAX_RUNS_PER_CYCLE})",
    )
    parser.add_argument(
        "--parallel",
        type=int,
        default=DEFAULT_PARALLEL,
        help=f"Number of parallel analysis runs (default: {DEFAULT_PARALLEL})",
    )
    parser.add_argument(
        "--lock-file",
        default=DEFAULT_LOCK_FILE,
        help=f"Lock file to prevent concurrent runs (default: {DEFAULT_LOCK_FILE})",
    )
    parser.add_argument(
        "--jira-config",
        default=None,
        help="Path to Jira INI config file (passed through to analyze-logs)",
    )
    parser.add_argument(
        "--max-budget",
        type=float,
        default=DEFAULT_MAX_BUDGET,
        help=f"Max spend per analysis in USD (default: {DEFAULT_MAX_BUDGET})",
    )
    parser.add_argument(
        "--max-failures",
        type=int,
        default=DEFAULT_MAX_FAILURES,
        help=f"Max failures to analyze per run (default: {DEFAULT_MAX_FAILURES})",
    )
    parser.add_argument(
        "--long-run-hours",
        type=float,
        default=DEFAULT_LONG_RUN_HOURS,
        help=f"Hours before flagging a worker as long_run (default: {DEFAULT_LONG_RUN_HOURS})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List what would be analyzed without running",
    )
    parser.add_argument(
        "--no-bug-filing",
        action="store_true",
        help="Disable automatic DFBUGS filing for product_bug classifications",
    )
    parser.add_argument(
        "--bug-filing-dry-run",
        action="store_true",
        help="Run bug validation but don't actually create Jira issues",
    )
    parser.add_argument(
        "--bug-filing-min-hits",
        type=int,
        default=2,
        help="Min times a failure must be seen before filing a bug (default: 2)",
    )
    parser.add_argument(
        "--no-git-pull",
        action="store_true",
        help="Skip the git pull step (useful for development)",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable verbose (DEBUG) logging",
    )

    args = parser.parse_args(argv)

    log_level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    log.info(f"Scanner starting at {datetime.now().astimezone().isoformat()}")
    start = time.monotonic()

    # Acquire exclusive lock to prevent concurrent scanner instances
    os.makedirs(os.path.dirname(args.lock_file), exist_ok=True)
    lock_fd = open(args.lock_file, "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("Another scanner instance is running, exiting")
        lock_fd.close()
        sys.exit(0)

    try:
        lock_fd.write(f"{os.getpid()}\n")
        lock_fd.flush()
        scan(args)
    except Exception:
        log.exception("Scanner failed")
        sys.exit(1)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()
        elapsed = time.monotonic() - start
        log.info(f"Scanner finished in {elapsed:.1f}s")


if __name__ == "__main__":
    main()
