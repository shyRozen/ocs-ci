# Scanner Agent Deployment Guide

## Prerequisites
- RHEL/CentOS agent with Python 3.11+
- HTTPS access to the Jenkins log server (read-only, no authentication, no mount needed)
- A local disk for the hosted output and the scanner state (see "Hosting")
- A web server on the agent that serves the hosted directory over HTTPS (TLS 1.2+, valid certificate, bound to a specific address, not `0.0.0.0`)
- Claude CLI installed at `/home/jenkins/.local/bin/claude`
- GCP service account credentials at `/opt/claude/auth/gcp-auth.json`

## Hosting

Nothing is written to the log server. Output goes to local directories that are set by environment variables:

| Variable | Meaning |
|----------|---------|
| `OCSCI_LOG_ANALYSIS_HOSTED_ROOT` | Local directory served over HTTPS (default `~/.ocs-ci/log_analysis/hosted`) |
| `OCSCI_LOG_ANALYSIS_HOSTED_URL` | Base URL the hosted root is served at. If unset, report links stay empty |
| `OCSCI_LOG_ANALYSIS_STATE_ROOT` | Local directory for scanner state, lock, history and cache. Not served (default `~/.ocs-ci/log_analysis/state`) |
| `OCSCI_LOG_ANALYSIS_LOGS_URL` | Log server artifacts URL to scan (default: the `df-qe-jenkins-storage` artifacts URL) |

Layout of the hosted root:

```
<hosted root>/index.html                      search page
<hosted root>/reports_index.json              data for the search page
<hosted root>/<cluster>/<run_id>/ai_analysis_report_<n>.html     <n> = number in test_results_<n>.xml (upgrade_test_results_<n>.xml: ai_analysis_report_upgrade_<n>.html)
<hosted root>/<cluster>/<run_id>/ai_analysis_report_<n>.json   written by default for every run (same data as the HTML), not linked from the search page; runs analysed before this was added have none
<hosted root>/<cluster>/<run_id>/ai_analysis_<n>.log
<hosted root>/<cluster>/<run_id>/report_meta.json
<hosted root>/<cluster>/<run_id>/sessions/    session transcripts
<hosted root>/<cluster>/<run_id>/evidence/<test>/<path in must-gather>
<hosted root>/<cluster>/<run_id>/cache/<hash>.json   copy of the cache records the report links to
<hosted root>/<cluster>/<run_id>/bug_sessions/      bug validation session transcripts (when bug filing is enabled)
```

Hosted files are world-readable. Must-gather archives are downloaded and extracted into a local cache, then deleted. Only the files that a report quotes as evidence are copied under `evidence/` (each cut at 20 MiB).
Run directories older than `--retention-days` (default 90, measured from the run date) are deleted at the start of each scan. To run the cleanup on its own:

```bash
python -m ocs_ci.utility.log_analysis.reporting.index --hosted-root <dir> --retention-days 90
```

## 1. Clone ocs-ci

```bash
mkdir -p /home/jenkins/ocs-ci-analysis
cd /home/jenkins/ocs-ci-analysis
git clone --branch log_anal --single-branch https://github.com/shyRozen/ocs-ci.git
```

## 2. Create virtualenv (Python 3.11)

```bash
python3.11 -m venv /home/jenkins/ocs-ci-analysis/venv
/home/jenkins/ocs-ci-analysis/venv/bin/pip install --upgrade pip
```

## 3. Install ocs-ci (without full deps)

The full `pip install -e .` fails due to `ocp-network-split` requiring a specific version.
Install without deps, then add only what log_analysis needs:

```bash
cd /home/jenkins/ocs-ci-analysis/ocs-ci
/home/jenkins/ocs-ci-analysis/venv/bin/pip install --no-deps -e .
/home/jenkins/ocs-ci-analysis/venv/bin/pip install \
    beautifulsoup4 jinja2 requests pyyaml urllib3 \
    atlassian-python-api anthropic
```

## 4. Verify Claude CLI works

```bash
GOOGLE_APPLICATION_CREDENTIALS=/opt/claude/auth/gcp-auth.json \
CLAUDE_CODE_USE_VERTEX=1 \
ANTHROPIC_VERTEX_PROJECT_ID=itpc-gcp-core-pe-eng-claude \
CLOUD_ML_REGION=global \
claude -p 'say hello' --max-turns 1
```

## 5. Verify scanner works (dry-run)

```bash
cd /home/jenkins/ocs-ci-analysis/ocs-ci
OCSCI_LOG_ANALYSIS_HOSTED_ROOT=/srv/log_analysis/hosted \
OCSCI_LOG_ANALYSIS_STATE_ROOT=/srv/log_analysis/state \
CLAUDE_CODE_USE_VERTEX=1 \
ANTHROPIC_VERTEX_PROJECT_ID=itpc-gcp-core-pe-eng-claude \
CLOUD_ML_REGION=global \
GOOGLE_APPLICATION_CREDENTIALS=/opt/claude/auth/gcp-auth.json \
/home/jenkins/ocs-ci-analysis/venv/bin/python \
    -m ocs_ci.utility.log_analysis.integrations.scanner \
    --ocs-ci-path /home/jenkins/ocs-ci-analysis/ocs-ci \
    --no-git-pull --dry-run -v
```

