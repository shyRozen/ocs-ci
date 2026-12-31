"""
Backfill cache hit tracking from existing JSON reports.

Scans JSON reports under the hosted root, finds cache-hit failures,
and records each hit in the authoritative cache file. Also writes
cache_hit_summary.json for the dashboard.

Usage:
    python -m ocs_ci.utility.log_analysis.scripts.backfill_cache_hits \
        --hosted-root /srv/log_analysis/hosted \
        --state-root /srv/log_analysis/state \
        --months 3
"""

import argparse
import glob
import json
import logging
import os
import time
from datetime import datetime, timezone

log = logging.getLogger(__name__)


def backfill(hosted_root: str, state_root: str, months: int = 3) -> dict:
    """Scan JSON reports and backfill cache hit records.

    Strategy: collect all cache_file references across reports, grouped
    by cache key. For each key referenced by multiple reports, the first
    (oldest) is the original classification and each subsequent reference
    is a cache hit.

    Returns dict with counts: reports_scanned, hits_recorded, already_present.
    """
    from collections import defaultdict

    cutoff = time.time() - (months * 30 * 86400)
    result = {"reports_scanned": 0, "hits_recorded": 0, "already_present": 0}

    pattern = os.path.join(hosted_root, "*", "*", "ai_analysis_report*.json")
    report_files = sorted(glob.glob(pattern))

    # Pass 1: collect all cache_file references
    cache_refs = defaultdict(list)

    for report_path in report_files:
        try:
            mtime = os.path.getmtime(report_path)
            if mtime < cutoff:
                continue
            with open(report_path) as f:
                report = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue

        result["reports_scanned"] += 1
        run_metadata = report.get("run_metadata", {})
        run_id = run_metadata.get("run_id", "")
        jenkins_url = run_metadata.get("jenkins_url", "")
        report_ts = report.get("timestamp", "")

        # Derive HTML report URL (relative to hosted root)
        html_rel = ""
        if hosted_root in report_path:
            html_rel = os.path.relpath(report_path, hosted_root)
            html_rel = html_rel.replace(".json", ".html")

        ocs_version = run_metadata.get("ocs_version", "")
        vparts = ocs_version.split(".")
        version_key = vparts[0] + "_" + vparts[1] if len(vparts) >= 2 else ""

        for idx, fa in enumerate(report.get("failure_analyses", []), 1):
            cache_file_url = fa.get("cache_file", "")
            if not cache_file_url:
                continue
            cache_key = os.path.splitext(os.path.basename(cache_file_url))[0]
            test_name = fa.get("test_name", "")
            cache_refs[(cache_key, version_key)].append(
                {
                    "run_id": run_id,
                    "jenkins_url": jenkins_url,
                    "timestamp": report_ts,
                    "report_url": html_rel,
                    "test_name": test_name,
                    "failure_index": idx,
                    "category": fa.get("category", ""),
                    "confidence": fa.get("confidence", 0),
                }
            )

    # Pass 2: for keys with >1 reference, record hits (skip the first = original)
    for (cache_key, version_key), refs in cache_refs.items():
        if len(refs) < 2:
            continue

        cache_path = _find_cache_file(state_root, cache_key, version_key)
        if not cache_path:
            continue

        # Sort by timestamp so oldest is first (the original classification)
        refs.sort(key=lambda r: r.get("timestamp", ""))

        for ref in refs[1:]:
            recorded = _record_hit(
                cache_path,
                ref["run_id"],
                ref["jenkins_url"],
                ref["timestamp"],
                report_url=ref.get("report_url", ""),
                test_name=ref.get("test_name", ""),
                failure_index=ref.get("failure_index", 0),
            )
            if recorded:
                result["hits_recorded"] += 1
            else:
                result["already_present"] += 1

    return result


