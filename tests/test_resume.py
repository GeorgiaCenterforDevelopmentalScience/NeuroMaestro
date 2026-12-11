"""
test_resume.py

Tests for DAGExecutor.execute() resume mode (dag.py):
  - completed subjects are skipped per task
  - all-complete task is skipped entirely
  - task with no checks config still runs normally
  - DAG dependency order preserved under resume
    (rest_post waits for rest_preprocess even when recon is skipped)
  - completed subjects an upstream task reruns stay skipped downstream and are named
  - skipped subjects whose recorded inputs changed are named
"""

import sqlite3

import pytest
from unittest.mock import patch, MagicMock

from neuromaestro.pipeline.utils.job_db import log_job_end, log_job_start
from neuromaestro.pipeline.utils.merge_logs_create_db import merge_json_to_db
from tests.conftest import MOCK_CONFIG, MOCK_PROJECT_CONFIG

CONFIG_PATH = "neuromaestro.pipeline.utils.config_utils.config"


def make_executor():
    with patch(CONFIG_PATH, MOCK_CONFIG):
        from neuromaestro.pipeline.dag import DAGExecutor
        ex = DAGExecutor(MOCK_CONFIG)
        ex.project_config = MOCK_PROJECT_CONFIG
        return ex


class TestDAGExecutorResume:
    """
    Tests for resume behaviour inside DAGExecutor.execute().
    _execute_single_task is mocked so no real sbatch calls are made.
    OutputChecker is mocked to control which subjects appear "completed".
    """

    SUBJECTS = ["001", "002", "003"]

    def _run_execute(self, requested_tasks, completed_map,
                     checks_config_path="fake_checks.yaml",
                     group_tasks=(), group_passes=True, group_rows=None,
                     unchecked=(), group_fails=(), db_path=None, dry_run=False):
        executor = make_executor()

        mock_execute = MagicMock(side_effect=lambda node, **kwargs: [f"job_{node.name}"])

        def fake_pending(task_name, subjects):
            done = set(completed_map.get(task_name, []))
            return [s for s in subjects if s not in done]

        mock_checker = MagicMock()
        mock_checker.get_pending_subjects.side_effect = fake_pending
        # Must be set explicitly: a bare MagicMock returns a truthy mock, which
        # would route every per-subject task down the group branch.
        mock_checker.is_group.side_effect = lambda task_name: task_name in group_tasks
        mock_checker.check_group.side_effect = lambda task_name: (
            group_rows if group_rows is not None
            else [{"status": "PASS" if group_passes and task_name not in group_fails else "FAIL"}]
        )
        mock_checker.has_task.side_effect = lambda task_name: task_name not in unchecked
        mock_checker.warn_missing_configs.return_value = []

        with patch(CONFIG_PATH, MOCK_CONFIG), \
             patch.object(executor, "_execute_single_task", mock_execute), \
             patch(
                 "neuromaestro.pipeline.dag.OutputChecker",
                 return_value=mock_checker,
             ):
            all_job_ids, _ = executor.execute(
                requested_tasks=requested_tasks,
                input_dir="/input",
                output_dir="/output",
                work_dir="/work",
                container_dir="/containers",
                dry_run=dry_run,
                context={"subjects": self.SUBJECTS},
                option_env={"session": "01"},
                project_config=MOCK_PROJECT_CONFIG,
                resume=True,
                checks_config_path=checks_config_path,
                db_path=db_path,
            )

        return executor, all_job_ids, mock_execute, mock_checker

    def test_no_resume_submits_all_subjects(self):
        """Without --resume every task is submitted with the full subject list."""
        executor = make_executor()
        mock_execute = MagicMock(return_value=["job_1"])

        with patch(CONFIG_PATH, MOCK_CONFIG), \
             patch.object(executor, "_execute_single_task", mock_execute):
            executor.execute(
                requested_tasks=["rest_preprocess"],
                input_dir="/in", output_dir="/out", work_dir="/work",
                container_dir="/c", dry_run=False,
                context={"subjects": self.SUBJECTS},
                option_env={"session": "01"},
                project_config=MOCK_PROJECT_CONFIG,
                resume=False,
            )

        _, kwargs = mock_execute.call_args
        submitted = kwargs["subjects"].split(",")
        assert set(submitted) == set(self.SUBJECTS)

    def test_resume_skips_completed_subjects(self):
        """Completed subjects are removed from the submitted subject list."""
        _, all_job_ids, mock_execute, _ = self._run_execute(
            requested_tasks=["rest_preprocess"],
            completed_map={"rest_preprocess": ["001"]},
        )

        _, kwargs = mock_execute.call_args
        submitted = set(kwargs["subjects"].split(","))
        assert "001" not in submitted
        assert {"002", "003"}.issubset(submitted)

    def test_resume_skips_task_entirely_when_all_complete(self, capsys):
        """If all subjects are done for a task, _execute_single_task is never called for it."""
        _, all_job_ids, mock_execute, _ = self._run_execute(
            requested_tasks=["rest_preprocess"],
            completed_map={"rest_preprocess": self.SUBJECTS},
        )

        assert all_job_ids["rest_preprocess"] == []
        mock_execute.assert_not_called()
        assert "[resume] Complete, skipped: rest_preprocess" in capsys.readouterr().out.splitlines()

    def test_resume_partially_complete_task_still_submits(self):
        """At least one pending subject → job is still submitted."""
        _, all_job_ids, mock_execute, _ = self._run_execute(
            requested_tasks=["rest_preprocess"],
            completed_map={"rest_preprocess": ["001", "002"]},
        )

        mock_execute.assert_called_once()
        assert all_job_ids["rest_preprocess"] != []

    def test_resume_respects_dag_dependency_order(self):
        """
        Scenario: recon complete, preprocess + post_fc pending.
        post_fc must still receive wait_jobs from preprocess job id.
        """
        _, all_job_ids, mock_execute, _ = self._run_execute(
            requested_tasks=["recon", "rest_preprocess", "rest_post"],
            completed_map={"recon": self.SUBJECTS},
        )

        assert all_job_ids["recon"] == []
        assert all_job_ids["rest_preprocess"] != []

        calls = mock_execute.call_args_list
        post_fc_call = next(
            (c for c in calls if c[0][0].name == "rest_post"), None
        )
        assert post_fc_call is not None
        wait_jobs = post_fc_call[1]["wait_jobs"]
        assert any("rest_preprocess" in j for j in wait_jobs)

    def test_resume_with_nothing_completed_submits_every_subject(self):
        """get_pending_subjects returning the full list must not filter anything.

        This is also what an unconfigured task looks like from here: the real
        OutputChecker returns no completed subjects for a task absent from the
        checks YAML (see test_output_checker.TestPendingCompleted).
        """
        _, all_job_ids, mock_execute, mock_checker = self._run_execute(
            requested_tasks=["rest_preprocess"],
            completed_map={},
        )

        mock_execute.assert_called_once()
        _, kwargs = mock_execute.call_args
        submitted = set(kwargs["subjects"].split(","))
        assert submitted == set(self.SUBJECTS)
        mock_checker.get_pending_subjects.assert_called_once()

    def test_resume_skips_group_task_when_group_result_passes(self, capsys):
        """A group-scope task with a passing group result is skipped whole."""
        _, all_job_ids, mock_execute, _ = self._run_execute(
            requested_tasks=["rest_preprocess"],
            completed_map={},
            group_tasks={"rest_preprocess"},
            group_passes=True,
        )

        assert all_job_ids["rest_preprocess"] == []
        mock_execute.assert_not_called()
        assert "[resume] Complete, skipped: rest_preprocess" in capsys.readouterr().out.splitlines()

    def test_resume_group_task_resubmits_all_subjects_when_group_fails(self):
        """A failing group result resubmits the task with the full subject list."""
        _, _, mock_execute, mock_checker = self._run_execute(
            requested_tasks=["rest_preprocess"],
            completed_map={"rest_preprocess": ["001"]},
            group_tasks={"rest_preprocess"},
            group_passes=False,
        )

        mock_execute.assert_called_once()
        _, kwargs = mock_execute.call_args
        assert set(kwargs["subjects"].split(",")) == set(self.SUBJECTS)
        # Group tasks are all-or-nothing, so per-subject filtering must not run.
        mock_checker.get_pending_subjects.assert_not_called()

    def test_resume_group_task_with_any_failing_row_is_resubmitted(self):
        """One failing row among passing ones still resubmits the whole group."""
        _, _, mock_execute, _ = self._run_execute(
            requested_tasks=["rest_preprocess"],
            completed_map={},
            group_tasks={"rest_preprocess"},
            group_rows=[{"status": "PASS"}, {"status": "FAIL"}],
        )

        mock_execute.assert_called_once()
        _, kwargs = mock_execute.call_args
        assert set(kwargs["subjects"].split(",")) == set(self.SUBJECTS)

    def test_resume_group_task_without_check_rows_is_resubmitted(self):
        """No check rows is not evidence of completion, so the group still runs."""
        _, _, mock_execute, _ = self._run_execute(
            requested_tasks=["rest_preprocess"],
            completed_map={},
            group_tasks={"rest_preprocess"},
            group_rows=[],
        )

        mock_execute.assert_called_once()

    def test_resume_false_does_not_instantiate_checker(self):
        """When resume=False, OutputChecker should never be imported/instantiated."""
        executor = make_executor()
        mock_execute = MagicMock(return_value=["job_1"])

        with patch(CONFIG_PATH, MOCK_CONFIG), \
             patch.object(executor, "_execute_single_task", mock_execute), \
             patch("neuromaestro.pipeline.dag.OutputChecker") as mock_cls:
            executor.execute(
                requested_tasks=["rest_preprocess"],
                input_dir="/in", output_dir="/out", work_dir="/work",
                container_dir="/c", dry_run=False,
                context={"subjects": self.SUBJECTS},
                option_env={"session": "01"},
                project_config=MOCK_PROJECT_CONFIG,
                resume=False,
            )

        mock_cls.assert_not_called()

    def test_dry_run_prepares_only_what_a_real_run_would_submit(self, capsys):
        """dry_run=True + resume=True previews resume: same skips and lines, nothing submitted."""
        _, all_job_ids, mock_execute, _ = self._run_execute(
            requested_tasks=["recon", "rest_preprocess"],
            completed_map={"recon": self.SUBJECTS, "rest_preprocess": ["001"]},
            dry_run=True,
        )

        assert all_job_ids["recon"] == []
        assert _submitted_tasks(mock_execute) == ["rest_preprocess"]
        assert _submitted(mock_execute, "rest_preprocess") == ["002", "003"]
        assert mock_execute.call_args.kwargs["dry_run"] is True
        out = capsys.readouterr().out.splitlines()
        assert [line for line in out if line.startswith("[resume]")] == [
            "[resume] rest_preprocess: 2 of 3 subject(s) incomplete: 002, 003",
            "[resume] Complete, skipped: recon"]


