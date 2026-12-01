#!/bin/bash

# ---------------------------------- Setup ---------------------------------------------


subject="$1"

input_dir="$INPUT_DIR"
output_dir="$OUTPUT_DIR"
work_dir="$WORK_DIR"/fmriprep/sub-${subject}

mkdir -p ${work_dir}
mkdir -p ${output_dir}

# ---------------------------------- Run Processing -------------------------------------

# If you want to use HaskinsPeds template you need to make and upload it to the template folder.
# See https://fmriprep.org/en/stable/spaces.html

# --nthreads below should track cpus_per_task in hpc_config.yaml.
# To follow it automatically, replace with:  --nthreads ${SLURM_CPUS_PER_TASK:-16} \
singularity run \
                -B ${CONTAINER_DIR}:/resources \
                -B ${input_dir}:/data \
                -B ${work_dir}:/work \
                -B ${output_dir}:/output \
                -B ${FREESURFER_DIR}:/freesurfer \
        ${CONTAINER_PATH} /data /output \
        participant --participant_label ${subject} \
        -w /work \
        --nthreads 16 \
        --fs-license-file /freesurfer/${LICENSE} \
        --skip_bids_validation \
        --dummy-scans ${REMOVE_TRS} \
        --use-syn-sdc warn \
        --force syn-sdc \
        --write-graph \
        --debug all \
        --notrack \
        -t restingstate \
        --cifti-output 91k \
        --output-spaces T1w ${TEMPLATE}
