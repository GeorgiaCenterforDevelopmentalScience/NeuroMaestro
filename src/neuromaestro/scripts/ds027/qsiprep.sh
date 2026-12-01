#!/bin/bash

# ---------------------------------- Setup ---------------------------------------------

subject="$1"

work_dir="$WORK_DIR"/qsiprep/sub-${subject}

mkdir -p ${work_dir}
mkdir -p ${OUTPUT_DIR}

echo "work dir: ${work_dir}"

# ---------------------------------- Run Processing -------------------------------------
# https://qsiprep.readthedocs.io/en/latest/quickstart.html
# NOTE: dwi/*.json in INPUT_DIR must have TotalReadoutTime, or gather_inputs crashes (no CLI override)

# --nthreads below should track cpus_per_task in hpc_config.yaml.
# To follow it automatically, replace with:  --nthreads ${SLURM_CPUS_PER_TASK:-16} \
singularity run \
                -B ${CONTAINER_DIR}:/resources \
                -B ${INPUT_DIR}:/data \
                -B ${work_dir}:/work \
                -B ${OUTPUT_DIR}:/output \
                -B ${FREESURFER_DIR}:/freesurfer \
        ${CONTAINER_PATH} /data /output \
        participant --participant-label ${subject} \
        -w /work \
        --nthreads 16 \
        --omp-nthreads 8 \
        --fs-license-file /freesurfer/${LICENSE} \
        --skip-bids-validation \
        --anatomical-template ${TEMPLATE} \
        --output-resolution ${OUTPUT_RESOLUTION} \
        --unringing-method ${UNRINGING_METHOD} \
        --use-syn-sdc warn \
        --force-syn \
        --notrack
