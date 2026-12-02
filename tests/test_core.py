"""
test_core.py

Tests for pipeline/core.py helper logic:
  - _parse_comma_list: comma expansion, whitespace trimming, empty-item filtering
  - parse_and_expand_tasks: correct keys are expanded; others pass through unchanged
  - CLI run command: exits with code 1 when --input directory is missing
"""

import re
import pytest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests.conftest import MOCK_CONFIG

# typer colours usage errors when GITHUB_ACTIONS is set, which splits option names apart
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(output):
    return _ANSI.sub("", output or "")


def _import_helpers():
    from neuromaestro.pipeline.core import _parse_comma_list, parse_and_expand_tasks
    return _parse_comma_list, parse_and_expand_tasks


# the run() options that accept comma-separated task lists
LIST_OPTIONS = ["intermed", "bids_prep", "bids_post", "staged_prep", "staged_post"]


# ---------------------------------------------------------------------------
# _resolve_config_dir
# ---------------------------------------------------------------------------

class TestResolveConfigDir:

    def _fn(self):
        from neuromaestro.pipeline.core import _resolve_config_dir
        return _resolve_config_dir

    def test_returns_explicit_arg(self, monkeypatch):
        monkeypatch.delenv("NEUROMAESTRO_CONFIG_DIR", raising=False)
        result = self._fn()("/some/path")
        assert result == "/some/path"

    def test_falls_back_to_env_var(self, monkeypatch):
        monkeypatch.setenv("NEUROMAESTRO_CONFIG_DIR", "/env/path")
        result = self._fn()(None)
        assert result == "/env/path"

    def test_cli_takes_precedence_over_env_var(self, monkeypatch):
        monkeypatch.setenv("NEUROMAESTRO_CONFIG_DIR", "/env/path")
        result = self._fn()("/cli/path")
        assert result == "/cli/path"

    def test_exits_when_neither_set(self, monkeypatch):
        import typer
        monkeypatch.delenv("NEUROMAESTRO_CONFIG_DIR", raising=False)
        with pytest.raises(typer.Exit):
            self._fn()(None)


# ---------------------------------------------------------------------------
# _parse_comma_list
# ---------------------------------------------------------------------------

class TestParseCommaList:

    def setup_method(self):
        self.fn, _ = _import_helpers()

    def test_single_comma_separated_string(self):
        assert self.fn(["cards,kidvid"]) == ["cards", "kidvid"]

    def test_already_individual_items(self):
        assert self.fn(["cards", "kidvid"]) == ["cards", "kidvid"]

    def test_mixed_input(self):
        assert self.fn(["cards,kidvid", "rest"]) == ["cards", "kidvid", "rest"]

    def test_strips_whitespace(self):
        assert self.fn(["cards, kidvid"]) == ["cards", "kidvid"]

    def test_filters_empty_items(self):
        assert self.fn(["cards,,kidvid"]) == ["cards", "kidvid"]

    def test_empty_list(self):
        assert self.fn([]) == []

    def test_single_item_no_comma(self):
        assert self.fn(["recon"]) == ["recon"]


# ---------------------------------------------------------------------------
# parse_and_expand_tasks
# ---------------------------------------------------------------------------

