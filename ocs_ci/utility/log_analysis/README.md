# AI-Powered Log Analysis for OCS-CI

## What This Module Does

OCS-CI runs hundreds of tests per run, dozens of runs per day. When tests fail, engineers spend significant time manually reading tracebacks, checking logs, searching Jira for known bugs, and figuring out whether a failure is a product bug, a test bug, an infrastructure issue, or just a flaky test.

This module automates that process. Given a test run (either a remote log URL or a local log directory), it:

1. **Parses** JUnit XML results and extracts all failures
2. **Matches** failures against known issue regex patterns (instant, no cost)
3. **Classifies** remaining failures using AI (Claude) into categories: `product_bug`, `test_bug`, `infra_issue`, `flaky_test`, or `unknown` — when must-gather data is available, the pipeline pre-resolves all paths and Claude investigates Ceph status, pod logs, and cluster state directly
4. **Searches Jira** for existing bugs that match each failure
5. **Files DFBUGS automatically** for confirmed product bugs — a second AI agent validates the classification, searches Jira for duplicates, improves the bug report, and creates the issue
6. **Tracks history** across runs to detect flaky tests and regressions
7. **Generates reports** in Markdown, JSON, or HTML -- HTML reports feature interactive collapsible failure cards, color-coded category badges, pass rate progress bars, and Chart.js graphs for trend analysis

The result is a structured report that tells you *why* each test failed, whether it's a known issue, and what to do about it -- in seconds rather than hours.

## Quick Start

The module is invoked via `python -m ocs_ci.utility.log_analysis.cli` from within your ocs-ci virtualenv.

### Analyze a single run

```bash
# Full AI analysis (uses Claude Code CLI, no API key needed)
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --model sonnet --no-jira \
  -o analysis_report.md

# Save as JSON
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --model sonnet --no-jira \
  -f json -o analysis_report.json

# Fast mode: regex-only, no AI, no cost
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --known-issues-only --no-jira

# Local log directory works too
python -m ocs_ci.utility.log_analysis.cli /tmp/ocs-ci-logs-1234567/
```

### Track history across runs

```bash
# Record each run to the history store (add --record-history to any analysis)
python -m ocs_ci.utility.log_analysis.cli \
  "<logs URL of an earlier run>" \
  --known-issues-only --no-jira --record-history

python -m ocs_ci.utility.log_analysis.cli \
  "<logs URL of another run>" \
  --known-issues-only --no-jira --record-history

python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --model sonnet --no-jira --record-history \
  -o analysis_report.md

# After recording multiple runs, view cross-run trends
python3 -c "
from ocs_ci.utility.log_analysis.cli import trends_main
trends_main(['-o', 'trends_report.md'])
"

# Trends as JSON (for dashboards)
python3 -c "
from ocs_ci.utility.log_analysis.cli import trends_main
trends_main(['-f', 'json', '-o', 'trends_report.json'])
"
```

### Use from Python

```python
from ocs_ci.utility.log_analysis import analyze_run

result = analyze_run(
    source="https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/",
    ai_backend="claude-code",  # or "anthropic" or "none"
    model="sonnet",
    no_jira=True,
)

for fa in result.failure_analyses:
    print(f"{fa.test_result.name}: {fa.category.value} ({fa.confidence:.0%})")
    print(f"  Root cause: {fa.root_cause_summary}")
```

## How It Works

### Architecture

```
                    analyze_run()
                         |
          +--------------+--------------+
          |              |              |
     [1] PARSE     [2] CLASSIFY    [3] ENRICH
          |              |              |
    JUnit XML       Known Issues    Jira Search
    Config YAML     Cache Lookup    History Annotation
    Test Logs       AI Backend      Report Generation
    Must-Gather
```

### The Analysis Pipeline

**Step 1: Parse.** The module fetches artifacts from the log directory (an HTTPS URL on the Jenkins log server, read-only with TLS certificate validation, or a local path). It parses JUnit XML for test results, the run config YAML for environment metadata (platform, OCS version, etc.), and per-test log files for additional error context. Log excerpts are filtered to remove noise lines (YAML field names like `error_count:`, `warning_count:` that falsely match ERROR/WARNING patterns).

**Step 2: Classify.** Each failure goes through a three-tier classification pipeline:

1. **Regex matching** (instant, free) -- checks the traceback against a built-in set of known issue patterns (e.g., `DFBUGS-2781` for Prometheus mgr module crashes). If matched, the failure is classified as `known_issue` and AI is skipped.

2. **Cache lookup** (instant, free) -- failures are fingerprinted by exception type and normalized traceback hash. If an identical failure was classified recently (within 30 days by default), the cached result is reused.

3. **AI classification** (costs money, takes a few seconds) -- the traceback, test log excerpt, and infrastructure context are sent to Claude, which returns a structured classification with category, confidence score, root cause summary, evidence, and recommended action.

