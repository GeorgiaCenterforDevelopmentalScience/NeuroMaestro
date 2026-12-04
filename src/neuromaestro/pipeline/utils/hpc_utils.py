import json
import os
import re
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
import typer
import yaml

from .config_utils import (checks_config_file, find_task_config_by_name_with_project, get_all_task_names,
                           get_config_dir, resolve_scripts_dir)
from .detect_subjects import subject_id_error

hpc_config: Optional[dict] = None

# Config keys are upper-cased into shell variables, so a key named e.g. "path"
# would overwrite $PATH inside the job and break every command in it. Only the
# variables that cannot survive being replaced are listed; ones a task might
# legitimately want to set (LANG, LC_ALL, PYTHONPATH, ...) are left alone.
RESERVED_ENV_NAMES = {
    "PATH", "HOME", "SHELL", "PWD", "OLDPWD", "IFS",
}

# The wrapper sets these itself, so a config key that upper-cases to one of them
# collides silently. CONTAINER_DIR is excluded: envir_dir is
# where it legitimately comes from, and it is re-exported with the same value.
WRAPPER_ENV_NAMES = {
    "SUBJECTS", "SUBJECT_ID", "SUBJECTS_ARRAY", "NUM_SUBJECTS",
    "INPUT_DIR", "OUTPUT_DIR", "WORK_DIR",
    "LOG_DIR", "SUB_LOG_DIR", "LOG_PATH",
    "DB_PATH", "TASK_NAME", "SCRIPT_DIR", "EXECUTION_ID", "ENV_FILE",
    "INPUT_FINGERPRINT", "INPUT_FINGERPRINT_PATHS", "INPUT_FINGERPRINT_PATTERNS", "OUTPUT_FINGERPRINT_SCOPE",
    "CONTAINER_PATH",
}


def _shell_quote(value) -> str:
    """Single-quote a value for bash, escaping any embedded single quotes.

    Always quotes, unlike shlex.quote, which leaves simple values bare and
    would make the generated wrapper inconsistent to read.
    """
    return "'" + str(value).replace("'", "'\\''") + "'"


def _export_line(name: str, value) -> str:
    """Render one `export NAME=value` line with the value safely quoted."""
    return f"export {name}={_shell_quote(value)}"


_SHELL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _env_name(key, label: str) -> str:
    """Upper-case a config key into the shell variable it is exported as, or raise."""
    name = str(key).upper()
    # bash rejects anything else in `export NAME=...`, and only once the job is running
    if not _SHELL_NAME.fullmatch(name):
        raise ValueError(
            f"{label} '{key}' is not a valid shell variable name. "
            "Use only letters, digits and underscores, not starting with a digit."
        )
    if name in RESERVED_ENV_NAMES | WRAPPER_ENV_NAMES:
        raise ValueError(
            f"{label} '{key}' maps to the reserved shell variable ${name}. "
            "Rename it, or the job environment will be corrupted."
        )
    return name


def _check_patterns(entry: Dict[str, Any]) -> List[str]:
    specs = [*(entry.get("required_files") or []), *(entry.get("count_check") or {}).values()]
    return [s if isinstance(s, str) else s.get("pattern", "") for s in specs if s]


def _subject_anchor(pattern: str) -> Optional[str]:
    """The pattern cut after its last component naming the subject or session, or None if it names no subject."""
    parts = pattern.split("/")
    if not any("{subject}" in p for p in parts):
        return None
    cut = max(i for i, p in enumerate(parts) if "{subject}" in p or "{session}" in p)
    end = max(parts[cut].rfind(t) + len(t) for t in ("{subject}", "{session}") if t in parts[cut])
    return "/".join(parts[:cut] + [parts[cut][:end]])


def _file_stem(pattern: str) -> Optional[str]:
    """The pattern with its file name cut at the first dot, as group_*.html gives group_*."""
    head, _, name = pattern.rpartition("/")
    stem = name.split(".", 1)[0]
    if not stem:
        return None
    return f"{head}/{stem}" if head else stem


def _shares_folder(checks: Dict[str, Any], name: str, folder: str) -> bool:
    """Whether another task's checks point at this folder or into it."""
    return any(other != name and isinstance(entry, dict) and entry.get("output_path")
               and (entry["output_path"].rstrip("/") + "/").startswith(folder + "/")
               for other, entry in checks.items())


def _load_checks(option_env: Dict[str, str]) -> Dict[str, Any]:
    try:
        with open(checks_config_file(option_env.get("project", "")), encoding="utf-8") as f:
            checks = yaml.safe_load(f) or {}
    except (OSError, RuntimeError, yaml.YAMLError):
        return {}
    return checks if isinstance(checks, dict) else {}


