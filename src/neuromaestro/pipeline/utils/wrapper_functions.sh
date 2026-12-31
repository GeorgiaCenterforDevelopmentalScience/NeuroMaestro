#!/bin/bash

# Report a failed logging call. Needed because these calls are piped into tee,
# so $? reflects tee rather than the command; callers pass ${PIPESTATUS[0]}.
warn_if_failed() {
    local status="$1"
    local what="$2"
    if [ "${status:-0}" -ne 0 ]; then
        echo "WARNING: Failed to $what (exit $status)" | tee -a "$LOG_PATH"
    fi
}

# SLURM, PBS Pro and Torque name these differently. Unexported, so task configs cannot shadow them.
resolve_scheduler_ids() {
    ARRAY_INDEX="${SLURM_ARRAY_TASK_ID:-${PBS_ARRAY_INDEX:-${PBS_ARRAYID:-}}}"
    if [ -n "$SLURM_JOB_ID" ]; then
        SCHED_JOB_ID="$SLURM_JOB_ID"
        if [ -n "$SLURM_ARRAY_JOB_ID" ] && [ -n "$SLURM_ARRAY_TASK_ID" ]; then
            FULL_JOB_ID="${SLURM_ARRAY_JOB_ID}_${SLURM_ARRAY_TASK_ID}"
        else
            FULL_JOB_ID="$SLURM_JOB_ID"
        fi
    else
        # a PBS array subjob id already carries its index, e.g. 1234[3].server
        SCHED_JOB_ID="${PBS_JOBID:-}"
        FULL_JOB_ID="${PBS_JOBID:-}"
    fi
}

# Global cleanup handler for signals
cleanup_on_signal() {
    local signal_name="$1"
    local exit_code="$2"
    
    echo "" | tee -a "$LOG_PATH" 2>/dev/null
    echo "=== Job Interrupted: $(date) ===" | tee -a "$LOG_PATH" 2>/dev/null
    echo "Signal: $signal_name (exit code: $exit_code)" | tee -a "$LOG_PATH" 2>/dev/null
    
    # Log cancellation to JSON
    if [ -n "$SUBJECT_ID" ] && [ -n "$TASK_NAME" ] && [ -n "$DB_PATH" ]; then
        echo "Logging cancellation..." | tee -a "$LOG_PATH" 2>/dev/null
        
        resolve_scheduler_ids
        local full_job_id="$FULL_JOB_ID"

        python3 "$SCRIPT_DIR/utils/job_db.py" log_end \
            "$SUBJECT_ID" "$TASK_NAME" "CANCELLED" \
            --exit-code "$exit_code" \
            --error-msg "Job interrupted by $signal_name" \
            --session "${SESSION:-}" \
            --job-id "$full_job_id" \
            --db-path "$DB_PATH" 2>&1 | tee -a "$LOG_PATH"
    fi
    
    echo "Cleanup complete, exiting..." | tee -a "$LOG_PATH" 2>/dev/null
    exit "$exit_code"
}

# Register signal handlers
trap 'cleanup_on_signal SIGTERM 143' SIGTERM
trap 'cleanup_on_signal SIGINT 130' SIGINT
trap 'cleanup_on_signal SIGHUP 129' SIGHUP

# Get SLURM job duration from accounting
get_slurm_duration() {
    local job_id="$1"
    
    if [ -z "$job_id" ]; then
        echo ""
        return
    fi
    
    # Wait for SLURM accounting to update
    sleep 2
    
    # Try to get elapsed time from sacct
    if command -v sacct &> /dev/null; then
        local elapsed=$(sacct -j "$job_id" --format=ElapsedRaw --noheader --parsable2 2>/dev/null | head -n 1 | tr -d ' ')
        
        if [ -n "$elapsed" ] && [ "$elapsed" -gt 0 ]; then
            echo "$elapsed"
            return
        fi
    fi
    
    echo ""
}

