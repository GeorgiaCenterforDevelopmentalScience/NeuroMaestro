"""
test_input_dir_resolution.py

Tests for the actual_input_dir resolution logic in submit_slurm_job.
The logic redirects INPUT_DIR to the upstream task's output_pattern, except for
a prep upstream (unzip, recon) that is not part of the current run.
"""

import pytest
from unittest.mock import patch
from tests.conftest import MOCK_CONFIG, MOCK_HPC_CONFIG, MOCK_PROJECT_CONFIG

# hpc_utils reads the pipeline config through config_utils, so that is
# the single place to patch.
PIPELINE_CONFIG_PATH = "neuromaestro.pipeline.utils.config_utils.config"
HPC_CONFIG_PATH      = "neuromaestro.pipeline.utils.hpc_utils.hpc_config"


def _run_submit(tmp_path, scripts_dir, task_config, requested_tasks,
                input_dir=None, output_dir=None, project_tasks=None):
    # Use tmp_path-based defaults so mkdir never touches a system path
    if input_dir is None:
        input_dir = str(tmp_path / "raw")
    if output_dir is None:
        output_dir = str(tmp_path / "output")

    project_config = {**MOCK_PROJECT_CONFIG, "scripts_dir": str(scripts_dir)}
    if project_tasks:
        project_config["tasks"] = {**MOCK_PROJECT_CONFIG["tasks"], **project_tasks}
    with patch(PIPELINE_CONFIG_PATH, MOCK_CONFIG), \
         patch(HPC_CONFIG_PATH, MOCK_HPC_CONFIG):
        from neuromaestro.pipeline.utils.hpc_utils import submit_slurm_job
        submit_slurm_job(
            script_name=task_config["scripts"][0],
            subjects="001,002",
            input_dir=input_dir,
            output_dir=output_dir,
            work_dir=str(tmp_path / "work"),
            container_dir="/containers",
            task_config=task_config,
            project_config=project_config,
            requested_tasks=requested_tasks,
            dry_run=True,
            db_path=str(tmp_path / "work" / "pipeline_jobs.db"),
        )

    wrapper_dir = tmp_path / "work" / "log" / "wrapper"
    wrappers = list(wrapper_dir.glob("*.sh"))
    assert wrappers, "Wrapper script should have been created"
    # Return both content and the resolved output_dir for use in assertions
    return wrappers[0].read_text(), output_dir