def output_fingerprint_scope(task_config: Dict[str, Any], option_env: Optional[Dict[str, str]],
                             output_dir: str, is_array: bool) -> Dict[str, Any]:
    """Where a successful job's outputs are recorded, taken from the task's entry in the project's checks file."""
    option_env = option_env or {}
    checks = _load_checks(option_env)
    entry = checks.get(task_config.get("name"))
    if not isinstance(entry, dict) or not entry.get("output_path"):
        return {"skip": "no output check entry for this task"}

    prefix = option_env.get("prefix") or ""

    def fill(text):
        return (text.replace("{work_dir}", output_dir).replace("{prefix}", prefix)
                .replace("{session}", option_env.get("session") or ""))

    parts = entry["output_path"].rstrip("/").split("/")
    if not is_array:
        folder = "/".join(parts)
        if not _shares_folder(checks, task_config.get("name"), folder):
            # a group task owns its folder, except what the subjects' own jobs put there
            return {"root": os.path.abspath(fill(folder)), "patterns": ["*", f"!{prefix}*"] if prefix else ["*"]}
        # where other tasks write too, as MRIQC's subject runs do, only the files its checks name and those beside them
        stems = [s for s in map(_file_stem, _check_patterns(entry)) if s]
        if not stems:
            return {"skip": "the task's output check names no files"}
        return {"root": os.path.abspath(fill(folder)),
                "patterns": list(dict.fromkeys(fill(x) for s in stems for x in (s, s + "[._]*")))}
    first = next((i for i, p in enumerate(parts) if "{" in p.replace("{work_dir}", "")), len(parts))
    root, rest = "/".join(parts[:first]), "/".join(parts[first:])
    if "{subject}" in rest:
        patterns = [rest]
    else:
        anchors = [a for a in (_subject_anchor("/".join(filter(None, [rest, p]))) for p in _check_patterns(entry)) if a]
        # the anchor itself and its siblings named after it, such as sub-01.html next to sub-01/
        patterns = [x for a in anchors for x in (a, a + "[._]*")]
        if anchors and not any("{subject}" in a.split("/")[0] for a in anchors):
            # BIDS derivatives keep the subject's folder at the top as well, as QSIRecon does beside derivatives/
            patterns += ["{prefix}{subject}", "{prefix}{subject}[._]*"]
    if not patterns:
        return {"skip": "the task's output check names no subject"}
    return {"root": os.path.abspath(fill(root)), "patterns": list(dict.fromkeys(fill(p) for p in patterns))}


def input_fingerprint_patterns(task_config: Dict[str, Any], option_env: Optional[Dict[str, str]],
                               output_dir: str, input_dir: str) -> Optional[List[str]]:
    """The input_from task's own folders when other tasks write into the same subject folders, else None."""
    option_env = option_env or {}
    upstream = (task_config or {}).get("input_from")
    checks = _load_checks(option_env)
    entry = checks.get(upstream) if upstream else None
    if not isinstance(entry, dict) or not entry.get("output_path"):
        return None
    parts = entry["output_path"].rstrip("/").split("/")
    at = next((i for i, p in enumerate(parts) if "{subject}" in p), len(parts) - 1)
    # a subfolder of a subject folder that holds other tasks' outputs too, as AFNI_derivatives/sub-01 does
    if at >= len(parts) - 1 or not _shares_folder(checks, upstream, "/".join(parts[:at + 1])):
        return None
    scope = output_fingerprint_scope({"name": upstream}, option_env, output_dir, True)
    if scope.get("root") != os.path.abspath(input_dir):
        return None
    return scope["patterns"]


def _ensure_hpc_config() -> dict:
    global hpc_config
    if hpc_config is None:
        with open(get_config_dir() / "hpc_config.yaml", "r", encoding="utf-8") as f:
            hpc_config = yaml.safe_load(f)
    return hpc_config


class HPCBackend(ABC):
    """Abstract base class for HPC scheduler backends.
    
    Subclass this to add support for a new scheduler (PBS, LSF, etc.).
    Only three methods need to be implemented:
      - build_job_args   → scheduler-specific submission flags
      - submit_job       → submit and return job id
      - wait_for_jobs    → poll until all jobs finish
    """

    @abstractmethod
    def build_job_args(
        self,
        resources: "HPCResources",
        array_param: Optional[str],
        wait_jobs: Optional[List[str]],
        job_name: str,
        log_output: str,
        log_error: str,
    ) -> List[str]:
        """Build the scheduler-specific argument list for job submission."""

    @abstractmethod
    def submit_job(self, args: List[str], wrapper_script: Path) -> Optional[str]:
        """Submit a job and return the job id string, or None on failure."""

    @abstractmethod
    def wait_for_jobs(self, job_ids: List[str], polling_interval: int = 60) -> None:
        """Block until all given job ids have left the active state."""


