"""
Report index for the hosted analysis reports.

Each report gets a ``report_meta_<n>.json`` next to it
(``<hosted root>/<cluster>/<run_id>/``), because a run can have several
reports. All of them are collected in
``<hosted root>/reports_index.json``, which the static page ``index.html``
loads to let people search for a report. The index can always be rebuilt from
the ``report_meta*.json`` files, so it never has to be parsed back from HTML.

Rebuild the index and install the page (optionally remove expired reports first):
    python -m ocs_ci.utility.log_analysis.reporting.index [--hosted-root DIR] [--retention-days N]
"""

import argparse
import fcntl
import glob
import json
import logging
import os
import re
import shutil
from collections import Counter
from datetime import datetime, timedelta, timezone

from ocs_ci.utility.log_analysis.locations import hosted_root

logger = logging.getLogger(__name__)

INDEX_NAME = "reports_index.json"
PAGE_NAME = "index.html"
META_GLOB = "report_meta*.json"
REPORT_GLOB = "ai_analysis_report*.html"
LOG_GLOB = "ai_analysis*.log"
# Not named *.html: MANIFEST.in excludes *.html from source distributions
PAGE_SOURCE = os.path.join(os.path.dirname(__file__), "static", PAGE_NAME + ".tmpl")

_REPORT_SUFFIX_RE = re.compile(r"ai_analysis_report_(.+)\.html$")

# Run directory names on the log server: 2026-12-15T07-43-55_24419
_BUILD_RE = re.compile(r"/\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}_(\d+)(?:/|$)")


def build_entry(run_analysis, output_path: str, source: str = "") -> dict:
    """Build the index entry for an analysed run.

    The cluster and run id are the two directories above the report, as
    written by the scanner (<hosted root>/<cluster>/<run_id>/<report>).

    Raises ValueError if the report is not at that place under the hosted root.
    """
    rel = os.path.relpath(os.path.abspath(output_path), hosted_root())
    parts = rel.split(os.sep)
    if len(parts) != 3 or parts[0] == "..":
        raise ValueError(
            f"{output_path} is not <hosted root>/<cluster>/<run_id>/<report>"
        )
    cluster, run_id, _ = parts

    meta = run_analysis.run_metadata
    build = _BUILD_RE.search(source or "")
    return {
        "cluster": cluster,
        "run_id": run_id,
        "build": build.group(1) if build else "",
        "run_date": meta.run_timestamp or "",
        "ocs_version": meta.ocs_build or meta.ocs_version or "",
        "ocp_version": meta.ocp_version or "",
        "platform": meta.platform or "",
        "total": run_analysis.total_tests,
        "failed": run_analysis.failed,
        "errors": run_analysis.error,
        "categories": dict(
            Counter(fa.category.value for fa in run_analysis.failure_analyses)
        ),
        "report": "/".join(parts),
        "analyzed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _meta_name(report: str) -> str:
    """Meta file name of a report: ai_analysis_report_<n>.html -> report_meta_<n>.json."""
    m = _REPORT_SUFFIX_RE.search(report)
    return f"report_meta_{m.group(1)}.json" if m else "report_meta.json"


def _write_json_atomic(path: str, data) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp, path)