**Must-gather investigation.** When must-gather artifacts are available on the log server (under `failed_testcase_ocs_logs_*/`), the Claude Code backend switches to **agentic mode**. Before calling Claude, the pipeline pre-resolves all paths to eliminate directory navigation overhead:

1. **Pre-resolution** — The pipeline navigates the must-gather directory structure upfront (cluster ID, `quay-io-*` hash directory), so Claude receives direct paths to the data. If only a `tar.gz` archive is available, it's automatically downloaded and extracted to `~/.ocs-ci/must_gather_cache/`.
2. **Test log URLs** — The per-test log directory URL is computed from the test classname and passed directly.
3. **UI test detection** — For UI tests, the pipeline checks if DOM snapshots and screenshots exist (under `ui_logs_dir_*/`) and passes those URLs. For non-UI tests, this section is omitted entirely.

With all paths pre-resolved, Claude goes straight to the evidence:

1. Starts with **OCS must-gather** — checks Ceph status, health details, OSD tree, operator pod logs, and namespace resources
2. If it suspects an **infrastructure issue**, it also explores the **OCP must-gather** — node conditions, kubelet logs, etcd health, network diagnostics
3. For **UI tests** — examines DOM snapshots and screenshots for error messages and UI state

Evidence entries include both the AI's interpretation and the actual log line that supports it:
```
Ceph cluster has degraded OSDs — ceph_health_detail: 'HEALTH_WARN 1 osds down; Degraded data redundancy'
```

When evidence links are available, each evidence card in the HTML report includes a clickable link to the referenced must-gather file. With `--evidence-dir <dir>` (under the hosted root), the files that are quoted as evidence are copied to `<dir>/<test>/<path in must-gather>` (each cut at 20 MiB) and the extracted must-gather is deleted, so the links keep working. With `--keep-mg`, the extracted must-gather is kept instead. When the must-gather is already extracted on the log server, the report links to it there.

This produces significantly more accurate classifications because Claude can correlate the traceback with the actual cluster state at the time of failure. Agentic calls are slower (3-10 minutes) and cost more (~$0.50-$1.50 per failure) but provide evidence-based root cause analysis with quoted log lines.

The pipeline always tries agentic mode first (even without must-gather data). If agentic classification fails, it falls back to non-agentic single-turn classification.

**Bug details for product bugs.** When a failure is classified as `product_bug`, the AI generates a structured DFBUGS-compatible bug report with all form fields pre-filled: bug subject, detailed description with log quotes, platform, deployment type, component versions, impact assessment, workaround, reproducibility, steps to reproduce, actual/expected results, and additional diagnostic data. Bug details appear as a collapsible red "Show Bug Details" button in the HTML report. Individual bug detail JSON files can also be written to a shared directory via `--bug-details-dir`.

**Automatic DFBUGS filing.** When the scanner finishes analyzing a run, it can automatically file DFBUGS Jira issues for `product_bug` classifications with confidence >= 85%. For each candidate, a separate agentic Claude call:

1. **Searches Jira** for duplicates — runs multiple JQL queries against DFBUGS (by error message, bug subject, component + symptom, scoped to the last 90 days) and reads the actual issue descriptions to judge if they are true duplicates
2. **Validates** the classification — investigates the must-gather to verify this is a real product defect, not infra/test/flaky
3. **Improves** the bug report — sharpens the title, adds concrete log quotes, ensures all DFBUGS fields are accurate

Based on the agent's decision:
- **file** — creates a DFBUGS issue with all form fields filled, adds the issue link to the HTML/JSON report, records the filing in the cache record and a persistent state file
- **reject** — logs the reason, annotates the report, marks the cache record so the same signature isn't re-evaluated
- **duplicate** — links the existing DFBUGS issue in the report

The validation session transcript is saved to `bug_sessions/` under the run directory and linked from the report, so reviewers can see exactly why a bug was filed or rejected.

The validation agent also provides a **second opinion** on the classification:
- **Reclassification** — recommends a category change with explanation (e.g., product_bug → test_bug if the test uses a deprecated API)
- **Code changes** — suggests ocs-ci code fixes with file, function, and description
- **Report updates** — corrected root cause, recommended action, or notes about version-specific behavior
- **Duplicate resolution** — for duplicates, reads the Jira issue and reports: status, fixed version, whether the fix applies to this version, and the resolution path

Enable with `--jira-config ~/jira.cfg` on the scanner. Disable with `--no-bug-filing`. Test with `--bug-filing-dry-run`. The bug filing threshold is configurable via `--bug-filing-min-hits N` (default 2): the same failure must appear in at least N runs before a bug is filed. Set to 0 or 1 for immediate filing on first classification.

Cost: ~$1-3 per product_bug validated (agentic call with Jira search + must-gather investigation).

**Cache hit tracking.** Every cache hit is recorded in the authoritative cache file with the run_id, Jenkins URL, report URL, and timestamp. This tracks how many times each failure signature has been seen across runs and which runs reused a cached classification. Hit data is synced to the hosted cache copies so it's visible from the report links. The failure signature normalization handles `file.py:NNN` line number variations (normalized to `.py:N`) to prevent duplicate cache entries caused by minor code shifts between builds.