def _submitted(mock_execute, task):
    call = next(c for c in mock_execute.call_args_list if c[0][0].name == task)
    return call.kwargs["subjects"].split(",")


def _submitted_tasks(mock_execute):
    return [c[0][0].name for c in mock_execute.call_args_list]


_MOVE_FIRST = ("If its script stops or skips when earlier results exist, as afni_proc and the bundled "
               "AFNI group scripts do, move them away first.")


def _named_by_upstream(task, subjects):
    return (f"[resume] {task}: an upstream task reruns {len(subjects)} of the skipped subject(s): "
            f"{', '.join(subjects)}. Their results here may be built from the outputs it replaces. "
            f"To rerun them, run this task for them without --resume once those jobs finish. {_MOVE_FIRST}")


class TestResumeNamesWhatUpstreamReruns:
    """Resume only leaves work out: completed subjects an upstream task reruns stay skipped and are named."""

    SUBJECTS = ["001", "002", "003"]
    _run_execute = TestDAGExecutorResume._run_execute

    def _lines(self, capsys, **kwargs):
        _, all_job_ids, mock_execute, _ = self._run_execute(**kwargs)
        return mock_execute, all_job_ids, capsys.readouterr().out.splitlines()

    def test_a_subject_rerun_upstream_stays_skipped_downstream_and_is_named(self, capsys):
        mock_execute, all_job_ids, lines = self._lines(
            capsys, requested_tasks=["rest_preprocess", "rest_post"],
            completed_map={"rest_preprocess": ["001", "003"], "rest_post": self.SUBJECTS})
        assert _submitted_tasks(mock_execute) == ["rest_preprocess"]
        assert all_job_ids["rest_post"] == []
        assert "[resume] Complete, skipped: rest_post" in lines
        assert _named_by_upstream("rest_post", ["002"]) in lines

    def test_downstream_submits_only_its_own_pending_subjects(self, capsys):
        mock_execute, _, lines = self._lines(
            capsys, requested_tasks=["rest_preprocess", "rest_post"],
            completed_map={"rest_preprocess": ["001"], "rest_post": ["001", "002"]})
        assert _submitted(mock_execute, "rest_post") == ["003"]
        # 003 is submitted anyway, so only the skipped 002 is named
        assert _named_by_upstream("rest_post", ["002"]) in lines

    def test_only_a_direct_upstream_task_is_named(self, capsys):
        executor, _, mock_execute, _ = self._run_execute(
            ["volume", "cards_preprocess", "cards_postprocess"],
            completed_map={"volume": ["001", "003"], "cards_preprocess": ["002", "003"],
                           "cards_postprocess": self.SUBJECTS},
        )
        lines = capsys.readouterr().out.splitlines()
        assert executor.nodes["cards_postprocess"].dependencies == {"cards_preprocess"}
        assert _submitted_tasks(mock_execute) == ["volume", "cards_preprocess"]
        assert _named_by_upstream("cards_preprocess", ["002"]) in lines
        # cards_preprocess skips 002, so only its own rerun of 001 replaces what cards_postprocess was built from
        assert _named_by_upstream("cards_postprocess", ["001"]) in lines

    @pytest.mark.parametrize("group_tasks", [(), ("rest_post",)])
    def test_nothing_rerun_upstream_names_nothing(self, capsys, group_tasks):
        mock_execute, all_job_ids, lines = self._lines(
            capsys, requested_tasks=["rest_preprocess", "rest_post"],
            completed_map={"rest_preprocess": self.SUBJECTS, "rest_post": self.SUBJECTS}, group_tasks=group_tasks)
        mock_execute.assert_not_called()
        assert all_job_ids == {"rest_preprocess": [], "rest_post": []}
        assert not any("an upstream task" in line for line in lines)

    def test_a_task_without_a_check_entry_names_nothing_downstream(self, capsys):
        mock_execute, _, lines = self._lines(
            capsys, requested_tasks=["rest_preprocess", "rest_post"],
            completed_map={"rest_post": self.SUBJECTS}, unchecked={"rest_preprocess"})
        assert _submitted_tasks(mock_execute) == ["rest_preprocess"]
        assert not any("an upstream task" in line for line in lines)

    def test_a_complete_group_task_stays_skipped_and_names_what_upstream_submits(self, capsys):
        mock_execute, _, lines = self._lines(
            capsys, requested_tasks=["rest_preprocess", "rest_post"],
            completed_map={"rest_preprocess": ["001", "003"]}, group_tasks={"rest_post"})
        assert _submitted_tasks(mock_execute) == ["rest_preprocess"]
        assert "[resume] Complete, skipped: rest_post" in lines
        assert ("[resume] rest_post: an upstream task submits 1 subject(s) in this run: 002. To update the group "
                f"result with them, run this task without --resume once those jobs finish. {_MOVE_FIRST}") in lines

    def test_a_group_rerun_names_every_subject_of_a_per_subject_task_after_it(self, capsys):
        mock_execute, _, lines = self._lines(
            capsys, requested_tasks=["rest_preprocess", "rest_post"],
            completed_map={"rest_post": self.SUBJECTS},
            group_tasks={"rest_preprocess"}, group_fails={"rest_preprocess"})
        assert _submitted_tasks(mock_execute) == ["rest_preprocess"]
        assert _named_by_upstream("rest_post", self.SUBJECTS) in lines

    def test_a_group_rerun_leaves_a_complete_group_task_after_it_skipped(self, capsys):
        mock_execute, _, lines = self._lines(
            capsys, requested_tasks=["rest_preprocess", "rest_post"], completed_map={},
            group_tasks={"rest_preprocess", "rest_post"}, group_fails={"rest_preprocess"})
        assert _submitted_tasks(mock_execute) == ["rest_preprocess"]
        assert any(line.startswith("[resume] rest_post: an upstream task submits 3 subject(s) in this run: "
                                   "001, 002, 003.") for line in lines)


