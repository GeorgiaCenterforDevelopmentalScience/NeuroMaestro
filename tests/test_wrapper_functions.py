"""
test_wrapper_functions.py — Tests for pipeline/utils/wrapper_functions.sh

Only the units that can run without a scheduler are covered:
  - execute_wrapper array-index guard (exits cleanly when the array range is
    wider than the subject list)
  - warn_if_failed (logging failures were masked by the tee pipeline)
  - resolve_scheduler_ids (array index and job id under SLURM, PBS Pro and Torque)
  - execute_script_with_logging (exit code and end status of the task script)
  - cleanup_on_signal (a job cancelled while its task script runs)
  - create_env_file (Python isolation after module loads, private file, values sourced verbatim)
  - stage_container (the image path a task sees, and its private node-local copy)
"""

import getpass
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

import neuromaestro

WRAPPER = Path(neuromaestro.__file__).parent / "pipeline" / "utils" / "wrapper_functions.sh"


def run_bash(script: str, env: dict = None) -> subprocess.CompletedProcess:
    body = f'source "{WRAPPER.as_posix()}"\n{script}\n'
    return subprocess.run(
        ["bash", "-c", body],
        capture_output=True, text=True, env={**(env or {}), "PATH": "/usr/bin:/bin"},
    )


class TestArrayIndexGuard:

    def _run(self, num_subjects, array_task_id, extra_env=None):
        subjects = " ".join(f"{i:03d}" for i in range(1, num_subjects + 1))
        return run_bash(
            'execute_wrapper /nonexistent/script.sh\n'
            'echo "rc=$?"',
            env={"SUBJECTS": subjects, "SLURM_ARRAY_TASK_ID": str(array_task_id),
                 **(extra_env or {})},
        )

    def test_index_beyond_subject_count_exits_zero(self):
        result = self._run(num_subjects=2, array_task_id=5)
        assert "rc=0" in result.stdout

    def test_index_beyond_subject_count_reports_reason(self):
        result = self._run(num_subjects=2, array_task_id=5)
        assert "has no matching subject" in result.stdout

    def test_out_of_range_does_not_create_log_dirs(self, tmp_path):
        subjects = "001 002"
        log_dir = tmp_path / "log"
        run_bash(
            'execute_wrapper /nonexistent/script.sh',
            env={"SUBJECTS": subjects, "SLURM_ARRAY_TASK_ID": "9",
                 "LOG_DIR": str(log_dir), "TASK_NAME": "task1"},
        )
        assert not log_dir.exists()

    def test_boundary_index_equal_to_count_is_rejected(self):
        # 2 subjects -> valid task ids are 1 and 2; id 3 maps to index 2
        result = self._run(num_subjects=2, array_task_id=3)
        assert "has no matching subject" in result.stdout

    def test_last_valid_index_is_not_rejected(self, tmp_path):
        # Proceeds past the guard and stops at the missing script instead.
        result = self._run(num_subjects=2, array_task_id=2,
                           extra_env={"LOG_DIR": str(tmp_path / "log"),
                                      "TASK_NAME": "task1"})
        assert "has no matching subject" not in result.stdout
        assert "Script not found" in result.stdout


class TestWarnIfFailed:

    def test_nonzero_status_emits_warning(self):
        result = run_bash('LOG_PATH=/dev/null; warn_if_failed 1 "log job start"')
        assert "WARNING: Failed to log job start" in result.stdout

    def test_nonzero_status_includes_exit_code(self):
        result = run_bash('LOG_PATH=/dev/null; warn_if_failed 42 "log job end"')
        assert "exit 42" in result.stdout

    def test_zero_status_is_silent(self):
        result = run_bash('LOG_PATH=/dev/null; warn_if_failed 0 "log job start"')
        assert "WARNING" not in result.stdout

    def test_empty_status_treated_as_success(self):
        result = run_bash('LOG_PATH=/dev/null; warn_if_failed "" "log job start"')
        assert "WARNING" not in result.stdout
        # without the :-0 default the test builtin errors here, which is also silent on stdout
        assert result.stderr == ""

    def test_pipestatus_captures_command_not_tee(self, tmp_path):
        # The regression: `false | tee` leaves $? at 0, so the old
        # `... | tee || echo WARNING` form never fired.
        script = tmp_path / "task.sh"
        script.write_text("exit 0\n")
        result = run_bash(
            # every job_db.py call in the wrapper goes through python3
            'python3() { return 3; }\n'
            f'LOG_PATH="{(tmp_path / "job.log").as_posix()}"\n'
            f'execute_script_with_logging "{script.as_posix()}" 001 recon'
        )
        for what in ("log job start", "log command output", "log job end"):
            assert f"WARNING: Failed to {what} (exit 3)" in result.stdout