**Dashboard.** The hosted `index.html` is a 5-tab interactive dashboard:

- **Reports** — searchable/filterable table of all reports with sortable columns, total test count, color-coded pass rate, and infinite scroll
- **Cache Hits** — all cached failure signatures with hit counts, ODF version, 12-week sparkline trend charts, category/confidence/date filters, cross-version grouping toggle, CSV export, "Ready to File" summary card, and a Validate button to trigger on-demand bug validation from the browser. Click a row to expand and see every run that hit this cache with links to the report (deep-linked to the specific failure card) and Jenkins
- **Stats** — category distribution donut chart, reports-per-week bar chart, top failing tests (clickable → jumps to Cache Hits), with date/category filters
- **Bugs** — filed and rejected DFBUGS issues with Jira links, status filter
- **Status** — live scanner status (auto-refreshes every 30s): active workers with elapsed time, pending queue, processed counts

All tabs support URL hash persistence (e.g., `#cache?cf-cat=product_bug&cf-min=3`) for bookmarkable/shareable filtered views.

**Validation API.** A lightweight HTTP server (`scripts/validation_api.py`) runs on port 8444 and is proxied through Apache at `/api/`. The dashboard's Validate buttons POST to it, triggering an agentic validation in the background. Results (decision, reclassification, code changes, duplicate resolution) are saved to `hosted/validations/` and displayed inline in the Cache Hits tab with a link to the full session transcript.

**Suggested fixes for test bugs.** When a failure is classified as `test_bug`, the AI generates a suggested code fix. If the upstream ocs-ci repo is accessible (cloned automatically to `~/.ocs-ci/upstream-repo/ocs-ci`), the AI reads the actual source file from the matching release branch using `git show` to verify the bug exists and produce an accurate fix. It also checks `master` to determine if the fix already exists and just needs a cherry-pick. The suggested fix includes:
- **File and function** where the change goes
- **Line number** verified by reading the actual source code
- **Description** of what's wrong and how to fix it
- **Code snippet** showing only the new/changed code
- **Unified diff** with context lines showing exactly where to apply the change (rendered with color highlighting in HTML)
- **Branch status** — whether the fix exists on `master` and needs cherry-picking to the release branch

Suggested fixes appear as a collapsible yellow "Show Suggested Fix" button in the HTML report.

**Session recording.** Every agentic investigation is automatically saved to `~/.ocs-ci/recorded_sessions/`. The transcript includes Claude's full tool call chain — every `cat`, `curl`, `grep` command and its output — so you can review exactly what data Claude examined and how it reached its conclusion. Session files are linked from the report.

**Console summary.** At the end of classification, a summary line reports total elapsed time and cost:
```
Classification complete in 12.3min, $4.56: 8 AI calls, 2 cache hits, 3 known issues
```

**Step 3: Enrich.** Classified failures are enriched with:

- **Jira search results** -- JQL queries built from must-gather evidence error messages (exact phrase match) and product/component keywords from the root cause analysis, searching DFBUGS for matching bugs
- **Cross-run context** -- if history is enabled, each failure is annotated with flakiness rate and regression status from previous runs

### Classification Categories

| Category | What it means | Examples |
|----------|--------------|---------|
| `product_bug` | Bug in ODF/OCS/Ceph/NooBaa/Rook — the product failed to do something it should | Unexpected API errors, wrong component status, data corruption |
| `test_bug` | Bug in the test code itself — includes tests using invalid/hardcoded data that the product correctly rejects | Wrong assertions, hardcoded values, placeholder credentials, stale UI locators |
| `infra_issue` | Environment/infrastructure problem | Network timeouts, node not ready, cloud API errors |
| `flaky_test` | Intermittent timing/race condition | Timeout waiting for resource state, poll window missed |
| `known_issue` | Matched a known regex pattern | Pre-cataloged bugs like DFBUGS-2781 |
| `unknown` | Could not determine | Insufficient information to classify |

### AI Backends

| Backend | Flag | API Key? | How it works |
|---------|------|----------|-------------|
| Claude Code CLI | `--ai-backend claude-code` (default) | No | Calls `claude -p` subprocess with `--json-schema` for structured output |
| Anthropic API | `--ai-backend anthropic` | Yes (`ANTHROPIC_API_KEY`) | Direct API calls via the Anthropic SDK |
| None | `--ai-backend none` or `--known-issues-only` | No | Regex matching only, no AI |

**Model choices** (via `--model`):
- **`sonnet`** (default) -- best balance of quality and cost. Recommended for production use.
- **`haiku`** -- cheaper and faster, good for high-volume CI where cost matters more than precision.
- **`opus`** -- highest quality but slowest. Use for deep investigation of critical failures.

### Cost Control

AI classification costs money. The module has several safeguards:

