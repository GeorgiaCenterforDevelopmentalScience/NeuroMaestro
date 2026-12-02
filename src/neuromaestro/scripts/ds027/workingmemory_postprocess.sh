#!/bin/bash

# Group-level analysis: two-sample t-test (GroupA vs GroupB) per contrast.
# Resamples each subject (stats + brain mask) onto a common grid, builds a group mask,
# runs 3dttest++ (with -Clustsim) within that mask, then applies cluster-level correction
# (3dClusterize) to each stat sub-brick.
# CONTRASTS lists which per-condition coef maps to test between groups (one 3dttest++ per
# entry); it does NOT form condition-vs-condition contrasts.

# https://afni.nimh.nih.gov/pub/dist/doc/htmldoc/programs/alpha/gen_group_command.py_sphx.html#ahelp-gen-group-command-py
# https://afni.nimh.nih.gov/pub/dist/doc/htmldoc/programs/alpha/3dttest%2B%2B_sphx.html#ahelp-3dttest
# https://afni.nimh.nih.gov/pub/dist/doc/htmldoc/programs/alpha/3dClustSim_sphx.html#ahelp-3dclustsim
# https://afni.nimh.nih.gov/pub/dist/doc/htmldoc/programs/alpha/3dClusterize_sphx.html#ahelp-3dclusterize

# ---------------------------------- Setup ---------------------------------------------

# Group membership: each submitted subject's GROUP_COLUMN value in PARTICIPANTS_FILE
IFS=' ' read -ra subjects <<< "$SUBJECTS"
column=$(head -n 1 "$PARTICIPANTS_FILE" 2>/dev/null | tr '\t' '\n' | grep -nxF "$GROUP_COLUMN" | cut -d: -f1)
if [ -z "$column" ]; then
    echo "[ERROR] cannot read column '${GROUP_COLUMN}' from ${PARTICIPANTS_FILE}"; exit 1
fi

GroupA_IDS=()
GroupB_IDS=()
for sub in "${subjects[@]}"; do
    group=$(awk -F'\t' -v id="${PREFIX}${sub}" -v col="$column" '$1 == id {print $col}' "$PARTICIPANTS_FILE")
    if [ "$group" = "$GROUP_A" ]; then
        GroupA_IDS+=("$sub")
    elif [ "$group" = "$GROUP_B" ]; then
        GroupB_IDS+=("$sub")
    else
        echo "  [in neither group, skipping]: ${PREFIX}${sub} (${GROUP_COLUMN}: ${group:-not listed})"
    fi
done
echo "GroupA (${GROUP_A}): ${GroupA_IDS[*]}"
echo "GroupB (${GROUP_B}): ${GroupB_IDS[*]}"

# split the space-joined env string back into an array
IFS=' ' read -ra contrasts <<< "$CONTRASTS"

RESAMPLE_DIR="${OUTPUT_DIR}/resampled"

# a rerun starts from an empty folder, so no earlier result or resampled file is reused
if [ -n "$(ls -A "$OUTPUT_DIR" 2>/dev/null)" ]; then
    echo "[ERROR] ${OUTPUT_DIR} already holds results. Move them out of the output tree, then run this task again."; exit 1
fi

mkdir -p "$OUTPUT_DIR"
mkdir -p "$RESAMPLE_DIR"
cd "$OUTPUT_DIR" || exit 1

# Reference grid for resampling: one subject's stats define the common grid
MASTER_FILE="${INPUT_DIR}/${PREFIX}${MASTER_ID}/workingmemory_output/${PREFIX}${MASTER_ID}.results/stats.${PREFIX}${MASTER_ID}_REML+tlrc"
ALL_IDS=("${GroupA_IDS[@]}" "${GroupB_IDS[@]}")

# ---------------------------- Resample to common grid --------------------------------
# 3dttest++ requires all inputs on the same grid; align each subject to MASTER_FILE
for sub in "${ALL_IDS[@]}"; do
    results_dir="${INPUT_DIR}/${PREFIX}${sub}/workingmemory_output/${PREFIX}${sub}.results"

    orig_file="${results_dir}/stats.${PREFIX}${sub}_REML+tlrc"
    orig_mask="${results_dir}/full_mask.${PREFIX}${sub}+tlrc"

    resamp_file="${RESAMPLE_DIR}/stats.${PREFIX}${sub}_REML+tlrc"
    resamp_mask="${RESAMPLE_DIR}/full_mask.${PREFIX}${sub}+tlrc"

    if [ ! -f "${orig_file}.HEAD" ]; then
        echo "  [missing source, skipping]: ${PREFIX}${sub}"
        continue
    fi

    echo "  resampling: ${PREFIX}${sub} ..."
    3dresample -master "$MASTER_FILE" -prefix "$resamp_file" -inset "$orig_file" >/dev/null 2>&1

    if [ -f "${orig_mask}.HEAD" ]; then
        3dresample -master "$MASTER_FILE" -rmode NN -prefix "$resamp_mask" -inset "$orig_mask" >/dev/null 2>&1
    fi
done
echo "resampling done"

