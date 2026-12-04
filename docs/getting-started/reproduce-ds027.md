---
title: Reproduce the Published Example
---

# Reproduce the Published Example (AOMIC-PIOP2)

Every other page in this documentation uses an invented project called `my_study`, because the paths and task names you will use are your own. This page is the exception. It walks through the one run that is fully reproducible from public data: the AOMIC-PIOP2 demonstration reported in the pipeline's methods paper.

The pipeline ships a matched config bundle for it (`ds027`), so you can run the same 13 tasks over the same 30 participants and compare against the reference outcome at the bottom of this page.

:::{note}
`ds027` is the internal project name for the run. The dataset itself is OpenNeuro accession **`ds002790`**, AOMIC-PIOP2 (Snoek et al., 2021, *Scientific Data*). It is openly downloadable with no access application.
:::

---

## What the reference run covered

| | |
|---|---|
| Participants | 30 (`sub-0001` to `sub-0030`) |
| Tasks | 13 |
| Jobs | 274 (270 per-subject array elements plus 4 group-level jobs) |
| Session label | `01` (nominal; AOMIC-PIOP2 has no session level) |

AOMIC ships as BIDS already, so the run starts at `--intermed volume`. The `unzip` and `recon` prep tasks are not exercised here. For those, see [Prep Pipeline](../pipeline-reference/prep.md).

The 13 tasks are:

| Stage | Flag | Tasks |
|-------|------|-------|
| Intermed | `--intermed volume` | `volume` |
| Resting-state | `--bids-prep rest --bids-post rest` | `rest_preprocess`, `rest_post` |
| DWI | `--bids-prep dwi --bids-post dwi` | `dwi_preprocess`, `dwi_post` |
| Task fMRI | `--staged-prep emomatching,stopsignal,workingmemory` | 3 preprocess tasks |
| Task fMRI group | `--staged-post emomatching,stopsignal,workingmemory` | 3 postprocess tasks |
| QC | `--mriqc all` | `mriqc_preprocess`, `mriqc_post` |

---

## Step 1: Download the data

The reference run used the first 30 participants by identifier, `sub-0001` to `sub-0030`. Download them into `{output}/{project}/BIDS`, which is where the pipeline expects raw BIDS data to sit and where the `recon` rule in `ds027_checks.yaml` resolves its `output_path`. Metadata first, then the subject directories:

```bash
BIDS_DIR=/path/to/ds027_out/ds027/BIDS
mkdir -p "$BIDS_DIR"

aws s3 sync --no-sign-request --region eu-west-1 \
  s3://openneuro.org/ds002790 "$BIDS_DIR" \
  --exclude "*" --include "*.tsv" --include "*.json" --exclude "derivatives/*"

for s in $(tail -n +2 "$BIDS_DIR/participants.tsv" | cut -f1 | head -30); do
  aws s3 sync --no-sign-request --region eu-west-1 \
    s3://openneuro.org/ds002790/$s "$BIDS_DIR/$s"
done
```

`$BIDS_DIR` is what you pass as `--input`, and `/path/to/ds027_out` is what you pass as `--output`. Putting the data elsewhere still runs, but the `recon` check in Step 7 then finds nothing and reports every participant as missing raw data.

---

## Step 2: Create the config directory

```bash
neuromaestro init /path/to/ds027_study
```

`neuromaestro init` copies every bundled project config and check file, so `ds027_config.yaml` and `ds027_checks.yaml` are already in place. It also copies the `ds027` scripts, 13 task scripts plus `make_afni_timing.py` for Step 3, into `scripts/ds027/`, where the config's `scripts_dir` already points:

```
/path/to/ds027_study/
├── config/
│   ├── config.yaml
│   ├── hpc_config.yaml
│   ├── project_config/
│   │   └── ds027_config.yaml       ← the bundle you will use
│   └── results_check/
│       └── ds027_checks.yaml
└── scripts/
    └── ds027/                      ← its scripts
```