- **Known issues bypass AI** -- regex-matched failures skip AI entirely (free)
- **Signature deduplication** -- failures with identical tracebacks share one AI call. A run with 40 failures but only 10 unique tracebacks makes 10 AI calls, not 40.
- **Caching** -- results cached for 30 days (configurable via `--cache-ttl`). Re-analyzing the same run is free. Cache files are self-contained records that include: full run metadata (platform, ODF/OCP versions, deployment type, launch name, Jenkins URL, run timestamp), test details (name, class, squad, status, polarion ID, traceback), classification metadata (model used, agentic flag), all analysis fields (bug details, suggested fix, must-gather URLs), and **hit tracking** (list of runs that reused this result with run_id, Jenkins URL, report link, and timestamp). Cache hits are indicated in the HTML report with a clickable link to the cache file. When a cache hit comes from a different test (same failure signature), the report shows the original "Cache Test" name for traceability. Failure signatures normalize `file.py:NNN` line numbers to `.py:N` so that minor code shifts between builds don't create duplicate cache entries.
- **Budget cap** -- `--max-budget-usd 0.50` (default) limits spend per AI call
- **Failure limit** -- `--max-failures 30` (default) caps total AI calls per run

A typical run with ~30 failures and ~10 unique signatures costs well under $0.10 with the `sonnet` model.

## CLI Reference

### `analyze-logs`

Analyze a single test run.

```
python -m ocs_ci.utility.log_analysis.cli <source> [options]
```

**Arguments:**

| Flag | Default | Description |
|------|---------|-------------|
| `source` | (required) | URL or local path to log directory |
| `-f`, `--format` | `markdown` | Output format: `json`, `markdown`, `html` |
| `-o`, `--output` | stdout | Write report to file |
| `--ai-backend` | `claude-code` | AI backend: `claude-code`, `anthropic`, `none` |
| `--model` | `sonnet` | AI model: `sonnet`, `haiku`, `opus` |
| `--known-issues-only` | off | Regex-only mode, no AI, no cost |
| `--no-jira` | off | Skip Jira integration |
| `--jira-config` | none | Path to Jira INI config file (with `url`, `username`, `password` in `[DEFAULT]` section) |
| `--max-budget-usd` | `0.50` | Max spend per AI classification call |
| `--max-failures` | `30` | Max unique failure signatures to classify with AI |
| `--test` | all | Only analyze failures matching these test name substrings (e.g., `--test noobaa pvc_clone`) |
| `--limit` | all | Limit total number of failures to process (for debugging) |
| `--squad` | all | Only analyze failures from a specific squad (e.g., `brown_squad`, `green_squad`) |
| `--cache-dir` | `~/.ocs-ci/analysis_cache` | Cache directory |
| `--cache-ttl` | `720` | Cache time-to-live in hours (default: 30 days). The scanner passes `876000` (100 years), so its cache records effectively never expire |
| `--known-issues-file` | none | Path to YAML file with additional known issue patterns |
| `--sessions-dir` | `~/.ocs-ci/recorded_sessions` | Directory for recorded session transcripts |
| `--keep-mg` | off | Keep extracted must-gather files after analysis (enables evidence links to local files) |
| `--evidence-dir` | none | Copy the must-gather files quoted as evidence to this directory (under the hosted root) |
| `--json-output` | none | Also write the JSON report to this file, in addition to `-f`/`-o` |
| `--update-index` | off | After writing the report, add it to `reports_index.json` in the hosted root (used by the search page) |
| `--bug-details-dir` | none | Directory to write individual bug detail JSON files for `product_bug` failures |
| `--ocs-ci-repo` | `~/.ocs-ci/upstream-repo/ocs-ci` | Path to bare clone of upstream ocs-ci repo for reading test source code |
| `--record-history` | off | Save results to history store for cross-run analysis |
| `--history-dir` | `~/.ocs-ci/analysis_history` | History store directory |
| `--save-prompts` | off | Save AI prompts to `~/.ocs-ci/prompts/<run_id>/` for debugging |
| `--junit-xml` | auto | Path to a specific JUnit XML to analyze (overrides auto-discovery) |
| `--no-summary` | off | Skip AI-generated run summary (saves tokens/cost) |
| `-v`, `--verbose` | off | Enable debug logging |

**Examples:**

```bash
# Quick triage -- regex only, no cost
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --known-issues-only --no-jira

# Full analysis with AI, save Markdown report
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --model sonnet --no-jira \
  -o analysis_report.md

# Full analysis with AI, save JSON report
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --model sonnet --no-jira \
  -f json -o analysis_report.json

# Analyze and record for trend tracking
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --model sonnet --no-jira --record-history \
  -o analysis_report.md

# Use cheaper model for bulk CI analysis
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --model haiku --no-jira

# Add custom known issue patterns
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --known-issues-file my_patterns.yaml --no-jira

# Use a custom Jira config file (for standalone CLI usage without framework config)
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --jira-config ~/jira.cfg --known-issues-only

# Analyze a specific XML (for upgrade runs with multiple XMLs per logs dir)
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --junit-xml "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/test_results_1794814374.xml" \
  --model sonnet --no-jira \
  -o ai_analysis_report.html
```

