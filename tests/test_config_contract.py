"""
test_config_contract.py

Almost every other test in this suite runs against conftest.MOCK_CONFIG and
MOCK_HPC_CONFIG, which are hand-written parallel copies of the shipped
config/*.yaml. Nothing forces the two to stay aligned, so a rename or a new
required field in the real config leaves the whole suite green while it
verifies a structure that no longer ships. These tests are that missing link.

They deliberately assert structure, not values: the mocks are meant to be a
minimal subset, so a mock may cover fewer sections and use different numbers,
but it may not use a section, field, profile or script that does not exist.
"""

import os

import yaml
import pytest
from pathlib import Path
from unittest.mock import patch

import neuromaestro
from tests.conftest import (
    MOCK_CONFIG,
    MOCK_HPC_CONFIG,
    MOCK_PROJECT_CONFIG,
    mock_script_names,
)

_PKG = Path(neuromaestro.__file__).parent


def _load_yaml(name):
    with open(_PKG / "config" / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


@pytest.fixture(scope="module")
def real_config():
    return _load_yaml("config.yaml")


@pytest.fixture(scope="module")
def real_hpc_config():
    return _load_yaml("hpc_config.yaml")


def _tasks(cfg):
    """Flatten every task section into {task_name: task_dict}."""
    out = {}
    for tasks in cfg.values():
        if isinstance(tasks, list):
            for t in tasks:
                if isinstance(t, dict) and "name" in t:
                    out[t["name"]] = t
    return out


# ---------------------------------------------------------------------------
# MOCK_CONFIG vs config.yaml
# ---------------------------------------------------------------------------

class TestMockConfigTracksTheRealConfig:

    def test_mock_is_not_empty(self, real_config):
        # everything below is a subset check, which an empty mock would pass
        assert len(_tasks(MOCK_CONFIG)) >= 10
        assert len(_tasks(real_config)) >= 10

    def test_every_mock_section_still_exists(self, real_config):
        assert set(MOCK_CONFIG) <= set(real_config)

    def test_every_mock_task_still_exists(self, real_config):
        assert set(_tasks(MOCK_CONFIG)) <= set(_tasks(real_config))

    def test_mock_tasks_declare_the_same_fields(self, real_config):
        """A field added to or renamed in the real config must reach the mock."""
        real = _tasks(real_config)
        for name, mock_task in _tasks(MOCK_CONFIG).items():
            assert set(mock_task) == set(real[name]), name

    def test_mock_input_from_targets_exist(self):
        names = set(_tasks(MOCK_CONFIG))
        for name, task in _tasks(MOCK_CONFIG).items():
            upstream = task.get("input_from")
            if upstream:
                assert upstream in names, f"{name} -> {upstream}"

    def test_mock_scripts_exist_in_the_package(self):
        """The regression: bfc pointed at bfc_scratch.sh long after the rename."""
        available = {p.name for p in (_PKG / "scripts").rglob("*.sh")}
        assert available
        referenced = mock_script_names()
        assert referenced
        for script in referenced:
            assert script in available, script


# ---------------------------------------------------------------------------
# MOCK_HPC_CONFIG vs hpc_config.yaml
# ---------------------------------------------------------------------------

class TestMockHpcConfigTracksTheRealConfig:

    def test_same_scheduler(self, real_hpc_config):
        assert MOCK_HPC_CONFIG["scheduler"] == real_hpc_config["scheduler"]

    def test_profile_names_match_exactly(self, real_hpc_config):
        # a profile the mock invents would let a task reference something the
        # real cluster config cannot resolve
        assert set(MOCK_HPC_CONFIG["resource_profiles"]) == set(
            real_hpc_config["resource_profiles"]
        )

    def test_every_mock_task_profile_is_a_real_profile(self, real_hpc_config):
        profiles = set(real_hpc_config["resource_profiles"])
        used = {t["profile"] for t in _tasks(MOCK_CONFIG).values() if "profile" in t}
        assert used
        assert used <= profiles

    def test_scheduler_block_fields_still_exist(self, real_hpc_config):
        scheduler = MOCK_HPC_CONFIG["scheduler"]
        assert set(MOCK_HPC_CONFIG[scheduler]) <= set(real_hpc_config[scheduler])

    def test_resource_flags_still_exist(self, real_hpc_config):
        scheduler = MOCK_HPC_CONFIG["scheduler"]
        mock_flags = set(MOCK_HPC_CONFIG[scheduler]["resource_flags"])
        real_flags = set(real_hpc_config[scheduler]["resource_flags"])
        assert mock_flags
        assert mock_flags <= real_flags

    def test_array_limits_are_positive_ints(self, real_hpc_config):
        # a string or 0 here would silently emit a broken "%" throttle
        sections = {"defaults": real_hpc_config["defaults"], **real_hpc_config["resource_profiles"]}
        for name, section in sections.items():
            limit = section.get("array_limit")
            if limit is not None:
                assert isinstance(limit, int) and limit > 0, name


# ---------------------------------------------------------------------------
# The shipped hpc_config.yaml, run through the real resolver
#
# The mocks never load the shipped file, so a profile that its merge with
# `defaults` leaves without a required key would otherwise surface only at
# submission on the cluster.
# ---------------------------------------------------------------------------

class TestTheShippedHpcConfigResolves:

    def test_every_profile_yields_complete_resources(self, real_hpc_config):
        from neuromaestro.pipeline.utils import hpc_utils

        profiles = list(real_hpc_config["resource_profiles"])
        assert profiles
        with patch.object(hpc_utils, "hpc_config", real_hpc_config):
            for profile in profiles:
                res = hpc_utils.get_hpc_resources({"profile": profile})
                for field in ("partition", "nodes", "ntasks", "cpus_per_task",
                              "memory", "time"):
                    assert getattr(res, field), f"{profile}.{field}"

    def test_unknown_profile_is_rejected(self, real_hpc_config):
        from neuromaestro.pipeline.utils import hpc_utils

        with patch.object(hpc_utils, "hpc_config", real_hpc_config):
            with pytest.raises(ValueError):
                hpc_utils.get_hpc_resources({"profile": "no_such_profile"})


# ---------------------------------------------------------------------------
# MOCK_PROJECT_CONFIG vs the shipped project_config templates
# ---------------------------------------------------------------------------

class TestMockProjectConfigTracksTheTemplates:

    @pytest.fixture
    def template(self):
        # MOCK_PROJECT_CONFIG documents itself as mirroring test_config.yaml
        path = _PKG / "config" / "project_config" / "test_config.yaml"
        assert path.exists(), path
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f)

    def test_top_level_keys_still_exist(self, template):
        assert set(MOCK_PROJECT_CONFIG) <= set(template)

    def test_envir_dir_keys_still_exist(self, template):
        mock_keys = set(MOCK_PROJECT_CONFIG["envir_dir"])
        assert mock_keys
        assert mock_keys <= set(template["envir_dir"])

    def test_mock_task_overrides_name_real_tasks(self, real_config):
        assert set(MOCK_PROJECT_CONFIG["tasks"]) <= set(_tasks(real_config))