## 6. Install crontab

```bash
cat <<'EOF' | crontab -
OCSCI_LOG_ANALYSIS_HOSTED_ROOT=/srv/log_analysis/hosted
OCSCI_LOG_ANALYSIS_HOSTED_URL=https://<host>/<path>
OCSCI_LOG_ANALYSIS_STATE_ROOT=/srv/log_analysis/state
CLAUDE_CODE_USE_VERTEX=1
ANTHROPIC_VERTEX_PROJECT_ID=itpc-gcp-core-pe-eng-claude
CLOUD_ML_REGION=global
GOOGLE_APPLICATION_CREDENTIALS=/opt/claude/auth/gcp-auth.json
PATH=/home/jenkins/.local/bin:/usr/local/bin:/usr/bin:/bin

*/5 * * * * cd /home/jenkins/ocs-ci-analysis/ocs-ci && /home/jenkins/ocs-ci-analysis/venv/bin/python -m ocs_ci.utility.log_analysis.integrations.scanner --ocs-ci-path /home/jenkins/ocs-ci-analysis/ocs-ci --no-git-pull --parallel 4 --jira-config ~/jira.cfg >> /srv/log_analysis/state/scanner.log 2>&1
EOF
```

## Key paths

| What | Path |
|------|------|
| ocs-ci clone | `/home/jenkins/ocs-ci-analysis/ocs-ci` |
| virtualenv | `/home/jenkins/ocs-ci-analysis/venv` |
| Claude CLI | `/home/jenkins/.local/bin/claude` |
| GCP credentials | `/opt/claude/auth/gcp-auth.json` |
| Scanner log | `<state root>/scanner.log` (from the crontab redirect) |
| State file | `<state root>/scanner_state.json` |
| Bug filing state | `<state root>/bug_filing_state.json` |
| Lock file | `<state root>/scanner.lock` |
| Cache dirs | `<state root>/cache_dir/{version}_cache_dir/` |
| History dirs | `<state root>/history_dir/{version}_history_dir/` |
| Must-gather cache | `~/.ocs-ci/must_gather_cache` (symlink it to the state root) |
| Hosted output | `<hosted root>/<cluster>/<run_id>/` |
| Scan target | `$OCSCI_LOG_ANALYSIS_LOGS_URL/j*/` (over HTTPS) |

## Crontab env vars (critical)

These must be in the crontab because cron has a minimal environment:

- `CLAUDE_CODE_USE_VERTEX=1` - tells Claude CLI to use Vertex AI
- `ANTHROPIC_VERTEX_PROJECT_ID=itpc-gcp-core-pe-eng-claude` - GCP project
- `CLOUD_ML_REGION=us-east5` - Vertex region
- `GOOGLE_APPLICATION_CREDENTIALS=/opt/claude/auth/gcp-auth.json` - GCP auth
- `PATH` must include `/home/jenkins/.local/bin` for the `claude` CLI

## Scanner defaults

- `--max-age-days 7` - only discover runs from last 7 days (once discovered, they stay in the pending queue regardless of age)
- `--retention-days 90` - delete hosted reports older than 90 days from the run date (0 disables)
- `--scan-dir` - log server artifacts URL (default from `OCSCI_LOG_ANALYSIS_LOGS_URL`); a local directory also works
- `--max-runs-per-cycle 5` - max new workers to launch per cron cycle
- `--parallel 4` - max concurrent worker processes (production setting)
- `--long-run-hours 3` - flag workers running longer than 3 hours in `long_run` list
- `--max-budget 2.0` - $2.00 max per analysis run
- `--max-failures 70` - analyze up to 70 failures per run
- `--jira-config ~/jira.cfg` - enable automatic DFBUGS filing for product_bug classifications (confidence >= 0.85)
- `--no-bug-filing` - disable automatic DFBUGS filing (even if `--jira-config` is set)
- `--bug-filing-dry-run` - run bug validation without creating Jira issues (for testing)
- Lock file prevents concurrent scanner instances (held only during discovery, not during analysis)

## Per-XML tracking

The scanner tracks each JUnit XML file individually. This supports upgrade runs that produce
multiple `test_results_*.xml` files (e.g., tier1 on 4.16, then upgrade and tier1 on 4.17).

- Each XML with failures becomes a separate pending/processed entry
- State file keys are full XML URLs (e.g., `.../logs/test_results_1774030457.xml`)
- Output goes to `<hosted root>/<cluster>/<run_id>/`, where `run_id` is read from the XML properties
- The CLI receives `--junit-xml <url>`, `--evidence-dir` and `--update-index` for each run
- ODF version is detected per-XML from `rp_ocs_build`, so upgrade runs
  use the correct version-specific cache/history for each phase

## Non-blocking architecture

The scanner uses a non-blocking worker model. Each cron cycle (every 5 min):

