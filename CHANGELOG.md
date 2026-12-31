# Dev Log - [NeuroMaestro]

---
## [Unreleased]

### Added
- Each job records a fingerprint of its input files when it starts, so that files changed afterwards can be found. Files under 1 MB, such as sidecars and event files, are recorded by their content too. A task can be left out, as the DICOM conversion is by default.
- `merge-logs` keeps these fingerprints in the job database.
- New `check-changes` command lists input files that changed after the job that read them.
- Setting `stage_dir` in the project config copies each container image to the compute node before a job runs, which avoids mount timeouts when many jobs start at once.
- The job database keeps a copy of each task script as it was submitted, so options written in the script are recorded too.
- Successful jobs also record a fingerprint of their output files, found through the output checks.
- `check-changes` lists changed output files as well.
- `check-changes` compares small files by content, so a copy or restore that left them unchanged is not listed.
- `--resume` names the skipped subjects whose input files changed since their last successful run.
- `--resume` names the skipped subjects of a later step that an earlier step of the same run reruns.
- Each run records the NeuroMaestro version that submitted it, and the report shows it. Each job log names the NeuroMaestro and Python versions the job ran with.

### Changed
- Python 3.11 or newer is required, since Python 3.10 is no longer maintained.
- Configs need less writing: the subject prefix, scripts folder and database location have defaults, and the shipped HPC profiles share their common settings.
- Each job log lists the job's folders and settings before the task script starts, so the bundled scripts no longer print them themselves.
- `check-outputs` and `--resume` check large cohorts much faster.
- `merge-logs` and `force-rebuild` run faster on cluster file systems, and an interrupted `merge-logs` can be run again without inserting any log twice.
- A post step submitted on its own reads its prep step's results, and `run` stops before submitting anything if they are missing.
- `neuromaestro init` also copies the scripts of the published ds027 example, and its config finds them without edits.
- Running `neuromaestro init` again keeps and lists the existing files that differ from the bundled ones, unless `--force` is given.
- The shipped project configs and the ones `generate-config` writes no longer list folders that none of their scripts read, such as `virtual_envir` and `atlas_dir`.
- The bundled AFNI task scripts no longer turn off `afni_proc.py`'s check of the stimulus timing files, so a missing or malformed timing file is reported before processing starts.
- The ds027 group comparisons take their two groups from `participants.tsv` instead of a fixed list, so they work for any set of submitted participants.
- The summary of a dry run says that nothing was submitted.
- A dry run with `--resume` shows which subjects would be skipped and prepares jobs only for the rest, as a real run would.

### Fixed
- The ICA tasks of the template pipeline now find the anatomy and their preprocessing results. Their preprocessing output moves to `AFNI_derivatives`, next to the other AFNI tasks.
- `check-outputs` checks the MRIQC group report once per run in every bundled setup, not once per subject.
- Running a bundled AFNI group analysis again no longer reuses earlier results or resampled subject files, which could keep outdated data in the result. It stops instead and asks to move the earlier results away.
- The ds027 output checks report a group comparison that is missing any of its contrasts, or whose cluster correction did not run.
- The report lists a group analysis that ended as successful while its output checks failed.
- A job that is cancelled or reaches its time limit is now recorded as `CANCELLED` in the job database. Before, its record was missing.
- The report counts cancelled jobs as failed and lists them with the failed jobs.

---
## [1.0.0] – 2026-10-24

First stable release. The public API, the CLI, and the YAML configuration schema are stable from this point on. Breaking changes to any of them raise the major version.

### Added
- `scripts/ds027/make_afni_timing.py`, which converts the `events.tsv` files into the AFNI timing files the three `ds027` task fMRI scripts read. Without it the task fMRI part of the bundle could not be rerun.