class TestParseAndExpandTasks:

    def setup_method(self):
        _, self.fn = _import_helpers()

    def _registry(self, return_value=None):
        reg = MagicMock()
        reg.expand_tasks.return_value = return_value or []
        return reg

    def test_intermed_comma_string_expanded(self):
        reg = self._registry()
        self.fn(reg, intermed=["volume,bfc"], bids_prep=None,
                bids_post=None, staged_prep=None, staged_post=None)
        assert reg.expand_tasks.call_args.kwargs["intermed"] == ["volume", "bfc"]

    def test_bids_prep_comma_string_expanded(self):
        reg = self._registry()
        self.fn(reg, intermed=None, bids_prep=["rest,dwi"],
                bids_post=None, staged_prep=None, staged_post=None)
        assert reg.expand_tasks.call_args.kwargs["bids_prep"] == ["rest", "dwi"]

    def test_staged_prep_comma_string_expanded(self):
        reg = self._registry()
        self.fn(reg, intermed=None, bids_prep=None,
                bids_post=None, staged_prep=["cards,kidvid"], staged_post=None)
        assert reg.expand_tasks.call_args.kwargs["staged_prep"] == ["cards", "kidvid"]

    @pytest.mark.parametrize("key", LIST_OPTIONS)
    def test_every_list_option_is_comma_expanded(self, key):
        reg = self._registry()
        self.fn(reg, **{**dict.fromkeys(LIST_OPTIONS), key: ["a,b"]})
        assert reg.expand_tasks.call_args.kwargs[key] == ["a", "b"]

    def test_none_keys_passed_through_unchanged(self):
        reg = self._registry()
        self.fn(reg, intermed=None, bids_prep=None,
                bids_post=None, staged_prep=None, staged_post=None)
        kwargs = reg.expand_tasks.call_args.kwargs
        for key in LIST_OPTIONS:
            assert kwargs[key] is None, key

    def test_non_list_kwargs_passed_through(self):
        reg = self._registry(["unzip"])
        self.fn(reg, prep="unzip", intermed=None,
                bids_prep=None, bids_post=None, staged_prep=None, staged_post=None)
        assert reg.expand_tasks.call_args.kwargs["prep"] == "unzip"

    def test_returns_registry_result(self):
        reg = self._registry(["recon", "volume"])
        result = self.fn(reg, intermed=None, bids_prep=None,
                         bids_post=None, staged_prep=None, staged_post=None)
        assert result == ["recon", "volume"]


# ---------------------------------------------------------------------------
# CLI — run command error paths
# ---------------------------------------------------------------------------

class TestCliRunErrors:

    def test_exits_when_config_dir_missing_and_no_env(self, tmp_path, monkeypatch):
        monkeypatch.delenv("NEUROMAESTRO_CONFIG_DIR", raising=False)
        from typer.testing import CliRunner
        from neuromaestro.pipeline.core import app
        runner = CliRunner()
        result = runner.invoke(app, [
            "run",
            "--subjects", "001",
            "--input", str(tmp_path),
            "--output", str(tmp_path),
            "--work", str(tmp_path),
            "--project", "test_proj",
            "--session", "01",
        ])
        assert result.exit_code == 1
        assert "NEUROMAESTRO_CONFIG_DIR" in (result.output or "")

    def test_env_var_used_when_no_config_dir_flag(self, tmp_path, monkeypatch):
        monkeypatch.setenv("NEUROMAESTRO_CONFIG_DIR", str(tmp_path))
        from typer.testing import CliRunner
        from neuromaestro.pipeline.core import app
        runner = CliRunner()
        with patch("neuromaestro.pipeline.core.set_config_dir") as mock_set, \
             patch("neuromaestro.pipeline.core.get_config", return_value=MOCK_CONFIG):
            runner.invoke(app, [
                "run",
                "--subjects", "001",
                "--input", str(tmp_path / "nonexistent"),
                "--output", str(tmp_path),
                "--work", str(tmp_path),
                "--project", "test_proj",
                "--session", "01",
            ])
        mock_set.assert_called_once_with(str(tmp_path))

    def test_exits_when_input_dir_missing(self, tmp_path):
        from typer.testing import CliRunner
        from neuromaestro.pipeline.core import app
        runner = CliRunner()
        with patch("neuromaestro.pipeline.core.set_config_dir"), \
             patch("neuromaestro.pipeline.core.get_config", return_value=MOCK_CONFIG):
            result = runner.invoke(app, [
                "run",
                "--subjects", "001",
                "--input", str(tmp_path / "nonexistent"),
                "--output", str(tmp_path / "output"),
                "--work", str(tmp_path / "work"),
                "--project", "test_proj",
                "--session", "01",
                "--config-dir", str(tmp_path),
            ])
        assert result.exit_code == 1
        assert "not found" in (result.output or "").lower()

    # ---- blank path options ------------------------------------------------
    # os.path.abspath("") returns the current directory, so a run launched with an
    # unset shell variable used to target wherever the user happened to be standing.
    # Exit code is 2, not 1: typer already returns 2 when the flag is omitted.

    @pytest.mark.parametrize("blank_flag", ["--input", "--output", "--work"])
    def test_blank_path_option_is_rejected(self, tmp_path, blank_flag):
        from typer.testing import CliRunner
        from neuromaestro.pipeline.core import app

        paths = {
            "--input": str(tmp_path),
            "--output": str(tmp_path / "output"),
            "--work": str(tmp_path / "work"),
        }
        paths[blank_flag] = ""

        result = CliRunner().invoke(app, [
            "run",
            "--subjects", "001",
            "--input", paths["--input"],
            "--output", paths["--output"],
            "--work", paths["--work"],
            "--project", "test_proj",
            "--session", "01",
            "--config-dir", str(tmp_path),
        ])
        assert result.exit_code == 2, result.output
        assert "empty" in _plain(result.output).lower()
        assert blank_flag in _plain(result.output)

    def test_whitespace_only_path_is_rejected(self, tmp_path):
        from typer.testing import CliRunner
        from neuromaestro.pipeline.core import app
        result = CliRunner().invoke(app, [
            "run",
            "--subjects", "001",
            "--input", "   ",
            "--output", str(tmp_path / "output"),
            "--work", str(tmp_path / "work"),
            "--project", "test_proj",
            "--session", "01",
            "--config-dir", str(tmp_path),
        ])
        assert result.exit_code == 2, result.output

    def test_blank_path_is_rejected_before_config_is_resolved(self, tmp_path, monkeypatch):
        """The callback runs ahead of set_config_dir, so a blank path fails even
        with no config dir available at all.
        """
        monkeypatch.delenv("NEUROMAESTRO_CONFIG_DIR", raising=False)
        from typer.testing import CliRunner
        from neuromaestro.pipeline.core import app
        result = CliRunner().invoke(app, [
            "run",
            "--subjects", "001",
            "--input", "",
            "--output", str(tmp_path / "output"),
            "--work", str(tmp_path / "work"),
            "--project", "test_proj",
            "--session", "01",
        ])
        assert result.exit_code == 2, result.output
        # the config-dir check would have fired first and exited 1
        assert "NEUROMAESTRO_CONFIG_DIR" not in _plain(result.output)

    def test_trailing_space_is_left_intact(self):
        """Only all-blank values are refused. A path that merely ends in a space is
        unusual but legal, so it must not be silently rewritten.
        """
        from neuromaestro.pipeline.core import _require_non_empty
        assert _require_non_empty("/data/in ", MagicMock()) == "/data/in "


