---
title: Database Commands
---

# Database Commands

Commands for verifying outputs, managing the job log database, and generating reports.

---

## `neuromaestro check-outputs`

Verifies task outputs for a set of subjects without submitting any jobs.

`--session` is required. Its value is written into every row of the output CSV, so requiring it keeps each result attributable to a session; without it, failures in a multi-session study could not be traced back to the session they came from. Projects whose checks config contains no `{session}` placeholder may pass any value.

`--work` is the output data root: the `run` `--output` directory with the project name appended (e.g. `/data/processed/my_study`), not the `run` `--work` directory. The `{work_dir}` placeholder in the checks config resolves to this path.

Subjects are auto-detected when `--subjects` is omitted: from `{--work}/BIDS/` if that directory exists, otherwise from `--work` itself.

```bash
# Auto-detect subjects, check one session
neuromaestro check-outputs \
  --project my_study \
  --work /data/processed/my_study \
  --config-dir /data/config \
  --session 01

# Check multiple sessions in one run
neuromaestro check-outputs \
  --project my_study \
  --work /data/processed/my_study \
  --config-dir /data/config \
  --session 01,02

# Filter to specific subjects and tasks
neuromaestro check-outputs \
  --project my_study \
  --work /data/processed/my_study \
  --config-dir /data/config \
  --subjects 001,002,003 \
  --session 01 \
  --task rest_preprocess \
  --task volume

# Project without sessions: pass any value, it is unused by the path templates
neuromaestro check-outputs \
  --project ds027 \
  --work /data/processed/ds027 \
  --config-dir /data/config \
  --session 01

# Use a custom checks directory
neuromaestro check-outputs \
  --project my_study \
  --work /data/processed/my_study \
  --config-dir /data/config \
  --session 01 \
  --checks-dir /path/to/custom/checks/
```

**Options:**

| Option | Description |
|--------|-------------|
| `--project` | Project name (required) |
| `--work` | Output data root: the `run` `--output` with the project name appended (required) |
| `--config-dir` | Path to config directory. Optional if `$NEUROMAESTRO_CONFIG_DIR` is set. |
| `--subjects` | Subject list or file path. Auto-detected from `{--work}/BIDS/` (or `--work`) if omitted |
| `--session` | Session ID(s), comma-separated (e.g. `01,02`) (required). Recorded in every CSV row. Projects without sessions may pass any value. |
| `--task` | Specific task(s) to check; repeatable; defaults to all configured |
| `--checks-dir` | Override the directory searched for `{project}_checks.yaml` |

Terminal output shows only subjects with issues, grouped by task. A full CSV is saved to `{--work}/check_results_{timestamp}.csv`, for example `/data/processed/my_study/check_results_20260401_120000.csv`.

→ See [Post-Run Verification](../how-to/post-run-verification.md) for a full workflow including report generation.

---

## `neuromaestro merge-logs`

Merges JSONL job logs into the SQLite database. Nothing merges automatically: the database file does not exist until the first `merge-logs`, so run it after jobs complete and before querying jobs or generating a report. After submitting jobs, `run` prints the exact `merge-logs` command for that run.

```bash
# work_dir is a positional argument (no flag): the run's --work, without the project name
neuromaestro merge-logs /data/work

# Specify database path explicitly
neuromaestro merge-logs /data/work \
  --db-path /data/work/database/pipeline_jobs.db
```

**Arguments / Options:**

| Argument/Option | Description |
|-----------------|-------------|
| `work_dir` | The `run` `--work` directory, without the project name (positional, required) |
| `--db-path` | Database path. Defaults to `{work_dir}/database/pipeline_jobs.db`. Pass it when your project config sets a different `database.db_path` |

JSONL logs are stored next to the database, in `{db_dir}/json/{task_name}/` and `{db_dir}/json/_pipeline/` (with the default config, `/data/work/database/json/`). After merging, processed JSON files are archived. The logs of each task folder go into the database with one commit, together with their file names, and are moved only after it. So `merge-logs` can be interrupted and run again: a log already in the database is only moved, never inserted twice.

Only logs containing both a start and an end event are merged. A job killed before the wrapper could write its end event (SIGKILL, an out-of-memory kill, or a node failure) leaves an incomplete log, which stays in place and is reported at the end of the run:

```
Skipped 7 incomplete log(s) with no end event: recon (2), rest_preprocess (5)
```

Those jobs are absent from the database entirely rather than recorded as failed, so
use `check-outputs` to see whether their outputs are complete.

---

## `neuromaestro force-rebuild`

Rebuilds a fresh SQLite database from all JSONL logs, including files already moved to `archived/` subdirectories by a previous `merge-logs`. The original database is never modified.