# ------------------------------- Build the group mask --------------------------------
# intersection of the resampled subject masks; restricts 3dttest++ (including its Clustsim)
GROUP_MASK="${OUTPUT_DIR}/group_mask+tlrc"
3dmask_tool -input "${RESAMPLE_DIR}"/full_mask.*+tlrc.HEAD -frac "${MASK_FRAC}" -prefix "$GROUP_MASK" >/dev/null 2>&1

mask_args=()
if [ -f "${GROUP_MASK}.HEAD" ]; then
    mask_args=(-mask "$GROUP_MASK")
else
    echo "[warn] no group mask built; running without a mask"
fi

# ---------------------------------- Group comparison ---------------------------------

# For each contrast, assemble the two groups' "label dataset[coef]" pairs and run 3dttest++.

for contrast in "${contrasts[@]}"; do
    out_prefix="Stats_GroupA_vs_GroupB_${contrast}"
    echo "processing: ${contrast}"

    # "label dataset[coef]" pairs per group (label selector, no 3dinfo needed)
    group_a=()
    n_a=0
    for sub in "${GroupA_IDS[@]}"; do
        f="${RESAMPLE_DIR}/stats.${PREFIX}${sub}_REML+tlrc"
        if [ -f "${f}.HEAD" ]; then
            group_a+=( "${PREFIX}${sub}" "${f}[${contrast}#0_Coef]" )
            n_a=$((n_a + 1))
        fi
    done

    group_b=()
    n_b=0
    for sub in "${GroupB_IDS[@]}"; do
        f="${RESAMPLE_DIR}/stats.${PREFIX}${sub}_REML+tlrc"
        if [ -f "${f}.HEAD" ]; then
            group_b+=( "${PREFIX}${sub}" "${f}[${contrast}#0_Coef]" )
            n_b=$((n_b + 1))
        fi
    done

    if [ "$n_a" -eq 0 ] || [ "$n_b" -eq 0 ]; then
        echo "  [skip] not enough subjects (GroupA: ${n_a}, GroupB: ${n_b})"
        continue
    fi

    # relative -prefix + cd: 3dttest++ -Clustsim rejects an absolute -prefix.
    # to control for nuisance variables, add: -covariates cov.1D -center DIFF
    3dttest++ -prefix "$out_prefix" "${mask_args[@]}" -AminusB \
        -setA GroupA "${group_a[@]}"                            \
        -setB GroupB "${group_b[@]}"                            \
        -Clustsim "$CLUSTSIM"

    echo "  done (GroupA: ${n_a}, GroupB: ${n_b})"

    # ---------------------- Multiple-comparison correction -------------------------------
    # 3dttest++ -Clustsim already computed per-contrast cluster tables (.CSimA .1D + embedded
    # header attrs); look up the size for (PTHR, ATHR) and apply 3dClusterize to each stat
    # sub-brick. -Clustsim auto-enables -toz, so the stat is "<base>_Zscr" and the effect
    # estimate is "<base>_mean".
    dset="${OUTPUT_DIR}/${out_prefix}+tlrc"
    clustsim_table="${OUTPUT_DIR}/${out_prefix}.CSimA.NN${NN}_bisided.1D"

    # skip contrasts with no result or no embedded clustsim table
    if [ ! -f "${dset}.HEAD" ]; then
        continue
    fi
    if [ ! -f "$clustsim_table" ]; then
        echo "  [no clustsim table for ${contrast}, skipping correction]"
        continue
    fi

    # cluster-size threshold (voxels) for this (PTHR, ATHR) from the embedded table
    min_cluster=$(1d_tool.py -infile "$clustsim_table" -csim_pthr "$PTHR" -csim_alpha "$ATHR" \
                             -csim_show_clustsize -verb 0 2>/dev/null | tail -n 1)
    if [ -z "$min_cluster" ]; then
        echo "  [could not read cluster size for ${contrast}, skipping]"
        continue
    fi

    # threshold each stat sub-brick (between-group + each group) and keep surviving clusters
    for base in GroupA-GroupB GroupA GroupB; do

        # ithr: z-stat sub-brick to threshold on; idat: matching effect (mean) to report
        z_index=$(3dinfo -label2index "${base}_Zscr" "$dset" 2>/dev/null)
        if [ -z "$z_index" ]; then
            echo "  [no '${base}_Zscr' in ${contrast}, skipping]"
            continue
        fi

        mean_index=$(3dinfo -label2index "${base}_mean" "$dset" 2>/dev/null)
        mean_args=()
        if [ -n "$mean_index" ]; then
            mean_args=(-idat "$mean_index" -pref_dat "clusters_${contrast}_${base}_dat.nii.gz")
        fi

        # voxelwise p=PTHR (bisided) + cluster size -> surviving-cluster map
        3dClusterize -inset "$dset" -ithr "$z_index" "${mean_args[@]}" "${mask_args[@]}" -NN "$NN" \
            -bisided "p=$PTHR" -clust_nvox "$min_cluster"                                       \
            -pref_map "clusters_${contrast}_${base}.nii.gz" >/dev/null 2>&1
        echo "  clusterized ${contrast}/${base}: ithr=${z_index}, p=${PTHR}, nvox>=${min_cluster}"
    done
done