def _runner():
    from typer.testing import CliRunner
    from neuromaestro.pipeline.core import app
    return CliRunner(), app


# ---------------------------------------------------------------------------
# CLI — merge-logs
# ---------------------------------------------------------------------------

class TestMergeLogsCmd:

    def test_no_json_dir_completes_successfully(self, tmp_path):
        runner, app = _runner()
        result = runner.invoke(app, ["merge-logs", str(tmp_path)])
        assert result.exit_code == 0

    def test_explicit_db_path_passed_through(self, tmp_path):
        runner, app = _runner()
        db_path = str(tmp_path / "custom.db")
        with patch("neuromaestro.pipeline.utils.merge_logs_create_db.merge_once") as mock_merge:
            runner.invoke(app, ["merge-logs", str(tmp_path), "--db-path", db_path])
        mock_merge.assert_called_once_with(str(tmp_path), db_path)


# ---------------------------------------------------------------------------
# CLI — force-rebuild
# ---------------------------------------------------------------------------

class TestForceRebuildCmd:

    def test_missing_json_dir_exits_1(self, tmp_path):
        runner, app = _runner()
        result = runner.invoke(app, ["force-rebuild", str(tmp_path)])
        assert result.exit_code == 1
        json_dir = tmp_path / "database" / "json"
        assert result.output.splitlines() == [f"Error: No JSON log directory found: {json_dir}"]

    def test_success_reports_count_and_path(self, tmp_path):
        runner, app = _runner()
        new_db = str(tmp_path / "pipeline_jobs_rebuild_20260101.db")
        with patch("neuromaestro.pipeline.utils.merge_logs_create_db.rebuild_db",
                   return_value=(new_db, 7)):
            result = runner.invoke(app, ["force-rebuild", str(tmp_path)])
        assert result.exit_code == 0
        assert result.output.splitlines() == [
            "Rebuilt 7 record(s) from all JSONL logs (including archived).",
            f"New database: {new_db}",
        ]