class SLURMBackend(HPCBackend):
    """SLURM scheduler backend (sbatch / squeue / scancel)."""

    def __init__(self, scheduler_cfg: Dict[str, Any]):
        self._cfg = scheduler_cfg
        self._flags = scheduler_cfg.get("resource_flags", {})

    def _fmt(self, key: str, value: Any) -> str:
        """Format a resource flag using the template from hpc_config.yaml."""
        template = self._flags[key]
        return template.format(value=value)

    def build_job_args(
        self,
        resources: "HPCResources",
        array_param: Optional[str],
        wait_jobs: Optional[List[str]],
        job_name: str,
        log_output: str,
        log_error: str,
    ) -> List[str]:
        args = [
            self._fmt("partition",     resources.partition),
            self._fmt("nodes",         resources.nodes),
            self._fmt("ntasks",        resources.ntasks),
            self._fmt("cpus_per_task", resources.cpus_per_task),
            self._fmt("time",          resources.time),
            self._fmt("job_name",      job_name),
            self._fmt("output",        log_output),
            self._fmt("error",         log_error),
        ]

        if resources.memory_per_cpu:
            args.append(self._fmt("mem_per_cpu", resources.memory_per_cpu))
        else:
            args.append(self._fmt("mem", resources.memory))

        if resources.gres and "gres" in self._flags:
            args.append(self._fmt("gres", resources.gres))

        if array_param:
            array_flag = self._cfg["array_flag"].format(array=array_param)
            args.append(array_flag)

        if resources.additional_args:
            args.extend(resources.additional_args)

        if wait_jobs:
            dep_flag = self._cfg["dependency_flag"].format(jobs=":".join(wait_jobs))
            args.append(dep_flag)

        return args

    def submit_job(self, args: List[str], wrapper_script: Path) -> Optional[str]:
        submit_cmd = self._cfg["submit_cmd"]
        cmd = [submit_cmd] + args + [str(wrapper_script)]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            # Parse job id according to hpc_config job_id_parse strategy
            parse = self._cfg.get("job_id_parse", "last_word")
            words = result.stdout.strip().split()
            if not words:
                # exit 0 with nothing usable on stdout is still a failed submission
                typer.echo(
                    f"Job submission returned no job id (exit 0). "
                    f"STDOUT: {result.stdout!r} STDERR: {result.stderr!r}",
                    err=True,
                )
                return None
            if parse == "last_word":
                job_id = words[-1]
            elif parse == "first_word":
                job_id = words[0]
            else:
                job_id = result.stdout.strip()
            typer.echo(f"Job submitted: {job_id}")
            return job_id
        except subprocess.CalledProcessError as e:
            typer.echo(f"Job submission failed: {e}", err=True)
            if e.stdout:
                typer.echo(f"STDOUT: {e.stdout}", err=True)
            if e.stderr:
                typer.echo(f"STDERR: {e.stderr}", err=True)
            return None

    def wait_for_jobs(self, job_ids: List[str], polling_interval: int = 60) -> None:
        if not job_ids:
            return

        typer.echo(f"Waiting for jobs: {', '.join(job_ids)}")
        status_cmd = self._cfg["status_cmd"]
        status_args = self._cfg.get("status_args", ["--noheader", "--format=%i %T"])
        active_states = set(self._cfg.get("active_states", ["PENDING", "RUNNING"]))

        while True:
            try:
                result = subprocess.run(
                    [status_cmd, "--job", ",".join(job_ids)] + status_args,
                    capture_output=True, text=True, check=True
                )

                if not result.stdout.strip():
                    typer.echo("All jobs completed")
                    break

                running_jobs = []
                for line in result.stdout.strip().split("\n"):
                    if line.strip():
                        parts = line.strip().split()
                        if len(parts) >= 2:
                            job_id, status = parts[0], parts[1]
                            if status in active_states:
                                running_jobs.append(f"{job_id}({status})")

                if running_jobs:
                    typer.echo(f"Waiting for: {', '.join(running_jobs)}")
                    time.sleep(polling_interval)
                else:
                    typer.echo("All jobs completed")
                    break

            except subprocess.CalledProcessError:
                typer.echo("All jobs completed (not found in queue)")
                break