# Main wrapper execution function
execute_wrapper() {
    local script_path="$1"
    
    # Parse subjects array
    IFS=' ' read -ra subjects_array <<< "$SUBJECTS"
    NUM_SUBJECTS=${#subjects_array[@]}

    resolve_scheduler_ids

    # Select subject based on array task ID
    if [ -n "$ARRAY_INDEX" ] && [ "$NUM_SUBJECTS" -gt 0 ]; then
        local idx=$((ARRAY_INDEX - 1))
        # Guard against an array range wider than the subject list (e.g. a
        # hand-edited --array range): bash would silently yield "".
        if [ "$idx" -lt 0 ] || [ "$idx" -ge "$NUM_SUBJECTS" ]; then
            echo "Array task $ARRAY_INDEX has no matching subject (only $NUM_SUBJECTS provided); exiting."
            return 0
        fi
        subject="${subjects_array[$idx]}"
    else
        subject="${subjects_array[0]}"
    fi
    
    # Export for signal handler access
    export SUBJECT_ID="$subject"
    
    # Setup task name
    if [ -n "$TASK_NAME" ]; then
        task_name="$TASK_NAME"
    else
        if [[ "$script_path" == *.py ]]; then
            task_name=$(basename "$script_path" .py)
        else
            task_name=$(basename "$script_path" .sh)
        fi
    fi
    export TASK_NAME="$task_name"
    
    # Setup log directories
    if [ -n "$ARRAY_INDEX" ]; then
        SUB_LOG_DIR="$LOG_DIR/$task_name/sub-${subject}"
    else
        SUB_LOG_DIR="$LOG_DIR/$task_name"
    fi
    mkdir -p "$SUB_LOG_DIR"

    # Create log file with timestamp and job_id
    timestamp=$(date +%Y%m%d_%H%M%S)
    if [ -n "$ARRAY_INDEX" ]; then
        LOG_PATH="$SUB_LOG_DIR/${task_name}_${SCHED_JOB_ID}_${ARRAY_INDEX}_${timestamp}.log"
    else
        LOG_PATH="$SUB_LOG_DIR/${task_name}_${SCHED_JOB_ID}_${timestamp}.log"
    fi
    
    export SUB_LOG_DIR LOG_PATH

    # Setup database path
    if [ -z "$DB_PATH" ]; then
        DB_PATH="$WORK_DIR/database/pipeline_jobs.db"
    fi
    export DB_PATH
    export EXECUTION_ID="${EXECUTION_ID:-}"
    
    # Create and source environment file
    if ! create_env_file; then
        echo "ERROR: Could not write the job environment file in ${TMPDIR:-/tmp}" | tee -a "$LOG_PATH"
        return 1
    fi
    source "$ENV_FILE"
    # read once; one per job would otherwise pile up in the node's /tmp
    rm -f "$ENV_FILE"
    
    # Execute the actual script with logging
    execute_script_with_logging "$script_path" "$subject" "$task_name"
}

# One export line, quoted so the value is not expanded again when the file is sourced
_export_quoted() {
    printf 'export %s=%q\n' "$1" "$2"
}

# Create environment file with all necessary variables
create_env_file() {
    # mktemp, not a guessable name: other users on the node can write to /tmp too.
    ENV_FILE=$(umask 077 && mktemp "${TMPDIR:-/tmp}/neuromaestro_env.XXXXXXXXXX") || return 1
    export ENV_FILE

    {
        echo "#!/bin/bash"
        echo "# Auto-generated environment file"

        # Load global Python environment
        if [ -n "$GLOBAL_PYTHON_COMMANDS" ]; then
            echo "# Load global Python environment"
            echo "$GLOBAL_PYTHON_COMMANDS"
            echo ""
        fi

        # Load environment modules
        if [ -n "$ENV_COMMANDS" ]; then
            echo "# Load environment modules"
            echo "$ENV_COMMANDS"
            echo ""
        fi

        # Re-apply Python isolation after module load / venv activate
        cat << 'PYISO_EOF'
# Python isolation (re-applied after env setup)
export PYTHONNOUSERSITE=1
unset PYTHONPATH
PYISO_EOF

        echo "# Basic environment variables"
        _export_quoted SUBJECT_ID "$subject"
        _export_quoted NUM_SUBJECTS "$NUM_SUBJECTS"
        _export_quoted SUBJECTS_ARRAY "${subjects_array[*]}"
        _export_quoted INPUT_DIR "$INPUT_DIR"
        _export_quoted OUTPUT_DIR "$OUTPUT_DIR"
        _export_quoted WORK_DIR "$WORK_DIR"
        _export_quoted CONTAINER_DIR "$CONTAINER_DIR"
        _export_quoted LOG_DIR "$LOG_DIR"
        _export_quoted DB_PATH "$DB_PATH"
        _export_quoted TASK_NAME "$TASK_NAME"
        _export_quoted SUB_LOG_DIR "$SUB_LOG_DIR"
        _export_quoted LOG_PATH "$LOG_PATH"
        _export_quoted SESSION "${SESSION:-}"
        _export_quoted SCRIPT_DIR "$SCRIPT_DIR"
        _export_quoted EXECUTION_ID "${EXECUTION_ID:-}"

        # Export global environment variables
        if [ -n "$GLOBAL_ENV_VARS" ]; then
            echo ""
            echo "# Global environment variables"
            echo "$GLOBAL_ENV_VARS"
        fi

        # Export task-specific parameters
        if [ -n "$TASK_PARAMS" ]; then
            echo ""
            echo "# Task-specific parameters"
            echo "$TASK_PARAMS"
        fi
    } > "$ENV_FILE" || return 1
}

# Lists the job's paths and config values in its log, so task scripts need not echo them
log_job_parameters() {
    echo "Input: ${INPUT_DIR}"
    echo "Output: ${OUTPUT_DIR}"
    echo "Work: ${WORK_DIR}"
    printf '%s\n' "${GLOBAL_ENV_VARS:-}" "${TASK_PARAMS:-}" | sed -n 's/^export //p'
}

# Exports CONTAINER_PATH, the image the task runs, for a task that sets `container`
stage_container() {
    unset CONTAINER_PATH
    [ -n "${CONTAINER:-}" ] || return 0
    export CONTAINER_PATH="${CONTAINER_DIR}/${CONTAINER}"
    if [ -n "${STAGE_DIR:-}" ] && [ -f "${CONTAINER_PATH}" ]; then
        _stage_image
    fi
    echo "Container: ${CONTAINER_PATH}"
}

# Points CONTAINER_PATH at a copy in the user's private cache under STAGE_DIR, or keeps it on failure
_stage_image() {
    local cache staged
    cache="${STAGE_DIR}/${USER:-$(id -un)}_sif"
    staged="${cache}/${CONTAINER}"
    if ! (umask 077 && mkdir -p "${cache}"); then
        echo "WARNING: cannot create ${cache}, image not staged"
        return
    fi
    # a directory another user created first could hold a swapped image
    if [ -L "${cache}" ] || [ ! -O "${cache}" ] || ! chmod 700 "${cache}"; then
        echo "WARNING: ${cache} is a symlink or not your own directory, image not staged"
        return
    fi
    # one job per node copies, the others wait and reuse its copy
    (
        flock 9
        if [ "$(stat -L -c%s "${staged}" 2>/dev/null)" != "$(stat -L -c%s "${CONTAINER_PATH}")" ]; then
            if ! { cp "${CONTAINER_PATH}" "${staged}.tmp.$$" && mv -f "${staged}.tmp.$$" "${staged}"; }; then
                rm -f "${staged}.tmp.$$"
            fi
        fi
    ) 9>"${cache}/${CONTAINER}.lock"
    if [ -f "${staged}" ] && [ "$(stat -L -c%s "${staged}")" = "$(stat -L -c%s "${CONTAINER_PATH}")" ]; then
        CONTAINER_PATH="${staged}"
    else
        echo "WARNING: copying the image to ${cache} failed, image not staged"
    fi
}

# Execute script with logging
execute_script_with_logging() {
    local script_path="$1"
    local subject="$2"
    local task_name="$3"
    
    # Verify script exists
    if [ ! -f "$script_path" ]; then
        echo "ERROR: Script not found: $script_path" | tee -a "$LOG_PATH"
        return 127
    fi
    
    local bash_start_time=$(date +%s)

    resolve_scheduler_ids
    local full_job_id="$FULL_JOB_ID"
    
    echo "=== Job Start: $(date) ===" | tee -a "$LOG_PATH"
    echo "Subject: $subject" | tee -a "$LOG_PATH"
    echo "Task: $task_name" | tee -a "$LOG_PATH"
    echo "Script: $script_path" | tee -a "$LOG_PATH"
    echo "SLURM Job ID: ${full_job_id:-N/A}" | tee -a "$LOG_PATH"
    log_job_parameters >> "$LOG_PATH"
    echo "===========================================" | tee -a "$LOG_PATH"
    
    # A group job reads every subject it was given, an array task only its own
    local fingerprint_subjects="$subject"
    [ -z "$ARRAY_INDEX" ] && fingerprint_subjects="${SUBJECTS:-$subject}"
    # without --input-dir log_start records no inputs
    local fingerprint_dir="$INPUT_DIR"
    [ "${INPUT_FINGERPRINT:-}" = "off" ] && fingerprint_dir=""

    # Log start to JSON, then the fingerprint of the input files.
    python3 "$SCRIPT_DIR/utils/job_db.py" log_start \
        "$subject" "$task_name" \
        --log-file-path "$LOG_PATH" \
        --job-id "$full_job_id" \
        --node-list "$SLURM_JOB_NODELIST" \
        --session "${SESSION:-}" \
        ${EXECUTION_ID:+--execution-id "$EXECUTION_ID"} \
        ${fingerprint_dir:+--input-dir "$fingerprint_dir"} \
        --prefix "${PREFIX:-}" \
        --subjects "$fingerprint_subjects" \
        ${INPUT_FINGERPRINT_PATTERNS:+--input-patterns "$INPUT_FINGERPRINT_PATTERNS"} \
        ${INPUT_FINGERPRINT_PATHS:+--fingerprint-paths "$INPUT_FINGERPRINT_PATHS"} \
        --db-path "$DB_PATH" 2>&1 | tee -a "$LOG_PATH"
    warn_if_failed "${PIPESTATUS[0]}" "log job start"

    # a redirect, unlike a pipe into tee, keeps the function in this shell so its export reaches the script
    stage_container >> "$LOG_PATH" 2>&1

    # in the background: bash holds back the signal handlers until a foreground command has ended
    if [[ "$script_path" == *.py ]]; then
        python "$script_path" "$subject" >> "$LOG_PATH" 2>&1 &
    else
        bash "$script_path" "$subject" >> "$LOG_PATH" 2>&1 &
    fi
    wait $!
    script_status=$?
    
    local bash_end_time=$(date +%s)
    local bash_duration=$((bash_end_time - bash_start_time))
    
    echo "===========================================" | tee -a "$LOG_PATH"
    echo "=== Job End: $(date) ===" | tee -a "$LOG_PATH"
    echo "Exit code: $script_status" | tee -a "$LOG_PATH"
    echo "Bash measured duration: ${bash_duration} seconds" | tee -a "$LOG_PATH"
    
    # Try to get SLURM duration
    local slurm_duration=""
    local final_duration=$bash_duration
    
    if [ -n "$full_job_id" ]; then
        slurm_duration=$(get_slurm_duration "$full_job_id")
        
        if [ -n "$slurm_duration" ] && [ "$slurm_duration" -gt 0 ]; then
            echo "SLURM measured duration: ${slurm_duration} seconds" | tee -a "$LOG_PATH"
            final_duration=$slurm_duration
        fi
    fi
    
    echo "Final recorded duration: ${final_duration} seconds" | tee -a "$LOG_PATH"
    echo "===========================================" | tee -a "$LOG_PATH"
    
    # Log command output (skip for unzip task)
    if [ "$task_name" != "unzip" ]; then
        if [ -f "$LOG_PATH" ]; then
            output_content=$(tail -n 50 "$LOG_PATH" 2>/dev/null || echo "")
        else
            output_content=""
        fi
        
        python3 "$SCRIPT_DIR/utils/job_db.py" log_command_output \
            "$subject" "$task_name" "$(basename "$script_path")" \
            "$script_path $subject" \
            --stdout "$output_content" \
            --exit-code "$script_status" \
            --log-file-path "$LOG_PATH" \
            --job-id "$full_job_id" \
            --session "${SESSION:-}" \
            ${EXECUTION_ID:+--execution-id "$EXECUTION_ID"} \
            --db-path "$DB_PATH" 2>&1 | tee -a "$LOG_PATH"
        warn_if_failed "${PIPESTATUS[0]}" "log command output"
    fi
    
    # Log end to JSON with job_id
    if [ $script_status -eq 0 ]; then
        python3 "$SCRIPT_DIR/utils/job_db.py" log_end \
            "$subject" "$task_name" "SUCCESS" \
            --exit-code "$script_status" \
            --duration-seconds "$final_duration" \
            --session "${SESSION:-}" \
            --job-id "$full_job_id" \
            --subjects "$fingerprint_subjects" \
            ${OUTPUT_FINGERPRINT_SCOPE:+--output-scope "$OUTPUT_FINGERPRINT_SCOPE"} \
            --db-path "$DB_PATH" 2>&1 | tee -a "$LOG_PATH"
        warn_if_failed "${PIPESTATUS[0]}" "log job end"
    else
        python3 "$SCRIPT_DIR/utils/job_db.py" log_end \
            "$subject" "$task_name" "FAILED" \
            --error-msg "Script failed with exit code $script_status" \
            --exit-code "$script_status" \
            --duration-seconds "$final_duration" \
            --session "${SESSION:-}" \
            --job-id "$full_job_id" \
            --db-path "$DB_PATH" 2>&1 | tee -a "$LOG_PATH"
        warn_if_failed "${PIPESTATUS[0]}" "log job end"
    fi

    return $script_status
}