# ---------------------------------------------------------------------------
# CLI — generate-report
# ---------------------------------------------------------------------------

class TestGenerateReportCmd:

    def test_missing_db_exits_1(self, tmp_path):
        runner, app = _runner()
        csv_path = tmp_path / "check_results.csv"
        csv_path.write_text("task,subject,status\n")
        result = runner.invoke(app, [
            "generate-report",
            "--db-path", str(tmp_path / "nonexistent.db"),
            "--project", "proj",
            "--check-results", str(csv_path),
        ])
        assert result.exit_code == 1
        assert f"Error: Database not found: {tmp_path / 'nonexistent.db'}" in result.output.splitlines()

    def test_success_prints_report_path(self, tmp_path):
        runner, app = _runner()
        out_html = str(tmp_path / "report.html")
        with patch("neuromaestro.pipeline.utils.report_generator.generate_report",
                   return_value=out_html):
            result = runner.invoke(app, [
                "generate-report",
                "--db-path", str(tmp_path / "db.db"),
                "--project", "proj",
                "--check-results", str(tmp_path / "results.csv"),
            ])
        assert result.output.splitlines()[-1] == f"Report: {out_html}"

    def test_without_a_config_dir_the_task_order_falls_back_with_a_warning(self, tmp_path, monkeypatch):
        monkeypatch.delenv("NEUROMAESTRO_CONFIG_DIR", raising=False)
        runner, app = _runner()
        with patch("neuromaestro.pipeline.utils.report_generator.generate_report", return_value="r.html"):
            result = runner.invoke(app, ["generate-report", "--db-path", str(tmp_path / "db.db"),
                                         "--project", "proj", "--check-results", str(tmp_path / "r.csv")])
        assert result.output.splitlines()[0] == (
            "Warning: no --config-dir or $NEUROMAESTRO_CONFIG_DIR; report tasks will be listed alphabetically.")


# ---------------------------------------------------------------------------
# CLI — check-outputs
# ---------------------------------------------------------------------------

class TestCheckOutputsCmd:

    @pytest.fixture
    def config_dir(self, tmp_path, monkeypatch):
        # set_config_dir runs for real here, so the globals it writes are restored afterwards
        from neuromaestro.pipeline.utils import config_utils, hpc_utils
        monkeypatch.setattr(config_utils, "_config_dir", config_utils._config_dir)
        monkeypatch.setattr(config_utils, "config", config_utils.config)
        monkeypatch.setattr(hpc_utils, "hpc_config", hpc_utils.hpc_config)
        monkeypatch.delenv("NEUROMAESTRO_CONFIG_DIR", raising=False)
        cfg = tmp_path / "config"
        (cfg / "results_check").mkdir(parents=True)
        (cfg / "config.yaml").write_text("{}\n")
        (cfg / "results_check" / "proj_checks.yaml").write_text(
            "task1:\n  output_path: '{work_dir}'\n"
            "  required_files:\n    - 'file.txt'\n"
        )
        return cfg

    def _invoke(self, config_dir, work_dir, project="proj", session="01"):
        runner, app = _runner()
        return runner.invoke(app, [
            "check-outputs",
            "--project", project,
            "--work", str(work_dir),
            "--config-dir", str(config_dir),
            "--session", session,
        ])

    def test_missing_checks_config_exits_1(self, config_dir, tmp_path):
        result = self._invoke(config_dir, tmp_path, project="no_such_project_xyz")
        assert isinstance(result.exception, SystemExit), result.exception
        assert result.exit_code == 1
        assert "Output checks config not found" in result.output

    def test_no_subjects_found_exits_1(self, config_dir, tmp_path):
        work = tmp_path / "work"
        work.mkdir()
        result = self._invoke(config_dir, work)
        assert isinstance(result.exception, SystemExit), result.exception
        assert result.exit_code == 1
        assert "no subjects found" in result.output

    def test_missing_session_exits_2(self, tmp_path):
        # --session is required: typer reports a usage error, not our exit(1)
        runner, app = _runner()
        with patch("neuromaestro.pipeline.core.set_config_dir"):
            result = runner.invoke(app, [
                "check-outputs",
                "--project", "proj",
                "--work", str(tmp_path),
                "--config-dir", str(tmp_path),
            ])
        assert result.exit_code == 2

    def test_blank_session_exits_1(self, config_dir, tmp_path):
        work = tmp_path / "work"
        # a subject must be found, or the run stops at subject detection first
        (work / "sub-001").mkdir(parents=True)
        result = self._invoke(config_dir, work, session=" , ")
        assert isinstance(result.exception, SystemExit), result.exception
        assert result.exit_code == 1
        assert "--session must contain at least one session ID" in result.output