class TestActualInputDirResolution:

    recon_TASK = {
        "name": "recon",
        "profile": "light_short",
        "array": True,
        "scripts": ["dcm2bids_convert_BIDS.sh"],
        "input_from": "unzip",
        "output_pattern": "{base_output}/BIDS",
    }

    REST_TASK = {
        "name": "rest_preprocess",
        "stage": "prep",
        "profile": "heavy_long",
        "array": True,
        "scripts": ["fmriprep_rs.sh"],
        "input_from": "recon",
        "output_pattern": "{base_output}/BIDS_derivatives/fmriprep",
    }

    def test_input_redirected_when_upstream_in_requested_tasks(self, tmp_path, scripts_dir):
        """unzip in requested_tasks → INPUT_DIR becomes unzip's output (output_dir/raw)"""
        output_dir = str(tmp_path / "output")
        content, _ = _run_submit(
            tmp_path, scripts_dir,
            task_config=self.recon_TASK,
            requested_tasks=["unzip", "recon"],
            output_dir=output_dir,
        )
        assert f"export INPUT_DIR='{output_dir}/raw'" in content

    def test_input_not_redirected_when_upstream_absent(self, tmp_path, scripts_dir):
        """recon alone (no unzip) → INPUT_DIR stays as provided"""
        input_dir = str(tmp_path / "raw")
        output_dir = str(tmp_path / "output")
        content, _ = _run_submit(
            tmp_path, scripts_dir,
            task_config=self.recon_TASK,
            requested_tasks=["recon"],
            input_dir=input_dir,
            output_dir=output_dir,
        )
        assert f"export INPUT_DIR='{input_dir}'" in content

    def test_nested_upstream_resolution(self, tmp_path, scripts_dir):
        """rest_preprocess with recon in run → INPUT_DIR = output_dir/BIDS"""
        output_dir = str(tmp_path / "output")
        content, _ = _run_submit(
            tmp_path, scripts_dir,
            task_config=self.REST_TASK,
            requested_tasks=["recon", "rest_preprocess"],
            output_dir=output_dir,
        )
        assert f"export INPUT_DIR='{output_dir}/BIDS'" in content

    def test_full_chain_uses_the_tasks_own_upstream(self, tmp_path, scripts_dir):
        """unzip, recon and rest_preprocess all requested → rest reads recon's output, not unzip's"""
        output_dir = str(tmp_path / "output")
        content, _ = _run_submit(
            tmp_path, scripts_dir,
            task_config=self.REST_TASK,
            requested_tasks=["unzip", "recon", "rest_preprocess"],
            output_dir=output_dir,
        )
        assert f"export INPUT_DIR='{output_dir}/BIDS'" in content

    def test_input_kept_when_running_single_step(self, tmp_path, scripts_dir):
        """rest_preprocess alone (recon already done) → INPUT_DIR kept as-is"""
        input_dir = str(tmp_path / "bids")
        output_dir = str(tmp_path / "output")
        content, _ = _run_submit(
            tmp_path, scripts_dir,
            task_config=self.REST_TASK,
            requested_tasks=["rest_preprocess"],
            input_dir=input_dir,
            output_dir=output_dir,
        )
        assert f"export INPUT_DIR='{input_dir}'" in content

    def test_upstream_output_pattern_overridden_in_project_config_is_followed(self, tmp_path, scripts_dir):
        """recon writes to the overridden folder, so rest_preprocess must read from there too"""
        output_dir = str(tmp_path / "output")
        content, _ = _run_submit(
            tmp_path, scripts_dir,
            task_config=self.REST_TASK,
            requested_tasks=["recon", "rest_preprocess"],
            output_dir=output_dir,
            project_tasks={"recon": {"output_pattern": "{base_output}/rawdata"}},
        )
        assert f"export INPUT_DIR='{output_dir}/rawdata'" in content

    POST_TASK = {
        "name": "rest_post",
        "stage": "post",
        "profile": "standard_short",
        "array": True,
        "scripts": ["xcpd_rs.sh"],
        "input_from": "rest_preprocess",
        "output_pattern": "{base_output}/BIDS_derivatives/xcpd",
    }

    @pytest.mark.parametrize("requested", [["rest_post"], ["rest_preprocess", "rest_post"]])
    def test_post_task_reads_its_upstream_output_with_or_without_it(self, tmp_path, scripts_dir, requested):
        output_dir = str(tmp_path / "output")
        content, _ = _run_submit(
            tmp_path, scripts_dir,
            task_config=self.POST_TASK,
            requested_tasks=requested,
            output_dir=output_dir,
        )
        assert f"export INPUT_DIR='{output_dir}/BIDS_derivatives/fmriprep'" in content

    def test_post_task_alone_follows_an_upstream_output_pattern_overridden_in_project_config(self, tmp_path,
                                                                                             scripts_dir):
        output_dir = str(tmp_path / "output")
        content, _ = _run_submit(
            tmp_path, scripts_dir,
            task_config=self.POST_TASK,
            requested_tasks=["rest_post"],
            output_dir=output_dir,
            project_tasks={"rest_preprocess": {"output_pattern": "{base_output}/fmriprep_25"}},
        )
        assert f"export INPUT_DIR='{output_dir}/fmriprep_25'" in content


class TestMissingUpstreamOutputs:

    @staticmethod
    def _missing(tmp_path, requested):
        from neuromaestro.pipeline.utils.hpc_utils import missing_upstream_outputs
        with patch(PIPELINE_CONFIG_PATH, MOCK_CONFIG):
            return missing_upstream_outputs(requested, str(tmp_path / "output"), MOCK_PROJECT_CONFIG)

    def test_post_task_alone_without_its_upstream_output_is_reported(self, tmp_path):
        assert self._missing(tmp_path, ["rest_post"]) == [
            f"rest_post reads the output of rest_preprocess, which does not exist: "
            f"{tmp_path / 'output'}/BIDS_derivatives/fmriprep"
        ]

    def test_existing_upstream_output_is_not_reported(self, tmp_path):
        (tmp_path / "output" / "BIDS_derivatives" / "fmriprep").mkdir(parents=True)
        assert self._missing(tmp_path, ["rest_post"]) == []

    def test_upstream_in_the_same_run_is_not_reported(self, tmp_path):
        assert self._missing(tmp_path, ["rest_preprocess", "rest_post"]) == []

    def test_prep_upstream_outside_the_run_is_read_from_input_and_not_reported(self, tmp_path):
        assert self._missing(tmp_path, ["rest_preprocess"]) == []