class PBSBackend(HPCBackend):
    """PBS/Torque scheduler backend (qsub / qstat / qdel)."""

    def __init__(self, scheduler_cfg: Dict[str, Any]):
        self._cfg = scheduler_cfg
        self._flags = scheduler_cfg.get("resource_flags", {})

    def _fmt(self, key: str, value: Any) -> Optional[str]:
        template = self._flags.get(key, "")
        if not template:
            return None
        return template.format(value=value)

    def build_job_args(
        self,
        resources: "HPCResources",
        array_param: Optional[str],
        wait_jobs: Optional[List[str]],
        job_name: str,
        log_output: str,
        log_error: str,
    ) -> List[str]:
        candidates = [
            ("partition",     resources.partition),
            ("nodes",         resources.nodes),
            ("ntasks",        resources.ntasks),
            ("cpus_per_task", resources.cpus_per_task),
            ("time",          resources.time),
            ("job_name",      job_name),
            ("output",        log_output),
            ("error",         log_error),
        ]
        args = [f for k, v in candidates if (f := self._fmt(k, v)) is not None]

        mem_key = "mem_per_cpu" if resources.memory_per_cpu else "mem"
        mem_val = resources.memory_per_cpu or resources.memory
        mem_flag = self._fmt(mem_key, mem_val)
        if mem_flag:
            args.append(mem_flag)

        if resources.gres:
            gres_flag = self._fmt("gres", resources.gres)
            if gres_flag:
                args.append(gres_flag)

        if array_param:
            args.append(self._cfg["array_flag"].format(array=array_param))

        if resources.additional_args:
            args.extend(resources.additional_args)

        if wait_jobs:
            args.append(self._cfg["dependency_flag"].format(jobs=":".join(wait_jobs)))

        return args

    def submit_job(self, args: List[str], wrapper_script: Path) -> Optional[str]:
        submit_cmd = self._cfg["submit_cmd"]
        cmd = [submit_cmd] + args + [str(wrapper_script)]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            parse = self._cfg.get("job_id_parse", "first_word")
            words = result.stdout.strip().split()
            if not words:
                # exit 0 with nothing usable on stdout is still a failed submission
                typer.echo(
                    f"Job submission returned no job id (exit 0). "
                    f"STDOUT: {result.stdout!r} STDERR: {result.stderr!r}",
                    err=True,
                )
                return None
            if parse == "last_word":
                job_id = words[-1]
            elif parse == "first_word":
                job_id = words[0]
            else:
                job_id = result.stdout.strip()
            typer.echo(f"Job submitted: {job_id}")
            return job_id
        except subprocess.CalledProcessError as e:
            typer.echo(f"Job submission failed: {e}", err=True)
            if e.stdout:
                typer.echo(f"STDOUT: {e.stdout}", err=True)
            if e.stderr:
                typer.echo(f"STDERR: {e.stderr}", err=True)
            return None

    def wait_for_jobs(self, job_ids: List[str], polling_interval: int = 60) -> None:
        if not job_ids:
            return

        typer.echo(f"Waiting for jobs: {', '.join(job_ids)}")
        status_cmd = self._cfg["status_cmd"]
        active_states = set(self._cfg.get("active_states", ["Q", "R", "H"]))

        while True:
            running_jobs = []
            for job_id in job_ids:
                try:
                    result = subprocess.run(
                        [status_cmd, job_id],
                        capture_output=True, text=True, check=True
                    )
                    for line in result.stdout.strip().splitlines():
                        parts = line.split()
                        if len(parts) >= 5 and parts[0].startswith(job_id.split(".")[0]):
                            state = parts[4]
                            if state in active_states:
                                running_jobs.append(f"{job_id}({state})")
                except subprocess.CalledProcessError:
                    pass  # job no longer in queue = completed

            if running_jobs:
                typer.echo(f"Waiting for: {', '.join(running_jobs)}")
                time.sleep(polling_interval)
            else:
                typer.echo("All jobs completed")
                break


def get_hpc_backend() -> HPCBackend:
    hpc_cfg = _ensure_hpc_config()
    scheduler = hpc_cfg.get("scheduler", "slurm").lower()
    scheduler_cfg = hpc_cfg.get(scheduler)

    if scheduler_cfg is None:
        raise ValueError(
            f"Scheduler '{scheduler}' selected in hpc_config.yaml "
            f"but has no config block defined."
        )

    if scheduler == "slurm":
        return SLURMBackend(scheduler_cfg)
    elif scheduler == "pbs":
        return PBSBackend(scheduler_cfg)
    else:
        raise NotImplementedError(
            f"Scheduler '{scheduler}' is not yet implemented. "
            f"See HPCBackend in hpc_utils.py to add support."
        )


@dataclass
class HPCResources:
    """HPC resource configuration for a job"""
    
    partition: str
    nodes: int
    ntasks: int
    cpus_per_task: int
    memory: Optional[str]
    time: str
    memory_per_cpu: Optional[str] = None
    gres: Optional[str] = None
    array: Optional[str] = None
    additional_args: Optional[List[str]] = None
    
    def __post_init__(self):
        if self.additional_args is None:
            self.additional_args = []