### Changed
- **Renamed the project to NeuroMaestro.** The distribution is now `neuromaestro` (was `neuroimage-pipe`), the import package is `neuromaestro` (was `neuro_pipeline`), and the console entry points are `neuromaestro` and `neuromaestro-gui` (were `neuropipe` and `neuropipe-gui`).
- `NEUROPIPE_CONFIG_DIR` is now `NEUROMAESTRO_CONFIG_DIR`. The old name is no longer read, so an existing shell profile export must be updated.
- Earlier entries in this log were rewritten to the new names. No release carried the old ones to PyPI.
- `check-outputs` statuses read `FAIL: reason` instead of `FAIL – reason`, and the other user-facing dashes became colons or parentheses. Anything matching on `FAIL` at the start is unaffected.
- `neuromaestro-gui` listens on `127.0.0.1` by default (was `0.0.0.0`) and rejects requests without the token in the link it prints at launch. Anyone who could reach the port, including other users on a shared login node, could otherwise edit files and submit jobs as the user who started it. Pass `--host 0.0.0.0` to accept remote connections, which still need the token.
- `neuromaestro-gui --debug` no longer starts the Werkzeug debugger console, which bypassed the token and ran Python code as the user. Dash dev tools and hot reload still work.
- `run` refuses subject IDs that contain anything other than letters, digits, `.`, `_` and `-`, or that start with `.` or `-`. IDs reach the generated job scripts and log paths, where a directory named like `sub-$(...)` or one containing a newline ran as a command.
- `run` stops before submission when a subject has no `<prefix><id>` entry in `--input`. A mistyped ID used to be submitted and fail in every job. The check is skipped with `--prep`, whose input is raw data rather than one folder per subject, and with `--skip-bids-validation`.
- BIDS validation now runs the official validator, `bids-validator-deno`, in place of pybids, which only checked `dataset_description.json` and passed datasets with misnamed or empty files. It still only warns. It needs glibc 2.27 or newer and no `ulimit -v` below about 33 GB, and says so when it cannot start. pybids is no longer a dependency.
- `matplotlib` is no longer a dependency. Nothing in the package imported it.
- A relative `scripts_dir` is resolved against the parent of the config directory (the study directory that `neuromaestro init` creates) instead of the directory `run` was started from, so the same config finds its scripts from anywhere. Absolute paths are unchanged. `template_config.yaml` and `generate-config` now default to `scripts`, the folder `init` fills, so a new study finds its scripts without editing the path.
- `cancel_cmd` is no longer part of `hpc_config.yaml`. Nothing read it, so it never cancelled anything, and an existing key is ignored.