class TestCheckOutputsResults:
    """The full check-outputs path, down to the CSV that generate-report reads."""

    @pytest.fixture
    def study(self, tmp_path, monkeypatch):
        from neuromaestro.pipeline.utils import config_utils, hpc_utils
        monkeypatch.setattr(config_utils, "_config_dir", config_utils._config_dir)
        monkeypatch.setattr(config_utils, "config", config_utils.config)
        monkeypatch.setattr(hpc_utils, "hpc_config", hpc_utils.hpc_config)
        monkeypatch.delenv("NEUROMAESTRO_CONFIG_DIR", raising=False)
        cfg = tmp_path / "config"
        (cfg / "results_check").mkdir(parents=True)
        (cfg / "config.yaml").write_text("{}\n")
        (cfg / "results_check" / "proj_checks.yaml").write_text(
            "recon:\n  output_path: '{work_dir}/{prefix}{subject}/ses-{session}'\n"
            "  required_files:\n    - 'out.txt'\n"
        )
        work = tmp_path / "work"
        # 001 has its output in ses-01 only, 002 has none
        (work / "sub-001" / "ses-01").mkdir(parents=True)
        (work / "sub-001" / "ses-01" / "out.txt").write_text("x")
        (work / "sub-002").mkdir()
        return SimpleNamespace(config_dir=cfg, work=work)

    def _invoke(self, study, *extra, session="01"):
        runner, app = _runner()
        return runner.invoke(app, ["check-outputs", "--project", "proj", "--work", str(study.work),
                                   "--config-dir", str(study.config_dir), "--session", session, *extra])

    @staticmethod
    def _csv(study):
        import pandas as pd
        (path,) = study.work.glob("check_results_*.csv")
        # read the way generate_report reads it
        return pd.read_csv(path, dtype={"subject": str, "session": str})

    def test_summary_names_only_the_failing_subjects(self, study):
        result = self._invoke(study)
        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        assert f"Auto-detected 2 subjects from {study.work}" in lines
        assert "Checking 2 subject(s) × 1 session(s)..." in lines
        assert lines[lines.index("[check-outputs] Issues found:") + 1] == "  recon: 002"

    def test_csv_has_one_row_per_subject_and_session(self, study):
        self._invoke(study, session="01,02")
        df = self._csv(study)
        got = sorted(zip(df["subject"], df["session"], df["status"].str[:4]))
        assert got == [("001", "01", "PASS"), ("001", "02", "FAIL"), ("002", "01", "FAIL"), ("002", "02", "FAIL")]
        assert set(df["task"]) == {"recon"}

    def test_report_path_is_printed(self, study):
        result = self._invoke(study)
        (path,) = study.work.glob("check_results_*.csv")
        assert result.output.splitlines()[-1] == f"Full report saved to: {path}"

    def test_csv_feeds_the_reports_silent_failure_check(self, study):
        from neuromaestro.pipeline.utils.report_generator import compute_suspicious_jobs
        self._invoke(study)
        jobs = [{"subject": s, "task_name": "recon", "status": "SUCCESS"} for s in ("001", "002")]
        suspicious = compute_suspicious_jobs(jobs, self._csv(study))
        assert [(r["subject"], r["task"]) for r in suspicious] == [("002", "recon")]

    def test_explicit_subjects_skip_detection(self, study):
        result = self._invoke(study, "--subjects", "001")
        assert result.exit_code == 0, result.output
        assert "Auto-detected" not in result.output
        assert "[check-outputs] All checks passed (1 subjects × 1 tasks)." in result.output.splitlines()
        assert list(self._csv(study)["subject"]) == ["001"]

    def test_subjects_are_detected_under_bids_when_present(self, study):
        (study.work / "BIDS" / "sub-009").mkdir(parents=True)
        result = self._invoke(study)
        assert f"Auto-detected 1 subjects from {study.work / 'BIDS'}" in result.output.splitlines()
        assert list(self._csv(study)["subject"]) == ["009"]

    def test_prefix_comes_from_the_project_config(self, study):
        (study.config_dir / "project_config").mkdir()
        (study.config_dir / "project_config" / "proj_config.yaml").write_text("prefix: 'P'\n")
        (study.work / "P001" / "ses-01").mkdir(parents=True)
        (study.work / "P001" / "ses-01" / "out.txt").write_text("x")
        result = self._invoke(study)
        assert result.exit_code == 0, result.output
        assert list(self._csv(study)["subject"]) == ["001"]
        assert "[check-outputs] All checks passed (1 subjects × 1 tasks)." in result.output.splitlines()

    def test_unconfigured_task_is_skipped_with_a_warning(self, study):
        result = self._invoke(study, "--task", "recon", "--task", "ghost")
        assert "Warning: no output check configured for task 'ghost', skipped." in result.output.splitlines()
        assert set(self._csv(study)["task"]) == {"recon"}

    def test_nothing_configured_exits_cleanly_without_a_csv(self, study):
        result = self._invoke(study, "--task", "ghost")
        assert result.exit_code == 0, result.output
        assert "No tasks to check (none have output check configs)." in result.output.splitlines()
        assert list(study.work.glob("check_results_*.csv")) == []

    def test_checks_dir_overrides_the_config_dir(self, study, tmp_path):
        other = tmp_path / "other_checks"
        other.mkdir()
        (other / "proj_checks.yaml").write_text("other:\n  output_path: '{work_dir}'\n  required_files: ['x']\n")
        result = self._invoke(study, "--checks-dir", str(other))
        assert f"Loaded checks config: {other / 'proj_checks.yaml'}" in result.output.splitlines()
        assert set(self._csv(study)["task"]) == {"other"}