The Jira config file is a simple INI file with a `[DEFAULT]` section containing
`url`, `username`, and `password` keys (same format as `/etc/jira.cfg`).

### Hosting the output

The scanner (and the CLI, when pointed at it) writes reports to a local directory that a web server serves over HTTPS. Nothing is written to the log server.

| Environment variable | Meaning |
|----------------------|---------|
| `OCSCI_LOG_ANALYSIS_HOSTED_ROOT` | Local directory served over HTTPS (default `~/.ocs-ci/log_analysis/hosted`) |
| `OCSCI_LOG_ANALYSIS_HOSTED_URL` | Base URL of the hosted root. If unset, links to hosted files are left empty |
| `OCSCI_LOG_ANALYSIS_STATE_ROOT` | Scanner state, lock, history and cache. Not served (default `~/.ocs-ci/log_analysis/state`) |
| `OCSCI_LOG_ANALYSIS_LOGS_URL` | Log server artifacts URL that the scanner reads |

The web server must serve the hosted root over HTTPS (TLS 1.2 or higher, a valid certificate, bound to a specific address and not `0.0.0.0`). Hosted files are world-readable.

Each run is written to `<hosted root>/<cluster>/<run_id>/` (`ai_analysis_report_<n>.html`, `ai_analysis_report_<n>.json`, `ai_analysis_<n>.log`, `report_meta.json`, `sessions/`, `evidence/`, `cache/`, `bug_sessions/`). The hosted root also contains dashboard data files generated at the end of each scanner cycle: `cache_hit_summary.json`, `bug_filing_summary.json`, `scanner_status.json`, and `validations/` (on-demand validation results and session transcripts). `cache/` holds a copy of each cache record the report links to, because the cache itself is not served. `<hosted root>/index.html` is a search page over `reports_index.json`. Both are maintained by `--update-index`. `<n>` is the number in the JUnit XML file name (`test_results_<n>.xml`; `upgrade_test_results_<n>.xml` gives `ai_analysis_report_upgrade_<n>.html`), the same naming the scanner used on the old log server. The scanner always writes the JSON report (same data as the HTML) next to the HTML report; it is not linked from the search page. Runs analysed before this was added have no JSON file.

Run directories whose run date is older than 90 days are deleted by the scanner (`--retention-days`, 0 keeps everything). The cleanup can also run alone:

```bash
python -m ocs_ci.utility.log_analysis.reporting.index --hosted-root <dir> --retention-days 90
```

### `analyze-trends`

Analyze patterns across multiple recorded runs. Requires at least 2 runs recorded with `--record-history`.

```bash
python3 -c "from ocs_ci.utility.log_analysis.cli import trends_main; trends_main([OPTIONS])"
```

| Flag | Default | Description |
|------|---------|-------------|
| `--history-dir` | `~/.ocs-ci/analysis_history` | History store directory |
| `--max-runs` | `100` | Maximum runs to analyze |
| `--platform` | all | Filter by platform (e.g., `aws`, `baremetal`) |
| `--ocs-version` | all | Filter by OCS version (e.g., `4.21`) |
| `--flavour` | all | Filter by launch name substrings (e.g., `--flavour tier1`, `--flavour BAREMETAL tier1`) |
| `-f`, `--format` | `markdown` | Output format: `json`, `markdown`, `html` |
| `-o`, `--output` | stdout | Write report to file |
| `-v`, `--verbose` | off | Enable debug logging |

**Examples:**

```bash
# View trends across all recorded runs
python3 -c "
from ocs_ci.utility.log_analysis.cli import trends_main
trends_main(['-o', 'trends_report.md'])
"

# Filter to a specific platform and version
python3 -c "
from ocs_ci.utility.log_analysis.cli import trends_main
trends_main(['--platform', 'baremetal', '--ocs-version', '4.21', '-o', 'trends.md'])
"

# Filter by run flavour (e.g., only tier1 runs)
python3 -c "
from ocs_ci.utility.log_analysis.cli import trends_main
trends_main(['--flavour', 'tier1', '-o', 'trends_tier1.md'])
"

# Combine filters: tier1 runs on baremetal only
python3 -c "
from ocs_ci.utility.log_analysis.cli import trends_main
trends_main(['--flavour', 'tier1', 'BAREMETAL', '-o', 'trends_bm_tier1.md'])
"

# Export as JSON for dashboard consumption
python3 -c "
from ocs_ci.utility.log_analysis.cli import trends_main
trends_main(['-f', 'json', '-o', 'trends.json'])
"
```

**The trend report includes:**