### Fixed
- PBS and Torque array jobs ran the first subject in every subtask, since only SLURM's array variables were read.
- A run whose execution record could not be written lost every job from the database: the wrapper passed an empty `--execution-id`, which `job_db.py` rejected.
- The report listed failures already fixed by a rerun, next to another attempt's output.
- The report took whether a task runs per subject or as one job from `config.yaml` alone, so a task the project config switched to a single job (`array: false`) showed every subject but one as not run. It now reads the project config of the reported project when the config directory holds it. The status table also no longer spreads the result of a task missing from `config.yaml` across all subjects, matching the task summary.
- Each job left its environment file in the node's `/tmp`.
- Each job's environment file had a guessable name in the shared `/tmp`, so another user on the node could plant a file the job then sourced. It is now made by `mktemp` with mode 0600 under `$TMPDIR` when set, and the job stops if it cannot be written.
- Values written to the environment file, such as the subject ID and the input and output paths, were expanded a second time when it was sourced, so `$`, backticks and quotes in them were interpreted. They are now passed verbatim.
- The GUI's command preview did not quote paths and other values, so pasting it into a shell could split or run them.
- The report escaped session IDs in headings but not in its navigation links and section anchors.
- `--skip-preflight` help and docs said pre-flight checks the filesystem. It checks only the config.
- `--staged-prep` without `--intermed` did not wait for `recon` in the same command, so a run such as `--prep unzip_recon --staged-prep cards` started the staged tasks before the BIDS data they read existed. Staged prep tasks now depend on `recon` in that case. With `--intermed` they still wait for the intermed tasks, and without `recon` in the command they still start right away. The GUI's dependency graph shows the same edge.
- The GUI's dependency graph drew no edge from `recon` to a BIDS post task selected without its prep task, although `run` makes that task wait for `recon`.
- A resource profile that set `memory_per_cpu` without `memory` failed with `KeyError: 'memory'`, although the docs offered either one. It now submits with `--mem-per-cpu` alone. A profile missing `memory` and `memory_per_cpu`, `partition`, `time` or another required field, in the profile and in `defaults`, now stops with an error naming the profile and the field instead of a bare `KeyError`.
- A profile whose `memory_per_cpu` was empty (no value, or null to clear one from `defaults`) and that set no `memory` was submitted with `--mem=None`, which the scheduler rejected. An empty `memory_per_cpu`, or any required field left empty, now counts as missing and is named in the error.
- Overriding a task's `output_pattern` in the project config moved the task's output but not the `$INPUT_DIR` of a downstream task, which still pointed at the folder from `config.yaml`. It now uses the merged config.
- An override of `stage` or `multi_stage` in the project config was applied only in part: the flags that select tasks read `config.yaml`, while parts of the dependency wiring read the override, so a task could get the dependencies of a stage other than the one it was selected for and run alongside the task whose output it reads. Pre-flight now rejects such an override. Both fields are set in `config.yaml` only.
- Pre-flight checked the `profile` of every task in `config.yaml` but not one overridden in the project config, so a misspelled override passed and failed only when that task was submitted, after earlier tasks were already queued.
- Pre-flight read an `environ` given as a single module name, which `run` accepts, letter by letter and reported each letter as an undefined module, so the run could start only with `--skip-preflight`. It also passed a `profile:` override left empty, which stopped the run when that task was submitted, after earlier tasks were already queued.
- `query_jobs` and `query_pipeline_executions` created an empty database at a mistyped `--db-path`, or at the default `pipeline_jobs.db` in the current directory, and reported `No matching records found`. They now stop with an error naming the path.
- `list-tasks` printed each task's `input_from` as `Dependencies`, although it only sets where the task reads its input. It is now labelled `Input from`.
- A task parameter or `envir_dir` key that is not a valid shell variable name, such as `my-param` or `voxel.size`, was exported as written, so the job failed on the compute node when its environment file was sourced. Generating the wrapper now stops with an error naming the key, so `--dry-run` reports it too.
- A `count_check` pattern was globbed as written, so `{subject}`, `{session}` or `{prefix}` in it matched no file and the check failed. It is now expanded like a `required_files` pattern.
- `neuromaestro-gui` ignored `$NEUROMAESTRO_CONFIG_DIR`, prefilled its config directory field with `./config`, and created that empty folder in the current directory at every launch. `--config-dir` now defaults to the environment variable, and the launcher creates nothing.
- The `--help` examples of `force-rebuild` and `generate-report` put the database under the project work directory, and those of `check-outputs` passed `--output` without the project name, so following them found no database or failed every check.
- `neuromaestro --help` listed `run` without a description.
- After a run, the hints called merging the logs optional and listed the status queries first, although jobs reach the database only through `merge-logs`. The merge command now comes first and names the database, so it also works with a custom `database.db_path`.

### Tests
- Fixed tests that passed without checking what they claim: check-outputs exits, report matrices, wrapper logging, count tolerance, exit codes, input redirection, resume of group tasks and job monitor filters.
- Pinned the scheduler contract: exact submit and status arguments, per-task dependencies, script validation before submission, profile precedence, wrapper syntax, re-runs into existing directories, and the job's exit code and end status.
- Checked the GUI wiring against the real Dash app (argument order, page-load triggers, duplicate outputs), and the GUI's run command against the real CLI.
- The job environment file is tested for its mode, location, verbatim values and a failed write, and subject ID validation for both `run` and direct submission. The GUI command preview is run through bash with hostile values.
- GUI callbacks are checked by their content: output-check summary, wrapper selection, merge-logs invocation, exported rows, and what each config editor writes to disk.
- The job database is tested from the real log writers to whole rows, including repeated merges, rebuilds from archived logs, requeued jobs, and the command lines the wrapper uses.
- The GUI token check is tested for missing, wrong, forged and correct tokens, on page loads and callback requests, and with Dash dev tools' catch-all error handler in place. The launcher test pins the loopback default and the disabled debugger.
- The test workflow is now tracked, so CI runs the suite on Linux. Patches that had no effect, a duplicate test and stale fixture notes were removed.
- First tests for `run` beyond the dry run (submission, `--wait`, `--resume`, pre-flight, when BIDS validation runs, failures), for the `check-outputs` CSV that `generate-report` reads, for BIDS validation itself, and for the force-rebuild and generate-report buttons.
- The HTML report is checked row by row, including empty sections, multi-session navigation and escaping.
- Submissions are checked for what they leave behind: log directories, the wrapper record the report reads, and GPU and extra scheduler flags.
- `query_jobs` and `query_pipeline_executions` are checked by what they print, through the command line that `run` suggests.
- The backup pruning test passed even when the backup itself failed. It now checks the exit code and which backups remain.
- merge-logs' report of jobs killed before their end event is checked, including finished logs a job filter leaves unmerged.
- Boundary values and defaults are pinned: output size and count limits, job duration in hours, output truncation, resume settings, the notice after a partial submission, config editor feedback and the wrapper inspector's filters.
- First tests for loading files into the config editors, and for what every editor does when it cannot load or save.
- Error and warning messages that users act on are checked word for word: submission failures, missing scripts, skipped tasks, backups, merges and the database commands.