1. **Reap** — Check PIDs in `in_progress`. Dead PIDs → move to `processed`.
2. **Flag** — Workers running > `--long-run-hours` (default 3h) → added to `long_run` list (informational, stays in `in_progress`).
3. **Discover** — List the log server over HTTPS for new XML files with failures.
4. **Launch** — Spawn new worker processes to fill available slots (`--parallel` minus current `in_progress` count).
5. **Exit** — Save state and release lock. Workers run detached (`start_new_session`).

Lock is held only during steps 1-5 (~30 seconds), not during analysis. This means discovery happens every 5 minutes regardless of how long individual analyses take.

## Automatic DFBUGS filing

When `--jira-config` is set, the scanner automatically files DFBUGS Jira issues for `product_bug` classifications after each worker completes. The flow:

1. Worker finishes → scanner reads the JSON report
2. Filters: `category == product_bug`, `confidence >= 0.85`, not a cache hit, not already filed
3. For each candidate, launches an agentic Claude call that:
   - Searches DFBUGS for duplicates (multiple JQL strategies, reads issue descriptions)
   - Validates the classification against the must-gather
   - Improves the bug report (title, description, fields)
4. Files the DFBUGS issue (or logs rejection/duplicate)
5. Updates: JSON report, HTML report, cache record, `bug_filing_state.json`
6. Saves the validation session transcript to `bug_sessions/`

The Jira config file is a simple INI format:
```ini
[DEFAULT]
url = https://redhat.atlassian.net
username = user@redhat.com
password = <API token>
```

State is tracked in `<state root>/bug_filing_state.json`:
```json
{
  "filed": { "<signature_hash>": { "jira_key": "DFBUGS-3456", "test_name": "...", "filed_at": "...", "run_id": "..." } },
  "rejected": { "<signature_hash>": { "reason": "...", "rejected_at": "...", "run_id": "..." } }
}
```

Bug filing is non-blocking — if it fails, the report and analysis are unaffected.

## State file

Entries go through these states: **discovered → pending → in_progress → processed**.

```json
{
  "processed": { "<xml_path>": { "timestamp": "...", "status": "done|failed", ... } },
  "pending": [ { "logs_dir": "...", "xml_path": "...", "version": "4_21" } ],
  "in_progress": [ { "...", "pid": 12345, "started_at": "...", "output_path": "..." } ],
  "long_run": [ { "xml_path": "...", "pid": 12345, "started_at": "...", "flagged_at": "..." } ]
}
```

- `in_progress` entries have `pid` and `started_at` for worker tracking
- `long_run` is informational — entries also remain in `in_progress`
- Dead PIDs are detected via `os.kill(pid, 0)` each cycle
- Timestamps use the machine's local timezone

Pending entries whose XML files no longer exist on disk are automatically dropped.
Analysis logs are written to `<hosted root>/<cluster>/<run_id>/ai_analysis_<n>.log` for live tailing.

## Troubleshooting

### "AI backend 'claude-code' is not available"
Missing `claude` in PATH or missing Vertex env vars. Check crontab.

### Fast analysis with "unknown" results
Cache poisoned with no-AI entries. Clean with:
```bash
python3 -c "
import json, os, glob
for f in glob.glob('/srv/log_analysis/state/cache_dir/*_cache_dir/*.json'):
    with open(f) as fh:
        d = json.load(fh)
    if d.get('analysis', {}).get('category') == 'unknown' and not d.get('analysis', {}).get('root_cause_summary'):
        os.remove(f)
        print(f'Removed {f}')
"
```
Then clear state: `echo '{"processed": {}, "pending": []}' > /srv/log_analysis/state/scanner_state.json`

### "Could not load the default credentials"
`GOOGLE_APPLICATION_CREDENTIALS` not set or file missing. Verify `/opt/claude/auth/gcp-auth.json` exists.

### Re-analyze specific runs
Remove the XML path from `"processed"` in the state file. It will be rediscovered (if within `--max-age-days`) and added to the pending queue.
To re-analyze all: `echo '{"processed": {}, "pending": []}' > /srv/log_analysis/state/scanner_state.json`

### Check scanner status
```bash
# Follow scanner log
tail -f /srv/log_analysis/state/scanner.log

# Follow a specific run's analysis log
tail -f /srv/log_analysis/hosted/j-xxx/<run_id>/ai_analysis_<n>.log

# Summary of state
python3 -c '
import json
with open("/srv/log_analysis/state/scanner_state.json") as f:
    d = json.load(f)
p = d.get("processed", {})
done = sum(1 for v in p.values() if v.get("status") == "done")
failed = sum(1 for v in p.values() if v.get("status") == "failed")
pending = d.get("pending", [])
ip = d.get("in_progress", [])
lr = d.get("long_run", [])
print(f"Processed: {len(p)} (done={done}, failed={failed})")
print(f"In-progress: {len(ip)}")
for e in ip:
    print(f"  PID {e.get(\"pid\")} - {e.get(\"logs_dir\",\"\").split(\"/\")[-2]} (since {e.get(\"started_at\",\"?\")[:19]})")
print(f"Long-run: {len(lr)}")
print(f"Pending: {len(pending)}")
if pending:
    print(f"  Oldest: {pending[0][\"logs_dir\"]}")
    print(f"  Newest: {pending[-1][\"logs_dir\"]}")
'
```