- **Analyzed runs table** -- each run with flavour (launch name), platform, OCS version, pass rate, and links to Jenkins and logs
- **Pass rate trend** -- pass rate per run over time
- **Regressions** -- tests that recently started failing after previously passing, with the date they broke
- **Flaky tests** -- tests that intermittently pass and fail, with flakiness rate and recent result pattern (e.g., `P F P F P`)
- **Most failing tests** -- ranked by total failure count
- **Squad health** -- per-squad pass rate, failure count, and flaky test count
- **Category distribution** -- how failure categories trend over time

## CI/CD Integration

The module can run automatically after every test run as a pytest plugin.

### Enable in config

Add to your cluster config YAML (or it will use defaults from `default_config.yaml`):

```yaml
LOG_ANALYSIS:
  ci_post_hook_enabled: true    # Enable automatic post-run analysis
  ai_backend: "claude-code"     # or "anthropic" or "none"
  model: "sonnet"
  ci_report_format: "all"       # "json", "markdown", "html", "both", or "all"
```

When enabled, after `pytest` finishes (and there are failures), the hook will:

1. Find the JUnit XML in the log directory
2. Run `analyze_run()` with `record_history=True`
3. Save reports to the log directory: `ai_analysis_report.json`, `ai_analysis_report.md`, and `ai_analysis_report.html`
4. Record the run to history for cross-run trend tracking (including run flavour, run_id, and Jenkins URL)

The hook is fully non-fatal -- if analysis fails for any reason, the test run result is unaffected.

### Framework config reference

All settings under `LOG_ANALYSIS:` in the ocs-ci config:

| Key | Default | Description |
|-----|---------|-------------|
| `ai_backend` | `"claude-code"` | AI backend |
| `model` | `"sonnet"` | AI model |
| `max_budget_usd` | `0.50` | Max spend per AI call |
| `max_failures_to_analyze` | `30` | Max unique failures for AI |
| `skip_ai_for_known_issues` | `true` | Bypass AI for regex matches |
| `cache_enabled` | `true` | Enable analysis caching |
| `cache_dir` | `"~/.ocs-ci/analysis_cache"` | Cache directory |
| `jira_search_enabled` | `true` | Search Jira for matching bugs |
| `jira_projects` | `["DFBUGS"]` | Jira projects to search |
| `sessions_dir` | `"~/.ocs-ci/recorded_sessions"` | Recorded session transcripts directory |
| `sessions_url` | `""` | HTTP base URL for session links (auto-derived from `sessions_dir` on Jenkins) |
| `history_dir` | `"~/.ocs-ci/analysis_history"` | Run history directory |
| `ci_post_hook_enabled` | `false` | Enable CI post-session hook |
| `ci_report_format` | `"all"` | CI report format: `json`, `markdown`, `html`, `both`, or `all` |

## Adding Custom Known Issue Patterns

Create a YAML file with your patterns:

```yaml
# my_known_issues.yaml
known_issues:
  - issue: "DFBUGS-9999"
    pattern: "NullPointerException.*rgw_bucket_sync"
    description: "RGW bucket sync NPE"

  - issue: "OCSQE-1234"
    pattern: "test_my_feature.*AssertionError"
    description: "Known assertion bug in test_my_feature"
```

Use with:

```bash
analyze-logs https://<log server>/artifacts/<cluster>/<run>/logs/ --known-issues-file my_known_issues.yaml
```

Patterns are Python regexes matched against the full traceback text (case-insensitive). When a pattern matches, the failure is classified as `known_issue` immediately, skipping AI.

## Module Structure