def get_hpc_resources(task_config: Dict[str, Any]) -> HPCResources:
    """Get HPC resource configuration from task config and global settings"""
    
    hpc_cfg = _ensure_hpc_config()
    defaults = hpc_cfg.get('defaults', {})
    profile_name = task_config.get('profile')
    profile_config = hpc_cfg.get('resource_profiles', {}).get(profile_name, {})

    if not profile_config:
        available = ', '.join(hpc_cfg.get('resource_profiles', {}).keys())
        if not profile_name:
            task_name = task_config.get('name', '<unnamed>')
            raise ValueError(f"Task '{task_name}' sets no 'profile'. Available: {available}")
        raise ValueError(f"Profile '{profile_name}' not found. Available: {available}")
    
    merged_config = {**defaults, **profile_config}

    # a non-empty memory_per_cpu replaces --mem in the submission, so either one is enough
    required = {key: key for key in ('partition', 'nodes', 'ntasks', 'cpus_per_task', 'time')}
    if not merged_config.get('memory_per_cpu'):
        required['memory'] = 'memory (or memory_per_cpu)'
    missing = [label for key, label in required.items() if merged_config.get(key) is None]
    if missing:
        raise ValueError(
            f"Profile '{profile_name}' in hpc_config.yaml sets no {', '.join(missing)}. "
            "Add it to the profile or to 'defaults'."
        )

    array_param = None
    if task_config.get('array', False):
        # {num} is filled in with the subject count in submit_slurm_job
        array_limit = merged_config.get('array_limit')
        array_param = '1-{num}' + (f'%{array_limit}' if array_limit else '')

    return HPCResources(
        partition=merged_config['partition'],
        nodes=merged_config['nodes'],
        ntasks=merged_config['ntasks'],
        cpus_per_task=merged_config['cpus_per_task'],
        memory=merged_config.get('memory'),
        memory_per_cpu=merged_config.get('memory_per_cpu'),
        gres=merged_config.get('gres'),
        time=merged_config['time'],
        array=array_param,
        additional_args=merged_config.get('additional_args', [])
    )

def get_environment_commands(task_config: Dict[str, Any], project_config: Dict[str, Any] = None) -> List[str]:
    """Get environment setup commands from task and project configuration"""
    env_commands = []
    environ_names = task_config.get('environ', [])
    
    if isinstance(environ_names, str):
        environ_names = [environ_names]
    elif not isinstance(environ_names, list):
        environ_names = []
    
    modules = {}
    if project_config and 'modules' in project_config:
        modules = project_config['modules']
    
    for env_name in environ_names:
        if env_name in modules:
            env_commands.extend(modules[env_name])
    
    return env_commands

def get_script_with_validation(script_name: str, scripts_dir: str) -> Optional[Path]:
    """Validate and return script path, with helpful error messages"""
    scripts_dir_path = Path(scripts_dir)
    script_path = scripts_dir_path / script_name

    if script_path.exists():
        return script_path

    if scripts_dir_path.exists():
        available = [f.name for f in scripts_dir_path.iterdir() if f.is_file()]
        typer.echo(f"[ERROR] Script '{script_name}' not found in {scripts_dir_path}. Available: {', '.join(sorted(available))}", err=True)
    else:
        typer.echo(f"[ERROR] Script '{script_name}' not found. Scripts directory {scripts_dir_path} does not exist.", err=True)

    return None


def upstream_output_dir(task_config: Optional[Dict[str, Any]], output_dir: str,
                        project_config: Optional[Dict[str, Any]],
                        requested_tasks: Optional[List[str]]) -> Optional[str]:
    """The output folder of the task's input_from task, or None when the task reads --input."""
    upstream = (task_config or {}).get("input_from")
    if not upstream:
        return None
    # a later run gets the raw or BIDS data as --input, wherever unzip and recon once wrote it
    if upstream not in (requested_tasks or []) and upstream in get_all_task_names("prep"):
        return None
    # merged, so an output_pattern overridden in the project config is where upstream actually writes
    upstream_config = find_task_config_by_name_with_project(upstream, project_config)
    if not upstream_config or "output_pattern" not in upstream_config:
        return None
    return upstream_config["output_pattern"].format(base_output=output_dir)


