---
title: Logging System & Resume
---

# Logging System & Resume

This page covers the dual JSONL/SQLite logging architecture, the merge and force-rebuild workflows, automatic database backup, and the resume output-checking flow.

---

## Logging System

The pipeline uses a **dual logging** approach: raw JSONL event files are written immediately on compute nodes (crash-safe), and a SQLite database is built from them via `neuromaestro merge-logs`.

### Directory structure

```
{--work}/
└── database/
    ├── pipeline_jobs.db               # SQLite (queryable)
    ├── backup/
    │   └── pipeline_jobs.backup_{ts}.db   # auto-backup before each merge-logs (last 10 kept)
    └── json/
        ├── _pipeline/
        │   ├── execution_{id}.jsonl       # pipeline-level events (start + update)
        │   ├── wrapper_{task}_{ts}.jsonl  # wrapper script content per submission
        │   └── archived/                  # moved here after merge
        └── {task_name}/
            ├── {job_id}_{timestamp}.jsonl # per-subject events (start + end + output)
            └── archived/                  # moved here after merge

{--work}/{project}/log/
    ├── wrapper/
    │   └── {script}_{timestamp}_wrapper.sh
    └── {task_name}/
        ├── {task}_%A-%a.out       # SLURM stdout (%A.out for non-array tasks)
        ├── {task}_%A-%a.err       # SLURM stderr (%A.err for non-array tasks)
        ├── sub-{subject}/
        │   └── {task}_{job_id}_{array_task_id}_{timestamp}.log  # per-subject log (array jobs)
        └── {task}_{job_id}_{timestamp}.log  # job log (non-array jobs)
```

The `database/` path is taken from `database.db_path` in the project config, and `json/` and `backup/` sit next to the `.db` file. With the default `$WORK_DIR/database/pipeline_jobs.db`, `$WORK_DIR` is the `--work` value **without** the project name, so the database is `/data/work/database/pipeline_jobs.db` and the JSONL logs are under `/data/work/database/json/`. Projects that share a `--work` therefore share one database. Wrappers and job logs are under `--work` plus the project name (e.g. `/data/work/my_study/log/`), which is also the value of `$WORK_DIR` inside the job environment.

### Events logged

Every significant event is written as a JSON line (JSONL) with `fsync()` to survive cluster crashes:

| Event | Written by | Trigger | Key fields |
|-------|-----------|---------|-----------|
| `pipeline_start` | Python (submit host) | `neuromaestro run` begins | command line, subjects, tasks, dry_run, NeuroMaestro version |
| `pipeline_update` | Python (submit host) | All tasks submitted | status (COMPLETED/FAILED), total_jobs |
| `wrapper_script` | Python (submit host) | Immediately after `sbatch` | task_name, job_id, full wrapper content split by section |
| `start` | Bash → Python CLI (compute node) | Subject begins executing | subject, task, job_id, node |
| `inputs` | Bash → Python CLI (compute node) | Right after `start`, unless the task sets `input_fingerprint: false` | mode, root, patterns, unmatched, n_files, total_bytes, elapsed_s, and per file: path, size, mtime_ns, ctime_ns, inode, sha256 (files under 1 MB), error |
| `outputs` | Bash → Python CLI (compute node) | Right before `end` of a successful job, when the task has an output check entry | the same fields as `inputs`, plus n_written |
| `end` | Bash → Python CLI (compute node) | Subject finishes | subject, task, status, exit_code, duration_hours, error_msg |
| `command_output` | Bash → Python CLI (compute node) | Script completes (not written for `unzip`) | last 50 lines of the job log, which holds the script's combined stdout and stderr, stored as `stdout` (`stderr` stays empty) |

Status values in `end` events: `SUCCESS`, `FAILED`, `CANCELLED` (SIGTERM/SIGINT caught via trap).

The `start` event always stays the first line of a job's file, since that line is how later events find the file, and `inputs` follows it. The fingerprint is taken after `start` is written, so a failure while taking it cannot cost the job its database entry: the failure goes into the event's `error` field and a warning into the job log, and the job runs as usual. File paths under `$INPUT_DIR` are stored relative to `root`, paths from `input_fingerprint_paths` outside it as absolute paths, and the patterns are stored as expanded on the compute node, since the job's variables are not set where the record is read later.

The `outputs` event is written before `end`, since `merge-logs` may archive the file as soon as `end` is there. Its scope comes from the task's output check entry, worked out at submission (see [Output fingerprints](../configuration/output-checks.md#output-fingerprints)), and `n_written` counts the files modified since the job started. A failed or cancelled job records no outputs, and a failure while taking the fingerprint is handled as for `inputs`.

### SQLite tables