```
ocs_ci/utility/log_analysis/
|-- __init__.py                  # analyze_run() entry point
|-- cli.py                       # analyze-logs and analyze-trends commands
|-- models.py                    # TestResult, FailureAnalysis, RunAnalysis dataclasses
|-- cache.py                     # File-based analysis result caching (with hit tracking)
|-- exceptions.py                # LogAnalysisError, AIBackendError, etc.
|
|-- ai/                          # AI classification backends
|   |-- base.py                  # AIBackend abstract class + get_backend() factory
|   |-- claude_code_backend.py   # Claude Code CLI backend (no API key)
|   |-- anthropic_backend.py     # Anthropic API backend (needs API key)
|   +-- prompt_templates/
|       |-- classify_failure.j2          # Non-agentic failure classification prompt (fallback)
|       |-- classify_failure_agentic.j2  # Agentic prompt with must-gather investigation
|       |-- classify_failure_ui.j2       # Agentic prompt for UI tests (DOM/screenshots)
|       |-- run_summary.j2              # Run summary prompt
|       +-- validate_bug.j2             # Bug validation + Jira search + improvement prompt
|
|-- analysis/                    # Analysis engines
|   |-- failure_classifier.py    # Classification pipeline orchestrator
|   |-- known_issues.py          # Regex-based known issue matching
|   |-- history_store.py         # Cross-run history persistence (JSON files)
|   +-- pattern_detector.py      # Flakiness, regression, and trend detection
|
|-- parsers/                     # Input parsing
|   |-- artifact_fetcher.py      # Fetch logs from URLs or local paths
|   |-- junit_parser.py          # Parse JUnit XML test results
|   |-- config_parser.py         # Parse run config YAML for metadata
|   |-- test_log_parser.py       # Extract errors/warnings from test logs
|   +-- must_gather_parser.py    # Extract Ceph/OSD context from must-gather
|
|-- integrations/                # External integrations
|   |-- jira_search.py           # Search Jira for matching bugs
|   |-- bug_filer.py             # Automatic DFBUGS filing with AI validation
|   |-- ci_hook.py               # pytest plugin for CI post-session analysis
|   +-- scanner.py               # Cron-driven scanner for unprocessed test runs
|
|-- scripts/                     # Standalone utilities
|   |-- backfill_cache_hits.py   # Backfill cache hit tracking from existing reports
|   |-- validate_cache_entry.py  # Validate a single cache entry (bug pipeline dry run)
|   +-- validation_api.py        # HTTP API server for dashboard validation buttons
|
+-- reporting/                   # Report generation
    |-- report_builder.py        # JSON, Markdown, HTML report builder
    |-- index.py                 # Report index, cache/bug/status summary generation
    |-- static/
    |   +-- index.html.tmpl      # 5-tab dashboard (Reports, Cache Hits, Stats, Bugs, Status)
    +-- templates/
        |-- analysis_report.md.j2     # Single-run Markdown report
        |-- analysis_report.html.j2   # Single-run HTML report (styled, interactive, deep-linkable)
        |-- trends_report.md.j2       # Cross-run Markdown trend report
        |-- trends_report.html.j2     # Cross-run HTML trend report (with Chart.js graphs)
        +-- jira_comment.j2           # Jira comment format
```

## Python API

### `analyze_run()`

The main entry point. Runs the full pipeline and returns a `RunAnalysis` object.

```python
from ocs_ci.utility.log_analysis import analyze_run

result = analyze_run(
    source="https://<log server>/artifacts/<cluster>/<run>/logs/",
    ai_backend="claude-code",      # "claude-code" | "anthropic" | "none"
    known_issues_only=False,       # True = regex only, no AI
    model="sonnet",                # "sonnet" | "haiku" | "opus"
    max_budget_usd=0.50,           # Max USD per AI call
    max_failures=30,               # Max unique signatures for AI
    cache_dir="~/.ocs-ci/analysis_cache",
    cache_enabled=True,
    no_jira=False,                 # True = skip Jira search
    jira_projects=["DFBUGS"],
    record_history=False,          # True = save to history store
    history_dir="~/.ocs-ci/analysis_history",
    junit_xml=None,                # Path to specific XML (overrides auto-discovery)
    bug_details_dir=None,          # Write bug detail JSONs for product_bug failures
    ocs_ci_repo=None,              # Path to bare clone of upstream ocs-ci repo
    keep_mg=False,                 # Keep extracted must-gather files
)

# result.total_tests, result.passed, result.failed, result.error, result.skipped
# result.summary -- AI-generated or fallback summary string
# result.failure_analyses -- list of FailureAnalysis objects
# result.run_metadata -- RunMetadata (platform, ocs_version, etc.)
```

### `FailureAnalysis` fields

```python
fa = result.failure_analyses[0]

fa.test_result.full_name     # "tests.functional.pv...::test_create_pvc"
fa.test_result.squad         # "Green"
fa.test_result.status        # TestStatus.FAILED
fa.test_result.traceback     # Full traceback string

fa.category                  # FailureCategory.PRODUCT_BUG
fa.confidence                # 0.85
fa.root_cause_summary        # "The RBD space reclaim job timed out because..."
fa.evidence                  # ["AI explanation — source: 'quoted log line'", ...]
fa.recommended_action        # "Check Ceph cluster health and OSD status"
fa.matched_known_issues      # ["DFBUGS-2781"] if regex-matched
fa.suggested_jira_issues     # [{"key": "DFBUGS-5678", "summary": "...", ...}]
fa.session_id                # "abc123..." Claude session ID (agentic mode)
fa.session_file              # "/home/user/.ocs-ci/recorded_sessions/run_session_test.txt"
fa.must_gather_url           # URL to the must-gather directory for this test
fa.mg_data_url               # URL to the OCS must-gather data (for evidence links)
fa.bug_details               # {} or DFBUGS form dict (product_bug only)
fa.suggested_fix             # {} or {file, function, line, diff, ...} (test_bug only)
fa.cache_file                # "" or path/URL to cache file (cache hits only)
fa.cache_test                # "" or original test name (when cache hit from different test)
fa.filed_jira_key            # "" or "DFBUGS-3456" (auto-filed or duplicate)
fa.bug_filing_status         # "" or "file" / "reject" / "duplicate:DFBUGS-1234"
fa.bug_validation_session    # "" or URL to the validation session transcript
```

### Report generation