---
## [0.18.0-alpha] – 2026-08-10

### Changed
- `profile` is now required on every task. It used to fall back to a profile named `standard`, so an omitted or misspelled name silently ran on whatever that profile defined. Missing profiles now raise, listing the available names, and `standard` is no longer a name the code depends on.
- Array concurrency moved from one global cap to `array_limit: N` per resource profile in `hpc_config.yaml`, so a 64 GB task and a 16 GB task no longer share one number. A profile without it submits an unthrottled array.

### Fixed
- PBS `array_flag` was `-J 1-{array}` while `{array}` already carried the full range, producing `-J 1-1-50%15`. Now `-J {array}`, matching the SLURM backend.
- `hpc_config.yaml` was cached for the life of the process, so switching config directory in the Dash app kept serving the previous project's profiles. `set_config_dir` now drops that cache. The CLI was never affected.
- Pre-flight accepted a task with no `profile` while rejecting a misspelled one, and only examined tasks the project config overrode. Every task in `config.yaml` is now checked.
- A submit command that exited 0 without printing a parsable job id raised `IndexError` out of `submit_job`, escaping the DAG executor's check that aborts a run on a failed submission. Both backends now report no job id instead. Reachable when the confirmation line is suppressed, for example `sbatch -Q`.

### Tests
- `array_flag` is asserted as a whole argument rather than a substring, which is why the PBS bug passed before.
- Switching config directory twice within one process.
- Pre-flight on a task with no `profile`, including when it has no project config entry.
- `wait_for_jobs` on both backends. Two cases previously ran without a single assertion, so a missing `break` would have hung the suite rather than failed it.
- First coverage of `PBSBackend.submit_job` and `PBSBackend.wait_for_jobs`, and of `OutputChecker.is_group` and `check_group`, which the resume tests had only ever mocked.
- Wrapper path exports and chart fallbacks are asserted by value, not by the presence of an `export NAME=` prefix or a returned `Figure`.
- `MOCK_CONFIG` gained `cards_postprocess`. Without a staged post task, the rule that intermediate tasks never wire to one had nothing to assert against, and the test covering it asserted the opposite of its name.
- Dropped the DAG tests for the `merge_logs` task, removed in 0.16.0-alpha. One asserted state the test itself had written.

### Removed
- `array_config` in `config.yaml`. **Migration:** delete the block and set `array_limit` on the profiles that need a cap. Carrying the old `%N` over means setting it on every profile. Leaving the block in place is harmless but has no effect.

---
## [0.17.0-alpha] – 2026-07-29

### Fixed
- `log_job_end` and `log_command_output` fell back to the most recently modified log in the task directory when they could not match a job id, appending the event to another subject's log. They now identify the log by subject and session.
- Those same two commands exited successfully when no log was found, so `warn_if_failed` never fired and the job was absent from the database with nothing in its own log to say why.
- The Job Monitor status filter for pipeline runs omitted `RUNNING`, so a run still in flight, or killed before its completion record was merged, could not be filtered for.
- Charts drew `COMPLETED` and `CANCELLED` in the unknown-status grey. `COMPLETED` is the pipeline-level name for `SUCCESS` and now shares its green.
- The Job Monitor results table applied a limit twice, so the per-type view limit had no effect and the truncated row count was reported as a total.
- Exporting query results with a relative database path wrote the CSV into the GUI working directory while reporting a bare filename.
- Exporting output check results accepted a subject list that parsed to nothing, although running the same checks rejected it.
- The command exit code chart was ordered by frequency rather than by exit code.
- Generating a project config with no config directory set surfaced a raw error instead of pointing at Analysis Control.
- `merge-logs --job-ids` raised on a log written without a job id and reported it as though the file were unreadable.
- A log that merged but could not be archived reported an error indistinguishable from a parse failure and was left out of the merged count. The message now points at `force-rebuild`.