```sql
-- One row per subject per task
CREATE TABLE job_status (
    id             INTEGER PRIMARY KEY,
    execution_id   INTEGER,    -- links to pipeline_executions.execution_id
    subject        TEXT,
    task_name      TEXT,
    session        TEXT,
    start_time     TEXT,
    end_time       TEXT,
    status         TEXT,       -- SUCCESS / FAILED / CANCELLED / RUNNING
    exit_code      INTEGER,
    error_msg      TEXT,
    duration_hours REAL,
    log_path       TEXT,
    job_id         TEXT,
    node_name      TEXT
);

-- One row per neuromaestro run invocation
CREATE TABLE pipeline_executions (
    id             INTEGER PRIMARY KEY,
    execution_id   INTEGER,    -- timestamp-based ID; join target for job_status and wrapper_scripts
    execution_time TIMESTAMP,
    command_line   TEXT,
    project_name   TEXT,
    session        TEXT,
    input_dir      TEXT,
    output_dir     TEXT,
    work_dir       TEXT,
    subjects       TEXT,
    requested_tasks TEXT,
    dry_run        BOOLEAN,
    total_jobs     INTEGER,
    status         TEXT,       -- RUNNING / COMPLETED / FAILED
    error_msg      TEXT,
    neuromaestro_version TEXT  -- version that submitted the run
);

-- One row per script execution (stdout/stderr captured)
CREATE TABLE command_outputs (
    id             INTEGER PRIMARY KEY,
    execution_id   INTEGER,    -- links to pipeline_executions.execution_id
    subject        TEXT,
    task_name      TEXT,
    session        TEXT,
    script_name    TEXT,
    command        TEXT,
    stdout         TEXT,
    stderr         TEXT,
    exit_code      INTEGER,
    execution_time TIMESTAMP,
    log_file_path  TEXT,
    job_id         TEXT
);

-- One row per sbatch submission (full wrapper content)
CREATE TABLE wrapper_scripts (
    id              INTEGER PRIMARY KEY,
    execution_id    INTEGER,   -- links to pipeline_executions.execution_id
    task_name       TEXT,
    job_id          TEXT,
    submission_time TEXT,
    wrapper_path    TEXT,
    full_content    TEXT,
    slurm_cmd       TEXT,
    basic_paths     TEXT,
    global_python   TEXT,
    env_modules     TEXT,
    global_env_vars TEXT,
    task_params     TEXT,
    execute_cmd     TEXT,
    task_script     TEXT
);

-- One row per job and role that recorded a fingerprint
CREATE TABLE job_file_sets (
    id             INTEGER PRIMARY KEY,
    job_status_id  INTEGER,    -- links to job_status.id
    role           TEXT,       -- input / output
    recorded_at    TEXT,
    mode           TEXT,       -- stat / hash
    root           TEXT,       -- the job's INPUT_DIR, or the folder of its output check
    patterns       TEXT,       -- JSON list, as expanded on the compute node
    unmatched      TEXT,       -- JSON list of patterns that matched nothing
    n_files        INTEGER,
    total_bytes    INTEGER,
    elapsed_s      REAL,
    error          TEXT
);

-- One row per fingerprinted file
CREATE TABLE job_files (
    id             INTEGER PRIMARY KEY,
    set_id         INTEGER,    -- links to job_file_sets.id
    path           TEXT,       -- relative to root, absolute outside it
    size           INTEGER,
    mtime_ns       INTEGER,
    ctime_ns       INTEGER,
    inode          TEXT,       -- text, since inode numbers can exceed SQLite integers
    sha256         TEXT,       -- files under 1 MB only
    error          TEXT
);

-- One row per log whose rows are in this database
CREATE TABLE merged_logs (
    name           TEXT PRIMARY KEY  -- <task folder>/<file name>, the same in archived/
);
```

### JSONL vs SQLite

