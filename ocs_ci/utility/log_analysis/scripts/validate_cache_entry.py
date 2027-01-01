"""
Validate a single cache entry through the bug filing pipeline (dry run).

Loads the cache file, runs the agentic validation (Jira search +
must-gather investigation), and writes results to the hosted directory.

Usage:
    python -m ocs_ci.utility.log_analysis.scripts.validate_cache_entry \
        --cache-key dadb6436d68553a3 --version 4_21 \
        --jira-config ~/jira.cfg \
        --state-root /srv/log_analysis/state \
        --hosted-root /srv/log_analysis/hosted
"""

import argparse
import glob
import json
import logging
import os
from datetime import datetime, timezone

log = logging.getLogger(__name__)

VALIDATIONS_DIR = "validations"


def validate(
    cache_key: str,
    version: str,
    jira_config: str,
    state_root: str,
    hosted_root: str,
    model: str = "sonnet",
    max_budget: float = 3.0,
) -> dict:
    """Run the full validation pipeline for a cache entry.

    Returns the result dict (also written to hosted_root/validations/).
    """
    result_dir = os.path.join(hosted_root, VALIDATIONS_DIR)
    os.makedirs(result_dir, exist_ok=True)
    result_path = os.path.join(result_dir, f"{cache_key}.json")

    # Write pending status
    _write_result(
        result_path,
        {
            "cache_key": cache_key,
            "status": "running",
            "started_at": datetime.now(timezone.utc).isoformat(),
        },
    )

    cache_path = _find_cache(state_root, cache_key, version)
    if not cache_path:
        return _write_result(
            result_path,
            {
                "cache_key": cache_key,
                "status": "error",
                "error": f"Cache file not found: {cache_key} in {version}_cache_dir",
            },
        )

    try:
        with open(cache_path) as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        return _write_result(
            result_path,
            {
                "cache_key": cache_key,
                "status": "error",
                "error": f"Failed to read cache file: {e}",
            },
        )

    analysis = data.get("analysis", {})
    test_name = data.get("test_name", "")
    test_class = data.get("test_class", "")
    rm = data.get("run_metadata", {})

    try:
        from ocs_ci.utility.log_analysis.ai.claude_code_backend import (
            ClaudeCodeBackend,
        )

        backend = ClaudeCodeBackend(model=model, max_budget_usd=max_budget)
        validation = backend.validate_bug(
            test_name=test_name,
            test_class=test_class,
            squad=data.get("squad", ""),
            confidence=analysis.get("confidence", 0),
            root_cause_summary=analysis.get("root_cause_summary", ""),
            evidence=analysis.get("evidence", []),
            traceback=data.get("traceback", ""),
            bug_details=analysis.get("bug_details", {}),
            run_metadata=rm,
            must_gather_url=analysis.get("mg_data_url", ""),
            jira_config_path=jira_config,
        )
    except Exception as e:
        return _write_result(
            result_path,
            {
                "cache_key": cache_key,
                "status": "error",
                "error": str(e),
            },
        )

    # Save validation session
    session_url = ""
    session_text = validation.get("session_text", "")
    if session_text:
        sess_dir = os.path.join(result_dir, "sessions")
        os.makedirs(sess_dir, exist_ok=True)
        sess_file = os.path.join(sess_dir, f"{cache_key}_validation.txt")
        try:
            with open(sess_file, "w") as f:
                f.write(f"Cache Key: {cache_key}\n")
                f.write(f"Test: {test_name}\n")
                f.write("Type: Manual Bug Validation\n")
                f.write("=" * 80 + "\n\n")
                f.write(session_text)
            hosted_url = os.environ.get("OCSCI_LOG_ANALYSIS_HOSTED_URL", "")
            if hosted_url:
                rel = os.path.relpath(sess_file, hosted_root)
                session_url = f"{hosted_url}/{rel}"
            else:
                session_url = sess_file
        except OSError:
            pass

    result = {
        "cache_key": cache_key,
        "status": "complete",
        "test_name": test_name,
        "category": analysis.get("category", ""),
        "confidence": analysis.get("confidence", 0),
        "decision": validation.get("decision", ""),
        "reason": validation.get("reason", ""),
        "duplicate_key": validation.get("duplicate_key"),
        "duplicate_resolution": validation.get("duplicate_resolution", {}),
        "jira_searches": validation.get("jira_searches_performed", []),
        "reclassification": validation.get("reclassification", {}),
        "code_changes": validation.get("code_changes", {}),
        "report_updates": validation.get("report_updates", {}),
        "improved_bug_details": validation.get("improved_bug_details", {}),
        "session_url": session_url,
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_result(result_path, result)
    _update_results_index(result_dir, cache_key, result)
    return result


def validate_group(
    cache_keys: list,
    versions: list,
    jira_config: str,
    state_root: str,
    hosted_root: str,
    model: str = "sonnet",
    max_budget: float = 5.0,
) -> dict:
    """Validate multiple cache entries for the same test in one AI call.

    Returns dict with shared_analysis and per-entry results.
    """
    result_dir = os.path.join(hosted_root, VALIDATIONS_DIR)
    os.makedirs(result_dir, exist_ok=True)

    # Load all cache entries
    entries = []
    for ck, ver in zip(cache_keys, versions):
        cache_path = _find_cache(state_root, ck, ver)
        if not cache_path:
            continue
        try:
            with open(cache_path) as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue
        analysis = data.get("analysis", {})
        entries.append(
            {
                "cache_key": ck,
                "odf_version": ver.replace("_", ".") if ver else "",
                "category": analysis.get("category", ""),
                "confidence": analysis.get("confidence", 0),
                "hit_count": data.get("hit_count", 0),
                "root_cause_summary": analysis.get("root_cause_summary", ""),
                "evidence": analysis.get("evidence", []),
                "traceback": data.get("traceback", ""),
                "bug_details": analysis.get("bug_details", {}),
                "must_gather_url": analysis.get("mg_data_url", ""),
            }
        )

    if not entries:
        return {"status": "error", "error": "No valid cache entries found"}

    test_name = entries[0].get("root_cause_summary", "")
    # Get test name from first cache file
    for ck, ver in zip(cache_keys, versions):
        cache_path = _find_cache(state_root, ck, ver)
        if cache_path:
            with open(cache_path) as f:
                d = json.load(f)
            test_name = d.get("test_name", "unknown")
            break

    # Write pending status for all keys
    for ck in cache_keys:
        _write_result(
            os.path.join(result_dir, f"{ck}.json"),
            {"cache_key": ck, "status": "running"},
        )

    try:
        from ocs_ci.utility.log_analysis.ai.claude_code_backend import (
            ClaudeCodeBackend,
        )

        backend = ClaudeCodeBackend(model=model, max_budget_usd=max_budget)
        validation = backend.validate_bug_group(
            test_name=test_name,
            entries=entries,
            jira_config_path=jira_config,
        )
    except Exception as e:
        for ck in cache_keys:
            _write_result(
                os.path.join(result_dir, f"{ck}.json"),
                {"cache_key": ck, "status": "error", "error": str(e)},
            )
        return {"status": "error", "error": str(e)}

    # Save session
    session_url = ""
    session_text = validation.get("session_text", "")
    if session_text:
        sess_dir = os.path.join(result_dir, "sessions")
        os.makedirs(sess_dir, exist_ok=True)
        group_id = "_".join(cache_keys[:3])
        sess_file = os.path.join(sess_dir, f"{group_id}_group_validation.txt")
        try:
            with open(sess_file, "w") as f:
                f.write(f"Test: {test_name}\n")
                f.write(f"Cache Keys: {', '.join(cache_keys)}\n")
                f.write("Type: Group Bug Validation\n")
                f.write("=" * 80 + "\n\n")
                f.write(session_text)
            hosted_url = os.environ.get("OCSCI_LOG_ANALYSIS_HOSTED_URL", "")
            if hosted_url:
                rel = os.path.relpath(sess_file, hosted_root)
                session_url = f"{hosted_url}/{rel}"
        except OSError:
            pass

    # Write per-entry results
    per_entry = validation.get("per_entry", {})
    shared = validation.get("shared_analysis", {})

    for ck in cache_keys:
        entry_result = per_entry.get(ck, {})
        reclass = entry_result.get("reclassification", {})
        code = entry_result.get("code_changes", {})
        report_upd = entry_result.get("report_updates", {})
        dup_res = entry_result.get("duplicate_resolution", {})

        result = {
            "cache_key": ck,
            "status": "complete",
            "test_name": test_name,
            "decision": entry_result.get("decision", ""),
            "reason": entry_result.get("reason", ""),
            "duplicate_key": entry_result.get("duplicate_key"),
            "duplicate_resolution": dup_res,
            "reclassification": reclass,
            "code_changes": code,
            "report_updates": report_upd,
            "shared_analysis": shared,
            "improved_bug_details": entry_result.get("improved_bug_details", {}),
            "session_url": session_url,
            "completed_at": datetime.now(timezone.utc).isoformat(),
        }
        _write_result(os.path.join(result_dir, f"{ck}.json"), result)
        _update_results_index(result_dir, ck, result)

    return {
        "status": "complete",
        "entries": len(cache_keys),
        "session_url": session_url,
    }


def _find_cache(state_root: str, cache_key: str, version: str) -> str:
    cache_base = os.path.join(state_root, "cache_dir")
    if version:
        path = os.path.join(cache_base, f"{version}_cache_dir", f"{cache_key}.json")
        if os.path.isfile(path):
            return path
    for vdir in glob.glob(os.path.join(cache_base, "*_cache_dir")):
        path = os.path.join(vdir, f"{cache_key}.json")
        if os.path.isfile(path):
            return path
    return ""


def _update_results_index(result_dir: str, cache_key: str, result: dict):
    """Update the results_index.json manifest with this result summary."""
    index_path = os.path.join(result_dir, "results_index.json")
    try:
        with open(index_path) as f:
            index = json.load(f)
    except (json.JSONDecodeError, OSError):
        index = {}
    reclass = result.get("reclassification", {})
    code = result.get("code_changes", {})
    report_upd = result.get("report_updates", {})
    dup_res = result.get("duplicate_resolution", {})
    index[cache_key] = {
        "status": result.get("status", ""),
        "decision": result.get("decision", ""),
        "reason": result.get("reason", ""),
        "duplicate_key": result.get("duplicate_key"),
        "dup_status": dup_res.get("status") if dup_res else None,
        "dup_fixed_in": dup_res.get("fixed_in_version") if dup_res else None,
        "dup_resolution_path": dup_res.get("resolution_path") if dup_res else None,
        "session_url": result.get("session_url", ""),
        "completed_at": result.get("completed_at", ""),
        "test_name": result.get("test_name", ""),
        "reclassify": (
            reclass.get("new_category") if reclass.get("recommended") else None
        ),
        "reclassify_reason": (
            reclass.get("explanation", "") if reclass.get("recommended") else None
        ),
        "code_change": code.get("description", "") if code.get("needed") else None,
        "code_file": code.get("file", "") if code.get("needed") else None,
        "report_notes": (
            report_upd.get("notes", "") if report_upd.get("needed") else None
        ),
    }
    try:
        with open(index_path, "w") as f:
            json.dump(index, f, indent=2)
    except OSError:
        pass


def _write_result(path: str, data: dict) -> dict:
    try:
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
    except OSError as e:
        log.warning(f"Failed to write validation result: {e}")
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="validate-cache-entry",
        description="Validate a cache entry through the bug filing pipeline",
    )
    parser.add_argument("--cache-key", required=True)
    parser.add_argument("--version", default="", help="ODF version key (e.g., 4_21)")
    parser.add_argument("--jira-config", required=True)
    parser.add_argument("--state-root", required=True)
    parser.add_argument("--hosted-root", required=True)
    parser.add_argument("--model", default="sonnet")
    parser.add_argument("--max-budget", type=float, default=3.0)
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )

    result = validate(
        cache_key=args.cache_key,
        version=args.version,
        jira_config=args.jira_config,
        state_root=args.state_root,
        hosted_root=args.hosted_root,
        model=args.model,
        max_budget=args.max_budget,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