def _find_cache_file(state_root: str, cache_key: str, version_key: str = "") -> str:
    """Find the authoritative cache file by its hash key.

    Prefers the version-specific directory (e.g., 4_21_cache_dir) if
    version_key is provided, to avoid cross-version mismatches.
    """
    cache_base = os.path.join(state_root, "cache_dir")
    if not os.path.isdir(cache_base):
        return ""
    if version_key:
        path = os.path.join(cache_base, version_key + "_cache_dir", cache_key + ".json")
        if os.path.isfile(path):
            return path
    for version_dir in glob.glob(os.path.join(cache_base, "*_cache_dir")):
        path = os.path.join(version_dir, cache_key + ".json")
        if os.path.isfile(path):
            return path
    return ""


def _record_hit(
    cache_path: str,
    run_id: str,
    jenkins_url: str,
    timestamp: str,
    report_url: str = "",
    test_name: str = "",
    failure_index: int = 0,
) -> bool:
    """Record a hit in a cache file. Returns True if newly recorded."""
    try:
        with open(cache_path) as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return False

    hits = data.get("hits", [])
    if any(h.get("run_id") == run_id for h in hits if run_id):
        return False

    hit_at = timestamp or datetime.now(timezone.utc).isoformat()
    entry = {
        "run_id": run_id,
        "jenkins_url": jenkins_url,
        "hit_at": hit_at,
    }
    if report_url:
        entry["report_url"] = report_url
    if test_name:
        entry["test_name"] = test_name
    if failure_index:
        entry["failure_index"] = failure_index
    hits.append(entry)
    data["hits"] = hits
    data["hit_count"] = len(hits)

    try:
        with open(cache_path, "w") as f:
            json.dump(data, f, indent=2)
        return True
    except OSError:
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="backfill-cache-hits",
        description="Backfill cache hit tracking from existing JSON reports",
    )
    parser.add_argument(
        "--hosted-root",
        required=True,
        help="Hosted root directory",
    )
    parser.add_argument(
        "--state-root",
        required=True,
        help="State root directory (where cache_dir lives)",
    )
    parser.add_argument(
        "--months",
        type=int,
        default=3,
        help="How many months back to scan (default: 3)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )

    result = backfill(args.hosted_root, args.state_root, args.months)
    print(
        f"Scanned {result['reports_scanned']} reports, "
        f"recorded {result['hits_recorded']} new hits, "
        f"{result['already_present']} already present"
    )

    # Also generate the summary
    from ocs_ci.utility.log_analysis.reporting.index import (
        rebuild_cache_summary,
    )

    count = rebuild_cache_summary(args.state_root, args.hosted_root)
    print(f"Cache hit summary: {count} entries with hits")

    # Sync hits to all hosted copies
    synced = _sync_all_hosted(args.state_root, args.hosted_root)
    print(f"Synced hits to {synced} hosted cache copies")


def _sync_all_hosted(state_root: str, hosted_root: str) -> int:
    """Copy hit data from authoritative cache files to all hosted copies."""
    synced = 0
    cache_base = os.path.join(state_root, "cache_dir")
    if not os.path.isdir(cache_base):
        return 0
    for version_dir in glob.glob(os.path.join(cache_base, "*_cache_dir")):
        for auth_path in glob.glob(os.path.join(version_dir, "*.json")):
            cache_key = os.path.splitext(os.path.basename(auth_path))[0]
            try:
                with open(auth_path) as f:
                    data = json.load(f)
            except (json.JSONDecodeError, OSError):
                continue
            hits = data.get("hits", [])
            if not hits:
                continue
            hit_fields = {"hits": hits, "hit_count": data.get("hit_count", 0)}
            for copy in glob.glob(
                os.path.join(hosted_root, "*", "*", "cache", cache_key + ".json")
            ):
                try:
                    with open(copy) as f:
                        hosted = json.load(f)
                    hosted.update(hit_fields)
                    with open(copy, "w") as f:
                        json.dump(hosted, f, indent=2)
                    synced += 1
                except (json.JSONDecodeError, OSError):
                    pass
    return synced


if __name__ == "__main__":
    main()