class TestResumeNamesChangedInputs:
    """Subjects resume skips whose recorded inputs changed since their last successful run are named, not rerun."""

    SUBJECTS = ["001", "002", "003"]
    _run_execute = TestDAGExecutorResume._run_execute
    LOOKUP = "neuromaestro.pipeline.dag.changed_input_counts"

    @pytest.fixture
    def db(self, tmp_path):
        path = tmp_path / "pipeline_jobs.db"
        path.write_bytes(b"")
        return str(path)

    def _run(self, db, counts, **kwargs):
        with patch(self.LOOKUP, return_value=counts) as lookup:
            _, _, mock_execute, _ = self._run_execute(db_path=db, **kwargs)
        return mock_execute, lookup

    def test_skipped_subjects_with_changed_inputs_are_named_and_stay_skipped(self, db, capsys):
        mock_execute, lookup = self._run(db, {"003": 2}, requested_tasks=["rest_preprocess"],
                                         completed_map={"rest_preprocess": ["001", "003"]})
        lookup.assert_called_once_with(db, "rest_preprocess", "01", ["001", "003"])
        assert _submitted(mock_execute, "rest_preprocess") == ["002"]
        assert ("[resume] rest_preprocess: inputs changed since the last successful run of 1 skipped subject(s): "
                f"003. To rerun them, pass them to --subjects without --resume. {_MOVE_FIRST} "
                "check-changes lists the files.") in capsys.readouterr().out.splitlines()

    def test_a_dry_run_names_them_too(self, db, capsys):
        mock_execute, lookup = self._run(db, {"003": 2}, requested_tasks=["rest_preprocess"],
                                         completed_map={"rest_preprocess": ["001", "003"]}, dry_run=True)
        lookup.assert_called_once_with(db, "rest_preprocess", "01", ["001", "003"])
        assert _submitted(mock_execute, "rest_preprocess") == ["002"]
        assert any(line.startswith("[resume] rest_preprocess: inputs changed since the last successful run of 1 "
                                   "skipped subject(s): 003.") for line in capsys.readouterr().out.splitlines())

    def test_a_task_skipped_whole_is_looked_up_too(self, db, capsys):
        mock_execute, lookup = self._run(db, {"002": 5, "001": 1}, requested_tasks=["rest_preprocess"],
                                         completed_map={"rest_preprocess": self.SUBJECTS})
        lookup.assert_called_once_with(db, "rest_preprocess", "01", self.SUBJECTS)
        mock_execute.assert_not_called()
        assert any(line.startswith("[resume] rest_preprocess: inputs changed since the last successful run of "
                                   "2 skipped subject(s): 001, 002. ")
                   for line in capsys.readouterr().out.splitlines())

    def test_subjects_an_upstream_task_reruns_are_looked_up_too(self, db):
        _, lookup = self._run(db, {}, requested_tasks=["rest_preprocess", "rest_post"],
                              completed_map={"rest_preprocess": ["001", "003"], "rest_post": self.SUBJECTS})
        assert lookup.call_args_list[-1].args == (db, "rest_post", "01", self.SUBJECTS)

    def test_nothing_skipped_needs_no_lookup(self, db):
        _, lookup = self._run(db, {"001": 1}, requested_tasks=["rest_preprocess"], completed_map={})
        lookup.assert_not_called()

    def test_unchanged_inputs_print_nothing(self, db, capsys):
        self._run(db, {}, requested_tasks=["rest_preprocess"], completed_map={"rest_preprocess": ["001"]})
        assert not any("inputs changed" in line for line in capsys.readouterr().out.splitlines())

    def test_skipped_group_run_with_changed_inputs_is_named(self, db, capsys):
        mock_execute, lookup = self._run(db, {None: 4}, requested_tasks=["rest_preprocess"],
                                         completed_map={}, group_tasks={"rest_preprocess"})
        lookup.assert_called_once_with(db, "rest_preprocess", "01", None)
        mock_execute.assert_not_called()
        assert ("[resume] rest_preprocess: 4 input file(s) changed since the last successful group run. "
                f"To rerun it, run the task without --resume. {_MOVE_FIRST} check-changes lists the files."
                ) in capsys.readouterr().out.splitlines()

    def test_a_group_task_reads_only_its_group_run(self, db, capsys):
        self._run(db, {"001": 3}, requested_tasks=["rest_preprocess"], completed_map={},
                  group_tasks={"rest_preprocess"})
        assert not any("changed since" in line for line in capsys.readouterr().out.splitlines())

    def test_a_group_task_that_reruns_is_not_looked_up(self, db):
        _, lookup = self._run(db, {None: 4}, requested_tasks=["rest_preprocess"], completed_map={},
                              group_tasks={"rest_preprocess"}, group_passes=False)
        lookup.assert_not_called()

    def test_without_a_database_nothing_is_looked_up(self, tmp_path):
        _, lookup = self._run(str(tmp_path / "missing.db"), {"001": 1}, requested_tasks=["rest_preprocess"],
                              completed_map={"rest_preprocess": ["001"]})
        lookup.assert_not_called()

    @pytest.mark.parametrize("error", [sqlite3.DatabaseError("file is not a database"),
                                       TypeError("'NoneType' object is not subscriptable")])
    def test_a_failed_comparison_warns_and_the_run_goes_on(self, db, capsys, error):
        with patch(self.LOOKUP, side_effect=error):
            _, _, mock_execute, _ = self._run_execute(["rest_preprocess", "rest_post"],
                                                      {"rest_preprocess": ["001"], "rest_post": ["001"]}, db_path=db)
        assert _submitted(mock_execute, "rest_preprocess") == ["002", "003"]
        assert _submitted(mock_execute, "rest_post") == ["002", "003"]
        err = capsys.readouterr().err.splitlines()
        assert f"Warning: [resume] rest_preprocess: could not compare the recorded inputs: {error}" in err
        assert f"Warning: [resume] rest_post: could not compare the recorded inputs: {error}" in err


