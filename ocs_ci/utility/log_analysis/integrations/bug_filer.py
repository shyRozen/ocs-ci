"""
Automatic DFBUGS filing for product_bug classifications.

After a run's analysis completes, validates high-confidence product bugs
via an agentic Claude call (Jira search + must-gather investigation),
then files DFBUGS issues for confirmed bugs.
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from ocs_ci.utility.log_analysis.models import FailureSignature, TestResult, TestStatus

logger = logging.getLogger(__name__)

DEFAULT_CONFIDENCE_THRESHOLD = 0.85
DEFAULT_STATE_FILE = "bug_filing_state.json"
JIRA_URL = "https://redhat.atlassian.net"


class BugFiler:
    """Orchestrates bug validation and filing for product_bug classifications."""

    def __init__(
        self,
        jira_config_path: str,
        hosted_root: str,
        hosted_url: str,
        state_dir: str,
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        dry_run: bool = False,
        model: str = "sonnet",
        max_budget_usd: float = 3.0,
        min_hits: int = 2,
    ):
        self.jira_config_path = jira_config_path
        self.hosted_root = hosted_root
        self.hosted_url = hosted_url
        self.state_dir = state_dir
        self.confidence_threshold = confidence_threshold
        self.dry_run = dry_run
        self.model = model
        self.max_budget_usd = max_budget_usd
        self.min_hits = min_hits
        self._state_path = os.path.join(state_dir, DEFAULT_STATE_FILE)
        self._state = None
        self._jira = None

    @property
    def state(self) -> dict:
        if self._state is None:
            self._state = self._load_state()
        return self._state

    @property
    def jira(self):
        if self._jira is None:
            import configparser

            from ocs_ci.framework import config as ocsci_config

            cp = configparser.ConfigParser()
            cp.read(self.jira_config_path)
            ocsci_config.AUTH["jira"] = {
                "url": cp["DEFAULT"]["url"],
                "username": cp["DEFAULT"]["username"],
                "password": cp["DEFAULT"]["password"],
            }
            from ocs_ci.utility.jira import JiraHelper

            self._jira = JiraHelper()
        return self._jira

    def process_run(self, json_report_path: str) -> dict:
        """Process a completed run's JSON report for bug filing.

        Args:
            json_report_path: Path to ai_analysis_report_<n>.json

        Returns:
            dict with keys: filed (list of DFBUGS keys), rejected (count),
            duplicates (list of existing keys), errors (count)
        """
        result = {"filed": [], "rejected": 0, "duplicates": [], "errors": 0}

        if not os.path.isfile(json_report_path):
            logger.warning(f"JSON report not found: {json_report_path}")
            return result

        with open(json_report_path) as f:
            report = json.load(f)

        run_metadata = report.get("run_metadata", {})
        run_id = run_metadata.get("run_id", "")
        report_dir = os.path.dirname(json_report_path)

        candidates = self._find_candidates(report)
        if not candidates:
            logger.debug(f"No bug filing candidates in {json_report_path}")
            return result

        logger.info(f"Bug filing: {len(candidates)} candidate(s) in run {run_id}")

        report_modified = False
        for idx, fa_data in candidates:
            test_name = fa_data.get("test_name", "unknown")
            try:
                outcome = self._process_candidate(
                    fa_data, run_metadata, report_dir, run_id
                )
                report["failure_analyses"][idx].update(outcome.get("updates", {}))
                report_modified = True

                if outcome["decision"] == "file":
                    result["filed"].append(outcome["jira_key"])
                elif outcome["decision"] == "duplicate":
                    result["duplicates"].append(outcome.get("duplicate_key", ""))
                elif outcome["decision"] == "reject":
                    result["rejected"] += 1
            except Exception as e:
                logger.error(f"Bug filing failed for {test_name}: {e}")
                result["errors"] += 1

        if report_modified:
            self._write_json_report(json_report_path, report)
            self._rerender_html(json_report_path, report)

        self._save_state()
        return result

    def _find_candidates(self, report: dict) -> list:
        """Find failure analyses eligible for bug filing.

        When min_hits <= 1, only fresh (non-cached) classifications are
        candidates. When min_hits > 1, cache hits whose authoritative
        cache file has hit_count >= min_hits - 1 are also candidates.

        Returns list of (index, fa_data) tuples.
        """
        candidates = []
        for idx, fa_data in enumerate(report.get("failure_analyses", [])):
            if fa_data.get("category") != "product_bug":
                continue
            if fa_data.get("confidence", 0) < self.confidence_threshold:
                continue
            if fa_data.get("filed_jira_key"):
                continue

            is_cache_hit = fa_data.get("cache_hit", False)

            if self.min_hits <= 1 and is_cache_hit:
                continue

            if self.min_hits > 1:
                hit_count = self._get_cache_hit_count(fa_data)
                # first classification counts as 1, each cache hit adds 1
                total_seen = hit_count + (0 if is_cache_hit else 1)
                if total_seen < self.min_hits:
                    continue

            sig = self._signature_hash(fa_data)
            if sig in self.state.get("filed", {}):
                logger.debug(
                    f"Already filed: {fa_data.get('test_name')} "
                    f"({self.state['filed'][sig]['jira_key']})"
                )
                continue
            if sig in self.state.get("rejected", {}):
                logger.debug(f"Previously rejected: {fa_data.get('test_name')}")
                continue

            candidates.append((idx, fa_data))
        return candidates

    def _get_cache_hit_count(self, fa_data: dict) -> int:
        """Read hit_count from the authoritative cache file."""
        cache_file = fa_data.get("cache_file", "")
        if not cache_file:
            return 0

        cache_path = cache_file
        if cache_file.startswith("http") and self.hosted_root and self.hosted_url:
            rel = cache_file.replace(self.hosted_url + "/", "")
            cache_path = os.path.join(self.hosted_root, rel)

        if not os.path.isfile(cache_path):
            return 0

        try:
            with open(cache_path) as f:
                data = json.load(f)
            return data.get("hit_count", 0)
        except (json.JSONDecodeError, OSError):
            return 0

    def _process_candidate(
        self, fa_data: dict, run_metadata: dict, report_dir: str, run_id: str
    ) -> dict:
        """Validate and optionally file a bug for a single candidate.

        Returns dict with decision, jira_key (if filed), duplicate_key,
        and updates (fields to merge into the report entry).
        """
        test_name = fa_data.get("test_name", "unknown")
        sig_hash = self._signature_hash(fa_data)

        # Run agentic validation
        validation = self._validate(fa_data, run_metadata)
        decision = validation.get("decision", "reject")
        reason = validation.get("reason", "")

        # Save validation session
        session_url = self._save_validation_session(
            test_name=test_name,
            session_text=validation.get("session_text", ""),
            session_id=validation.get("session_id", ""),
            report_dir=report_dir,
            run_id=run_id,
        )

        updates = {
            "bug_filing_status": decision,
            "bug_validation_session": session_url,
        }
        outcome = {"decision": decision, "updates": updates}

        if decision == "file":
            bug_details = validation.get(
                "improved_bug_details", fa_data.get("bug_details", {})
            )
            jira_key = self._file_bug(bug_details, fa_data, run_metadata, session_url)
            updates["filed_jira_key"] = jira_key
            outcome["jira_key"] = jira_key

            self.state.setdefault("filed", {})[sig_hash] = {
                "jira_key": jira_key,
                "test_name": test_name,
                "filed_at": datetime.now(timezone.utc).isoformat(),
                "run_id": run_id,
                "confidence": fa_data.get("confidence", 0),
            }
            self._update_cache_record(fa_data, jira_key=jira_key)
            logger.info(f"Filed {jira_key} for {test_name}")

        elif decision == "duplicate":
            dup_key = validation.get("duplicate_key", "")
            updates["filed_jira_key"] = dup_key
            updates["bug_filing_status"] = f"duplicate:{dup_key}"
            outcome["duplicate_key"] = dup_key

            self.state.setdefault("filed", {})[sig_hash] = {
                "jira_key": dup_key,
                "test_name": test_name,
                "filed_at": datetime.now(timezone.utc).isoformat(),
                "run_id": run_id,
                "confidence": fa_data.get("confidence", 0),
                "duplicate": True,
            }
            logger.info(f"Duplicate of {dup_key} for {test_name}")

        elif decision == "reject":
            self.state.setdefault("rejected", {})[sig_hash] = {
                "reason": reason,
                "rejected_at": datetime.now(timezone.utc).isoformat(),
                "run_id": run_id,
            }
            self._update_cache_record(fa_data, rejected=True, reason=reason)
            logger.info(f"Rejected bug for {test_name}: {reason}")

        return outcome

    def _validate(self, fa_data: dict, run_metadata: dict) -> dict:
        """Run the agentic validation call."""
        from ocs_ci.utility.log_analysis.ai.claude_code_backend import (
            ClaudeCodeBackend,
        )

        backend = ClaudeCodeBackend(
            model=self.model, max_budget_usd=self.max_budget_usd
        )

        test_full = fa_data.get("test_name", "")
        parts = test_full.rsplit("::", 1)
        test_class = parts[0] if len(parts) > 1 else ""
        test_name = parts[-1]

        return backend.validate_bug(
            test_name=test_name,
            test_class=test_class,
            squad=fa_data.get("squad", ""),
            confidence=fa_data.get("confidence", 0),
            root_cause_summary=fa_data.get("root_cause_summary", ""),
            evidence=fa_data.get("evidence", []),
            traceback=fa_data.get("traceback", ""),
            bug_details=fa_data.get("bug_details", {}),
            run_metadata=run_metadata,
            must_gather_url=fa_data.get("mg_data_url", ""),
            jira_config_path=self.jira_config_path,
        )

    def _file_bug(
        self,
        bug_details: dict,
        fa_data: dict,
        run_metadata: dict,
        session_url: str,
    ) -> str:
        """Create a DFBUGS issue and return the issue key."""
        summary = bug_details.get("bug_subject", "")
        if not summary:
            test_name = fa_data.get("test_name", "unknown")
            summary = f"ODF: {test_name} failure"

        description = self._build_jira_description(
            bug_details, fa_data, run_metadata, session_url
        )

        labels = ["auto-detected", "ai-filed"]
        squad = fa_data.get("squad")
        if squad:
            labels.append(f"squad-{squad.lower()}")

        if self.dry_run:
            logger.info(f"DRY RUN: would file DFBUGS issue: {summary[:80]}")
            return "DFBUGS-DRYRUN"

        return self.jira.create_issue(
            project="DFBUGS",
            summary=summary[:255],
            description=description,
            priority="Major",
            labels=labels,
        )

    def _build_jira_description(
        self,
        bug_details: dict,
        fa_data: dict,
        run_metadata: dict,
        session_url: str,
    ) -> str:
        """Build the full Jira issue description in Jira markup."""
        parts = []

        desc = bug_details.get("description", "")
        if desc:
            parts.append(desc)
            parts.append("")

        parts.append("h2. Environment")
        parts.append(
            f"*Platform*: {bug_details.get('platform', run_metadata.get('platform', 'N/A'))}"
        )
        parts.append(
            f"*OCP Deployment*: {bug_details.get('deployment_type_ocp', 'N/A')}"
        )
        parts.append(
            f"*ODF Deployment*: {bug_details.get('deployment_type_odf', 'N/A')}"
        )
        cv = bug_details.get("component_versions", {})
        if cv:
            versions = ", ".join(f"{k.upper()}: {v}" for k, v in cv.items() if v)
            if versions:
                parts.append(f"*Versions*: {versions}")
        parts.append("")

        if bug_details.get("steps_to_reproduce"):
            parts.append("h2. Steps to Reproduce")
            for step in bug_details["steps_to_reproduce"]:
                clean = re.sub(r"^\d+\.\s*", "", step)
                parts.append(f"# {clean}")
            parts.append("")

        if bug_details.get("actual_results"):
            parts.append("h2. Actual Results")
            parts.append(bug_details["actual_results"])
            parts.append("")

        if bug_details.get("expected_results"):
            parts.append("h2. Expected Results")
            parts.append(bug_details["expected_results"])
            parts.append("")

        if bug_details.get("additional_info"):
            parts.append("h2. Additional Info")
            parts.append(bug_details["additional_info"])
            parts.append("")

        for field_name, label in [
            ("impacts_ability_to_work", "Impacts Ability to Work"),
            ("workaround", "Workaround"),
            ("reproducible", "Reproducible"),
            ("regression_info", "Regression"),
        ]:
            val = bug_details.get(field_name)
            if val:
                parts.append(f"*{label}*: {val}")

        parts.append("")
        parts.append("h2. AI Analysis Details")
        parts.append(f"*Test*: {fa_data.get('test_name', 'N/A')}")
        parts.append(f"*Squad*: {fa_data.get('squad', 'N/A')}")
        parts.append(f"*Confidence*: {fa_data.get('confidence', 0):.0%}")
        parts.append(f"*Run ID*: {run_metadata.get('run_id', 'N/A')}")
        if run_metadata.get("jenkins_url"):
            parts.append(f"*Jenkins*: {run_metadata['jenkins_url']}")
        if run_metadata.get("logs_url"):
            parts.append(f"*Logs*: {run_metadata['logs_url']}")
        if session_url:
            parts.append(f"*Validation Session*: {session_url}")

        if fa_data.get("evidence"):
            parts.append("")
            parts.append("h2. Evidence")
            for e in fa_data["evidence"]:
                parts.append(f"* {e}")

        traceback = fa_data.get("traceback", "")
        if traceback:
            parts.append("")
            parts.append("h2. Traceback")
            parts.append(f"{{noformat}}\n{traceback[:3000]}\n{{noformat}}")

        parts.append("")
        parts.append("_Filed automatically by OCS-CI AI Log Analysis_")

        return "\n".join(parts)

    def _save_validation_session(
        self,
        test_name: str,
        session_text: str,
        session_id: str,
        report_dir: str,
        run_id: str,
    ) -> str:
        """Save the validation session transcript. Returns URL or path."""
        bug_sessions_dir = os.path.join(report_dir, "bug_sessions")
        os.makedirs(bug_sessions_dir, exist_ok=True)

        safe_name = re.sub(r"[^\w\-]", "_", test_name)[:80]
        filename = f"{run_id}_bug_validation_{safe_name}.txt"
        filepath = os.path.join(bug_sessions_dir, filename)

        try:
            with open(filepath, "w") as f:
                f.write(f"Session ID: {session_id}\n")
                f.write(f"Test: {test_name}\n")
                f.write(f"Run ID: {run_id}\n")
                f.write("Type: Bug Validation\n")
                f.write("=" * 80 + "\n\n")
                f.write(session_text or "(no session text)")
            logger.debug(f"Saved bug validation session to {filepath}")
        except Exception as e:
            logger.warning(f"Failed to save validation session: {e}")
            return ""

        # Build hosted URL if the report_dir is under hosted_root
        if self.hosted_url and self.hosted_root:
            rel = os.path.relpath(filepath, self.hosted_root)
            return f"{self.hosted_url}/{rel}"
        return filepath

    def _update_cache_record(
        self,
        fa_data: dict,
        jira_key: str = "",
        rejected: bool = False,
        reason: str = "",
    ):
        """Update the cache record with bug filing info."""
        cache_file = fa_data.get("cache_file", "")
        if not cache_file:
            return

        # Resolve local path from URL or path
        cache_path = cache_file
        if cache_file.startswith("http"):
            if self.hosted_root and self.hosted_url:
                rel = cache_file.replace(self.hosted_url + "/", "")
                cache_path = os.path.join(self.hosted_root, rel)

        if not os.path.isfile(cache_path):
            return

        try:
            with open(cache_path) as f:
                record = json.load(f)
            if jira_key:
                record["jira_key"] = jira_key
            if rejected:
                record["bug_filing_rejected"] = True
                record["bug_filing_rejection_reason"] = reason
            with open(cache_path, "w") as f:
                json.dump(record, f, indent=2)
        except Exception as e:
            logger.debug(f"Failed to update cache record {cache_path}: {e}")

    def _write_json_report(self, json_path: str, report: dict):
        """Write updated JSON report."""
        try:
            with open(json_path, "w") as f:
                json.dump(report, f, indent=2)
            logger.debug(f"Updated JSON report: {json_path}")
        except Exception as e:
            logger.warning(f"Failed to update JSON report: {e}")

    def _rerender_html(self, json_report_path: str, report: dict):
        """Re-render the HTML report from updated data."""
        html_path = json_report_path.replace(".json", ".html")
        if not os.path.isfile(html_path):
            return

        try:
            from ocs_ci.utility.log_analysis.models import (
                FailureAnalysis,
                RunAnalysis,
                RunMetadata,
                TestResult,
                TestStatus,
            )
            from ocs_ci.utility.log_analysis.reporting.report_builder import (
                ReportBuilder,
            )

            rm = report.get("run_metadata", {})
            run_metadata = RunMetadata(
                **{k: rm.get(k, "") for k in RunMetadata.__dataclass_fields__}
            )

            failure_analyses = []
            for fa_data in report.get("failure_analyses", []):
                tn = fa_data.get("test_name", "")
                parts = tn.rsplit("::", 1)
                tr = TestResult(
                    classname=parts[0] if len(parts) > 1 else "",
                    name=parts[-1],
                    status=TestStatus(fa_data.get("status", "failed")),
                    duration=fa_data.get("duration", 0),
                    traceback=fa_data.get("traceback", ""),
                    squad=fa_data.get("squad"),
                    polarion_id=fa_data.get("polarion_id"),
                )
                fa = FailureAnalysis.from_dict(fa_data, tr)
                failure_analyses.append(fa)

            run_analysis = RunAnalysis(
                run_url=report.get("run_url", ""),
                run_metadata=run_metadata,
                total_tests=report.get("total_tests", 0),
                passed=report.get("passed", 0),
                failed=report.get("failed", 0),
                skipped=report.get("skipped", 0),
                error=report.get("error", 0),
                failure_analyses=failure_analyses,
                summary=report.get("summary", ""),
                timestamp=report.get("timestamp", ""),
            )

            builder = ReportBuilder()
            html = builder.build_html(run_analysis)
            with open(html_path, "w") as f:
                f.write(html)
            logger.debug(f"Re-rendered HTML report: {html_path}")
        except Exception as e:
            logger.warning(f"Failed to re-render HTML report: {e}")

    @staticmethod
    def _signature_hash(fa_data: dict) -> str:
        """Compute a signature hash for dedup, matching FailureSignature.cache_key."""
        test_name = fa_data.get("test_name", "")
        name = test_name.rsplit("::", 1)[-1] if "::" in test_name else test_name
        tr = TestResult(
            classname="",
            name=name,
            status=TestStatus.FAILED,
            duration=0,
            traceback=fa_data.get("traceback", ""),
        )
        sig = FailureSignature.from_test_result(tr)
        return sig.cache_key

    def _load_state(self) -> dict:
        if os.path.isfile(self._state_path):
            try:
                with open(self._state_path) as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Failed to load bug filing state: {e}")
        return {"filed": {}, "rejected": {}}

    def _save_state(self):
        os.makedirs(os.path.dirname(self._state_path), exist_ok=True)
        try:
            with open(self._state_path, "w") as f:
                json.dump(self.state, f, indent=2)
        except OSError as e:
            logger.warning(f"Failed to save bug filing state: {e}")
