---
title: "neuromaestro run"
---

# `neuromaestro run`

```
neuromaestro run [OPTIONS]
```

---

## Required Arguments

| Argument | Description | Example |
|----------|-------------|---------|
| `--subjects` | Subject IDs — comma-separated string or path to a text file (one ID per line, or comma-separated) | `001,002` or `subjects.txt` |
| `--input` | Input data directory | `/data/BIDS` |
| `--output` | Output base directory | `/data/processed` |
| `--work` | Work base directory (logs, database, temp files) | `/data/work` |
| `--config-dir` | Path to config directory — must contain `config.yaml`, `hpc_config.yaml`, and `project_config/`. Optional if `$NEUROMAESTRO_CONFIG_DIR` is set. | `/data/config` |
| `--project` | Project name — loads `{project}_config.yaml` from `--config-dir/project_config/` | `my_study` |
| `--session` | Session or wave ID | `01` |

:::{important}
**Project name is automatically appended** to `--output` and `--work`:
- Actual output directory: `{--output}/{--project}/`
- Actual work directory: `{--work}/{--project}/`

So `--output /data/processed --project my_study` stores data under `/data/processed/my_study/`.

The database path is resolved differently: `$WORK_DIR` in the project config's
`database.db_path` expands to `--work` **without** the project name. With the default
`$WORK_DIR/database/pipeline_jobs.db`, projects sharing a `--work` also share one
database and one JSON log directory. Use a separate `--work` per project to keep
them apart.
:::

---

## Processing Options

The pipeline uses two categories of multi-step pipelines:

- **BIDS pipelines** (`--bids-prep`/`--bids-post`): containerized tools (fMRIPrep, XCP-D, QSIPrep) that take BIDS input directly. Depend on `recon` when `--prep recon` or `--prep unzip_recon` is also requested.
- **Staged pipelines** (`--staged-prep`/`--staged-post`): AFNI-based task fMRI. Staged prep tasks wait for every requested `--intermed` task. Without `--intermed` they wait for `recon` when it runs in the same command, and otherwise start right away, so the intermed outputs they read must already exist.

| Option | Values | Description |
|--------|--------|-------------|
| `--prep` | `unzip` \| `recon` \| `unzip_recon` | Data preparation |
| `--intermed` | `volume` \| `volume,bfc` \| ... | Intermed tasks (comma-separated). Staged prep tasks wait for these when given. Omit it only when the intermed outputs already exist from an earlier run |
| `--bids-prep` | `rest` \| `dwi` \| `rest,dwi` | BIDS pipeline preprocessing |
| `--bids-post` | `rest` \| `dwi` \| `rest,dwi` | BIDS pipeline postprocessing |
| `--staged-prep` | `emomatching` \| `stopsignal` \| `emomatching,stopsignal,workingmemory` | Staged pipeline preprocessing |
| `--staged-post` | `emomatching` \| `stopsignal` \| `emomatching,stopsignal,workingmemory` | Staged pipeline postprocessing |
| `--mriqc` | `individual` \| `group` \| `all` | Quality control (MRIQC) |

Pipeline section names (e.g. `rest`, `dwi`, `emomatching`) must match section names defined in `config.yaml`.

---

## Task Expansion Rules