# ---------------------------------------------------------------------------
# CLI — detect-subjects
# ---------------------------------------------------------------------------

class TestDetectSubjectsCmd:

    def test_missing_input_dir_exits_1(self, tmp_path):
        runner, app = _runner()
        result = runner.invoke(app, ["detect-subjects", str(tmp_path / "nonexistent")])
        assert result.exit_code == 1
        assert result.output.splitlines() == [f"Error: Directory not found: {tmp_path / 'nonexistent'}"]

    def test_prints_subjects_to_stdout(self, tmp_path):
        runner, app = _runner()
        (tmp_path / "sub-001").mkdir()
        (tmp_path / "sub-002").mkdir()
        result = runner.invoke(app, ["detect-subjects", str(tmp_path)])
        assert result.exit_code == 0
        assert result.output.splitlines() == ["Detected 2 subjects:", "001,002"]

    def test_saves_subjects_to_file(self, tmp_path):
        runner, app = _runner()
        (tmp_path / "sub-001").mkdir()
        out_file = str(tmp_path / "subjects.txt")
        result = runner.invoke(app, ["detect-subjects", str(tmp_path), "--output", out_file])
        assert result.exit_code == 0
        from pathlib import Path
        assert Path(out_file).exists()
        assert result.output.splitlines() == ["Detected 1 subjects", f"Saved to: {out_file}", "Subjects: 001"]

    def test_no_subjects_is_not_an_error(self, tmp_path):
        runner, app = _runner()
        result = runner.invoke(app, ["detect-subjects", str(tmp_path)])
        assert (result.exit_code, result.output.splitlines()) == (0, ["No subjects found with prefix: sub-"])


# ---------------------------------------------------------------------------
# CLI — generate-config / generate-checks
# ---------------------------------------------------------------------------

