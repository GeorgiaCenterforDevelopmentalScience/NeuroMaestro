"""Compare the files each job recorded, its inputs at the start and its outputs at the end, with the disk now."""

import csv
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .job_db import collect_files, file_sha256

_NS = 10 ** 9

_THREADS = 16
_CHUNK = 500

ROLES = ("input", "output")

CSV_FIELDS = ["task", "subject", "session", "job_id", "job_start", "role", "change", "path",
              "recorded_size", "current_size", "recorded_mtime", "current_mtime"]


@dataclass
class ChangeReport:
    has_records: bool
    checked: int = 0
    rows: List[dict] = field(default_factory=list)
    unrecorded: List[dict] = field(default_factory=list)


def _connect_read_only(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)


def _in_clause(column: str, values: Sequence[str], params: list) -> str:
    params.extend(values)
    return f" AND {column} IN ({','.join('?' * len(values))})"


def _is_group_job(job_id: Optional[str]) -> bool:
    # the wrapper logs an array task as <array id>_<index> under SLURM, and PBS names it <id>[<index>]
    return bool(job_id) and "_" not in job_id and "[" not in job_id


def latest_successful_jobs(conn, tasks=None, subjects=None, sessions=None) -> List[dict]:
    """The latest successful job per subject, task and session, or per task and session for a group task."""
    params: list = []
    filters = ""
    if tasks:
        filters += _in_clause("js.task_name", tasks, params)
    if sessions:
        filters += _in_clause("js.session", sessions, params)
    sql = f"""
        SELECT js.id, js.subject, js.task_name, js.session, js.job_id, js.start_time,
               (SELECT MAX(fs.id) FROM job_file_sets fs
                WHERE fs.job_status_id = js.id AND fs.role = 'input') AS input_set_id,
               (SELECT MAX(fs.id) FROM job_file_sets fs
                WHERE fs.job_status_id = js.id AND fs.role = 'output') AS output_set_id
        FROM job_status js
        WHERE js.status = 'SUCCESS' {filters}
        ORDER BY js.start_time, js.id
    """
    conn.row_factory = sqlite3.Row
    latest: Dict[tuple, dict] = {}
    for row in conn.execute(sql, params):
        # a group job is logged under its first subject, yet every run rewrites the task's group results
        subject = None if _is_group_job(row["job_id"]) else row["subject"]
        # in start order, so a later run, or the same log merged twice, replaces the earlier row
        latest[(subject, row["task_name"], row["session"])] = dict(row)
    # filtered only now, so a group run replaced by one starting with another subject stays replaced
    jobs = [job for job in latest.values() if not subjects or job["subject"] in subjects]
    return sorted(jobs, key=lambda job: (job["task_name"], job["subject"] or "", job["session"] or "", job["id"]))