`config.yaml` already defines the `emomatching`, `stopsignal`, and `workingmemory` staged sections, so no edits are needed there.

### Paths you must change

`ds027_config.yaml` is shipped with the paths of the original cluster, so they are site-specific. Replace each of the following with the equivalent on your system:

| Field | Shipped value | What it needs to be |
|-------|--------------|---------------------|
| `envir_dir.container_dir` | a site path | Directory holding the `.sif` containers |
| `envir_dir.template_dir` | a site path | Directory holding the AFNI template named by `TEMPLATE` |
| `envir_dir.freesurfer_dir` | a site path | Directory containing `license.txt` |
| `envir_dir.stimulus_dir` | a site path | Timing files generated in Step 3 |
| `envir_dir.participants_file` | a site path | `$BIDS_DIR/participants.tsv` from Step 1. The `stopsignal` and `workingmemory` group comparisons split the submitted participants by its `education_category` column, `academic` against `applied`, and skip anyone in neither |
| `envir_dir.stage_dir` | `/tmp` | A disk local to each compute node, where the container images are copied before a job runs. `/tmp` works on most clusters. Delete the line to run the images from `container_dir` directly. See [Staging container images](../configuration/project-config.md#stage-dir) |
| `global_python` | a site path | The second line activates the Python environment used for job logging on the compute nodes. Point it at a Python 3.11 or newer environment with `typer`, such as the one NeuroMaestro is installed in. Depending on your site, AFNI's Python tools may run in this environment too: if it lacks `matplotlib`, the AFNI QC pages fall back to a simpler style. See [`global_python`](../configuration/project-config.md#global-python) |

The `global_python` and `modules` blocks use Lmod module names from the original cluster (`ml AFNI/24.3.06-foss-2023a` and similar). Substitute the module names your site actually provides. See [Project Config Guide](../configuration/project-config.md).

Container versions referenced by the bundle are fMRIPrep 25.2.5, XCP-D 0.11.0rc1, QSIPrep 1.0.0, QSIRecon 1.2.0, MRIQC 24.0.2, and AFNI 24.3.06. Different versions will run, but outputs will not match the reference exactly.

Resource profiles come from `hpc_config.yaml`, which is cluster-wide rather than per-project. Adjust partition names, time limits, and memory to your scheduler before submitting. See [HPC Config](../configuration/hpc-config.md).

---

## Step 3: Generate the AFNI timing files

The three task fMRI pipelines are AFNI based and consume `stim_times` files rather than the BIDS `events.tsv` directly. `make_afni_timing.py`, copied into `scripts/ds027/` in Step 2, converts them and writes one `.1D` per condition per subject. Set `ROOT` to the BIDS directory from Step 1 and `OUT_DIR` to where the timing files should go, at the top of the script, then run it:

```bash
python3 /path/to/ds027_study/scripts/ds027/make_afni_timing.py
```

Point `envir_dir.stimulus_dir` at `OUT_DIR`. The scripts expect one subdirectory per subject, named with the full BIDS ID (`sub-0001`).

:::{important}
Without these files, the `emomatching`, `stopsignal`, and `workingmemory` tasks have no regressors to model.
:::

---

## Step 4: Build the subject list

```bash
neuromaestro detect-subjects /path/to/ds027_out/ds027/BIDS --prefix "sub-" --output subjects.txt
```

This writes bare IDs (`0001`, `0002`, ...). The reference run used the first 30.

---

## Step 5: Dry-run

```bash
neuromaestro run \
  --subjects subjects.txt \
  --input /path/to/ds027_out/ds027/BIDS \
  --output /path/to/ds027_out \
  --work /path/to/ds027_work \
  --config-dir /path/to/ds027_study/config \
  --project ds027 --session 01 \
  --intermed volume \
  --bids-prep rest,dwi --bids-post rest,dwi \
  --staged-prep emomatching,stopsignal,workingmemory \
  --staged-post emomatching,stopsignal,workingmemory \
  --mriqc all \
  --dry-run
```

The printed DAG plan should list 13 tasks. Preflight catches config errors here, before anything is queued: missing required keys, module names a task uses but the config does not define, and unknown profile names. It does not check that the modules or containers exist on the cluster.

---

## Step 6: Submit

Drop `--dry-run` and the same command submits the run:

```bash
neuromaestro run \
  --subjects subjects.txt \
  --input /path/to/ds027_out/ds027/BIDS \
  --output /path/to/ds027_out \
  --work /path/to/ds027_work \
  --config-dir /path/to/ds027_study/config \
  --project ds027 --session 01 \
  --intermed volume \
  --bids-prep rest,dwi --bids-post rest,dwi \
  --staged-prep emomatching,stopsignal,workingmemory \
  --staged-post emomatching,stopsignal,workingmemory \
  --mriqc all
```

Nine tasks are submitted as 30-element array jobs. The three staged postprocess tasks and `mriqc_post` are group-level and submit as single jobs that wait on their upstream array.

---

## Step 7: Verify

**Merge the JSONL logs into the database.** The positional argument is the directory that contains `database/`. With the bundle's default `db_path` of `$WORK_DIR/database/pipeline_jobs.db`, that is your `--work` value **without** the project name appended:

```bash
neuromaestro merge-logs /path/to/ds027_work
```

**Check the outputs.** Here `--work` is the output data root, meaning your `--output` value **with** the project name appended. It is the directory that directly contains `BIDS/`, `AFNI_derivatives/`, `BIDS_derivatives/`, and `quality_control/`:

```bash
neuromaestro check-outputs \
  --project ds027 \
  --work /path/to/ds027_out/ds027 \
  --config-dir /path/to/ds027_study/config \
  --subjects subjects.txt \
  --session 01
```

This writes `check_results_{timestamp}.csv` into that same directory.

**Generate the report**, passing the CSV from the previous step:

```bash
neuromaestro generate-report \
  --db-path /path/to/ds027_work/database/pipeline_jobs.db \
  --project ds027 \
  --session 01 \
  --config-dir /path/to/ds027_study/config \
  --check-results /path/to/ds027_out/ds027/check_results_{timestamp}.csv
```

See [Post-Run Verification](../how-to/post-run-verification.md) for what each command reports and how to read the disagreements between them.

---

## Reference outcome

These are the numbers from the original run. They depend on tool versions and cluster behaviour, so treat them as a comparison target rather than a guarantee.

**Job outcomes:** 261 SUCCESS, 13 FAILED, 0 CANCELLED.

**Output checks:** 21 of 30 participants passed every per-subject check. The nine that did not:

| Participants | Cause |
|--------------|-------|
| `0001` | No emomatching run in the raw data |
| `0010` | No emomatching and no resting-state run in the raw data |
| `0007`, `0008`, `0014`, `0015` | fMRIPrep failure |
| `0005` | MRIQC failure |
| `0002` | No timing file for one stop-signal condition, see below |
| `0004` | False positive, see below |

Two results are worth understanding before you read your own report:

**`0002` has no timing file for one condition.** This participant inhibited every stop trial, so the `unsuccesful_stop` condition had zero events and no timing file was written for it. `afni_proc.py` checks the timing files before it writes the processing script, so the `stopsignal_preprocess` job stops there, the database records it as FAILED, and the job log names the missing file.

**`0004` `rest_post` is a false positive.** XCP-D succeeded, but its report HTML came in at 20 KB against a 50 KB minimum in `ds027_checks.yaml`, so the check failed on a file size threshold rather than on a real problem. HTML size thresholds are a weak signal. Completeness judgements should rest on the data files.

:::{note}
The group-level outputs from the three `_postprocess` tasks are illustrative of the coordination layer only. They are not intended as neuroscience findings, and no interpretation of them is offered here or in the paper.
:::