### Changed
- `merge-logs` reads only `execution_*.jsonl` when scanning `_pipeline/`, instead of opening every wrapper log to find out it is not a pipeline record.

### Removed
- `calculate_duration_hours`, which had no callers.

### Tests
- First tests for `execute_sql_query_callback`, `create_query_charts`, `apply_config_dir` and `init_study`.
- `plot_utils` tests assert chart contents rather than only that a `Figure` was returned.
- Status vocabularies are checked in both directions: every offered value must exist in the schema, and every value the pipeline writes must be offered. The missing `RUNNING` slipped through the second direction.

---
## [0.16.0-alpha] – 2026-07-28

### Added
- Report section **Reported SUCCESS but Output Check Failed**: lists jobs the database recorded as successful whose output checks failed, so silent failures no longer require eyeballing two matrices.
- `generate-report --config-dir`: lists report tasks in pipeline order instead of alphabetically.
- `merge-logs` now reports how many logs it skipped because the job was killed before it could write an end event.
- `generate-config` and `generate-checks` take `--force`; without it they refuse to overwrite an existing file instead of silently replacing your settings.
- The GUI wrapper inspector shows which project and session a wrapper came from.

### Changed
- `check-outputs --session` is now required. Its value is recorded in every result row, which is what keeps a failure attributable to a session. Projects without sessions may pass any value. The GUI enforces the same rule.
- Output checks moved to a shared function used by both the CLI and the GUI, so the two cannot drift apart.
- A config key that maps to a shell variable the job cannot survive losing (`PATH`, `HOME`, `SHELL`, `PWD`, `OLDPWD`, `IFS`) is now rejected instead of silently overwriting it. Other variables, such as `LC_ALL` or `PYTHONPATH`, can still be set from a task.

### Removed
- Leftover machinery for the `merge_logs` task, which has not been defined in `config.yaml` since the task-name refactor, plus a few unused parameters and helpers. The `merge-logs` command itself is unaffected.
- `database.include_project_name` from the generated project config template. It was never read by any code.

### Fixed
- Report tasks were always listed alphabetically; the task order was read before any config was loaded.
- `check-outputs` without `--session` checked all sessions at once, so a file found in one session was reported as a pass for every session.
- Subject IDs lost their leading zeros when the check-results CSV was read back (`001` became `1`).
- A task name missing from `config.yaml` was silently skipped, and later surfaced as a misleading "Circular dependency detected".
- Job logging failures in the wrapper were never reported, because the warning checked the exit code of `tee` rather than of the logging command.
- `merge-logs` could overwrite job records from earlier runs, and left partial rows behind when a log file failed to merge.
- `generate-config` wrote `db_path` under `log/` while everything else expects `database/`, so `merge-logs` could not find a newly generated project's database.
- Array jobs ran with an empty subject when the array range was wider than the subject list.
- Submitting more than about 65 subjects at once could abort with a path-length error on Python below 3.13.
- Config values containing `$` or backticks were expanded or executed on the compute node instead of being passed through as written.
- The array job pattern was cached on first use, so switching config directory in the GUI kept applying the previous project's setting.
- Every session in a report showed the same wrapper script, so a session processed with an older container was documented with a newer one. Wrappers are now scoped to their own project and session.
- A failed run lost the original traceback, which pointed at the re-raise rather than at where it broke.

### Tests
- Added regression tests for all of the above, including the first tests that run `wrapper_functions.sh` under bash.

### Docs
- Documented the `--session` requirement, the new report section, and why a `SUCCESS` status alone does not confirm an analysis succeeded.
- Corrected where the database actually lives: `$WORK_DIR` in `database.db_path` expands to `--work` without the project name, so projects sharing a `--work` share one database while their job logs stay separate.