class TestChangedInputsFromARealDatabase:

    SUBJECTS = ["001", "002"]
    _run_execute = TestDAGExecutorResume._run_execute

    def test_the_subject_whose_input_changed_is_named(self, tmp_path, capsys):
        bids = tmp_path / "BIDS"
        db = tmp_path / "work" / "database" / "pipeline_jobs.db"
        for subject in self.SUBJECTS:
            anat = bids / f"sub-{subject}" / "anat"
            anat.mkdir(parents=True)
            (anat / f"sub-{subject}_T1w.nii.gz").write_bytes(b"t1")
            common = dict(session="01", job_id=f"7700_{subject}", db_path=str(db))
            log_job_start(subject, "rest_preprocess", input_dir=str(bids), prefix="sub-", **common)
            log_job_end(subject, "rest_preprocess", "SUCCESS", **common)
        merge_json_to_db(str(db.parent / "json"), str(db))
        (bids / "sub-002" / "anat" / "sub-002_T1w.nii.gz").write_bytes(b"re-converted")

        self._run_execute(["rest_preprocess"], {"rest_preprocess": self.SUBJECTS}, db_path=str(db))
        assert any(line.startswith("[resume] rest_preprocess: inputs changed since the last successful run of "
                                   "1 skipped subject(s): 002. ")
                   for line in capsys.readouterr().out.splitlines())


