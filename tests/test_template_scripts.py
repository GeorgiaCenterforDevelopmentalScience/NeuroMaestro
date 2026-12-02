"""Bundled task scripts read from the directories the shipped config gives them."""

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import neuromaestro

_PKG = Path(neuromaestro.__file__).parent
_SCRIPTS = _PKG / "scripts"


def _config_tasks():
    with open(_PKG / "config" / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    return [t for section in cfg.values() if isinstance(section, list) for t in section]


def test_scripts_reading_sswarp2_share_the_volume_output_dir():
    # these scripts read volume's anatomy through their own $OUTPUT_DIR
    tasks = _config_tasks()
    volume_output = next(t["output_pattern"] for t in tasks if t["name"] == "volume")
    readers = {p.name for p in _SCRIPTS.glob("*/*.sh")
               if re.search(r"\$\{output_dir\}/.*sswarp2", p.read_text(encoding="utf-8"))}
    assert "ica_task_preprocess.sh" in readers
    by_script = {}
    for t in tasks:
        for script in t.get("scripts", []):
            by_script.setdefault(script, []).append(t)
    assert all(by_script.get(name) for name in readers), readers - by_script.keys()
    mismatched = sorted(t["name"] for name in readers for t in by_script[name]
                        if t["output_pattern"] != volume_output)
    assert mismatched == []


def _stub(path, body):
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="runs bash scripts")
@pytest.mark.parametrize("kind", ["task", "rest"])
def test_ica_postprocess_reads_the_preprocess_output_from_input_dir(tmp_path, kind):
    subj = "sub-001"
    input_dir = tmp_path / "AFNI_derivatives"
    results = input_dir / subj / "ses-01" / f"ica_{kind}_output" / f"{subj}.results"
    results.mkdir(parents=True)
    for ext in ("HEAD", "BRIK.gz"):
        (results / f"all_runs.{subj}+tlrc.{ext}").touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # writes its -prefix file, which fails when the directory does not exist
    _stub(bin_dir / "3dAFNItoNIFTI", ': > "$2"')
    _stub(bin_dir / "melodic", "exit 0")
    _stub(bin_dir / "fslchfiletype", "exit 0")
    output_dir = tmp_path / "postprocessing"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "INPUT_DIR": str(input_dir),
           "OUTPUT_DIR": str(output_dir), "PREFIX": "sub-", "SESSION": "01",
           "AFNI_DSET": "all_runs", "MMTHRESH": "0.5"}
    r = subprocess.run(["bash", str(_SCRIPTS / "template" / f"ica_{kind}_postprocess.sh"), "001"],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (output_dir / subj / "ses-01" / f"ica_{kind}_output" / f"{subj}_preproc.nii.gz").is_file()


_AFNI_GROUP_SCRIPTS = ["ds027/emomatching_postprocess.sh", "ds027/stopsignal_postprocess.sh",
                       "ds027/workingmemory_postprocess.sh"] + [
    f"{bundle}/afni_{task}_postprocessing.sh" for bundle in ("branch", "template", "test")
    for task in ("cards", "kidvid")]


def _run_group_script(rel, tmp_path, output_dir, **overrides):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    participants = tmp_path / "participants.tsv"
    participants.write_text("participant_id\tage\teducation_category\n"
                            "sub-001\t25\tacademic\nsub-002\t23\tapplied\nsub-003\t24\tn/a\n")
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "INPUT_DIR": str(tmp_path / "input"),
           "OUTPUT_DIR": str(output_dir), "PREFIX": "sub-", "SESSION": "01",
           "SUBJECTS": "001 002", "MASTER_ID": "001", "PARTICIPANTS_FILE": str(participants),
           "GROUP_COLUMN": "education_category", "GROUP_A": "academic", "GROUP_B": "applied",
           **overrides}
    return subprocess.run(["bash", str(_SCRIPTS / rel)], capture_output=True, text=True, env=env, timeout=60)


@pytest.mark.skipif(sys.platform == "win32", reason="runs bash scripts")
@pytest.mark.parametrize("rel", _AFNI_GROUP_SCRIPTS)
def test_group_script_stops_when_its_output_folder_holds_earlier_results(tmp_path, rel):
    output_dir = tmp_path / "group"
    output_dir.mkdir()
    (output_dir / "old_result+tlrc.HEAD").write_text("old")
    r = _run_group_script(rel, tmp_path, output_dir)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "already holds results" in r.stdout
    assert [p.name for p in output_dir.iterdir()] == ["old_result+tlrc.HEAD"]


@pytest.mark.skipif(sys.platform == "win32", reason="runs bash scripts")
@pytest.mark.parametrize("rel", _AFNI_GROUP_SCRIPTS)
def test_group_script_starts_in_an_empty_output_folder(tmp_path, rel):
    output_dir = tmp_path / "group"
    output_dir.mkdir()
    r = _run_group_script(rel, tmp_path, output_dir)
    assert "already holds results" not in r.stdout, r.stdout
    assert (output_dir / "resampled").is_dir()


_DS027_TTEST_SCRIPTS = ["ds027/stopsignal_postprocess.sh", "ds027/workingmemory_postprocess.sh"]


@pytest.mark.skipif(sys.platform == "win32", reason="runs bash scripts")
@pytest.mark.parametrize("rel", _DS027_TTEST_SCRIPTS)
def test_ds027_ttest_splits_the_submitted_subjects_by_the_participants_column(tmp_path, rel):
    r = _run_group_script(rel, tmp_path, tmp_path / "group", SUBJECTS="002 001 003 004")
    assert "GroupA (academic): 001\n" in r.stdout, r.stdout
    assert "GroupB (applied): 002\n" in r.stdout
    assert "[in neither group, skipping]: sub-003 (education_category: n/a)" in r.stdout
    assert "[in neither group, skipping]: sub-004 (education_category: not listed)" in r.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="runs bash scripts")
@pytest.mark.parametrize("rel", _DS027_TTEST_SCRIPTS)
@pytest.mark.parametrize("override", [{"GROUP_COLUMN": "education"}, {"PARTICIPANTS_FILE": "/no/such/file.tsv"}])
def test_ds027_ttest_stops_when_it_cannot_read_the_group_column(tmp_path, rel, override):
    output_dir = tmp_path / "group"
    output_dir.mkdir()
    r = _run_group_script(rel, tmp_path, output_dir, **override)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "[ERROR] cannot read column" in r.stdout
    assert not any(output_dir.iterdir())