class TestGenerateConfigCmd:

    def test_generate_config_delegates_to_utility(self, tmp_path):
        runner, app = _runner()
        with patch("neuromaestro.pipeline.core.set_config_dir"), \
             patch("neuromaestro.pipeline.utils.generate_project_config.generate_project_config") as mock_fn:
            runner.invoke(app, [
                "generate-config", "my_study",
                "--config-dir", str(tmp_path),
                "--output-dir", str(tmp_path),
            ])
        mock_fn.assert_called_once()

    def test_generate_checks_delegates_to_utility(self, tmp_path):
        runner, app = _runner()
        with patch("neuromaestro.pipeline.core.set_config_dir"), \
             patch("neuromaestro.pipeline.utils.generate_results_check.generate_results_check") as mock_fn:
            runner.invoke(app, [
                "generate-checks", "my_study",
                "--config-dir", str(tmp_path),
                "--output-dir", str(tmp_path),
            ])
        mock_fn.assert_called_once()

    @pytest.mark.parametrize("command, filename", [("generate-config", "my_study_config.yaml"),
                                                   ("generate-checks", "my_study_checks.yaml")])
    def test_existing_file_is_refused_with_the_reason(self, tmp_path, command, filename):
        runner, app = _runner()
        (tmp_path / filename).write_text("# my edits\n")
        with patch("neuromaestro.pipeline.core.set_config_dir"):
            result = runner.invoke(app, [command, "my_study", "--config-dir", str(tmp_path),
                                         "--output-dir", str(tmp_path)])
        assert result.exit_code == 1
        (line,) = result.output.splitlines()
        assert line.startswith(f"Error: {tmp_path / filename} already exists.")
        assert line.endswith("Pass --force to replace it.")
        assert (tmp_path / filename).read_text() == "# my edits\n"


# ---------------------------------------------------------------------------
# CLI — init
# ---------------------------------------------------------------------------

class TestInitCmd:

    def test_creates_output_dir_and_prints_next_steps(self, tmp_path):
        runner, app = _runner()
        result = runner.invoke(app, ["init", str(tmp_path / "study")])
        assert result.exit_code == 0
        assert "Initialised at" in result.output
        lines = result.output.splitlines()
        config, scripts = tmp_path / "study" / "config", tmp_path / "study" / "scripts"
        start = lines.index("Next steps:")
        assert lines[start + 1:start + 6] == [
            f"  1. Edit {config}/hpc_config.yaml  (scheduler and resource settings)",
            f"  2. Edit {config}/project_config/  (project-specific config)",
            f"  3. Edit {scripts}/                (adapt the .sh scripts to your HPC)",
            "",
            "Then run:",
        ]
        assert lines[start + 6] == f"  neuromaestro run --config-dir {config} ..."

    def test_prints_env_var_tip(self, tmp_path):
        runner, app = _runner()
        result = runner.invoke(app, ["init", str(tmp_path / "study")])
        assert result.exit_code == 0
        assert "NEUROMAESTRO_CONFIG_DIR" in result.output

    @pytest.mark.parametrize("extra, heading, kept", [
        ((), "Kept 1 existing file(s) that differ from the bundled ones. "
             "Delete them, or pass --force, to get the bundled versions:", True),
        (("--force",), "Replaced 1 existing file(s) that differed from the bundled ones:", False),
    ])
    def test_rerun_names_the_edited_file(self, tmp_path, extra, heading, kept):
        runner, app = _runner()
        runner.invoke(app, ["init", str(tmp_path / "study")])
        hpc = tmp_path / "study" / "config" / "hpc_config.yaml"
        hpc.write_text("# mine\n", encoding="utf-8")
        result = runner.invoke(app, ["init", str(tmp_path / "study"), *extra])
        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        assert lines[lines.index(heading) + 1] == "  config/hpc_config.yaml"
        assert (hpc.read_text(encoding="utf-8") == "# mine\n") is kept



# ---------------------------------------------------------------------------
# generate-config template must agree with the merge/rebuild auto-detect path
# ---------------------------------------------------------------------------

class TestGeneratedProjectConfigTemplate:
    """The template shipped db_path under log/ while every real project config
    and the merge-logs / force-rebuild auto-detect use database/. A freshly
    generated project could not be found by `neuromaestro merge-logs <work_dir>`.
    """

    @staticmethod
    def _generate(tmp_path):
        import yaml
        from neuromaestro.pipeline.utils.generate_project_config import generate_project_config
        generate_project_config("proj", str(tmp_path))
        return yaml.safe_load((tmp_path / "proj_config.yaml").read_text(encoding="utf-8"))

    def test_db_path_uses_database_subdir(self, tmp_path):
        cfg = self._generate(tmp_path)
        assert cfg["database"]["db_path"] == "$WORK_DIR/database/pipeline_jobs.db"

    def test_db_path_matches_merge_once_autodetect(self, tmp_path):
        import os
        cfg = self._generate(tmp_path)
        generated = cfg["database"]["db_path"].replace("$WORK_DIR", "/work")
        autodetected = os.path.join("/work", "database", "pipeline_jobs.db")
        assert Path(generated) == Path(autodetected)

    def test_db_path_placeholder_is_resolvable(self, tmp_path):
        cfg = self._generate(tmp_path)
        resolved = cfg["database"]["db_path"].replace("$WORK_DIR", "/work")
        assert "$WORK_DIR" not in resolved