class TestScriptExecution:

    def _run(self, tmp_path, exit_code):
        script = tmp_path / "task.sh"
        script.write_text(f"exit {exit_code}\n")
        calls = tmp_path / "calls.txt"
        result = run_bash(
            # record each job_db.py call instead of running it
            f'python3() {{ printf "%s\\n" "$*" >> "{calls.as_posix()}"; }}\n'
            f'LOG_PATH="{(tmp_path / "job.log").as_posix()}"\n'
            f'execute_script_with_logging "{script.as_posix()}" 001 recon\n'
            'echo "rc=$?"'
        )
        log_end = [c for c in calls.read_text().splitlines() if " log_end " in c]
        assert len(log_end) == 1, log_end
        return result, log_end[0]

    def test_script_exit_code_is_returned(self, tmp_path):
        result, _ = self._run(tmp_path, 7)
        assert "rc=7" in result.stdout

    def test_success_is_logged_as_success(self, tmp_path):
        _, log_end = self._run(tmp_path, 0)
        assert " log_end 001 recon SUCCESS --exit-code 0 " in log_end

    def test_failure_is_logged_as_failed(self, tmp_path):
        _, log_end = self._run(tmp_path, 7)
        assert (" log_end 001 recon FAILED --error-msg Script failed with exit code 7"
                " --exit-code 7 ") in log_end


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
class TestSignalWhileTheTaskRuns:

    @pytest.mark.parametrize("name", ["task.sh", "task.py"])
    def test_cancellation_is_logged_before_the_task_ends(self, tmp_path, name):
        started, calls = tmp_path / "started", tmp_path / "calls.txt"
        script = tmp_path / name
        script.write_text(f'touch "{started}"\nsleep 60\n')
        body = (
            f'source "{WRAPPER}"\n'
            f'python3() {{ printf "%s\\n" "${{*//$\'\\n\'/ }}" >> "{calls}"; }}\n'
            'python() { bash "$@"; }\n'
            f'SUBJECT_ID=001 TASK_NAME=recon DB_PATH=jobs.db LOG_PATH="{tmp_path / "job.log"}"\n'
            f'execute_script_with_logging "{script}" 001 recon\n'
        )
        wrapper = subprocess.Popen(["bash", "-c", body], env={"PATH": "/usr/bin:/bin"}, start_new_session=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 20
            while not started.exists():
                assert time.monotonic() < deadline, "the task script did not start"
                time.sleep(0.05)
            wrapper.send_signal(signal.SIGTERM)
            assert wrapper.wait(timeout=20) == 143
        finally:
            os.killpg(wrapper.pid, signal.SIGKILL)
            wrapper.wait()
        log_end = [c for c in calls.read_text().splitlines() if " log_end " in c]
        assert len(log_end) == 1, log_end
        assert " log_end 001 recon CANCELLED --exit-code 143 " in log_end[0]


class TestJobParameters:

    ENV = {"INPUT_DIR": "/in", "OUTPUT_DIR": "/out", "WORK_DIR": "/work",
           "GLOBAL_ENV_VARS": "export TEMPLATE_DIR='/templates'\nexport SESSION='01'",
           "TASK_PARAMS": "export REMOVE_TRS='0'\nexport NUISANCE_REGRESSORS='36P'"}

    def test_paths_and_config_values_are_listed(self):
        result = run_bash("log_job_parameters", env=self.ENV)
        assert result.stdout.splitlines() == [
            "Input: /in", "Output: /out", "Work: /work", "TEMPLATE_DIR='/templates'",
            "SESSION='01'", "REMOVE_TRS='0'", "NUISANCE_REGRESSORS='36P'"]

    def test_they_reach_the_job_log_before_the_script_output(self, tmp_path):
        script = tmp_path / "task.sh"
        script.write_text('echo "script ran"\n')
        log = tmp_path / "job.log"
        run_bash('python3() { :; }\n'
                 f'LOG_PATH="{log.as_posix()}"\n'
                 f'execute_script_with_logging "{script.as_posix()}" 001 rest', env=self.ENV)
        lines = log.read_text().splitlines()
        assert lines.index("REMOVE_TRS='0'") < lines.index("script ran")


class TestSchedulerIds:

    def _run(self, tmp_path, **env):
        result = run_bash(
            'execute_wrapper /nonexistent/script.sh >/dev/null\n'
            'echo "subject=$SUBJECT_ID log=$LOG_PATH"',
            env={"SUBJECTS": "001 002 003", "LOG_DIR": (tmp_path / "log").as_posix(),
                 "TASK_NAME": "recon", **env},
        )
        return result.stdout

    def test_pbs_pro_array_index_selects_the_subject(self, tmp_path):
        assert "subject=003" in self._run(tmp_path, PBS_ARRAY_INDEX="3", PBS_JOBID="1234[3].pbs")

    def test_torque_array_id_selects_the_subject(self, tmp_path):
        assert "subject=002" in self._run(tmp_path, PBS_ARRAYID="2", PBS_JOBID="1234-2.pbs")

    def test_slurm_index_takes_precedence(self, tmp_path):
        out = self._run(tmp_path, SLURM_ARRAY_TASK_ID="1", SLURM_JOB_ID="77", PBS_ARRAY_INDEX="3")
        assert "subject=001" in out

    def test_pbs_array_task_logs_into_its_subject_dir(self, tmp_path):
        out = self._run(tmp_path, PBS_ARRAY_INDEX="3", PBS_JOBID="1234[3].pbs")
        assert f"log={(tmp_path / 'log').as_posix()}/recon/sub-003/recon_1234[3].pbs_3_" in out

    def test_pbs_index_beyond_subject_count_is_rejected(self, tmp_path):
        result = run_bash('execute_wrapper /nonexistent/script.sh',
                          env={"SUBJECTS": "001 002", "PBS_ARRAY_INDEX": "9"})
        assert "has no matching subject" in result.stdout


class TestJobDbArguments:

    def _calls(self, tmp_path, **env):
        script = tmp_path / "task.sh"
        script.write_text("exit 0\n")
        calls = tmp_path / "calls.txt"
        # one line per call: --stdout carries the multi-line log tail
        stub = 'python3() { printf "%s\\n" "${*//$\'\\n\'/ }" >> "' + calls.as_posix() + '"; }\n'
        run_bash(
            stub
            + f'LOG_PATH="{(tmp_path / "job.log").as_posix()}"\n'
            + f'execute_script_with_logging "{script.as_posix()}" 001 recon',
            env=env,
        )
        lines = calls.read_text().splitlines()
        assert len(lines) == 3, lines   # log_start, log_command_output, log_end
        return lines

    def test_empty_execution_id_is_left_out(self, tmp_path):
        # job_db.py rejects --execution-id "" and then logs nothing for the job
        assert all("--execution-id" not in c for c in self._calls(tmp_path, EXECUTION_ID=""))

    def test_execution_id_is_passed_when_set(self, tmp_path):
        start, output, _end = self._calls(tmp_path, EXECUTION_ID="17")
        assert "--execution-id 17 " in start
        assert "--execution-id 17 " in output

    def test_pbs_job_id_is_recorded(self, tmp_path):
        calls = self._calls(tmp_path, PBS_JOBID="1234[3].pbs", PBS_ARRAY_INDEX="3")
        assert all("--job-id 1234[3].pbs " in c for c in calls)


class TestFingerprintArguments:

    def _start_args(self, tmp_path, **env):
        script = tmp_path / "task.sh"
        script.write_text("exit 0\n")
        args_file = tmp_path / "start_args.txt"
        # one argument per line, for the log_start call only
        stub = ('python3() { [ "$2" = log_start ] && printf "%s\\n" "$@" > "'
                + args_file.as_posix() + '"; return 0; }\n')
        run_bash(stub + f'LOG_PATH="{(tmp_path / "job.log").as_posix()}"\n'
                 + f'execute_script_with_logging "{script.as_posix()}" 001 rest', env=env)
        return args_file.read_text().splitlines()

    @staticmethod
    def _value(args, option):
        return args[args.index(option) + 1]

    def test_settings_reach_log_start(self, tmp_path):
        paths = '["$STIMULUS_DIR/{prefix}{subject}"]'
        args = self._start_args(tmp_path, INPUT_DIR="/data/bids", PREFIX="sub-", SLURM_ARRAY_TASK_ID="1",
                                SUBJECTS="001 002", INPUT_FINGERPRINT_PATHS=paths)
        assert self._value(args, "--input-dir") == "/data/bids"
        assert self._value(args, "--prefix") == "sub-"
        assert self._value(args, "--fingerprint-paths") == paths
        assert self._value(args, "--subjects") == "001"

    def test_group_job_passes_every_subject(self, tmp_path):
        args = self._start_args(tmp_path, INPUT_DIR="/data/bids", SUBJECTS="001 002 003")
        assert self._value(args, "--subjects") == "001 002 003"

    def test_no_extra_paths_option_without_extra_paths(self, tmp_path):
        assert "--fingerprint-paths" not in self._start_args(tmp_path, INPUT_DIR="/data/bids")

    def test_upstream_folders_reach_log_start(self, tmp_path):
        patterns = '["sub-{subject}/emomatching_output"]'
        args = self._start_args(tmp_path, INPUT_DIR="/out/AFNI_derivatives", INPUT_FINGERPRINT_PATTERNS=patterns)
        assert self._value(args, "--input-patterns") == patterns
        assert "--input-patterns" not in self._start_args(tmp_path, INPUT_DIR="/data/bids")

    def test_switched_off_task_passes_no_input_dir(self, tmp_path):
        args = self._start_args(tmp_path, INPUT_DIR="/data/bids", INPUT_FINGERPRINT="off")
        assert "--input-dir" not in args
        assert "rest" in args


class TestOutputFingerprintArguments:

    SCOPE = '{"root": "/out", "patterns": ["sub-{subject}", "sub-{subject}[._]*"]}'

    def _end_args(self, tmp_path, exit_code=0, **env):
        script = tmp_path / "task.sh"
        script.write_text(f"exit {exit_code}\n")
        args_file = tmp_path / "end_args.txt"
        # one argument per line, for the log_end call only
        stub = ('python3() { [ "$2" = log_end ] && printf "%s\\n" "$@" > "'
                + args_file.as_posix() + '"; return 0; }\n')
        run_bash(stub + f'LOG_PATH="{(tmp_path / "job.log").as_posix()}"\n'
                 + f'execute_script_with_logging "{script.as_posix()}" 001 rest', env=env)
        return args_file.read_text().splitlines()

    def test_scope_and_the_subject_reach_log_end(self, tmp_path):
        args = self._end_args(tmp_path, SLURM_ARRAY_TASK_ID="1", SUBJECTS="001 002",
                              OUTPUT_FINGERPRINT_SCOPE=self.SCOPE)
        assert args[args.index("--output-scope") + 1] == self.SCOPE
        assert args[args.index("--subjects") + 1] == "001"

    def test_group_job_passes_every_subject(self, tmp_path):
        args = self._end_args(tmp_path, SUBJECTS="001 002 003", OUTPUT_FINGERPRINT_SCOPE=self.SCOPE)
        assert args[args.index("--subjects") + 1] == "001 002 003"

    def test_failed_job_passes_no_scope(self, tmp_path):
        args = self._end_args(tmp_path, exit_code=3, OUTPUT_FINGERPRINT_SCOPE=self.SCOPE)
        assert "FAILED" in args
        assert "--output-scope" not in args

    def test_wrapper_from_before_output_fingerprints_passes_no_scope(self, tmp_path):
        assert "--output-scope" not in self._end_args(tmp_path)


class TestEnvFile:

    def test_env_file_is_removed_after_sourcing(self, tmp_path):
        result = run_bash(
            'execute_wrapper /nonexistent/script.sh >/dev/null\n'
            '[ -e "$ENV_FILE" ] && echo "env_file=kept" || echo "env_file=removed"',
            env={"SUBJECTS": "001", "LOG_DIR": (tmp_path / "log").as_posix(), "TASK_NAME": "recon"},
        )
        assert "env_file=removed" in result.stdout

    def test_python_isolation_is_reapplied_after_module_loads(self):
        # a module load that sets PYTHONPATH must not leak into the task's Python
        result = run_bash(
            "ENV_COMMANDS='export PYTHONPATH=/opt/module/lib'\n"
            "TASK_NAME=t SLURM_JOB_ID=1 subject=001\n"
            "create_env_file\n"
            'source "$ENV_FILE"; rm -f "$ENV_FILE"\n'
            'echo "pythonpath=${PYTHONPATH-unset} nousersite=$PYTHONNOUSERSITE"'
        )
        assert "pythonpath=unset nousersite=1" in result.stdout

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_env_file_is_private_and_under_tmpdir(self, tmp_path):
        # other users on the node can write to /tmp, so the name must not be guessable
        result = run_bash(
            "TASK_NAME=t subject=001\n"
            "create_env_file\n"
            'stat -c "%a %U" "$ENV_FILE"; dirname "$ENV_FILE"; basename "$ENV_FILE"; rm -f "$ENV_FILE"',
            env={"TMPDIR": str(tmp_path)},
        )
        mode, directory, name = result.stdout.splitlines()
        assert mode == f"600 {getpass.getuser()}"
        assert directory == str(tmp_path)
        assert name.startswith("neuromaestro_env.") and "001" not in name

    def test_values_are_not_expanded_again_when_sourced(self, tmp_path):
        values = {
            "subject": "$(touch pwned)",
            "INPUT_DIR": "/data/a b/`touch pwned`",
            "OUTPUT_DIR": "it's \"x\"\nnext; touch pwned",
            "SESSION": "$HOME",
        }
        result = run_bash(
            f'cd "{tmp_path.as_posix()}"\n'
            "TASK_NAME=t\n"
            "create_env_file\n"
            "unset subject INPUT_DIR OUTPUT_DIR SESSION\n"
            'source "$ENV_FILE"; rm -f "$ENV_FILE"\n'
            "printf '%s\\n--\\n' \"$SUBJECT_ID\" \"$INPUT_DIR\" \"$OUTPUT_DIR\" \"$SESSION\"",
            env=values,
        )
        expected = [values[k] for k in ("subject", "INPUT_DIR", "OUTPUT_DIR", "SESSION")]
        assert result.stdout == "".join(f"{v}\n--\n" for v in expected)
        assert not (tmp_path / "pwned").exists()

    def test_unwritable_tmpdir_stops_before_the_task(self, tmp_path):
        marker = tmp_path / "task_ran"
        script = tmp_path / "task.sh"
        script.write_text(f'touch "{marker.as_posix()}"\n')
        result = run_bash(
            f'execute_wrapper "{script.as_posix()}"\necho "rc=$?"',
            env={"SUBJECTS": "001", "LOG_DIR": (tmp_path / "log").as_posix(), "TASK_NAME": "recon",
                 "TMPDIR": (tmp_path / "missing").as_posix()},
        )
        assert "ERROR: Could not write the job environment file" in result.stdout
        assert result.stdout.splitlines()[-1] == "rc=1"
        assert not marker.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership, modes and flock")
class TestStageContainer:

    @pytest.fixture
    def image(self, tmp_path):
        containers = tmp_path / "containers"
        containers.mkdir()
        (containers / "app.sif").write_bytes(b"image v1")
        return containers / "app.sif"

    @staticmethod
    def _cache(tmp_path):
        import pwd
        return tmp_path / "stage" / f"{pwd.getpwuid(os.geteuid()).pw_name}_sif"

    def _stage(self, tmp_path, prelude="", **env):
        """Output lines of one stage_container call, and the CONTAINER_PATH it left."""
        result = run_bash(
            prelude + 'stage_container\necho "path=${CONTAINER_PATH-unset}"',
            env={"CONTAINER_DIR": (tmp_path / "containers").as_posix(), "CONTAINER": "app.sif", **env},
        )
        *lines, path = result.stdout.splitlines()
        assert path.startswith("path="), result.stdout + result.stderr
        return lines, path[len("path="):]

    def _staged_run(self, tmp_path, prelude="", **env):
        return self._stage(tmp_path, prelude, STAGE_DIR=(tmp_path / "stage").as_posix(), **env)

    def test_without_stage_dir_the_original_image_is_used_and_nothing_is_created(self, tmp_path, image):
        lines, path = self._stage(tmp_path)
        assert path == image.as_posix()
        assert lines == [f"Container: {image.as_posix()}"]
        assert sorted(p.name for p in tmp_path.iterdir()) == ["containers"]

    def test_task_without_container_leaves_container_path_unset(self, tmp_path, image):
        # a value inherited from the submitting shell must not reach a task that runs no image
        lines, path = self._staged_run(tmp_path, CONTAINER="", CONTAINER_PATH="/stale/old.sif")
        assert (lines, path) == ([], "unset")
        assert not (tmp_path / "stage").exists()

    def test_the_task_runs_a_private_copy_with_the_same_content(self, tmp_path, image):
        lines, path = self._staged_run(tmp_path)
        staged = self._cache(tmp_path) / "app.sif"
        assert path == staged.as_posix()
        assert lines == [f"Container: {staged.as_posix()}"]
        assert staged.read_bytes() == b"image v1"
        assert stat.S_IMODE(os.stat(self._cache(tmp_path)).st_mode) == 0o700

    def test_a_new_cache_is_private_from_the_start(self, tmp_path, image):
        # under a group-writable umask, a cache made private only by chmod is open until then
        no_chmod = 'umask 002\nchmod() { :; }\n'
        self._staged_run(tmp_path, prelude=no_chmod)
        assert stat.S_IMODE(os.stat(self._cache(tmp_path)).st_mode) == 0o700

    def test_an_existing_cache_of_ones_own_is_made_private(self, tmp_path, image):
        self._cache(tmp_path).mkdir(parents=True, mode=0o755)
        os.chmod(self._cache(tmp_path), 0o755)
        _lines, path = self._staged_run(tmp_path)
        assert path == (self._cache(tmp_path) / "app.sif").as_posix()
        assert stat.S_IMODE(os.stat(self._cache(tmp_path)).st_mode) == 0o700

    def test_a_later_job_reuses_the_copy(self, tmp_path, image):
        _lines, first = self._staged_run(tmp_path)
        inode = os.stat(first).st_ino
        _lines, second = self._staged_run(tmp_path)
        assert second == first
        assert os.stat(second).st_ino == inode

    def test_a_copy_of_another_size_is_replaced(self, tmp_path, image):
        self._cache(tmp_path).mkdir(parents=True, mode=0o700)
        (self._cache(tmp_path) / "app.sif").write_bytes(b"old")
        _lines, path = self._staged_run(tmp_path)
        assert path == (self._cache(tmp_path) / "app.sif").as_posix()
        assert Path(path).read_bytes() == b"image v1"

    def test_a_symlinked_cache_is_refused_and_its_target_left_untouched(self, tmp_path, image):
        # another user could create the link first and swap the image behind it
        target = tmp_path / "elsewhere"
        target.mkdir(mode=0o755)
        os.chmod(target, 0o755)
        (tmp_path / "stage").mkdir()
        self._cache(tmp_path).symlink_to(target)
        lines, path = self._staged_run(tmp_path)
        assert path == image.as_posix()
        assert lines[0] == f"WARNING: {self._cache(tmp_path).as_posix()} is a symlink or not your own directory, image not staged"
        assert list(target.iterdir()) == []
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o755

    @pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes anywhere")
    def test_an_unwritable_stage_dir_falls_back_to_the_original(self, tmp_path, image):
        (tmp_path / "stage").mkdir(mode=0o500)
        os.chmod(tmp_path / "stage", 0o500)
        try:
            lines, path = self._staged_run(tmp_path)
        finally:
            os.chmod(tmp_path / "stage", 0o700)
        assert path == image.as_posix()
        assert f"WARNING: cannot create {self._cache(tmp_path).as_posix()}, image not staged" in lines

    def test_a_failed_copy_falls_back_and_leaves_no_partial_file(self, tmp_path, image):
        # a copy that dies half way, as on a full disk
        failing_cp = 'cp() { printf partial > "$2"; return 1; }\n'
        lines, path = self._staged_run(tmp_path, prelude=failing_cp)
        assert path == image.as_posix()
        assert f"WARNING: copying the image to {self._cache(tmp_path).as_posix()} failed, image not staged" in lines
        assert sorted(p.name for p in self._cache(tmp_path).iterdir()) == ["app.sif.lock"]

    def test_a_stale_copy_is_not_run_when_the_recopy_fails(self, tmp_path, image):
        self._cache(tmp_path).mkdir(parents=True, mode=0o700)
        (self._cache(tmp_path) / "app.sif").write_bytes(b"old")
        _lines, path = self._staged_run(tmp_path, prelude='cp() { return 1; }\n')
        assert path == image.as_posix()

    def test_a_missing_image_is_not_staged(self, tmp_path, image):
        lines, path = self._staged_run(tmp_path, CONTAINER="missing.sif")
        assert path == (tmp_path / "containers" / "missing.sif").as_posix()
        assert not (tmp_path / "stage").exists()

    def test_a_symlinked_image_is_copied_as_a_file_and_reused(self, tmp_path):
        store = tmp_path / "store"
        store.mkdir()
        (store / "app_v1.sif").write_bytes(b"image v1")
        (tmp_path / "containers").mkdir()
        (tmp_path / "containers" / "app.sif").symlink_to(store / "app_v1.sif")
        _lines, first = self._staged_run(tmp_path)
        staged = self._cache(tmp_path) / "app.sif"
        assert first == staged.as_posix()
        assert not staged.is_symlink() and staged.read_bytes() == b"image v1"
        inode = os.stat(staged).st_ino
        _lines, second = self._staged_run(tmp_path)
        assert second == first and os.stat(staged).st_ino == inode

    def test_the_task_script_runs_the_staged_image(self, tmp_path, image):
        script = tmp_path / "task.sh"
        script.write_text('echo "task sees $CONTAINER_PATH"\n')
        log = tmp_path / "job.log"
        run_bash(
            'python3() { :; }\n'
            f'LOG_PATH="{log.as_posix()}"\n'
            f'execute_script_with_logging "{script.as_posix()}" 001 rest',
            env={"CONTAINER_DIR": (tmp_path / "containers").as_posix(), "CONTAINER": "app.sif",
                 "STAGE_DIR": (tmp_path / "stage").as_posix()},
        )
        staged = (self._cache(tmp_path) / "app.sif").as_posix()
        assert f"task sees {staged}" in log.read_text().splitlines()