```python
from ocs_ci.utility.log_analysis.reporting.report_builder import ReportBuilder

builder = ReportBuilder()

# Single-run reports
md_report = builder.build(result, fmt="markdown")
json_report = builder.build(result, fmt="json")
html_report = builder.build(result, fmt="html")

# Trend reports (from PatternDetector)
from ocs_ci.utility.log_analysis.analysis.history_store import RunHistoryStore
from ocs_ci.utility.log_analysis.analysis.pattern_detector import PatternDetector

store = RunHistoryStore()
history = store.get_history()
detector = PatternDetector(history)
trend = detector.build_trend_report()

trend_md = builder.build_trends_report(trend, fmt="markdown")
trend_json = builder.build_trends_report(trend, fmt="json")
```

### Cross-run analysis

```python
from ocs_ci.utility.log_analysis.analysis.history_store import RunHistoryStore
from ocs_ci.utility.log_analysis.analysis.pattern_detector import PatternDetector

store = RunHistoryStore(history_dir="~/.ocs-ci/analysis_history")

# Load history (optionally filtered)
history = store.get_history(max_runs=50, platform="aws", ocs_version="4.21")

# Filter by flavour (launch name substrings, all must match)
history = store.get_history(flavour=["tier1", "BAREMETAL"])

detector = PatternDetector(history)

# Find flaky tests
flaky = detector.detect_flaky_tests(min_runs=3, flakiness_threshold=0.1)
for t in flaky:
    print(f"{t.test_name}: {t.flakiness_rate:.0%} flaky, recent: {t.recent_results[-5:]}")

# Find regressions
regressions = detector.detect_regressions(min_consecutive_failures=2)
for r in regressions:
    print(f"{r.test_name}: failing since {r.first_failure_timestamp[:10]}, "
          f"{r.consecutive_failures} runs in a row")

# Full trend report
trend = detector.build_trend_report()
print(f"Period: {trend.period}, Runs: {trend.runs_analyzed}")
print(f"Flaky: {len(trend.top_flaky_tests)}, Regressions: {len(trend.regressions)}")
```

## End-to-End Demo Walkthrough

A step-by-step demo showing the full capabilities. Run from the ocs-ci virtualenv.

### Prep: clear old cache and history

```bash
rm -rf ~/.ocs-ci/analysis_cache ~/.ocs-ci/analysis_history
```

### Step 1: Regex-only baseline (instant, free)

This shows what you get without AI -- almost everything is `UNKNOWN`:

```bash
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --known-issues-only --no-jira \
  -o demo_regex_only.md
```

Open `demo_regex_only.md` -- you'll see ~40 failures, nearly all marked `UNKNOWN` with raw tracebacks. This is the status quo: you'd have to read every traceback manually.

### Step 2: Full AI analysis (the main event)

Now run with AI classification:

```bash
python -m ocs_ci.utility.log_analysis.cli \
  "https://df-qe-jenkins-storage.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/artifacts/j095gism1c33t1/2026-11-16T07-32-54_23985/logs/" \
  --model sonnet --no-jira \
  --record-history \
  -o demo_ai_analysis.md
```

Open `demo_ai_analysis.md` -- each failure now has:
- **Category**: `product_bug`, `test_bug`, `infra_issue`, or `flaky_test`
- **Confidence score**: how sure the AI is (e.g., 85%)
- **Root cause summary**: plain-English explanation of why it failed
- **Evidence**: key log lines and observations supporting the classification
- **Recommended action**: what to do about it
- **AI-generated run summary** at the top of the report

### Step 3: Record more runs for cross-run analysis

Record two older runs (regex-only is fast, we just need the test outcomes for history):

```bash
python -m ocs_ci.utility.log_analysis.cli \
  "<logs URL of an earlier run>" \
  --known-issues-only --no-jira --record-history

python -m ocs_ci.utility.log_analysis.cli \
  "<logs URL of another run>" \
  --known-issues-only --no-jira --record-history
```

### Step 4: Cross-run trend analysis

With 3 runs recorded, generate the trend report:

```bash
python3 -c "
from ocs_ci.utility.log_analysis.cli import trends_main
trends_main(['-o', 'demo_trends.md'])
"
```

Open `demo_trends.md` -- you'll see:
- **Pass rate trend**: 81.2% -> 80.1% -> 80.1% across Jan 5, Jan 13, Jan 22
- **Regressions**: tests that started failing mid-January (e.g., `test_bucket_logs_integrity`, `test_bucket_notifications`)
- **Flaky tests**: 21 tests with intermittent pass/fail, showing patterns like `P F P F P`
- **Squad health**: per-squad breakdown (Red squad: 82 tests, 83.4% pass rate, 9 flaky)
- **Most failing tests**: ranked by total failures across all runs

### Step 5: JSON output for automation

```bash
python3 -c "
from ocs_ci.utility.log_analysis.cli import trends_main
trends_main(['-f', 'json', '-o', 'demo_trends.json'])
"
```

Structured JSON that can feed into dashboards, Slack bots, or CI gates.