def missing_upstream_outputs(requested_tasks: List[str], output_dir: str,
                             project_config: Optional[Dict[str, Any]]) -> List[str]:
    """Requested tasks whose input_from task is not in this run and whose output folder does not exist."""
    missing = []
    for name in requested_tasks:
        task_config = find_task_config_by_name_with_project(name, project_config)
        upstream = (task_config or {}).get("input_from")
        if upstream in requested_tasks:
            continue
        path = upstream_output_dir(task_config, output_dir, project_config, requested_tasks)
        if path and not os.path.isdir(path):
            missing.append(f"{name} reads the output of {upstream}, which does not exist: {path}")
    return missing


def submit_slurm_job(
    script_name: str,
    subjects: str,
    input_dir: str,
    output_dir: str,
    work_dir: str,
    container_dir: str,
    wait_jobs: Optional[List[str]] = None,
    task_config: Optional[Dict[str, Any]] = None,
    dry_run: bool = False,
    option_env: Optional[Dict[str, str]] = None,
    project_config: Optional[Dict[str, Any]] = None,
    requested_tasks: Optional[List[str]] = None,
    original_work_dir: Optional[str] = None,
    db_path: Optional[str] = None,
    execution_id: Optional[int] = None,
) -> Optional[str]:
    """Submit a SLURM job for the given script and subjects"""

    # Locate and validate script
    scripts_dir = str(resolve_scripts_dir(project_config))
    script_path = get_script_with_validation(script_name, scripts_dir)
    
    if not script_path:
        raise FileNotFoundError(f"Script '{script_name}' not found in scripts_dir='{scripts_dir}'")

    if not task_config:
        raise ValueError(
            f"submit_slurm_job('{script_name}') requires task_config: the resource "
            f"profile is resolved from it and has no default."
        )

    resources = get_hpc_resources(task_config)
    env_commands = get_environment_commands(task_config, project_config=project_config)

    actual_input_dir = upstream_output_dir(task_config, output_dir, project_config, requested_tasks) or input_dir

    # Create directories
    Path(work_dir).mkdir(parents=True, exist_ok=True)

    # Setup database path
    if not db_path:
        db_path = str(Path(work_dir) / "database" / "pipeline_jobs.db")

    # Handle output pattern
    if task_config and 'output_pattern' in task_config:
        output_pattern = task_config['output_pattern']
        actual_output_dir = output_pattern.format(base_output=output_dir)
    else:
        actual_output_dir = output_dir

    # The pattern subdirectory, not base_output: that is where the job actually writes.
    Path(actual_output_dir).mkdir(parents=True, exist_ok=True)

    # os.path.isfile, not Path.is_file: subjects is usually a comma-joined list,
    # and past ~64 IDs it exceeds NAME_MAX, where Path.stat() propagates
    # ENAMETOOLONG on Python < 3.13. os.path.isfile returns False instead.
    if os.path.isfile(subjects):
        with open(subjects, 'r') as f:
            subjects_list = [line.strip() for line in f if line.strip()]
    else:
        subjects_list = [s.strip() for s in subjects.split(',') if s.strip()]

    if not subjects_list:
        typer.echo("Error: No subjects provided", err=True)
        return None
    id_error = subject_id_error(subjects_list)
    if id_error:
        typer.echo(f"Error: {id_error}", err=True)
        return None

    is_array_job = task_config and 'array' in task_config and task_config['array']

    # Setup array parameter
    if is_array_job:
        array_param = resources.array
        if array_param and '{num}' in array_param:
            array_param = array_param.replace('{num}', str(len(subjects_list)))
    else:
        array_param = None

    # Get task name for log directory
    task_name = task_config.get('name', script_path.stem) if task_config else script_path.stem

    # Setup log paths - always use task-specific directory
    log_dir = Path(work_dir) / "log"
    task_log_dir = log_dir / task_name
    task_log_dir.mkdir(parents=True, exist_ok=True)

    # Create per-subject subdirectories inside task log dir for array jobs
    if is_array_job:
        for subject in subjects_list:
            (task_log_dir / f"sub-{subject}").mkdir(parents=True, exist_ok=True)
    
    if is_array_job:
        slurm_output = f"{task_log_dir}/{task_name}_%A-%a.out"
        slurm_error = f"{task_log_dir}/{task_name}_%A-%a.err"
    else:
        slurm_output = f"{task_log_dir}/{task_name}_%A.out"
        slurm_error = f"{task_log_dir}/{task_name}_%A.err"
        
    # Build scheduler arguments via the configured backend
    backend = get_hpc_backend()
    slurm_args = backend.build_job_args(
        resources=resources,
        array_param=array_param,
        wait_jobs=wait_jobs,
        job_name=script_path.stem,
        log_output=slurm_output,
        log_error=slurm_error,
    )

    # Create wrapper script
    wrapper_script, wrapper_sections = create_wrapper_script(
        script_path=script_path,
        subjects_list=subjects_list,
        input_dir=actual_input_dir,
        output_dir=actual_output_dir,
        work_dir=work_dir,
        container_dir=container_dir,
        use_array=bool(array_param),
        env_commands=env_commands,
        project_config=project_config,
        task_config=task_config,
        db_path=str(db_path),
        option_env=option_env,
        slurm_args=slurm_args,
        execution_id=execution_id,
        output_scope=output_fingerprint_scope(task_config, option_env, output_dir, bool(is_array_job)),
        input_patterns=input_fingerprint_patterns(task_config, option_env, output_dir, actual_input_dir),
    )

    # Dry run mode
    if dry_run:
        return f"dry_run_{script_path.stem}"

    # Submit via the configured backend
    job_id = backend.submit_job(slurm_args, wrapper_script)
    if job_id:
        try:
            from .job_db import log_wrapper_script
            log_wrapper_script(task_name, job_id, str(wrapper_script), wrapper_sections,
                               execution_id=execution_id, db_path=str(db_path))
        except Exception:
            pass  # never block submission over a logging failure
    return job_id


