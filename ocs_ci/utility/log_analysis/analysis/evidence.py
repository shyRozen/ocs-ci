"""
Evidence file handling for analysis reports.

The AI quotes must-gather files as evidence, in entries shaped like
``<explanation> — <path in must-gather>: '<quoted text>'``. This module finds
the file path in such an entry (used by the HTML report to build links) and
copies the quoted files from the temporary local must-gather to the hosted
directory, so the links keep working after the must-gather is deleted.
"""

import logging
import os
import re
import shutil

logger = logging.getLogger(__name__)

# Largest evidence file copied as is. Larger files are cut to this size.
MAX_EVIDENCE_FILE_BYTES = 20 * 1024 * 1024


def evidence_source_path(entry) -> str:
    """Return the must-gather file path quoted in an evidence entry, or ''.

    Only the path in the last ' — ' part counts, up to the first ':'. Names of
    ocs-ci source files are not must-gather files and are ignored.
    """
    if not isinstance(entry, str):
        return ""
    parts = entry.split(" — ")
    if len(parts) < 2:
        return ""
    source = parts[-1].split(":")[0].strip()
    if not source or " " in source:
        return ""
    if not (
        "/" in source
        or source.startswith("ceph_")
        or source.endswith((".log", ".yaml"))
    ):
        return ""
    if source.endswith(".py") or source.startswith(("ocs_ci/", "tests/")):
        return ""
    return source


def publish_evidence(
    mg_root: str,
    evidence: list,
    dest_dir: str,
    max_bytes: int = MAX_EVIDENCE_FILE_BYTES,
) -> int:
    """Copy the files quoted in evidence entries from mg_root to dest_dir.

    A file keeps its path relative to mg_root, so a link is the base URL of
    dest_dir plus that path. Paths that are missing, are directories or lead
    outside mg_root are skipped. A file over max_bytes is cut to max_bytes and
    a note is added at the end.

    Returns the number of files copied.
    """
    root = os.path.realpath(mg_root)
    copied = 0
    for entry in evidence or []:
        rel = evidence_source_path(entry)
        if not rel:
            continue
        src = os.path.realpath(os.path.join(root, rel))
        # The path comes from AI output: it must stay inside the must-gather,
        # including after following symlinks.
        if os.path.commonpath([root, src]) != root or not os.path.isfile(src):
            logger.debug(f"Evidence file not published: {rel}")
            continue
        dest = os.path.normpath(os.path.join(dest_dir, rel))
        if os.path.commonpath([os.path.abspath(dest_dir), dest]) != os.path.abspath(
            dest_dir
        ):
            continue
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            size = os.path.getsize(src)
            with open(src, "rb") as fin, open(dest, "wb") as fout:
                fout.write(fin.read(max_bytes))
                if size > max_bytes:
                    fout.write(
                        f"\n[truncated by log analysis: file is {size} bytes, "
                        f"first {max_bytes} bytes kept]\n".encode()
                    )
            copied += 1
        except OSError as e:
            logger.warning(f"Failed to publish evidence file {rel}: {e}")
    return copied


def safe_test_dir_name(test_name: str) -> str:
    """Directory name for a test's evidence files."""
    return re.sub(r"[^\w\-]", "_", test_name)[:80]


def publish_cache_file(src: str, dest_dir: str) -> str:
    """Copy a cache record to dest_dir so the report can link to it.

    The cache lives in the state root, which is not served over HTTP.

    Returns the path of the copy, or '' if the file could not be copied.
    """
    dest = os.path.join(dest_dir, os.path.basename(src))
    try:
        os.makedirs(dest_dir, exist_ok=True)
        shutil.copyfile(src, dest)
    except OSError as e:
        logger.warning(f"Failed to publish cache file {src}: {e}")
        return ""
    return dest