# ---------------------------------------------------------------------------
# Bundled results_check files vs config.yaml
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("checks_file", sorted((_PKG / "config" / "results_check").glob("*_checks.yaml")),
                         ids=lambda p: p.name)
def test_a_check_is_group_scoped_exactly_when_its_task_is_not_an_array(real_config, checks_file):
    tasks = _tasks(real_config)
    checks = yaml.safe_load(checks_file.read_text(encoding="utf-8")) or {}
    for name, entry in checks.items():
        assert ((entry or {}).get("scope") == "group") == (not tasks[name].get("array", False)), name


@pytest.mark.parametrize("task", ["stopsignal_postprocess", "workingmemory_postprocess"])
def test_ds027_ttest_checks_name_every_configured_contrast(task):
    contrasts = _load_yaml("project_config/ds027_config.yaml")["tasks"][task]["contrasts"]
    checks = _load_yaml("results_check/ds027_checks.yaml")[task]["required_files"]
    assert [c["pattern"] for c in checks] == [f"Stats_GroupA_vs_GroupB_{c}+tlrc.HEAD" for c in contrasts]


@pytest.mark.parametrize("checks_file", sorted((_PKG / "config" / "results_check").glob("*_checks.yaml")),
                         ids=lambda p: p.name)
def test_bundled_array_tasks_record_their_own_outputs(real_config, checks_file):
    from neuromaestro.pipeline.utils.hpc_utils import output_fingerprint_scope
    tasks = _tasks(real_config)
    checks = yaml.safe_load(checks_file.read_text(encoding="utf-8")) or {}
    with patch("neuromaestro.pipeline.utils.hpc_utils.checks_config_file", lambda project: checks_file):
        scopes = {name: output_fingerprint_scope({"name": name}, {"project": "p", "prefix": "sub-", "session": "01"},
                                                 "/out", True)
                  for name in checks if tasks[name].get("array")}
    for name, scope in scopes.items():
        assert scope.get("patterns") and all("{subject}" in p for p in scope["patterns"]), name
    # tasks writing into one folder must not take each other's files
    items = sorted(scopes.items())
    for i, (a, sa) in enumerate(items):
        for b, sb in items[i + 1:]:
            if sa["root"] == sb["root"]:
                for pa in sa["patterns"]:
                    for pb in sb["patterns"]:
                        assert pa != pb and not pa.startswith(pb + "/") and not pb.startswith(pa + "/"), (a, b)


# the folder each bundled AFNI script writes for one subject
_AFNI_FOLDERS = {"volume": "sswarp2", "emomatching_preprocess": "emomatching_output",
                 "stopsignal_preprocess": "stopsignal_output", "workingmemory_preprocess": "workingmemory_output",
                 "cards_preprocess": "cards_output", "kidvid_preprocess": "kidvid_output"}


