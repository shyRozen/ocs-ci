"""
Lightweight HTTP API for triggering cache entry validation from the dashboard.

Runs on a local port (default 8444). The dashboard POSTs to trigger
validation, and polls the result file in the hosted directory.

Endpoints:
    POST /validate  - body: {"cache_key": "...", "version": "..."}
                      Spawns validation in background, returns immediately.
    GET /status/<key> - Returns current validation status.

Usage:
    PYTHONPATH=. python -m ocs_ci.utility.log_analysis.scripts.validation_api \
        --jira-config ~/jira.cfg \
        --state-root /srv/log_analysis/state \
        --hosted-root /srv/log_analysis/hosted \
        --port 8444

The dashboard fetches from the hosted URL (Apache) which serves the
result files. This API only handles triggering validations.
"""

import argparse
import json
import logging
import os
import subprocess
import sys
from http.server import HTTPServer, BaseHTTPRequestHandler

log = logging.getLogger(__name__)

_config = {}


class ValidationHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path == "/validate-group":
            self._handle_validate_group()
            return
        if self.path != "/validate":
            self._json_response(404, {"error": "not found"})
            return

        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length)) if length else {}
        except (json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "invalid JSON"})
            return

        cache_key = body.get("cache_key", "")
        version = body.get("version", "")
        if not cache_key:
            self._json_response(400, {"error": "cache_key required"})
            return

        # Check if already running
        result_path = os.path.join(
            _config["hosted_root"], "validations", f"{cache_key}.json"
        )
        if os.path.isfile(result_path):
            try:
                with open(result_path) as f:
                    existing = json.load(f)
                if existing.get("status") == "running":
                    self._json_response(
                        200, {"status": "already_running", "cache_key": cache_key}
                    )
                    return
            except (json.JSONDecodeError, OSError):
                pass

        # Spawn validation in background
        cmd = [
            sys.executable,
            "-m",
            "ocs_ci.utility.log_analysis.scripts.validate_cache_entry",
            "--cache-key",
            cache_key,
            "--version",
            version,
            "--jira-config",
            _config["jira_config"],
            "--state-root",
            _config["state_root"],
            "--hosted-root",
            _config["hosted_root"],
        ]
        env = os.environ.copy()
        env["PYTHONPATH"] = _config.get("ocs_ci_path", ".")

        try:
            subprocess.Popen(
                cmd,
                cwd=_config.get("ocs_ci_path", "."),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            log.info(f"Started validation for {cache_key} (version={version})")
            self._json_response(200, {"status": "started", "cache_key": cache_key})
        except Exception as e:
            log.error(f"Failed to start validation: {e}")
            self._json_response(500, {"status": "error", "error": str(e)})

    def _handle_validate_group(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length)) if length else {}
        except (json.JSONDecodeError, ValueError):
            self._json_response(400, {"error": "invalid JSON"})
            return

        cache_keys = body.get("cache_keys", [])
        versions = body.get("versions", [])
        if not cache_keys or len(cache_keys) < 2:
            self._json_response(400, {"error": "need at least 2 cache_keys"})
            return

        if len(versions) < len(cache_keys):
            versions.extend([""] * (len(cache_keys) - len(versions)))

        cmd = [
            sys.executable,
            "-c",
            "import json,sys;"
            "from ocs_ci.utility.log_analysis.scripts"
            ".validate_cache_entry import validate_group;"
            "r=validate_group(%s,%s,%s,%s,%s);"
            "print(json.dumps(r))"
            % (
                repr(cache_keys),
                repr(versions),
                repr(_config["jira_config"]),
                repr(_config["state_root"]),
                repr(_config["hosted_root"]),
            ),
        ]
        env = os.environ.copy()
        env["PYTHONPATH"] = _config.get("ocs_ci_path", ".")

        try:
            subprocess.Popen(
                cmd,
                cwd=_config.get("ocs_ci_path", "."),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            log.info(
                "Started group validation for %d keys (%s)",
                len(cache_keys),
                cache_keys[0],
            )
            self._json_response(200, {"status": "started", "cache_keys": cache_keys})
        except Exception as e:
            log.error("Failed to start group validation: %s", e)
            self._json_response(500, {"status": "error", "error": str(e)})

    def do_GET(self):
        if self.path.startswith("/status/"):
            cache_key = self.path.split("/status/")[1]
            result_path = os.path.join(
                _config["hosted_root"], "validations", f"{cache_key}.json"
            )
            if os.path.isfile(result_path):
                try:
                    with open(result_path) as f:
                        data = json.load(f)
                    self._json_response(200, data)
                except (json.JSONDecodeError, OSError):
                    self._json_response(404, {"status": "not_found"})
            else:
                self._json_response(404, {"status": "not_found"})
        else:
            self._json_response(404, {"error": "not found"})

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors_headers()
        self.end_headers()

    def _json_response(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def log_message(self, format, *args):
        log.info(format % args)


def main(argv=None):
    global _config
    parser = argparse.ArgumentParser(
        prog="validation-api",
        description="HTTP API for triggering cache entry validation",
    )
    parser.add_argument("--port", type=int, default=8444)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--jira-config", required=True)
    parser.add_argument("--state-root", required=True)
    parser.add_argument("--hosted-root", required=True)
    parser.add_argument(
        "--ocs-ci-path",
        default=os.path.abspath("."),
        help="Path to ocs-ci checkout",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )

    _config = {
        "jira_config": os.path.abspath(args.jira_config),
        "state_root": os.path.abspath(args.state_root),
        "hosted_root": os.path.abspath(args.hosted_root),
        "ocs_ci_path": os.path.abspath(args.ocs_ci_path),
    }

    server = HTTPServer((args.bind, args.port), ValidationHandler)
    log.info(f"Validation API listening on {args.bind}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down")
        server.server_close()


if __name__ == "__main__":
    main()