class TestResumeChecksTheOutputTree:
    """The checks YAML resolves {work_dir} against the tree output_pattern writes
    to, which is output_dir. Building the checker from work_dir made every glob
    miss whenever the two differ, and resume then silently re-ran everything.
    """

    def _execute_with(self, **overrides):
        executor = make_executor()
        mock_checker = MagicMock()
        mock_checker.get_pending_subjects.side_effect = lambda task, subjects: subjects
        mock_checker.is_group.return_value = False
        mock_checker.warn_missing_configs.return_value = []

        kwargs = dict(
            requested_tasks=["rest_preprocess"],
            input_dir="/input",
            output_dir="/output",
            work_dir="/work",
            container_dir="/containers",
            dry_run=False,
            context={"subjects": ["001"]},
            option_env={"session": "01"},
            project_config=MOCK_PROJECT_CONFIG,
            resume=True,
            checks_config_path="fake_checks.yaml",
        )
        kwargs.update(overrides)

        with patch(CONFIG_PATH, MOCK_CONFIG), \
             patch.object(executor, "_execute_single_task",
                          MagicMock(side_effect=lambda node, **kw: [f"job_{node.name}"])), \
             patch("neuromaestro.pipeline.dag.OutputChecker",
                   return_value=mock_checker) as mock_cls:
            executor.execute(**kwargs)

        return mock_cls

    def test_checker_is_built_from_output_dir(self):
        mock_cls = self._execute_with()
        assert mock_cls.call_args.kwargs["work_dir"] == "/output"

    def test_checker_does_not_use_the_work_dir(self):
        """The two are different roots in every documented invocation."""
        mock_cls = self._execute_with()
        assert mock_cls.call_args.kwargs["work_dir"] != "/work"

    def test_output_dir_is_followed_when_it_changes(self):
        mock_cls = self._execute_with(output_dir="/elsewhere/derivatives")
        assert mock_cls.call_args.kwargs["work_dir"] == "/elsewhere/derivatives"