---
## [0.15.0-alpha] – 2026-07-21

### Added
- Config and processing scripts for the AOMIC dataset (Snoek et al., 2021).
- Group-level postprocessing scripts (t-test, LMER).
- Optional GPU support via a `gres` key in HPC resource profiles.

### Changed
- Improved container handling: local caching and refactored staging to avoid squashfuse mount timeouts.
- GUI input fields now persist across sessions.

---
## [0.14.2-alpha] – 2026-05-02

### Added
- `NEUROMAESTRO_CONFIG_DIR` environment variable: all commands that previously required `--config-dir` now fall back to this variable, making it optional. Set it once in `~/.bashrc` to avoid passing `--config-dir` on every command. Explicit `--config-dir` always takes precedence.
- `neuromaestro init` now prints a tip with the exact `export` line to add to `~/.bashrc`.

### Changed
- `neuromaestro init` no longer generates project config files. Copy `template_config.yaml` as a starting point instead.
- Report generation and GUI job monitor further enhanced for multi-session data; related functions and tests refactored for clarity.

### Docs
- Updated Getting Started, CLI Reference (run, utility commands), and README to document the new env var.

---
## [0.14.1-alpha] – 2026-04-29

### Tests
- Added test files for core, db backup, job database, and report generator.
- Expanded `test_dag.py` and `test_hpc_utils.py` coverage.

### Changed
- `check-outputs` and `generate-report` now support multiple session IDs.
- Updated container versions for qsiprep, qsirecon, and fmriprep; standardized session ID parameters across preprocessing scripts.
- Added postprocessing scripts for new modalities.

### Docs
- Updated CLI reference for `check-outputs` and `generate-report` to document multi-session usage.
- Added GitHub Actions workflow for automated handbook deployment.

---
## [0.14.0-alpha] – 2026-04-13

### Added
- **Handbook (initial release):** First complete version of the project documentation site, covering CLI reference, configuration guides, pipeline task reference, how-to guides, and internals.

---
## [0.13.2-alpha] – 2026-04-13

### Changed
- Database backup now runs on `neuromaestro merge-logs` instead of `neuromaestro run`. Each merge creates a snapshot of the database before new records are written; the last 10 backups are kept.
- `execution_id` added to database and logging: `job_status`, `command_outputs`, and `wrapper_scripts` tables now link back to the originating `pipeline_executions` row via `execution_id`.
- Refactored subject parsing and detection; job monitor callbacks now support auto-detection of subjects and wildcard session matching in `check-outputs`.
- Updated query output format for execution details in `job_db.py`.

### Tests
- Added tests for backup behavior in `merge_once`.
- Aligned `mock_db` schema with production schema; added wildcard session matching tests for `check-outputs`.

---
## [0.13.1-alpha] – 2026-04-10

### Added
- **Force rebuild:** Database and UI now support a force-rebuild option to regenerate outputs regardless of existing state.
- **Results-check template generator:** New `neuromaestro generate-checks` CLI command scaffolds a blank results-check config template.

### Changed
- Renamed task `recon_bids` → `recon` across pipeline for consistency.
- Replaced `structural` terminology with `intermed` throughout pipeline configuration and code.
- Centralized config directory references in `output_checker.py` and `preflight.py`.
- Refactored job monitor layout for improved usability.
- Refactored HTML summary report generation.
- Refactored config callbacks.

### Fixed
- Downloaded DAG visualization image was too small; corrected sizing.
- Config file could not be saved from the interface due to a callback bug.

### Other
- Added clientside callback for DAG visualization download.
- Added skip BIDS validation toggle and download DAG visualization button to interface.

---

## [0.13.0-alpha] – 2026-04-04

### Changed
- **CLI redesign (breaking):** Replaced hard-coded modality flags (`--rest-prep`, `--dwi-prep`) with two abstract flags:
  - `--bids-prep <modalities>` — for standard BIDS pipelines (e.g. fMRIPrep) that go directly from reconstruction to preprocessing.
  - `--staged-prep <modalities>` — for local staged pipelines (e.g. AFNI, FSL) that require intermediate steps (e.g. sswarper) before modality preprocessing.
  - Modalities are now declared in `config.yaml`; no backend changes are needed when adding new modalities.