def create_wrapper_script(
    script_path: Path,
    subjects_list: List[str],
    input_dir: str,
    output_dir: str,
    work_dir: str,
    container_dir: str = "",
    use_array: bool = True,
    env_commands: Optional[List[str]] = None,
    project_config: Optional[Dict[str, Any]] = None,
    task_config: Optional[Dict[str, Any]] = None,
    db_path: Optional[str] = None,
    option_env: Optional[Dict[str, str]] = None,
    slurm_args: Optional[List[str]] = None,
    execution_id: Optional[int] = None,
    output_scope: Optional[Dict[str, Any]] = None,
    input_patterns: Optional[List[str]] = None,
) -> Tuple[Path, Dict[str, str]]:
    """Generate minimal wrapper script that calls bash template"""

    wrapper_dir = Path(work_dir) / "log" / "wrapper"
    wrapper_dir.mkdir(parents=True, exist_ok=True)
    
    script_name = script_path.stem
    timestamp = int(time.time())
    wrapper_filename = f"{script_name}_{timestamp}_wrapper.sh"
    wrapper_path = wrapper_dir / wrapper_filename
    
    # Prepare environment commands
    env_commands_str = ""
    if env_commands:
        env_commands_str = "\n".join(env_commands)
    
    # Prepare global Python commands
    global_python_str = ""
    if project_config:
        global_python = project_config.get('global_python', [])
        if global_python:
            global_python_str = "\n".join(global_python)
    
    # Prepare global environment variables
    global_env_vars = {}
    envir_dir = project_config.get('envir_dir') if project_config else None
    if envir_dir:
        global_env_vars.update(envir_dir)
    
    if option_env:
        for key, value in option_env.items():
            if value is not None:
                global_env_vars[key] = value
    
    global_env_str = ""
    if global_env_vars:
        global_env_lines = []
        for k, v in global_env_vars.items():
            global_env_lines.append(_export_line(_env_name(k, "Config key"), v))
        global_env_str = "\n".join(global_env_lines)

    # Prepare task parameters
    task_params_str = ""
    if task_config:
        excluded_keys = {'name', 'environ', 'input_from', 'scripts', 'profile', 'array', 'output_pattern',
                         'input_fingerprint', 'input_fingerprint_paths'}
        task_params = []
        for key, value in task_config.items():
            if key in excluded_keys:
                continue
            name = _env_name(key, "Task parameter")
            if isinstance(value, (str, int, float)):
                task_params.append(_export_line(name, value))
            elif isinstance(value, list):
                task_params.append(_export_line(name, " ".join(map(str, value))))
            else:
                typer.echo(f"[WARN] Task parameter '{key}' has unsupported type {type(value).__name__} (nested dict/object); skipped. Config values must be scalars or flat lists.", err=True)
        task_params_str = "\n".join(task_params)
    
    # Get task name
    task_name = task_config.get('name', script_name) if task_config else script_name
    
    # Setup database path
    if not db_path:
        db_path = str(Path(work_dir) / "database" / "pipeline_jobs.db")

    # pipeline/ dir: used by bash wrapper to locate utils/wrapper_functions.sh
    pipeline_root = Path(__file__).parent.parent

    fingerprint_paths = list((task_config or {}).get("input_fingerprint_paths") or [])
    basic_paths = [
        _export_line("SUBJECTS", " ".join(subjects_list)),
        _export_line("INPUT_DIR", input_dir),
        _export_line("OUTPUT_DIR", output_dir),
        _export_line("WORK_DIR", work_dir),
        _export_line("CONTAINER_DIR", container_dir),
        _export_line("LOG_DIR", f"{work_dir}/log"),
        _export_line("DB_PATH", db_path),
        _export_line("TASK_NAME", task_name),
        _export_line("SCRIPT_DIR", pipeline_root),
    ]
    if (task_config or {}).get("input_fingerprint") is False:
        basic_paths.append(_export_line("INPUT_FINGERPRINT", "off"))
    else:
        if input_patterns:
            basic_paths.append(_export_line("INPUT_FINGERPRINT_PATTERNS", json.dumps(input_patterns)))
        if fingerprint_paths:
            # expanded on the compute node, where the job's variables are set
            basic_paths.append(_export_line("INPUT_FINGERPRINT_PATHS", json.dumps(fingerprint_paths)))
    if output_scope is not None:
        basic_paths.append(_export_line("OUTPUT_FINGERPRINT_SCOPE", json.dumps(output_scope)))
    basic_paths_str = "\n".join(basic_paths)

    # Write minimal wrapper script
    with open(wrapper_path, 'w') as f:
        f.write("#!/bin/bash\n\n")
        f.write("# Auto-generated wrapper script\n")
        f.write(f"# Generated at: {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"# Original script: {script_path.resolve()}\n")
        f.write(f"# Subjects: {', '.join(subjects_list[:5])}{'...' if len(subjects_list) > 5 else ''}\n")
        f.write(f"# Number of subjects: {len(subjects_list)}\n")
        f.write(f"# Array job: {'Yes' if use_array else 'No'}\n")
        
        # Submission command reference (for debugging)
        if slurm_args:
            _hc = _ensure_hpc_config()
            submit_cmd = _hc.get(_hc.get("scheduler", "slurm"), {}).get("submit_cmd", "sbatch")
            f.write("#\n")
            f.write("# Submission Command:\n")
            f.write(f"# {submit_cmd} {' '.join(slurm_args)} {wrapper_path}\n")
        
        f.write("\n")

        # Export all configuration as environment variables
        f.write("# Basic paths and configuration\n")
        f.write(basic_paths_str + "\n")
        f.write(_export_line("EXECUTION_ID", execution_id or "") + "\n")
        f.write("\n")
        
        # Export command strings if present
        if global_python_str:
            f.write("# Global Python environment commands\n")
            f.write(f'export GLOBAL_PYTHON_COMMANDS=$(cat << "PYTHON_EOF"\n')
            f.write(global_python_str + "\n")
            f.write("PYTHON_EOF\n)\n\n")
        
        if env_commands_str:
            f.write("# Environment module commands\n")
            f.write(f'export ENV_COMMANDS=$(cat << "ENV_EOF"\n')
            f.write(env_commands_str + "\n")
            f.write("ENV_EOF\n)\n\n")
        
        if global_env_str:
            f.write("# Global environment variables\n")
            f.write(f'export GLOBAL_ENV_VARS=$(cat << "GENV_EOF"\n')
            f.write(global_env_str + "\n")
            f.write("GENV_EOF\n)\n\n")
        
        if task_params_str:
            f.write("# Task-specific parameters\n")
            f.write(f'export TASK_PARAMS=$(cat << "TASK_EOF"\n')
            f.write(task_params_str + "\n")
            f.write("TASK_EOF\n)\n\n")
        
        # Source the template and execute
        f.write("# Source wrapper template and execute\n")
        f.write(f'source "$SCRIPT_DIR/utils/wrapper_functions.sh"\n')
        f.write(f'execute_wrapper "{script_path.resolve()}"\n')

    os.chmod(wrapper_path, 0o755)

    _hc = _ensure_hpc_config()
    submit_cmd = _hc.get(_hc.get("scheduler", "slurm"), {}).get("submit_cmd", "sbatch")
    sections = {
        "full_content": wrapper_path.read_text(),
        "slurm_cmd": f"{submit_cmd} {' '.join(slurm_args)} {wrapper_path}" if slurm_args else "",
        "basic_paths": basic_paths_str,
        "global_python":   global_python_str,
        "env_modules":     env_commands_str,
        "global_env_vars": global_env_str,
        "task_params":     task_params_str,
        "execute_cmd": "\n".join([
            f'source "$SCRIPT_DIR/utils/wrapper_functions.sh"',
            f'execute_wrapper "{script_path.resolve()}"',
        ]),
        "task_script": script_path.read_text(encoding="utf-8", errors="replace"),
    }
    return wrapper_path, sections

def wait_for_jobs(job_ids: List[str], polling_interval: int = 60):
    """Wait for jobs to complete using the configured HPC backend."""
    backend = get_hpc_backend()
    backend.wait_for_jobs(job_ids, polling_interval)