def classify(recorded: dict, current: Optional[os.stat_result]) -> Optional[str]:
    """How a recorded file differs from its current state, or None when it does not."""
    if recorded.get("size") is None:
        # unreadable when recorded
        return None if current is None else "modified"
    if current is None:
        return "missing"
    # whole seconds: sub-second timestamps can differ between clients of a network filesystem
    if (recorded["size"] != current.st_size
            or recorded["mtime_ns"] // _NS != current.st_mtime_ns // _NS):
        return "modified"
    # a change time no later than the unchanged mtime dates from the last write, which preceded the record
    ctime_changed = (recorded["ctime_ns"] // _NS != current.st_ctime_ns // _NS
                     and current.st_ctime_ns // _NS > current.st_mtime_ns // _NS)
    if ctime_changed or str(recorded["inode"]) != str(current.st_ino):
        return "metadata"
    return None


def settle_by_content(path: str, recorded: dict) -> Optional[str]:
    """A metadata-only change of a file hashed when recorded: none if its content is the same, else modified."""
    try:
        return None if file_sha256(path) == recorded["sha256"] else "modified"
    except OSError:
        return "metadata"


def _stat_or_none(path: str) -> Optional[os.stat_result]:
    try:
        return os.stat(path)
    except OSError:
        return None


def _stat_many(paths: List[str]) -> List[Optional[os.stat_result]]:
    return [_stat_or_none(path) for path in paths]


def _stat(path: str, cache: dict) -> Optional[os.stat_result]:
    if path not in cache:
        cache[path] = _stat_or_none(path)
    return cache[path]


def _prefetch(conn, set_ids: List[int]) -> tuple:
    """Stat and glob caches for the sets, filled in parallel since a network filesystem answers many calls at once."""
    keys, paths = set(), set()
    for set_id in set_ids:
        root, patterns = conn.execute("SELECT root, patterns FROM job_file_sets WHERE id = ?", (set_id,)).fetchone()
        keys.add((root, tuple(json.loads(patterns or "[]"))))
        paths.update(os.path.normpath(os.path.join(root, row[0]))
                     for row in conn.execute("SELECT path FROM job_files WHERE set_id = ?", (set_id,)))
    keys = list(keys)
    with ThreadPoolExecutor(_THREADS) as pool:
        glob_cache = dict(zip(keys, pool.map(lambda key: collect_files(key[0], list(key[1]))[0], keys)))
        for files in glob_cache.values():
            paths.update(files)
        paths = list(paths)
        # chunks, so that a few hundred thousand files do not each hold a future
        chunks = [paths[i:i + _CHUNK] for i in range(0, len(paths), _CHUNK)]
        stat_cache = {}
        for chunk, stats in zip(chunks, pool.map(_stat_many, chunks)):
            stat_cache.update(zip(chunk, stats))
    return stat_cache, glob_cache


def _timestamp(ns: Optional[int]) -> Optional[str]:
    return None if ns is None else datetime.fromtimestamp(ns / _NS).isoformat(timespec="seconds")


def _change_row(kind: str, path: str, recorded: Optional[dict], current) -> dict:
    recorded = recorded or {}
    return {
        "change": kind,
        "path": path,
        "recorded_size": recorded.get("size"),
        "current_size": None if current is None else current.st_size,
        "recorded_mtime": _timestamp(recorded.get("mtime_ns")),
        "current_mtime": None if current is None else _timestamp(current.st_mtime_ns),
    }


def compare_file_set(root: str, patterns: List[str], recorded_files: List[dict],
                     stat_cache: dict, glob_cache: dict) -> List[dict]:
    """Modified, metadata-only, missing and added files of one recorded file set."""
    changes = []
    recorded_paths = set()
    for recorded in recorded_files:
        path = os.path.normpath(os.path.join(root, recorded["path"]))
        recorded_paths.add(path)
        current = _stat(path, stat_cache)
        kind = classify(recorded, current)
        if kind == "metadata" and recorded.get("sha256"):
            kind = settle_by_content(path, recorded)
        if kind:
            changes.append(_change_row(kind, path, recorded, current))
    key = (root, tuple(patterns))
    if key not in glob_cache:
        glob_cache[key] = collect_files(root, patterns)[0]
    for path in glob_cache[key]:
        if path not in recorded_paths:
            changes.append(_change_row("added", path, None, _stat(path, stat_cache)))
    return changes


def _has_file_sets(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master "
                        "WHERE type = 'table' AND name = 'job_file_sets'").fetchone() is not None


def _compare_recorded_set(conn, set_id: int, stat_cache: dict, glob_cache: dict) -> List[dict]:
    file_set = conn.execute("SELECT root, patterns FROM job_file_sets WHERE id = ?", (set_id,)).fetchone()
    recorded = [dict(r) for r in conn.execute(
        "SELECT path, size, mtime_ns, ctime_ns, inode, sha256 FROM job_files WHERE set_id = ?", (set_id,))]
    return compare_file_set(file_set["root"], json.loads(file_set["patterns"] or "[]"),
                            recorded, stat_cache, glob_cache)


def check_changes(db_path: str, tasks=None, subjects=None, sessions=None) -> ChangeReport:
    """Every recorded input and output file changed since the latest successful job, see latest_successful_jobs."""
    conn = _connect_read_only(db_path)
    try:
        if not _has_file_sets(conn):
            return ChangeReport(has_records=False)
        report = ChangeReport(has_records=True)
        jobs = latest_successful_jobs(conn, tasks, subjects, sessions)
        stat_cache, glob_cache = _prefetch(conn, [job[f"{role}_set_id"] for job in jobs for role in ROLES
                                                  if job[f"{role}_set_id"] is not None])
        for job in jobs:
            set_ids = {role: job[f"{role}_set_id"] for role in ROLES if job[f"{role}_set_id"] is not None}
            if not set_ids:
                report.unrecorded.append(job)
                continue
            report.checked += 1
            subject = "GROUP" if _is_group_job(job["job_id"]) else job["subject"]
            for role, set_id in set_ids.items():
                report.rows.extend(
                    {"task": job["task_name"], "subject": subject, "session": job["session"],
                     "job_id": job["job_id"], "job_start": job["start_time"], "role": role, **change}
                    for change in _compare_recorded_set(conn, set_id, stat_cache, glob_cache)
                )
        return report
    finally:
        conn.close()


def changed_input_counts(db_path: str, task: str, session: str,
                         subjects: Optional[List[str]] = None) -> Dict[Optional[str], int]:
    """Input files modified or missing since the task's latest successful run, per subject (None for a group run)."""
    conn = _connect_read_only(db_path)
    try:
        if not _has_file_sets(conn):
            return {}
        counts: Dict[Optional[str], int] = {}
        jobs = [job for job in latest_successful_jobs(conn, [task], subjects, [session])
                if job["input_set_id"] is not None]
        stat_cache, glob_cache = _prefetch(conn, [job["input_set_id"] for job in jobs])
        for job in jobs:
            changes = _compare_recorded_set(conn, job["input_set_id"], stat_cache, glob_cache)
            # added files are mostly a later session or a sibling task's output, which check-changes still lists
            n = sum(1 for change in changes if change["change"] in ("modified", "missing"))
            if n:
                counts[None if _is_group_job(job["job_id"]) else job["subject"]] = n
        return counts
    finally:
        conn.close()


def save_csv(rows: List[dict], path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def summary_lines(report: ChangeReport, max_jobs: int = 20) -> List[str]:
    lines = [f"Checked the files recorded by {report.checked} job(s), the latest successful run "
             "of each subject, task and session (of each task and session for a group task)."]
    if report.unrecorded:
        lines.append(f"{len(report.unrecorded)} more job(s) recorded no files "
                     "(submitted before fingerprints were recorded, or without an output check entry).")
    per_job: Dict[tuple, Dict[str, int]] = {}
    for row in report.rows:
        counts = per_job.setdefault((row["task"], row["subject"], row["session"]), {})
        kind = f"{row['role']} {row['change']}"
        counts[kind] = counts.get(kind, 0) + 1
    if not per_job:
        lines.append("No changes found.")
        return lines
    lines.append(f"Files changed since the job ran: {len(per_job)} job(s)")
    for (task, subject, session), counts in list(per_job.items())[:max_jobs]:
        detail = ", ".join(f"{kind} {n}" for kind, n in counts.items())
        lines.append(f"  {task}  {subject}  session {session or '-'}: {detail}")
    if len(per_job) > max_jobs:
        lines.append(f"  ... and {len(per_job) - max_jobs} more, see the CSV")
    if any(row["change"] == "metadata" for row in report.rows):
        lines.append("'metadata' means only the change time or inode of a file of 1 MB or more differs, so its "
                     "content may be the same (chmod, a copy that kept timestamps, a restore from backup). "
                     "Smaller files are compared by content.")
    return lines