- **Config refactor:** Both `config.yaml` and `hpc_config.yaml` were restructured to support the new pipeline model and to centralize HPC resource profiles and defaults.

### Added
- **Dynamic DAG visualization:** Pipeline graph is now generated and rendered dynamically from the DAG definition, replacing the previous static plot.
- **HTML summary report:** A self-contained HTML report is generated at the end of each run summarizing task outcomes, logs, and pipeline structure.
- **Resume functionality:** Tasks can now be resumed from the last successful checkpoint; each task's expected outputs are checked before re-submission.
- PBS scheduler support: HPC backend now supports both Slurm and PBS/Torque job submission.
- BIDS validation: Optional pre-run BIDS validation via pybids (warning-only, non-blocking).

### Fixed
- Fixed database configuration issue in the interface that prevented saving project settings.

### Other
- Interface: Project configuration page enhanced; callback functions reorganized.
- Tests: Added unit tests for interface, input directory resolution, PBS backend smoke tests, and task name validation.

## [0.12.2-alpha] – 2026-03-10
### Added
- Enhanced task parameter usage: CLI commands now support flexiable `--task-prep` options (e.g., `--task-prep cards`) after configuration in config files, with support for task-specific configurations like `task_afni`.
- Configurable script directories: Each project can now specify its own `script_dir` path for greater flexibility in script management.

## [0.12.1-alpha] – 2026-01-21
### Removed
- Deprecated DB function completely.

## [0.12.0-alpha] – 2025-12-15

### Added
- Automatic database file backup:
  - Each run now creates a backup.
  - Keeps a maximum of 10 backups; older backups are automatically removed.
- Default DAG job (`merge_logs`) added to automatically merge all JSON logs into a single database file after all tasks complete (archived JSONL files are excluded).  
- Standalone scripts for:
  - Manual backup of database files.
  - Manual merging of JSON logs into a database file, for flexible user use.  

### Changed
- Refactored database handling:
  - Replaced the previous DB file format with JSONL-based storage for safer, more reliable logging.  
  - Integrated new logging and merging mechanism into DAG execution flow.  

### Fixed
- Resolved critical issue where canceling jobs (e.g., via `scancel`) could corrupt the database file.  
- Improved robustness of database operations under incomplete or interrupted runs.  

### Removed
- Deprecated DB handling code prone to corruption during job interruptions.

## [0.11.1-alpha] – 2025-12-12
### Changed
- Updated `config_dir` in project config yaml.

### Fixed
- Fixed an issue where IDs could not be detected when the prefix was empty.

### Removed
- Remove WAL mode configuration from database connection setup.
- Removed hard-coded `config_dir` in dcm2bids script.

## [0.11.0-alpha] – 2025-12-10
### Changed
- Interface layout and logic were refactored for better clarity and maintainability.
- CLI command interface was revised, improving workflow handling for RS and task analyses.
- Database model and path resolution logic were improved for greater consistency.

### Added
- Database visualization page was introduced.

### Fixed
- Configuration file generation in the interface module was corrected.

### Removed
- NIfTI file viewer functionality was removed from the interface.
- `fieldmap` and `afni_surface` CLI were removed.

---

## [0.10.0-alpha] – 2025-07-06
### Added
- New CLI arguments: `session`, `prefix`, `project`.
- Automatic BIDS ID extraction.
- Project-level configuration YAML generator.
- Command history logging module.
- Job status logging system with SQL backend.
- DAG builder module and workflow plot generation.
- Environment test suite for analysis scripts.

### Changed
- Simplified resting-state pipeline; removed legacy AFNI volume-based `rest_prep`.
- Cleaned and reorganized argument structure.
- Improved debug logging (directory/file echo).
- Updated template handling, TR removal, and smoothing workflow.

### Fixed
- Enhanced workflow/error summary logging.

### Removed
- Deprecated AFNI volume-based resting-state preprocessing arguments.

---

## [0.1.0-dev] – 2025-07-01
### Added
- Initial project structure and module layout.
- Drafted CLI argument parsing and usage documentation.
- Basic DAG module structure.
- Script cleanup and inline comments.

### Changed
- Minor internal refactoring and project organization improvements.

---