class TestGeneratorsDoNotOverwrite:
    """Regenerating over a tuned config used to silently discard it."""

    @staticmethod
    def _gen_config(tmp_path, **kw):
        from neuromaestro.pipeline.utils.generate_project_config import generate_project_config
        return generate_project_config("proj", str(tmp_path), **kw)

    @staticmethod
    def _gen_checks(tmp_path, **kw):
        from neuromaestro.pipeline.utils.generate_results_check import generate_results_check
        return generate_results_check("proj", str(tmp_path), **kw)

    def test_project_config_refuses_to_overwrite(self, tmp_path):
        self._gen_config(tmp_path)
        with pytest.raises(FileExistsError, match="already exists"):
            self._gen_config(tmp_path)

    def test_project_config_force_overwrites(self, tmp_path):
        self._gen_config(tmp_path)
        (tmp_path / "proj_config.yaml").write_text("edited: true\n", encoding="utf-8")
        self._gen_config(tmp_path, force=True)
        assert "edited" not in (tmp_path / "proj_config.yaml").read_text(encoding="utf-8")

    def test_project_config_content_preserved_when_refused(self, tmp_path):
        self._gen_config(tmp_path)
        (tmp_path / "proj_config.yaml").write_text("edited: true\n", encoding="utf-8")
        with pytest.raises(FileExistsError):
            self._gen_config(tmp_path)
        assert (tmp_path / "proj_config.yaml").read_text(encoding="utf-8") == "edited: true\n"

    def test_checks_refuses_to_overwrite(self, tmp_path):
        self._gen_checks(tmp_path)
        with pytest.raises(FileExistsError, match="already exists"):
            self._gen_checks(tmp_path)

    def test_checks_force_overwrites(self, tmp_path):
        self._gen_checks(tmp_path)
        (tmp_path / "proj_checks.yaml").write_text("edited: true\n", encoding="utf-8")
        self._gen_checks(tmp_path, force=True)
        assert "edited" not in (tmp_path / "proj_checks.yaml").read_text(encoding="utf-8")

    def test_cli_generate_config_exits_1_on_existing(self, tmp_path):
        runner, app = _runner()
        self._gen_config(tmp_path)
        with patch("neuromaestro.pipeline.core.set_config_dir"):
            result = runner.invoke(app, [
                "generate-config", "proj",
                "--output-dir", str(tmp_path),
                "--config-dir", str(tmp_path),
            ])
        assert result.exit_code == 1

    def test_cli_generate_config_force_succeeds(self, tmp_path):
        runner, app = _runner()
        self._gen_config(tmp_path)
        with patch("neuromaestro.pipeline.core.set_config_dir"):
            result = runner.invoke(app, [
                "generate-config", "proj",
                "--output-dir", str(tmp_path),
                "--config-dir", str(tmp_path),
                "--force",
            ])
        assert result.exit_code == 0


class TestListTasks:

    def test_input_from_is_labelled_as_input_not_as_a_dependency(self):
        # printed as "Dependencies:" before, although input_from adds no job dependency
        import neuromaestro
        from neuromaestro.pipeline.utils import config_utils, hpc_utils
        runner, app = _runner()
        saved = (config_utils._config_dir, config_utils.config, hpc_utils.hpc_config)
        try:
            result = runner.invoke(app, ["list-tasks", "--config-dir",
                                         str(Path(neuromaestro.__file__).parent / "config")])
        finally:
            config_utils._config_dir, config_utils.config, hpc_utils.hpc_config = saved
        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        i = lines.index("  - recon")
        assert lines[i + 1:i + 3] == ["    Scripts: dcm2bids_convert_BIDS.sh", "    Input from: unzip"]
        assert "Dependencies" not in result.output