def _read_index(index_path: str) -> list:
    try:
        with open(index_path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


VIEWER_SOURCE = os.path.join(os.path.dirname(__file__), "static", "validation_viewer.html")


def install_page(root: str) -> None:
    """Copy the search page and viewer to the hosted root if missing or outdated."""
    for src, name in [(PAGE_SOURCE, PAGE_NAME), (VIEWER_SOURCE, "validation_viewer.html")]:
        if not os.path.isfile(src):
            continue
        target = os.path.join(root, name)
        with open(src, "rb") as f:
            wanted = f.read()
        try:
            with open(target, "rb") as f:
                if f.read() == wanted:
                    continue
        except OSError:
            pass
        tmp = f"{target}.{os.getpid()}.tmp"
        shutil.copyfile(src, tmp)
        os.replace(tmp, target)


def update_index(root: str, entry: dict) -> None:
    """Write the entry's meta file and add it to the index.

    An entry for the same report replaces the earlier one. Several analyses
    may finish at the same time, so the index is updated under a lock and
    replaced atomically.
    """
    report_dir = os.path.join(root, os.path.dirname(entry["report"]))
    os.makedirs(report_dir, exist_ok=True)
    _write_json_atomic(os.path.join(report_dir, _meta_name(entry["report"])), entry)

    with open(os.path.join(root, f".{INDEX_NAME}.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        index_path = os.path.join(root, INDEX_NAME)
        entries = [
            e for e in _read_index(index_path) if e.get("report") != entry["report"]
        ]
        entries.append(entry)
        _write_json_atomic(index_path, entries)
    install_page(root)


def rebuild_index(root: str) -> int:
    """Rebuild the index from the report_meta*.json files. Returns the count."""
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, f".{INDEX_NAME}.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        entries = {}
        for path in sorted(glob.glob(os.path.join(root, "*", "*", META_GLOB))):
            try:
                with open(path) as f:
                    entry = json.load(f)
                report = entry["report"]
            except (OSError, ValueError, KeyError, TypeError) as e:
                logger.warning(f"Skipping unreadable {path}: {e}")
                continue
            if os.path.isfile(os.path.join(root, report)):
                entries[report] = entry
        _write_json_atomic(os.path.join(root, INDEX_NAME), list(entries.values()))
    install_page(root)
    return len(entries)


def _entry_date(report_dir: str) -> datetime:
    """Date a run directory is measured from, as a UTC datetime.

    This is the run date from the JUnit file (report_meta*.json). A directory
    without it (for example an analysis that failed) uses its modified time.
    """
    try:
        meta = sorted(glob.glob(os.path.join(report_dir, META_GLOB)))[0]
        with open(meta) as f:
            run_date = json.load(f).get("run_date", "")
        parsed = datetime.fromisoformat(run_date)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (IndexError, OSError, ValueError, AttributeError):
        return datetime.fromtimestamp(os.path.getmtime(report_dir), timezone.utc)


def _is_run_dir(path: str) -> bool:
    """Only directories this tool wrote are ever removed."""
    return os.path.isdir(path) and (
        bool(glob.glob(os.path.join(path, META_GLOB)))
        or bool(glob.glob(os.path.join(path, REPORT_GLOB)))
        or bool(glob.glob(os.path.join(path, LOG_GLOB)))
    )


def cleanup_expired(root: str, retention_days: int, now: datetime = None) -> int:
    """Remove hosted run directories older than retention_days.

    Age is measured from the run date, not from the analysis time. Removed
    runs are also taken out of the index, and empty cluster directories are
    removed. Returns the number of run directories removed.
    """
    if retention_days <= 0 or not os.path.isdir(root):
        return 0
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=retention_days)
    removed = []
    with open(os.path.join(root, f".{INDEX_NAME}.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for cluster in sorted(os.listdir(root)):
            cluster_dir = os.path.join(root, cluster)
            if cluster.startswith(".") or not os.path.isdir(cluster_dir):
                continue
            for run_id in sorted(os.listdir(cluster_dir)):
                run_dir = os.path.join(cluster_dir, run_id)
                if not _is_run_dir(run_dir) or _entry_date(run_dir) >= cutoff:
                    continue
                try:
                    shutil.rmtree(run_dir)
                except OSError as e:
                    logger.warning(f"Failed to remove {run_dir}: {e}")
                    continue
                removed.append(f"{cluster}/{run_id}/")
                logger.info(f"Removed expired report directory {run_dir}")
            try:
                os.rmdir(cluster_dir)  # only succeeds when empty
            except OSError:
                pass
        if removed:
            index_path = os.path.join(root, INDEX_NAME)
            entries = [
                e
                for e in _read_index(index_path)
                if not str(e.get("report", "")).startswith(tuple(removed))
            ]
            _write_json_atomic(index_path, entries)
    return len(removed)


def rebuild_cache_summary(sr: str, hr: str) -> int:
    """Build cache_hit_summary.json from all cache files in state_root.

    Writes the summary to hosted_root so the dashboard can fetch it.
    Returns the number of entries with at least one hit.
    """
    entries = []
    cache_base = os.path.join(sr, "cache_dir")
    if not os.path.isdir(cache_base):
        return 0

    bug_state = {}
    bug_state_path = os.path.join(sr, "bug_filing_state.json")
    if os.path.isfile(bug_state_path):
        try:
            with open(bug_state_path) as f:
                bug_state = json.load(f)
        except (json.JSONDecodeError, OSError):
            pass

    filed = bug_state.get("filed", {})
    rejected = bug_state.get("rejected", {})

    for version_dir in sorted(glob.glob(os.path.join(cache_base, "*_cache_dir"))):
        vdir_name = os.path.basename(version_dir).replace("_cache_dir", "")
        odf_version = vdir_name.replace("_", ".")
        for cache_file in sorted(glob.glob(os.path.join(version_dir, "*.json"))):
            try:
                with open(cache_file) as f:
                    data = json.load(f)
            except (json.JSONDecodeError, OSError):
                continue

            cache_key = os.path.splitext(os.path.basename(cache_file))[0]
            analysis = data.get("analysis", {})
            hit_count = data.get("hit_count", 0)
            hits = sorted(
                data.get("hits", []), key=lambda h: h.get("hit_at", "")
            )
            ts = data.get("timestamp", 0)

            jira_key = data.get("jira_key", "")
            status = ""
            if cache_key in filed:
                jira_key = jira_key or filed[cache_key].get("jira_key", "")
                dup = filed[cache_key].get("duplicate", False)
                status = "duplicate" if dup else "filed"
            elif cache_key in rejected:
                status = "rejected"
            elif data.get("bug_filing_rejected"):
                status = "rejected"

            entries.append(
                {
                    "cache_key": cache_key,
                    "test_name": data.get("test_name", ""),
                    "odf_version": odf_version,
                    "category": analysis.get("category", ""),
                    "confidence": analysis.get("confidence", 0),
                    "hit_count": hit_count,
                    "first_seen": (
                        hits[0].get("hit_at", "")
                        if hits
                        else (
                            datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
                            if ts
                            else ""
                        )
                    ),
                    "last_hit": hits[-1].get("hit_at", "") if hits else "",
                    "hits": hits,
                    "jira_key": jira_key,
                    "bug_filing_status": status,
                }
            )

    # Merge entries with same (test_name, odf_version, category)
    from collections import defaultdict

    groups = defaultdict(list)
    for e in entries:
        groups[(e["test_name"], e["odf_version"], e["category"])].append(e)

    merged = []
    for key, group in groups.items():
        if len(group) == 1:
            merged.append(group[0])
            continue
        # Pick highest confidence as canonical
        group.sort(key=lambda e: e.get("confidence", 0), reverse=True)
        canonical = dict(group[0])
        # Combine hits, dedup by run_id
        all_hits = []
        seen = set()
        for e in group:
            for h in e.get("hits", []):
                rid = h.get("run_id", "")
                if rid not in seen:
                    all_hits.append(h)
                    seen.add(rid)
        all_hits.sort(key=lambda h: h.get("hit_at", ""))
        canonical["hits"] = all_hits
        canonical["hit_count"] = len(all_hits)
        canonical["cache_keys"] = [e["cache_key"] for e in group]
        if all_hits:
            canonical["first_seen"] = all_hits[0].get("hit_at", "")
            canonical["last_hit"] = all_hits[-1].get("hit_at", "")
        # Keep jira_key if any entry has one
        for e in group:
            if e.get("jira_key"):
                canonical["jira_key"] = e["jira_key"]
                canonical["bug_filing_status"] = e.get("bug_filing_status", "")
                break
        merged.append(canonical)

    merged.sort(key=lambda e: e["hit_count"], reverse=True)
    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "entries": merged,
    }
    _write_json_atomic(os.path.join(hr, "cache_hit_summary.json"), summary)
    return sum(1 for e in merged if e["hit_count"] > 0)


def rebuild_bug_summary(sr: str, hr: str) -> None:
    """Build bug_filing_summary.json from bug_filing_state.json."""
    path = os.path.join(sr, "bug_filing_state.json")
    if not os.path.isfile(path):
        return
    try:
        with open(path) as f:
            state = json.load(f)
    except (json.JSONDecodeError, OSError):
        return

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "filed": list(state.get("filed", {}).values()),
        "rejected": list(state.get("rejected", {}).values()),
    }
    _write_json_atomic(os.path.join(hr, "bug_filing_summary.json"), summary)


def write_scanner_status(scanner_state: dict, hr: str, duration: float = 0) -> None:
    """Write scanner_status.json to the hosted root for the dashboard."""
    pending = scanner_state.get("pending", [])
    processed = scanner_state.get("processed", {})

    done = sum(1 for v in processed.values() if v.get("status") == "done")
    failed = sum(1 for v in processed.values() if v.get("status") == "failed")

    status = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "in_progress": [
            {
                "pid": e.get("pid"),
                "logs_dir": e.get("logs_dir", ""),
                "started_at": e.get("started_at", ""),
                "run_id": e.get("run_id", ""),
            }
            for e in scanner_state.get("in_progress", [])
        ],
        "long_run": scanner_state.get("long_run", []),
        "pending_count": len(pending),
        "oldest_pending": pending[0].get("logs_dir", "") if pending else "",
        "newest_pending": pending[-1].get("logs_dir", "") if pending else "",
        "processed_total": len(processed),
        "processed_done": done,
        "processed_failed": failed,
        "last_scan_duration_seconds": round(duration, 1),
    }
    _write_json_atomic(os.path.join(hr, "scanner_status.json"), status)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="rebuild-report-index",
        description="Rebuild reports_index.json and install index.html",
    )
    parser.add_argument(
        "--hosted-root",
        default=None,
        help="Hosted root directory (default: OCSCI_LOG_ANALYSIS_HOSTED_ROOT)",
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=0,
        help="First delete reports whose run date is older than N days (default: off)",
    )
    args = parser.parse_args(argv)
    root = os.path.abspath(args.hosted_root) if args.hosted_root else hosted_root()
    if args.retention_days > 0:
        print(f"Removed {cleanup_expired(root, args.retention_days)} expired report(s)")
    count = rebuild_index(root)
    print(f"Indexed {count} report(s) in {os.path.join(root, INDEX_NAME)}")


if __name__ == "__main__":
    main()
