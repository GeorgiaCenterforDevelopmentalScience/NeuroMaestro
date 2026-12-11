---
title: Rerun Specific Subjects
---

# How To: Rerun Specific Subjects

## Scenario

Some subjects failed or produced incomplete outputs and you want to reprocess only them, without resubmitting the subjects that already completed successfully.

## Option 1: Explicit Subject List

Pass only the failing subjects to `--subjects`:

```bash
neuromaestro run \
  --subjects 003,007,012 \
  --input /data/BIDS \
  --output /data/processed \
  --work /data/work \
  --config-dir /data/config \
  --project my_study \
  --session 01 \
  --intermed volume \
  --bids-prep rest
```

(earlier-results)=
### Earlier results that block a rerun

A rerun replaces a subject's earlier results only if the task's script does. `afni_proc.py`, which the bundled AFNI tasks use, stops without processing when the subject's results folder already exists, and the bundled AFNI group scripts stop with an error when their output folder is not empty. Move those results out of the output tree before rerunning, for example:

```bash
mkdir -p /data/old/sub-003
mv /data/processed/my_study/AFNI_derivatives/sub-003/emomatching_output /data/old/sub-003/
mv /data/processed/my_study/postprocessing/emomatching /data/old/emomatching_group
```

### Finding which subjects failed

Query the job database (run `neuromaestro merge-logs /data/work` first so the latest results are in it):

```bash
sqlite3 /data/work/database/pipeline_jobs.db \
  "SELECT DISTINCT subject FROM job_status
   WHERE task_name = 'rest_preprocess' AND status = 'FAILED';"
```

Or use `check-outputs` to find subjects with missing files. Its `--work` is the output data root (`--output` with the project name appended):

```bash
neuromaestro check-outputs \
  --project my_study \
  --work /data/processed/my_study \
  --config-dir /data/config \
  --subjects $(cat all_subjects.txt | tr '\n' ',') \
  --session 01 \
  --task rest_preprocess
```

Then create a file with just those IDs and pass it:

```bash
# subjects_failed.txt
003
007
012

neuromaestro run --subjects subjects_failed.txt ...
```

## Option 2: `--resume` Flag

If you want the pipeline to automatically skip subjects that already have valid outputs, pass all subjects:

```bash
neuromaestro run \
  --subjects 001,002,003,007,012 \
  --input /data/BIDS \
  --output /data/processed \
  --work /data/work \
  --config-dir /data/config \
  --project my_study \
  --session 01 \
  --intermed volume \
  --resume
```

The pipeline checks `{project}_checks.yaml` for each task and excludes subjects that already passed. For each task where it skipped some, it prints a `[resume] {task}: N of M subject(s) incomplete: ...` line naming the ones it submits. Tasks it skips as a whole are listed once, in a `[resume] Complete, skipped: ...` line. Subjects with missing or incomplete outputs are submitted as normal. Skipped subjects whose input files changed since their last successful run, or that an earlier task in the same run reruns, are named but not rerun. To rerun them, use Option 1 with their IDs, in the second case once the earlier task's jobs finish. See [`run --resume`](../cli-reference/run.md) for details.

:::{note}
`--resume` requires `{project}_checks.yaml` to exist inside `<config-dir>/results_check/`. See [Output Checks Configuration](../configuration/output-checks.md) for how to define check rules.
:::

## Option 3: Dry-Run First

Always validate your subject list before a large rerun:

```bash
neuromaestro run --subjects subjects_failed.txt \
  --project my_study --config-dir /data/config ... \
  --intermed volume --dry-run
```

This prints the DAG execution plan and a summary, and writes the wrapper scripts to `{--work}/{project}/log/wrapper/` without queuing anything. Each wrapper records its full submission command, including the `--array=` range, in a `# Submission Command:` comment. With `--resume`, the dry run skips the subjects a real run would skip and prints the same `[resume]` lines, so the plan covers only the subjects that would be submitted.