For full dependency and parallel execution behavior, see [Pipeline Reference → CLI Flags Overview](../pipeline-reference/index.md#cli-flags-overview).

---

## Execution Options

| Option | Description |
|--------|-------------|
| `--dry-run` | Print the DAG execution plan and a summary without submitting. Wrapper scripts are still written to `{--work}/{project}/log/wrapper/` so you can inspect them. |
| `--resume` | Skip subjects whose outputs already pass checks in `{project}_checks.yaml`, and name skipped subjects whose inputs changed or that an earlier task in the run reruns. Submits full count with warning if file is missing. |
| `--skip-preflight` | Skip pre-flight config schema checks. |
| `--skip-bids-validation` | Skip BIDS format validation (runs automatically when `--bids-prep` or `--mriqc individual/all` is used without `--prep`) and the check that each subject has a directory in `--input` (which `--prep` runs skip anyway). |
| `--wait` | Wait for all submitted jobs to complete before exiting |
| `--polling-interval N` | Seconds between SLURM status polls when `--wait` is active (default: 60) |

---

## Passing Subjects

**Comma-separated:**
```bash
--subjects 001,002,003
```

**Repeated pipeline flags (both forms are equivalent):**
```bash
--staged-prep emomatching,stopsignal
--staged-prep emomatching --staged-prep stopsignal
```

This applies to the pipeline flags only. `--subjects` takes a single value: given twice, only the last one is used.

**From a text file (one ID per line, or comma-separated):**
```bash
# one per line
printf "001\n002\n003" > subjects.txt

# or comma-separated
echo "001,002,003" > subjects.txt

neuromaestro run --subjects subjects.txt ...
```

The subject prefix (`sub-`) comes from the project config `prefix` field; do not include it in subject IDs.

Subject IDs may contain only letters, digits, `.`, `_` and `-`, and must start with a letter or digit. `run` stops with an error naming any other ID, because IDs end up in generated job scripts and log paths.

`run` also stops, before anything is submitted, when a subject has no `<prefix><id>` entry in `--input`, so a mistyped ID such as `001` for `sub-0001` fails at once instead of in every job. The check reads the input directory once and is skipped when that directory holds no `<prefix>` entries at all, when `--prep` is given (its input is raw data, not one folder per subject), or with `--skip-bids-validation`.

:::{tip}
On HPC systems, pasting a long comma-separated list directly into the terminal can hit the shell's line-length limit and cause an error. If you have more than a few dozen subjects, use a text file instead.
:::

---

## `--dry-run`

Prints the DAG execution plan (each task with the tasks it waits for) and a summary, and writes every wrapper script, but does not queue anything. It does not print `sbatch` commands. Each wrapper in `{--work}/{project}/log/wrapper/` records its full submission command in a `# Submission Command:` comment near the top. Use it to:
- Verify module names and paths before a large run
- Preview SLURM array sizes (the `--array=` value in the recorded submission command)
- Inspect generated env-vars in `{--work}/{project}/log/wrapper/`

---

## `--resume`

Before submitting each task's array job, the pipeline calls `OutputChecker` to find which subjects already have valid outputs. Only pending subjects are included in the array. If a task has no pending subjects at all, it is skipped entirely and downstream tasks are submitted without a dependency on it.

Resume only leaves work out. A subject whose outputs pass is skipped even when an earlier task in the same run reruns it, although its results were built from the outputs that task replaces. A line `[resume] {task}: an upstream task reruns N of the skipped subject(s): ...` names them. To rerun them, run the task for them without `--resume` once those jobs finish. A skipped group task gets a similar line when an earlier task submits any subject. A task without an entry in the checks file submits every subject since nothing shows which are complete, so its subjects are not named in the tasks after it.

For each subject it skips, a run with `--resume` compares the input files that the subject's latest successful job in the database recorded with the disk now, as [`check-changes`](database-commands.md) does. It does not merge the job logs itself, so jobs not yet merged with `merge-logs` are not seen. A line `[resume] N job log(s) of these tasks are not merged into the database yet ...` says when there are any, with the `merge-logs` command to run first. Skipped subjects whose inputs changed are named in a line `[resume] {task}: inputs changed since the last successful run of N skipped subject(s): ...`, and a skipped group task gets a similar line. They are not rerun: pass them to `--subjects` without `--resume` to rerun them. Only modified and missing files are counted. A file of 1 MB or more whose change time or inode alone differs is not, and neither is a file added since, such as a later session of the subject. `check-changes` lists both.

Whether such a rerun replaces the earlier results depends on the task's script, so both kinds of line also say to move them away first when the script stops or skips because they exist. See [Earlier results that block a rerun](../how-to/rerun-subjects.md#earlier-results).

If `{project}_checks.yaml` is missing, `--resume` prints a warning and has no effect: all subjects are submitted.

With `--dry-run`, `--resume` checks the outputs and prints the same `[resume]` lines as a real run, and the plan and wrappers cover only the subjects it would submit. Nothing is submitted, so this previews what `--resume` will do.