class TestCheckerSettingsAndMessages:

    SUBJECTS = ["001", "002"]

    def _execute(self, completed=(), fail_on=None, resume=True, checks="checks.yaml",
                 tasks=("rest_preprocess",)):
        executor = make_executor()

        def fake_task(node, **kwargs):
            if node.name == fail_on:
                raise RuntimeError("sbatch: error")
            return [f"job_{node.name}"]

        checker = MagicMock()
        checker.is_group.return_value = False
        checker.get_pending_subjects.side_effect = lambda task, subjects: [s for s in subjects if s not in completed]
        with patch(CONFIG_PATH, MOCK_CONFIG), \
             patch.object(executor, "_execute_single_task", MagicMock(side_effect=fake_task)), \
             patch("neuromaestro.pipeline.dag.OutputChecker", return_value=checker) as checker_cls:
            executor.execute(
                requested_tasks=list(tasks), input_dir="/in", output_dir="/out", work_dir="/work",
                container_dir="/c", dry_run=False, context={"subjects": self.SUBJECTS},
                option_env={"session": "02"}, project_config={**MOCK_PROJECT_CONFIG, "prefix": "P"},
                resume=resume, checks_config_path=checks,
            )
        return checker_cls, checker

    def test_checker_uses_the_projects_prefix_and_the_run_session(self):
        checker_cls, checker = self._execute()
        checker_cls.assert_called_once_with(config_path="checks.yaml", work_dir="/out", prefix="P", session="02")
        checker.warn_missing_configs.assert_called_once_with(["rest_preprocess"])

    def test_resume_without_a_checks_config_checks_nothing(self):
        # run() passes resume=True with no path when the checks file is missing
        checker_cls, _ = self._execute(checks=None)
        checker_cls.assert_not_called()

    def test_only_the_incomplete_subjects_are_named(self, capsys):
        self._execute(completed=("001",))
        lines = capsys.readouterr().out.splitlines()
        assert [line for line in lines if line.startswith("[resume]")] == [
            "[resume] rest_preprocess: 1 of 2 subject(s) incomplete: 002"]

    def test_nothing_is_reported_when_nothing_was_skipped(self, capsys):
        self._execute()
        assert not any(line.startswith("[resume]") for line in capsys.readouterr().out.splitlines())

    def test_failure_after_a_submission_names_the_queued_jobs(self, capsys):
        with pytest.raises(RuntimeError, match="sbatch: error"):
            self._execute(resume=False, tasks=("rest_preprocess", "rest_post"), fail_on="rest_post")
        err = capsys.readouterr().err
        assert "Already submitted before this failure: job_rest_preprocess" in err
        assert "These jobs stay queued; cancel them if the partial run is unwanted." in err

    def test_failure_before_any_submission_mentions_no_queued_jobs(self, capsys):
        with pytest.raises(RuntimeError):
            self._execute(resume=False, fail_on="rest_preprocess")
        assert "Already submitted" not in capsys.readouterr().err