| | JSONL | SQLite |
|--|-------|--------|
| Written by | compute nodes + submit host, in real time | populated from JSONL after jobs complete |
| Survives cluster crash? | Yes (fsync'd immediately) | Only if merge has run |
| Queryable with SQL? | No | Yes |
| Source of truth | Yes | Derived — re-buildable via `neuromaestro force-rebuild` |

### Signal handling

The wrapper registers signal traps for `SIGTERM`, `SIGINT`, and `SIGHUP`. If SLURM stops a job with a catchable signal (time limit, `scancel`), the trap fires and logs a `CANCELLED` status before exit. The task script runs in the background while the wrapper waits for it, because bash runs a trap only after a foreground command has ended, and SLURM kills the job soon after the signal (`KillWait`, 30 s by default). A job killed outright (SIGKILL, out-of-memory kill, node failure) cannot run the trap: its log keeps only the `start` event, and `merge-logs` skips it and reports it as incomplete.

```bash
# In wrapper_functions.sh
trap 'cleanup_on_signal SIGTERM 143' SIGTERM
trap 'cleanup_on_signal SIGINT 130'  SIGINT
trap 'cleanup_on_signal SIGHUP 129'  SIGHUP
```

`cleanup_on_signal` calls `log_end` with status `CANCELLED` and the signal name as the error message. Cancelled jobs appear correctly in the database rather than remaining as dangling `RUNNING` records.

---

## Merge Logs: Implementation

`neuromaestro merge-logs` reads unprocessed JSONL files and populates the SQLite database.

### Three merge functions

`merge_json_to_db()` walks `database/json/` and dispatches by directory name. All three functions below go through `_merge_logs()`, which inserts a folder's logs in one transaction. Each log runs inside a savepoint, so a log that fails rolls back only its own rows, and its `<task folder>/<file name>` goes into `merged_logs` in the same transaction. The folder's merged logs are moved to `archived/` after the commit. A log already listed in `merged_logs`, committed by a merge that stopped before moving it, is moved without being inserted again. One commit per folder rather than per log matters on a network filesystem, where every commit creates and deletes a journal file and waits for two syncs.

**`_merge_pipeline(task_dir, conn)`**
Handles `_pipeline/execution_*.jsonl` files. Each file may contain two events: a `pipeline_start` record and a `pipeline_update` record appended later. The function reads all lines, keys them by `event` name, then inserts one row into `pipeline_executions` combining fields from both. Files are moved to `_pipeline/archived/` after processing.

**`_merge_jobs(task_dir, conn)`**
Handles per-subject JSONL files in task directories. A file is only processed when **both** a `start` event and an `end` event are present. Files with only a `start` (job still running, or killed before it could log its end) are left in place, retried on the next merge, and counted in a "Skipped N incomplete log(s)" message. When complete, it inserts a row into `job_status` and, if a `command_output` event is present, a row into `command_outputs`. Files are moved to `{task}/archived/` after processing.

**`_merge_wrappers(task_dir, conn)`**
Handles `_pipeline/wrapper_*.jsonl` files. Each file contains a single `wrapper_script` event. Inserts one row into `wrapper_scripts`. Files are moved to `_pipeline/archived/` after processing.

### `merge_once` vs `rebuild_db`

| | `merge_once` (via `neuromaestro merge-logs`) | `rebuild_db` (via `neuromaestro force-rebuild`) |
|--|------------------------------------------|----------------------------------------------|
| Scans | Active files only (`json/**/*.jsonl`) | Active + `archived/` subdirectories |
| Output | Updates existing `pipeline_jobs.db` | Creates a new `pipeline_jobs_rebuild_{ts}.db` |
| Moves files? | Yes → `archived/` after processing | No — files are never touched |
| Modifies original db? | Yes | Never |

Use `force-rebuild` when the database is corrupted, accidentally deleted, or missing records after a cluster failure. It scans every JSONL file ever written (including already-archived ones) and produces a fresh database.

Both commands take the directory that contains `database/`, which with the default `db_path` is the `--work` value without the project name:

```bash
# Normal post-run merge
neuromaestro merge-logs /data/work

# Full rebuild from all historical JSONL (original db untouched)
neuromaestro force-rebuild /data/work
```

---

## Auto-Backup

Every time `neuromaestro merge-logs` runs, if `pipeline_jobs.db` already exists, it is copied to:

```
{db_dir}/backup/pipeline_jobs.backup_{timestamp}.db
```

The last 10 backups are kept; older ones are deleted automatically.

To restore manually:

```bash
cp {db_dir}/backup/pipeline_jobs.backup_{ts}.db {db_dir}/pipeline_jobs.db
```

---

## Resume: Output Checking Flow

When `--resume` is passed, the pipeline loads `{config-dir}/results_check/{project}_checks.yaml` and instantiates an `OutputChecker`, with `{work_dir}` in the checks set to `--output` plus the project name. Before submitting each task's array job, the checker evaluates every subject:

```
For each subject in the full subject list:
  1. Resolve base_path template ({work_dir}, {prefix}, {subject}, {session})
  2. required_files: each pattern must match at least one file and meet min_size_kb
  3. count_check: glob matches must fall within expected_count ± tolerance
  4. All checks PASS → subject is COMPLETE → excluded from array job
  5. Any check FAILS → subject is PENDING → included in array job
```

The submitted `--array` range covers only pending subjects. Completed subjects are never resubmitted. Each task notes the subjects it submits because its checks failed (every subject for a group task). A task that skips some of the subjects noted by a task it depends on directly names them in a `[resume]` line, and a skipped group task names every subject so noted. A task without a checks entry notes nothing, since it submits every subject for want of checks.

Resume writes nothing to the database. It counts the `.jsonl` files left in `json/<task>/` for the requested tasks and, if there are any, prints how many are not merged yet. For the subjects a task skips (or a skipped group task), `change_checker.changed_input_counts` takes the latest successful job per subject and session, compares its recorded input files with the disk as `check-changes` does, and counts modified and missing files, leaving out metadata-only changes and added files. Subjects with a count are named in a `[resume]` line and stay skipped. A database without fingerprint tables gives no line. A failed comparison gives a warning, and the run goes on.

If the checks file has no entry for a task, a Python warning is printed and all subjects of that task are submitted:

```
UserWarning: [OutputChecker] No output check configured for task 'cards_preprocess'. This task will be skipped during resume checks.
```

If the checks file itself is missing, the run prints `Warning: --resume requested but no checks config found. Proceeding without skipping.` and submits every subject.

For the checks config syntax and standalone `check-outputs` command, see [Resume: Skip Completed Subjects](../pipeline-reference/index.md#resume-skip-completed-subjects).