@pytest.mark.parametrize("checks_file", sorted((_PKG / "config" / "results_check").glob("*_checks.yaml")),
                         ids=lambda p: p.name)
def test_bundled_afni_tasks_record_the_folder_their_script_writes(checks_file):
    from neuromaestro.pipeline.utils.hpc_utils import output_fingerprint_scope
    checks = yaml.safe_load(checks_file.read_text(encoding="utf-8")) or {}
    session = "" if checks_file.name == "ds027_checks.yaml" else "ses-01/"
    with patch("neuromaestro.pipeline.utils.hpc_utils.checks_config_file", lambda project: checks_file):
        for name in sorted(set(checks) & set(_AFNI_FOLDERS)):
            scope = output_fingerprint_scope({"name": name}, {"project": "p", "prefix": "sub-", "session": "01"},
                                             "/out", True)
            assert scope["patterns"] == [f"sub-{{subject}}/{session}{_AFNI_FOLDERS[name]}"], name


@pytest.mark.parametrize("checks_file", sorted((_PKG / "config" / "results_check").glob("*_checks.yaml")),
                         ids=lambda p: p.name)
def test_only_tasks_reading_a_shared_subject_folder_record_just_their_upstream_folder(real_config, checks_file):
    from neuromaestro.pipeline.utils.hpc_utils import input_fingerprint_patterns
    tasks = _tasks(real_config)
    checks = yaml.safe_load(checks_file.read_text(encoding="utf-8")) or {}
    session = "" if checks_file.name == "ds027_checks.yaml" else "ses-01/"
    out = os.path.abspath("/out")
    recorded = {}
    with patch("neuromaestro.pipeline.utils.hpc_utils.checks_config_file", lambda project: checks_file):
        for name, task in tasks.items():
            upstream = tasks.get(task.get("input_from"), {})
            if "output_pattern" in upstream:
                patterns = input_fingerprint_patterns(task, {"project": "p", "prefix": "sub-", "session": "01"},
                                                      out, upstream["output_pattern"].format(base_output=out))
                if patterns is not None:
                    recorded[name] = patterns
    assert recorded == {name: [f"sub-{{subject}}/{session}{_AFNI_FOLDERS[task['input_from']]}"]
                        for name, task in tasks.items()
                        if task.get("input_from") in _AFNI_FOLDERS and task["input_from"] in checks}


@pytest.mark.parametrize("checks_file", sorted((_PKG / "config" / "results_check").glob("*_checks.yaml")),
                         ids=lambda p: p.name)
def test_bundled_mriqc_group_task_records_only_its_group_files(tmp_path, checks_file):
    from neuromaestro.pipeline.utils.hpc_utils import output_fingerprint_scope
    from neuromaestro.pipeline.utils.job_db import collect_files
    qc = tmp_path / "quality_control" / "mriqc"
    # every MRIQC run, a subject's too, rewrites dataset_description.json and adds to logs/
    for rel in ("group_T1w.html", "group_bold.tsv", "dataset_description.json", "logs/config-1.toml",
                "sub-001_T1w.html", "sub-001/anat/sub-001_T1w.json"):
        (qc / rel).parent.mkdir(parents=True, exist_ok=True)
        (qc / rel).write_text("x")
    with patch("neuromaestro.pipeline.utils.hpc_utils.checks_config_file", lambda project: checks_file):
        scope = output_fingerprint_scope({"name": "mriqc_post"}, {"project": "p", "prefix": "sub-", "session": "01"},
                                         str(tmp_path), False)
    files, _ = collect_files(scope["root"], scope["patterns"])
    assert sorted(os.path.relpath(f, qc).replace(os.sep, "/") for f in files) == ["group_T1w.html", "group_bold.tsv"]


def test_bundled_unzip_records_its_archives_and_recon_no_dicoms(tmp_path, real_config):
    from neuromaestro.pipeline.utils.job_db import DEFAULT_INPUT_PATTERNS, collect_files, expand_patterns
    # unzip reads every archive at any depth
    for script in (_PKG / "scripts").glob("*/unzip_rename.sh"):
        text = script.read_text(encoding="utf-8")
        assert '*.zip' not in text or 'find "$input_dir" -name "*.zip"' in text, script
    archive = tmp_path / "raw" / "site_a" / "e12345.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"x")
    tasks = _tasks(real_config)
    patterns = expand_patterns([*DEFAULT_INPUT_PATTERNS, *tasks["unzip"]["input_fingerprint_paths"]],
                               ["001"], "sub-", "01")
    assert os.path.normpath(archive) in collect_files(str(tmp_path / "raw"), patterns)[0]
    # a subject's DICOMs can be too many files to record, and the BIDS data recon writes are recorded downstream
    assert tasks["recon"]["input_fingerprint"] is False
    assert "input_fingerprint_paths" not in tasks["recon"]