```bash
# Auto-detect database path from work directory
neuromaestro force-rebuild /data/work

# Specify database path explicitly
neuromaestro force-rebuild /data/work \
  --db-path /data/work/database/pipeline_jobs.db
```

The new database is written as `pipeline_jobs_rebuild_{timestamp}.db` next to the original.

**Arguments / Options:**

| Argument/Option | Description |
|-----------------|-------------|
| `work_dir` | The `run` `--work` directory, without the project name (positional, required) |
| `--db-path` | Original database path. Defaults to `{work_dir}/database/pipeline_jobs.db` |

Use this when:
- The database is corrupted or has missing records that `merge-logs` cannot recover (because the JSONL files were already archived)
- You want a clean historical rebuild after restoring from backup

→ See [Post-Run Verification](../how-to/post-run-verification.md) for when to use this vs `merge-logs`.

---

## `neuromaestro check-changes`

Lists input and output files that changed after the latest successful job that recorded them. Every job records a fingerprint of its inputs when it starts (see [Input fingerprints](../configuration/project-config.md#input-fingerprint)), and every successful job a fingerprint of its outputs when it ends (see [Output fingerprints](../configuration/output-checks.md#output-fingerprints)). `merge-logs` stores both in the database. This command compares those records with the files on disk now. It reads a file again only when it is under 1 MB and its change time or inode alone differs, so even a large study is checked quickly.

```bash
# Every task, subject and session in the database
neuromaestro check-changes --db-path /data/work/database/pipeline_jobs.db

# Some tasks and subjects only, CSV saved to a chosen path
neuromaestro check-changes --db-path /data/work/database/pipeline_jobs.db \
  --task rest_preprocess --task rest_post --subjects 001,002 --output changes.csv
```

**Options:**

| Option | Description |
|--------|-------------|
| `--db-path` | Path to `pipeline_jobs.db` (required). Run `merge-logs` first |
| `--task` | Task(s) to check; repeatable; defaults to all |
| `--subjects` | Subject list or file path; defaults to all |
| `--session` | Session ID(s), comma-separated; defaults to all |
| `--output`, `-o` | CSV file to write. Defaults to `file_changes_{timestamp}.csv` next to the database |

Each changed file is reported with its role, `input` or `output`, and one of:

| Change | Meaning |
|--------|---------|
| `modified` | Its size or modification time differs from the record, or it is under 1 MB and its content differs |
| `metadata` | Only its change time or inode differs, and it is 1 MB or larger. A change time no later than the modification time is not counted, since it dates from the last write, before the job recorded the file. The content may be the same, for example after `chmod`, a copy that kept the timestamps, or a restore from backup. A smaller file is compared by content instead and listed only if that differs |
| `missing` | It was recorded but is gone |
| `added` | It matches the job's recorded paths now but was not there when the job ran, such as a new run or a new session |

Only the latest successful job of each subject, task and session is checked, since its outputs are the ones on disk. A group task rewrites its results on every run, so only its latest successful run is checked, whichever subjects it covered. Its job is listed as `GROUP`, and `--subjects` matches it by the first subject the run was given. The terminal summary counts the changes per job, for example `input modified 1, output missing 2`. Jobs that recorded no files (submitted before fingerprints were recorded, or without an output check entry) are counted but have no record to compare. The command only reads the database.

---

## `python -m neuromaestro.pipeline.utils.job_db query_jobs`

Prints the most recent `job_status` records from the database. After submitting jobs, `run` prints this command with the database path filled in. It reads only merged records, so run `merge-logs` first.

```bash
# The 20 most recent job records (the default limit)
python -m neuromaestro.pipeline.utils.job_db query_jobs \
  --db-path /data/work/database/pipeline_jobs.db

# Failed rest_preprocess jobs only
python -m neuromaestro.pipeline.utils.job_db query_jobs \
  --db-path /data/work/database/pipeline_jobs.db \
  --task-name rest_preprocess \
  --status FAILED
```

**Options:**

| Option | Description |
|--------|-------------|
| `--db-path` | Path to `pipeline_jobs.db`. Always pass it: the default is `pipeline_jobs.db` in the current directory. A path with no database stops with an error instead of querying an empty one |
| `--limit` | Maximum number of records, newest first (default: 20) |
| `--subject` | Filter by subject ID |
| `--task-name` | Filter by task name |
| `--session` | Filter by session |
| `--status` | Filter by status (`SUCCESS`, `FAILED`, `CANCELLED`) |

---

## `neuromaestro generate-report`

Generates a standalone HTML report from the job tracking database: summary statistics, per-subject status heatmap, and task durations.

```bash
# Minimal: report saved next to the database
neuromaestro generate-report \
  --db-path /data/work/database/pipeline_jobs.db \
  --project my_study \
  --check-results /data/processed/my_study/check_results_20260401_120000.csv

# With --config-dir so tasks are listed in pipeline order
neuromaestro generate-report \
  --db-path /data/work/database/pipeline_jobs.db \
  --project my_study \
  --config-dir /data/config \
  --check-results /data/processed/my_study/check_results_20260401_120000.csv

# Filter by session
neuromaestro generate-report \
  --db-path /data/work/database/pipeline_jobs.db \
  --project my_study \
  --session 01 \
  --check-results /data/processed/my_study/check_results_20260401_120000.csv

# Save to a specific path
neuromaestro generate-report \
  --db-path /data/work/database/pipeline_jobs.db \
  --project my_study \
  --session 01 \
  --check-results /data/processed/my_study/check_results_20260401_120000.csv \
  -o /data/reports/my_study_report.html
```

**Options:**

| Option | Description |
|--------|-------------|
| `--db-path` | Path to `pipeline_jobs.db` (required) |
| `--project` | Project name (required) |
| `--session` | Session ID(s) to include, comma-separated (e.g. `01,02`). Defaults to all sessions |
| `--output` / `-o` | Output HTML file, or a directory (the `pipeline_report_{project}_{timestamp}.html` name is added inside it). Defaults to that name next to the database |
| `--check-results` | Path to a `check_results_*.csv` from `check-outputs` (required). Run `check-outputs` first to generate this file. |
| `--config-dir` | Path to config directory. Used to list report tasks in pipeline order instead of alphabetically. Defaults to `$NEUROMAESTRO_CONFIG_DIR`; the report still renders without it. |

→ See [Post-Run Verification](../how-to/post-run-verification.md) for a full workflow and report contents description.

---

## Database Schema

The job tracking SQLite database (by default `{--work}/database/pipeline_jobs.db`, without the project name) has six tables:

### `job_status` — per-subject job records

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER | Auto-increment primary key (row number) |
| `execution_id` | INTEGER | Links to `pipeline_executions.execution_id` |
| `subject` | TEXT | Subject ID |
| `task_name` | TEXT | Task name |
| `session` | TEXT | Session label |
| `start_time` | TEXT | ISO datetime |
| `end_time` | TEXT | ISO datetime |
| `status` | TEXT | `SUCCESS`, `FAILED`, `CANCELLED` (only logs with an end event are merged) |
| `exit_code` | INTEGER | Shell exit code |
| `error_msg` | TEXT | Error message if failed |
| `duration_hours` | REAL | Runtime in hours |
| `log_path` | TEXT | Path to subject log file |
| `job_id` | TEXT | SLURM job/array task ID |
| `node_name` | TEXT | Compute node hostname |

### `pipeline_executions` — full pipeline run records

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER | Auto-increment primary key (row number) |
| `execution_id` | INTEGER | Timestamp-based ID generated at submission time; used to link `job_status` and `wrapper_scripts` |
| `execution_time` | TIMESTAMP | When the run was submitted |
| `command_line` | TEXT | Full `neuromaestro run` command |
| `project_name` | TEXT | Project name |
| `session` | TEXT | Session label |
| `input_dir` | TEXT | `--input` path |
| `output_dir` | TEXT | `--output` path with the project name appended |
| `work_dir` | TEXT | `--work` path with the project name appended |
| `subjects` | TEXT | Comma-separated subject list |
| `requested_tasks` | TEXT | Comma-separated task list |
| `dry_run` | BOOLEAN | Whether it was a dry-run |
| `total_jobs` | INTEGER | Number of SLURM submissions (one per task script, an array job counts once) |
| `status` | TEXT | `RUNNING`, `COMPLETED`, `FAILED` |
| `error_msg` | TEXT | Error message if submission failed |
| `neuromaestro_version` | TEXT | Version of NeuroMaestro that submitted the run |

### `command_outputs` — captured stdout/stderr

One row per subject per task per run, written when the analysis script finishes. The `unzip` task does not write to this table.

| Column | Type | Description |
|--------|------|-------------|
| `id` | INTEGER | Auto-increment primary key (row number) |
| `execution_id` | INTEGER | Links to `pipeline_executions.execution_id` |
| `subject` | TEXT | Subject ID |
| `task_name` | TEXT | Task name |
| `session` | TEXT | Session label |
| `script_name` | TEXT | Script filename |
| `command` | TEXT | Full command string executed |
| `stdout` | TEXT | Last 50 lines of the job log (stdout + stderr combined — the wrapper redirects both streams into one log file) |
| `stderr` | TEXT | Always NULL in current wrapper — reserved for future use |
| `exit_code` | INTEGER | Shell exit code |
| `execution_time` | TIMESTAMP | When the script ran |
| `log_file_path` | TEXT | Path to the per-subject `.log` file |
| `job_id` | TEXT | SLURM job/array task ID |

### `wrapper_scripts` — sbatch submission records

One row per `sbatch` call. Stores the full wrapper script content split into sections so the exact submission environment can always be reconstructed. Also carries `execution_id` to link back to the pipeline run. Schema documented in [Logging System & Resume](../internals/logging-resume.md#sqlite-tables). `task_script` keeps the task script as it was when the job was submitted, so options written directly in the script are recorded too. A database created by version 1.0 lacks this column, and `merge-logs` cannot add new submission records to it. `force-rebuild` builds a new database from the logs.

### `job_file_sets` and `job_files`: input and output fingerprints

One `job_file_sets` row per job and role (`input` or `output`) that the job recorded (see [Input fingerprints](../configuration/project-config.md#input-fingerprint) and [Output fingerprints](../configuration/output-checks.md#output-fingerprints)), linked to its `job_status` row by `job_status_id`, and one `job_files` row per file with its size, modification time, change time, inode and, for files under 1 MB, SHA-256. A database created before input fingerprints gains both tables the next time `merge-logs` runs. Schema documented in [Logging System & Resume](../internals/logging-resume.md#sqlite-tables).

### `merged_logs`: logs already in the database

One row per merged log, named by its task folder and file name, written in the same commit as the log's rows by `merge-logs` and `force-rebuild`. A log whose move to `archived/` was interrupted is therefore not inserted again, and neither is a log still in `json/` when `merge-logs` runs on a database that `force-rebuild` wrote. A database created before this table gains it the next time `merge-logs` runs.

### Example Queries

```sql
-- Find subjects where the script exited non-zero for a task
-- Note: status='FAILED' only catches non-zero exits; silent failures (exit 0, bad output)
-- require check-outputs. Also query for 'CANCELLED' to see SLURM-killed jobs.
SELECT subject, task_name, status, error_msg, start_time
FROM job_status
WHERE task_name = 'rest_preprocess' AND status != 'SUCCESS'
ORDER BY start_time DESC;

-- Jobs from last 7 days
SELECT subject, task_name, status, duration_hours
FROM job_status
WHERE start_time > datetime('now', '-7 days');

-- Full pipeline run history
SELECT execution_time, command_line, total_jobs, status
FROM pipeline_executions
ORDER BY execution_time DESC
LIMIT 10;

-- All jobs submitted in a specific pipeline run
-- (execution_id is the timestamp-based ID printed at submission time)
SELECT j.subject, j.task_name, j.status, j.duration_hours
FROM job_status j
JOIN pipeline_executions p ON j.execution_id = p.execution_id
WHERE p.execution_id = 1699000000000
ORDER BY j.task_name, j.subject;
```

---

## Log Directory Structure

With the default `database.db_path`, the database sits directly under `--work`, while logs and wrapper scripts sit under `--work` with the project name appended:

```
{--work}/                                    # e.g. /data/work
├── database/
│   ├── pipeline_jobs.db                     # SQLite job database (created by the first merge-logs)
│   ├── backup/
│   │   └── pipeline_jobs.backup_*.db        # Auto-backups (created before each merge-logs)
│   └── json/
│       ├── {task_name}/
│       │   ├── {job_id}_*.jsonl             # Per-job JSONL logs (raw, before merge)
│       │   └── archived/
│       └── _pipeline/
│           ├── execution_*.jsonl            # Pipeline-level event logs
│           ├── wrapper_*.jsonl              # Wrapper script content per submission
│           └── archived/
└── {project}/                               # e.g. /data/work/my_study
    └── log/
        ├── wrapper/
        │   └── {script}_{timestamp}_wrapper.sh   # Generated SLURM scripts, named after the script file
        └── {task_name}/
            ├── {task_name}_{job_id}-{array_index}.out   # SLURM stdout (non-array: {task_name}_{job_id}.out)
            ├── {task_name}_{job_id}-{array_index}.err   # SLURM stderr
            └── sub-{subject}/
                └── {task_name}_{job_id}_{array_index}_{timestamp}.log   # Per-subject execution log
```

:::{note}
The database is **automatically backed up** before every `neuromaestro merge-logs`. Backups are stored in `{db_dir}/backup/` with a timestamp suffix; the last 10 are kept.
:::
