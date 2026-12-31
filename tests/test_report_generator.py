"""
test_report_generator.py

Tests for pipeline/utils/report_generator.py using mock data.
  - compute_task_summary: counts, duration string, task ordering, empty input
  - get_report_data: subject collection, session filter, metadata, failed_jobs
  - generate_report: error paths (missing db/csv, no subjects), happy path
"""

import sqlite3
import pytest
import pandas as pd
from pathlib import Path
from unittest.mock import patch

from tests.conftest import MOCK_CONFIG
from neuromaestro.pipeline.utils.job_db import get_db_connection
from neuromaestro.pipeline.utils.report_generator import (
    compute_task_summary,
    compute_suspicious_jobs,
    _wrappers_for_session,
    get_report_data,
    ordered_tasks_from_summary,
    generate_report,
    _build_sessions_data,
)
from neuromaestro.pipeline.utils.report_html import _section_status_matrix

TASK_ORDER_PATH = "neuromaestro.pipeline.utils.report_generator.get_all_task_names"
MOCK_TASK_ORDER = ["recon", "volume", "rest_preprocess", "rest_post"]


def _mock_task_order():
    return list(MOCK_TASK_ORDER)


# ---------------------------------------------------------------------------
# Shared DB fixture
# ---------------------------------------------------------------------------

def _make_db(tmp_path, project="proj", session="01"):
    db_path = str(tmp_path / "pipeline_jobs.db")
    conn = get_db_connection(db_path)
    conn.execute(
        "INSERT INTO pipeline_executions "
        "(execution_id, project_name, session, status, subjects, requested_tasks, dry_run, total_jobs, execution_time) "
        "VALUES (1001, ?, ?, 'COMPLETED', '001,002', 'recon,volume', 0, 4, '2024-01-01 09:00:00')",
        [project, session],
    )
    conn.execute(
        "INSERT INTO pipeline_executions "
        "(execution_id, project_name, session, status, subjects, requested_tasks, dry_run, total_jobs, execution_time) "
        "VALUES (1002, ?, ?, 'COMPLETED', '001,002,003', 'recon', 0, 3, '2024-01-02 09:00:00')",
        [project, session],
    )
    conn.execute(
        "INSERT INTO job_status "
        "(execution_id, subject, task_name, session, status, duration_hours, start_time, end_time) "
        "VALUES (1001, '001', 'recon', ?, 'SUCCESS', 1.0, '2024-01-01 10:00:00', '2024-01-01 11:00:00')",
        [session],
    )
    conn.execute(
        "INSERT INTO job_status "
        "(execution_id, subject, task_name, session, status, duration_hours, start_time, end_time) "
        "VALUES (1001, '002', 'recon', ?, 'SUCCESS', 3.0, '2024-01-01 10:00:00', '2024-01-01 13:00:00')",
        [session],
    )
    conn.execute(
        "INSERT INTO job_status "
        "(execution_id, subject, task_name, session, status, duration_hours, start_time) "
        "VALUES (1001, '001', 'volume', ?, 'FAILED', NULL, '2024-01-01 11:30:00')",
        [session],
    )
    conn.execute(
        "INSERT INTO job_status "
        "(execution_id, subject, task_name, session, status, duration_hours, start_time, end_time) "
        "VALUES (1002, '003', 'recon', ?, 'SUCCESS', 2.0, '2024-01-02 10:00:00', '2024-01-02 12:00:00')",
        [session],
    )
    conn.commit()
    conn.close()
    return db_path


# ---------------------------------------------------------------------------
# compute_task_summary
# ---------------------------------------------------------------------------

class TestComputeTaskSummary:

    SUBJECTS = ["001", "002", "003"]

    JOB_STATUS = [
        {"subject": "001", "task_name": "recon",  "status": "SUCCESS", "duration_hours": 1.0, "start_time": "2024-01-01T10:00:00"},
        {"subject": "002", "task_name": "recon",  "status": "SUCCESS", "duration_hours": 3.0, "start_time": "2024-01-01T10:00:00"},
        {"subject": "003", "task_name": "recon",  "status": "FAILED",  "duration_hours": None, "start_time": "2024-01-01T09:00:00"},
        {"subject": "001", "task_name": "volume", "status": "FAILED",  "duration_hours": None, "start_time": "2024-01-01T11:00:00"},
    ]

    def _run(self, job_status=None, subjects=None):
        js = job_status if job_status is not None else self.JOB_STATUS
        subj = subjects if subjects is not None else self.SUBJECTS
        with patch(TASK_ORDER_PATH, _mock_task_order):
            return compute_task_summary(js, subj)

    # --- counts ---

    def test_ok_count(self):
        summary = self._run()
        recon = next(r for r in summary if r["task"] == "recon")
        assert recon["ok"] == 2

    def test_failed_count(self):
        summary = self._run()
        recon = next(r for r in summary if r["task"] == "recon")
        assert recon["failed"] == 1

    def test_not_run_count(self):
        summary = self._run()
        volume = next(r for r in summary if r["task"] == "volume")
        # 3 subjects total, only 1 has a volume record
        assert volume["not_run"] == 2

    def test_all_run_no_not_run(self):
        summary = self._run()
        recon = next(r for r in summary if r["task"] == "recon")
        assert recon["not_run"] == 0

    def test_total_always_equals_subject_count(self):
        summary = self._run()
        # guards the loop below against passing on an empty summary
        assert [r["task"] for r in summary] == ["recon", "volume"]
        for row in summary:
            assert row["total"] == len(self.SUBJECTS)

    # --- duration string ---

    def test_duration_mean_std_for_two_successes(self):
        # durations 1.0 and 3.0 → mean=2.0, std=1.4
        summary = self._run()
        recon = next(r for r in summary if r["task"] == "recon")
        assert "h ±" in recon["dur"]
        assert recon["dur"].startswith("2.0h")

    def test_duration_single_value_for_one_success(self):
        js = [{"subject": "001", "task_name": "recon", "status": "SUCCESS",
               "duration_hours": 2.5, "start_time": "2024-01-01T10:00:00"}]
        summary = self._run(job_status=js, subjects=["001"])
        recon = next(r for r in summary if r["task"] == "recon")
        assert recon["dur"] == "2.5h"

    def test_duration_dash_when_no_successes(self):
        summary = self._run()
        volume = next(r for r in summary if r["task"] == "volume")
        assert volume["dur"] == "—"

    # --- last_run date ---

    def test_last_run_formatted_as_date(self):
        summary = self._run()
        recon = next(r for r in summary if r["task"] == "recon")
        assert recon["last"] == "2024-01-01"

    # --- task ordering ---

    def test_tasks_ordered_by_task_order(self):
        summary = self._run()
        task_names = [r["task"] for r in summary]
        # recon comes before volume in MOCK_TASK_ORDER
        assert task_names.index("recon") < task_names.index("volume")

    def test_extra_tasks_not_in_task_order_appear_at_end(self):
        js = self.JOB_STATUS + [
            {"subject": "001", "task_name": "zzz_custom", "status": "SUCCESS",
             "duration_hours": 1.0, "start_time": "2024-01-01T10:00:00"}
        ]
        summary = self._run(job_status=js)
        task_names = [r["task"] for r in summary]
        assert task_names[-1] == "zzz_custom"

    # --- empty input ---

    def test_empty_job_status_returns_empty_list(self):
        with patch(TASK_ORDER_PATH, _mock_task_order):
            summary = compute_task_summary([], ["001", "002"])
        assert summary == []


    def test_success_rate_never_exceeds_100_percent_multi_session(self):
        # 2 subjects × 2 sessions = 4 SUCCESS records for the same task
        # When compute_task_summary is called with only session-01 jobs and
        # only session-01 subjects, ok/total must be ≤ 1.0
        js_sess01 = [
            {"subject": "001", "task_name": "recon", "session": "01",
             "status": "SUCCESS", "duration_hours": 1.0, "start_time": "2024-01-01"},
            {"subject": "002", "task_name": "recon", "session": "01",
             "status": "SUCCESS", "duration_hours": 1.0, "start_time": "2024-01-01"},
        ]
        with patch(TASK_ORDER_PATH, _mock_task_order):
            summary = compute_task_summary(js_sess01, ["001", "002"])
        recon = next(r for r in summary if r["task"] == "recon")
        assert recon["ok"] <= recon["total"]


# ---------------------------------------------------------------------------
# _build_sessions_data
# ---------------------------------------------------------------------------

class TestBuildSessionsData:

    def _make_jobs(self):
        return [
            {"subject": "001", "task_name": "recon", "session": "01",
             "status": "SUCCESS", "duration_hours": 1.0, "start_time": "2024-01-01"},
            {"subject": "002", "task_name": "recon", "session": "01",
             "status": "FAILED",  "duration_hours": None, "start_time": "2024-01-01"},
            {"subject": "001", "task_name": "recon", "session": "02",
             "status": "SUCCESS", "duration_hours": 2.0, "start_time": "2024-01-15"},
        ]

    def test_splits_into_one_entry_per_session(self):
        sessions_data = _build_sessions_data(self._make_jobs(), [], [])
        assert len(sessions_data) == 2
        assert {sd["session"] for sd in sessions_data} == {"01", "02"}

    def test_subjects_per_session_are_correct(self):
        sessions_data = _build_sessions_data(self._make_jobs(), [], [])
        sess01 = next(sd for sd in sessions_data if sd["session"] == "01")
        sess02 = next(sd for sd in sessions_data if sd["session"] == "02")
        assert set(sess01["all_subjects"]) == {"001", "002"}
        assert set(sess02["all_subjects"]) == {"001"}

    def test_task_summary_total_matches_session_subjects(self):
        with patch(TASK_ORDER_PATH, _mock_task_order):
            sessions_data = _build_sessions_data(self._make_jobs(), [], [])
        sess01 = next(sd for sd in sessions_data if sd["session"] == "01")
        recon = next(r for r in sess01["task_summary"] if r["task"] == "recon")
        assert recon["total"] == 2   # only 2 subjects in session 01

    def test_failed_jobs_split_by_session(self):
        failed = [
            {"subject": "002", "task_name": "recon", "session": "01", "status": "FAILED",
             "start_time": "2024-01-01", "exit_code": 1, "error_msg": "OOM",
             "stderr": "", "stdout": ""},
        ]
        sessions_data = _build_sessions_data(self._make_jobs(), failed, [])
        sess01 = next(sd for sd in sessions_data if sd["session"] == "01")
        sess02 = next(sd for sd in sessions_data if sd["session"] == "02")
        assert len(sess01["failed_jobs"]) == 1
        assert len(sess02["failed_jobs"]) == 0

    def test_no_session_field_groups_all_under_none(self):
        jobs_no_sess = [
            {"subject": "001", "task_name": "recon", "session": None,
             "status": "SUCCESS", "duration_hours": 1.0, "start_time": "2024-01-01"},
        ]
        sessions_data = _build_sessions_data(jobs_no_sess, [], [])
        assert len(sessions_data) == 1
        assert sessions_data[0]["session"] is None


# ---------------------------------------------------------------------------
# ordered_tasks_from_summary
# ---------------------------------------------------------------------------

class TestOrderedTasksFromSummary:

    def test_extracts_task_names_in_order(self):
        summary = [{"task": "recon"}, {"task": "volume"}, {"task": "rest_preprocess"}]
        assert ordered_tasks_from_summary(summary) == ["recon", "volume", "rest_preprocess"]

    def test_empty_summary(self):
        assert ordered_tasks_from_summary([]) == []


# ---------------------------------------------------------------------------
# get_report_data
# ---------------------------------------------------------------------------

class TestGetReportData:

    def test_collects_all_subjects_across_executions(self, tmp_path):
        db_path = _make_db(tmp_path)
        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01")
        # Execution 1 has 001,002; execution 2 has 001,002,003 → union = {001,002,003}
        assert set(data["all_subjects"]) == {"001", "002", "003"}

    def test_subjects_sorted_alphabetically(self, tmp_path):
        db_path = _make_db(tmp_path)
        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01")
        assert data["all_subjects"] == sorted(data["all_subjects"], key=str.lower)

    def test_metadata_is_latest_execution(self, tmp_path):
        db_path = _make_db(tmp_path)
        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01")
        # execution_id 1002 is more recent (2024-01-02 > 2024-01-01)
        assert data["metadata"].get("execution_id") == 1002

    def test_versions_of_the_real_runs_oldest_first(self, tmp_path):
        db_path = _make_db(tmp_path)
        conn = sqlite3.connect(db_path)
        conn.execute("UPDATE pipeline_executions SET neuromaestro_version = '1.1.0' WHERE execution_id = 1001")
        conn.execute("UPDATE pipeline_executions SET neuromaestro_version = '1.1.1' WHERE execution_id = 1002")
        for eid, dry, day in [(1003, 1, "03"), (1004, 0, "04")]:
            conn.execute("INSERT INTO pipeline_executions (execution_id, project_name, session, dry_run, "
                         "execution_time, neuromaestro_version) VALUES (?, 'proj', '01', ?, ?, ?)",
                         (eid, dry, f"2024-01-{day} 09:00:00", "9.9.9" if dry else "1.1.1"))
        conn.commit()
        conn.close()
        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01")
        assert data["metadata"]["neuromaestro_versions"] == ["1.1.0", "1.1.1"]

    def test_a_database_from_before_the_version_column_still_reads(self, tmp_path):
        db_path = _make_db(tmp_path)
        conn = sqlite3.connect(db_path)
        conn.execute("ALTER TABLE pipeline_executions DROP COLUMN neuromaestro_version")
        conn.commit()
        conn.close()
        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01")
        assert data["metadata"]["neuromaestro_versions"] == []
        assert data["metadata"]["execution_id"] == 1002

    def test_job_status_returns_records(self, tmp_path):
        db_path = _make_db(tmp_path)
        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01")
        assert len(data["job_status"]) > 0

    def test_failed_jobs_only_contains_failed_records(self, tmp_path):
        db_path = _make_db(tmp_path)
        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01")
        # the fixture holds exactly one FAILED row (001/volume); without this
        # the loop would also pass on an empty result
        assert len(data["failed_jobs"]) == 1
        for job in data["failed_jobs"]:
            assert job["status"] == "FAILED"

    def test_session_filter_excludes_other_sessions(self, tmp_path):
        db_path = _make_db(tmp_path, session="01")
        # Add a record for session 02
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO pipeline_executions "
            "(execution_id, project_name, session, status, subjects, requested_tasks, dry_run, total_jobs, execution_time) "
            "VALUES (9999, 'proj', '02', 'COMPLETED', '099', 'recon', 0, 1, '2024-01-03 09:00:00')"
        )
        conn.commit()
        conn.close()

        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01")
        assert "099" not in data["all_subjects"]

    def test_no_session_filter_collects_all(self, tmp_path):
        db_path = _make_db(tmp_path, session="01")
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO pipeline_executions "
            "(execution_id, project_name, session, status, subjects, requested_tasks, dry_run, total_jobs, execution_time) "
            "VALUES (9999, 'proj', '02', 'COMPLETED', '099', 'recon', 0, 1, '2024-01-03 09:00:00')"
        )
        conn.commit()
        conn.close()

        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", session=None)
        assert "099" in data["all_subjects"]

    def test_comma_sessions_collect_subjects_from_all(self, tmp_path):
        db_path = _make_db(tmp_path, session="01")
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO pipeline_executions "
            "(execution_id, project_name, session, status, subjects, requested_tasks, dry_run, total_jobs, execution_time) "
            "VALUES (8888, 'proj', '02', 'COMPLETED', '099', 'recon', 0, 1, '2024-01-04 09:00:00')"
        )
        conn.commit()
        conn.close()

        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01,02")
        assert "099" in data["all_subjects"]
        assert "001" in data["all_subjects"]

    def test_comma_sessions_exclude_unlisted_session(self, tmp_path):
        db_path = _make_db(tmp_path, session="01")
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO pipeline_executions "
            "(execution_id, project_name, session, status, subjects, requested_tasks, dry_run, total_jobs, execution_time) "
            "VALUES (7777, 'proj', '03', 'COMPLETED', '077', 'recon', 0, 1, '2024-01-05 09:00:00')"
        )
        conn.commit()
        conn.close()

        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01")
        assert "077" not in data["all_subjects"]

    def test_comma_sessions_with_spaces(self, tmp_path):
        db_path = _make_db(tmp_path, session="01")
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO pipeline_executions "
            "(execution_id, project_name, session, status, subjects, requested_tasks, dry_run, total_jobs, execution_time) "
            "VALUES (6666, 'proj', '02', 'COMPLETED', '088', 'recon', 0, 1, '2024-01-06 09:00:00')"
        )
        conn.commit()
        conn.close()

        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01, 02")  # space after comma
        assert "088" in data["all_subjects"]
        assert "001" in data["all_subjects"]

    def test_empty_db_returns_empty_subjects(self, tmp_path):
        db_path = str(tmp_path / "empty.db")
        get_db_connection(db_path).close()
        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01")
        assert data["all_subjects"] == []
        assert data["job_status"] == []
        assert data["failed_jobs"] == []


# ---------------------------------------------------------------------------
# generate_report
# ---------------------------------------------------------------------------

class TestFailedJobsAreTheLatestAttempt:
    """001/recon/01 run more than once: only a failure that is still the latest is listed."""

    @staticmethod
    def _failed(tmp_path, attempts):
        # attempts: (job_id, start_time, status, stderr, output_merged_at)
        db_path = str(tmp_path / "jobs.db")
        conn = get_db_connection(db_path)
        conn.execute("INSERT INTO pipeline_executions "
                     "(execution_id, project_name, session, status, subjects, execution_time) "
                     "VALUES (1, 'proj', '01', 'COMPLETED', '001', '2024-01-01 08:00:00')")
        for job_id, start, status, stderr, merged_at in attempts:
            conn.execute("INSERT INTO job_status "
                         "(execution_id, subject, task_name, session, start_time, status, job_id) "
                         "VALUES (1, '001', 'recon', '01', ?, ?, ?)", (start, status, job_id))
            conn.execute("INSERT INTO command_outputs "
                         "(execution_id, subject, task_name, session, stderr, job_id, execution_time) "
                         "VALUES (1, '001', 'recon', '01', ?, ?, ?)", (stderr, job_id, merged_at))
        conn.commit()
        conn.close()
        with patch(TASK_ORDER_PATH, _mock_task_order):
            return get_report_data(db_path, "proj", "01")["failed_jobs"]

    def test_failure_fixed_by_a_rerun_is_not_listed(self, tmp_path):
        assert self._failed(tmp_path, [
            ("11", "2024-01-01 09:00:00", "FAILED", "out of memory", "2024-01-01 10:00:00"),
            ("12", "2024-01-02 09:00:00", "SUCCESS", "", "2024-01-02 10:00:00"),
        ]) == []

    def test_failure_after_a_success_is_listed(self, tmp_path):
        [job] = self._failed(tmp_path, [
            ("11", "2024-01-01 09:00:00", "SUCCESS", "", "2024-01-01 10:00:00"),
            ("12", "2024-01-02 09:00:00", "FAILED", "out of memory", "2024-01-02 10:00:00"),
        ])
        assert (job["start_time"], job["stderr"]) == ("2024-01-02 09:00:00", "out of memory")

    def test_output_is_the_failed_attempts_own(self, tmp_path):
        # force-rebuild inserts outputs in file order, so the older one can carry the later timestamp
        [job] = self._failed(tmp_path, [
            ("11", "2024-01-01 09:00:00", "FAILED", "segfault in an old run", "2024-03-01 10:00:00"),
            ("12", "2024-01-02 09:00:00", "FAILED", "out of memory", "2024-02-01 10:00:00"),
        ])
        assert job["stderr"] == "out of memory"


class TestCancelledJobsCountAsFailed:
    """001/recon succeeded and 002/recon was cancelled."""

    @staticmethod
    def _report(tmp_path):
        db_path = str(tmp_path / "jobs.db")
        conn = get_db_connection(db_path)
        for run, start in ((1, "2024-01-01"), (2, "2024-01-02")):
            conn.execute("INSERT INTO pipeline_executions "
                         "(execution_id, project_name, session, status, subjects, execution_time) "
                         "VALUES (?, 'proj', '01', 'COMPLETED', '001,002', ?)", (run, f"{start} 08:00:00"))
            for subject, status, code in (("001", "SUCCESS", 0), ("002", "CANCELLED", 143)):
                conn.execute("INSERT INTO job_status "
                             "(execution_id, subject, task_name, session, start_time, status, exit_code) "
                             "VALUES (?, ?, 'recon', '01', ?, ?, ?)", (run, subject, f"{start} 09:00:00", status, code))
        conn.commit()
        conn.close()
        checks, out = tmp_path / "checks.csv", tmp_path / "report.html"
        checks.write_text("subject,session,task,check_type,pattern,status\n")
        with patch(TASK_ORDER_PATH, _mock_task_order):
            data = get_report_data(db_path, "proj", "01")
            generate_report(db_path, "proj", str(checks), str(out), "01")
            [summary] = compute_task_summary(data["job_status"], data["all_subjects"])
        return data, summary, out.read_text(encoding="utf-8")

    def test_summary_counts_add_up(self, tmp_path):
        _, summary, _ = self._report(tmp_path)
        assert (summary["ok"], summary["failed"], summary["not_run"], summary["total"]) == (1, 1, 0, 2)

    def test_listed_with_its_own_status(self, tmp_path):
        data, _, html = self._report(tmp_path)
        assert [(j["subject"], j["status"]) for j in data["failed_jobs"]] == [("002", "CANCELLED")]
        assert "<td>002</td><td>CANCELLED</td>" in html

    def test_shown_as_failed_in_the_matrix_and_the_run_history(self, tmp_path):
        _, _, html = self._report(tmp_path)
        assert '<td>recon</td><td class="cell-ok">OK</td><td class="cell-fail">FAIL</td>' in html
        assert html.count('<span class="dot dot-fail"></span>') == 2

    def test_cancelled_group_job_is_not_hidden_by_a_later_row(self):
        jobs = [{"subject": "001", "task_name": "recon", "status": "CANCELLED"},
                {"subject": "002", "task_name": "recon", "status": "SUCCESS"}]
        with patch(TestGroupTaskAccounting.CONFIG_PATH, MOCK_CONFIG):
            html = _section_status_matrix(jobs, ["001", "002"], ["recon"], {"tasks": {"recon": {"array": False}}})
        assert html.count('class="cell-fail"') == 2


class TestGenerateReport:

    def _make_check_csv(self, tmp_path):
        csv_path = tmp_path / "check_results.csv"
        pd.DataFrame({
            "task":    ["recon", "recon"],
            "subject": ["001", "002"],
            "status":  ["PASS", "PASS"],
        }).to_csv(csv_path, index=False)
        return str(csv_path)

    def test_raises_if_db_not_found(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="Database not found"):
            generate_report(
                db_path=str(tmp_path / "nonexistent.db"),
                project_name="proj",
                check_results_path=str(tmp_path / "checks.csv"),
            )

    def test_raises_if_check_results_not_found(self, tmp_path):
        db_path = _make_db(tmp_path)
        with patch(TASK_ORDER_PATH, _mock_task_order):
            with pytest.raises(FileNotFoundError, match="check-results file not found"):
                generate_report(
                    db_path=db_path,
                    project_name="proj",
                    check_results_path=str(tmp_path / "nonexistent.csv"),
                )

    def test_raises_if_no_subjects_in_db(self, tmp_path):
        db_path = str(tmp_path / "empty.db")
        get_db_connection(db_path).close()
        csv_path = self._make_check_csv(tmp_path)
        with patch(TASK_ORDER_PATH, _mock_task_order):
            with pytest.raises(ValueError, match="No records found"):
                generate_report(
                    db_path=db_path,
                    project_name="proj",
                    check_results_path=csv_path,
                )

    def test_creates_html_file_at_default_path(self, tmp_path):
        db_path = _make_db(tmp_path)
        csv_path = self._make_check_csv(tmp_path)
        with patch(TASK_ORDER_PATH, _mock_task_order), \
             patch("neuromaestro.pipeline.utils.report_generator.render_html",
                   return_value="<html>mock</html>"):
            out = generate_report(
                db_path=db_path,
                project_name="proj",
                check_results_path=csv_path,
                session="01",
            )
        assert Path(out).exists()
        assert Path(out).read_text() == "<html>mock</html>"

    def test_creates_html_file_at_explicit_path(self, tmp_path):
        db_path = _make_db(tmp_path)
        csv_path = self._make_check_csv(tmp_path)
        out_path = str(tmp_path / "my_report.html")
        with patch(TASK_ORDER_PATH, _mock_task_order), \
             patch("neuromaestro.pipeline.utils.report_generator.render_html",
                   return_value="<html>mock</html>"):
            out = generate_report(
                db_path=db_path,
                project_name="proj",
                check_results_path=csv_path,
                output_path=out_path,
                session="01",
            )
        assert out == out_path
        assert Path(out_path).exists()

    def test_creates_html_file_in_output_directory(self, tmp_path):
        db_path = _make_db(tmp_path)
        csv_path = self._make_check_csv(tmp_path)
        out_dir = tmp_path / "reports"
        out_dir.mkdir()
        with patch(TASK_ORDER_PATH, _mock_task_order), \
             patch("neuromaestro.pipeline.utils.report_generator.render_html",
                   return_value="<html>mock</html>"):
            out = generate_report(
                db_path=db_path,
                project_name="proj",
                check_results_path=csv_path,
                output_path=str(out_dir),
                session="01",
            )
        assert Path(out).parent == out_dir
        assert Path(out).name.startswith("pipeline_report_proj_")
        assert Path(out).exists()

    def test_passes_the_project_config_to_the_report(self, tmp_path):
        db_path = _make_db(tmp_path)
        csv_path = self._make_check_csv(tmp_path)
        project_config = {"tasks": {"volume": {"array": False}}}
        with patch(TASK_ORDER_PATH, _mock_task_order), \
             patch("neuromaestro.pipeline.utils.config_utils.config", MOCK_CONFIG), \
             patch("neuromaestro.pipeline.utils.report_generator.load_project_config",
                   return_value=project_config) as load, \
             patch("neuromaestro.pipeline.utils.report_generator.render_html",
                   return_value="<html>mock</html>") as render:
            generate_report(db_path=db_path, project_name="proj",
                            check_results_path=csv_path, session="01")
        load.assert_called_once_with("proj")
        assert render.call_args.kwargs["project_config"] is project_config
        summary = render.call_args.kwargs["sessions_data"][0]["task_summary"]
        volume = next(r for r in summary if r["task"] == "volume")
        # one job for three subjects, as submitted, not two subjects "not run"
        assert (volume["total"], volume["not_run"]) == (1, 0)

    def test_missing_project_config_falls_back_to_config_yaml(self, tmp_path):
        db_path = _make_db(tmp_path)
        csv_path = self._make_check_csv(tmp_path)
        with patch(TASK_ORDER_PATH, _mock_task_order), \
             patch("neuromaestro.pipeline.utils.report_generator.load_project_config",
                   side_effect=FileNotFoundError("Config not found")), \
             patch("neuromaestro.pipeline.utils.report_generator.render_html",
                   return_value="<html>mock</html>") as render:
            generate_report(db_path=db_path, project_name="proj",
                            check_results_path=csv_path, session="01")
        assert render.call_args.kwargs["project_config"] is None


# ---------------------------------------------------------------------------
# Group tasks: one job, counted per job rather than per subject
# ---------------------------------------------------------------------------

class TestGroupTaskAccounting:

    CONFIG_PATH = "neuromaestro.pipeline.utils.config_utils.config"
    SUBJECTS = ["001", "002", "003"]
    JOB_STATUS = [{"subject": "001", "task_name": "recon", "status": "SUCCESS",
                   "duration_hours": 1.0, "start_time": "2024-01-01"}]

    def _recon(self, project_config=None):
        with patch(self.CONFIG_PATH, MOCK_CONFIG):
            summary = compute_task_summary(self.JOB_STATUS, self.SUBJECTS, project_config)
        recon = next(r for r in summary if r["task"] == "recon")
        return recon["total"], recon["not_run"]

    def test_array_task_is_counted_per_subject(self):
        assert self._recon() == (3, 2)

    def test_project_override_to_one_job_is_counted_per_job(self):
        # submission honours the override, so the report must too
        assert self._recon({"tasks": {"recon": {"array": False}}}) == (1, 0)


# ---------------------------------------------------------------------------
# Regression: task order was resolved at import time
# ---------------------------------------------------------------------------

class TestTaskOrderResolvedAtCallTime:
    """report_generator used to bind TASK_ORDER = get_all_task_names() at import
    time, before set_config_dir() had populated config_utils.config. Every test
    above patches the lookup, so the empty-config case went unnoticed and the
    CLI silently fell back to alphabetical order.
    """

    CONFIG_PATH = "neuromaestro.pipeline.utils.config_utils.config"

    # volume precedes bfc in config order but follows it alphabetically
    JOB_STATUS = [
        {"subject": "001", "task_name": "bfc", "status": "SUCCESS",
         "duration_hours": 1.0, "start_time": "2024-01-01T10:00:00"},
        {"subject": "001", "task_name": "volume", "status": "SUCCESS",
         "duration_hours": 1.0, "start_time": "2024-01-01T10:00:00"},
    ]

    def test_follows_config_order_when_config_loaded(self):
        with patch(self.CONFIG_PATH, MOCK_CONFIG):
            summary = compute_task_summary(self.JOB_STATUS, ["001"])
        assert [r["task"] for r in summary] == ["volume", "bfc"]

    def test_falls_back_to_alphabetical_when_config_empty(self):
        with patch(self.CONFIG_PATH, {}):
            summary = compute_task_summary(self.JOB_STATUS, ["001"])
        assert [r["task"] for r in summary] == ["bfc", "volume"]

    def test_config_loaded_after_import_is_still_picked_up(self):
        # The real failure mode: module imported first, config set afterwards.
        with patch(self.CONFIG_PATH, {}):
            compute_task_summary(self.JOB_STATUS, ["001"])
        with patch(self.CONFIG_PATH, MOCK_CONFIG):
            summary = compute_task_summary(self.JOB_STATUS, ["001"])
        assert [r["task"] for r in summary] == ["volume", "bfc"]


# ---------------------------------------------------------------------------
# Regression: check-outputs without --session writes session="*"
# ---------------------------------------------------------------------------

class TestWildcardSessionCheckRows:
    """check-outputs run without --session globs across sessions and records
    the literal '*' in the session column. The per-session filter compared it
    for equality, so those rows vanished from the report.
    """

    JOB_STATUS = [
        {"subject": "001", "task_name": "recon", "session": "01",
         "status": "SUCCESS", "duration_hours": 1.0, "start_time": "2024-01-01T10:00:00"},
    ]

    @staticmethod
    def _check_df(session):
        return pd.DataFrame([{
            "task": "recon", "subject": "001", "session": session,
            "check_type": "required_files", "pattern": "*.nii.gz",
            "expected": "exists", "actual": 1, "status": "PASS",
        }])

    def test_wildcard_rows_kept_for_every_session(self):
        sessions = _build_sessions_data(
            self.JOB_STATUS, [], [], check_df=self._check_df("*"),
        )
        assert len(sessions) == 1
        assert sessions[0]["session"] == "01"
        assert not sessions[0]["check_df"].empty

    def test_matching_session_rows_still_kept(self):
        sessions = _build_sessions_data(
            self.JOB_STATUS, [], [], check_df=self._check_df("01"),
        )
        assert not sessions[0]["check_df"].empty

    def test_other_session_rows_still_excluded(self):
        sessions = _build_sessions_data(
            self.JOB_STATUS, [], [], check_df=self._check_df("02"),
        )
        assert sessions[0]["check_df"].empty


# ---------------------------------------------------------------------------
# Reported SUCCESS but output check failed
# ---------------------------------------------------------------------------

class TestSuspiciousJobs:
    """Analysis scripts do not set -e, so a script whose last command succeeds
    exits 0 and is recorded as SUCCESS even when the real work failed. The
    cross-check against filesystem results is what surfaces those.
    """

    JOB_STATUS = [
        {"subject": "001", "task_name": "recon", "session": "01",
         "status": "SUCCESS", "duration_hours": 1.0, "start_time": "2024-01-01T10:00:00"},
        {"subject": "002", "task_name": "recon", "session": "01",
         "status": "FAILED", "duration_hours": None, "start_time": "2024-01-01T10:00:00"},
    ]

    @staticmethod
    def _checks(rows):
        return pd.DataFrame(rows)

    def test_success_with_failed_check_is_flagged(self):
        df = self._checks([
            {"task": "recon", "subject": "001", "session": "01",
             "check_type": "required_files", "pattern": "*.nii.gz",
             "status": "FAIL - file not found (*.nii.gz)"},
        ])
        out = compute_suspicious_jobs(self.JOB_STATUS, df)
        assert len(out) == 1
        assert out[0]["subject"] == "001"
        assert out[0]["task"] == "recon"
        assert "file not found" in out[0]["reason"]

    def test_success_with_passing_check_is_not_flagged(self):
        df = self._checks([
            {"task": "recon", "subject": "001", "session": "01",
             "check_type": "required_files", "pattern": "*.nii.gz", "status": "PASS"},
        ])
        assert compute_suspicious_jobs(self.JOB_STATUS, df) == []

    def test_already_failed_job_is_not_flagged(self):
        # 002 is FAILED, so a failing check is expected, not suspicious
        df = self._checks([
            {"task": "recon", "subject": "002", "session": "01",
             "check_type": "required_files", "pattern": "*.nii.gz",
             "status": "FAIL - file not found"},
        ])
        assert compute_suspicious_jobs(self.JOB_STATUS, df) == []

    def test_check_for_task_never_run_is_not_flagged(self):
        df = self._checks([
            {"task": "volume", "subject": "001", "session": "01",
             "check_type": "required_files", "pattern": "*.nii.gz",
             "status": "FAIL - file not found"},
        ])
        assert compute_suspicious_jobs(self.JOB_STATUS, df) == []

    @staticmethod
    def _group_job(subject, status, start):
        return {"subject": subject, "task_name": "group_stats", "session": "01",
                "status": status, "duration_hours": 0.1, "start_time": start}

    GROUP_FAIL = {"task": "group_stats", "subject": "GROUP", "session": "01",
                  "check_type": "required_files", "pattern": "stats+tlrc.HEAD", "status": "FAIL: file not found"}

    def test_group_job_logged_under_its_first_subject_is_flagged_as_group(self):
        jobs = [self._group_job("001", "SUCCESS", "2024-01-02T10:00:00")]
        out = compute_suspicious_jobs(jobs, self._checks([self.GROUP_FAIL]))
        assert [(r["task"], r["subject"]) for r in out] == [("group_stats", "GROUP")]

    def test_only_the_latest_group_run_counts(self):
        # an earlier run started with 002, the latest one with 001
        succeeded_last = [self._group_job("002", "FAILED", "2024-01-01T10:00:00"),
                          self._group_job("001", "SUCCESS", "2024-01-02T10:00:00")]
        failed_last = [self._group_job("002", "SUCCESS", "2024-01-01T10:00:00"),
                       self._group_job("001", "FAILED", "2024-01-02T10:00:00")]
        assert len(compute_suspicious_jobs(succeeded_last, self._checks([self.GROUP_FAIL]))) == 1
        assert compute_suspicious_jobs(failed_last, self._checks([self.GROUP_FAIL])) == []

    def test_group_task_never_run_is_not_flagged(self):
        assert compute_suspicious_jobs(self.JOB_STATUS, self._checks([self.GROUP_FAIL])) == []

    def test_passing_group_check_is_not_flagged(self):
        jobs = [self._group_job("001", "SUCCESS", "2024-01-02T10:00:00")]
        assert compute_suspicious_jobs(jobs, self._checks([{**self.GROUP_FAIL, "status": "PASS"}])) == []

    def test_empty_check_df_returns_empty(self):
        assert compute_suspicious_jobs(self.JOB_STATUS, pd.DataFrame()) == []

    def test_none_check_df_returns_empty(self):
        assert compute_suspicious_jobs(self.JOB_STATUS, None) == []

    def test_results_sorted_by_task_then_subject(self):
        js = self.JOB_STATUS + [
            {"subject": "003", "task_name": "volume", "session": "01",
             "status": "SUCCESS", "duration_hours": 1.0, "start_time": "2024-01-01T10:00:00"},
        ]
        df = self._checks([
            {"task": "volume", "subject": "003", "session": "01",
             "check_type": "c", "pattern": "p", "status": "FAIL - x"},
            {"task": "recon", "subject": "001", "session": "01",
             "check_type": "c", "pattern": "p", "status": "FAIL - x"},
        ])
        out = compute_suspicious_jobs(js, df)
        assert [(r["task"], r["subject"]) for r in out] == [("recon", "001"), ("volume", "003")]

    def test_exposed_through_build_sessions_data(self):
        df = self._checks([
            {"task": "recon", "subject": "001", "session": "01",
             "check_type": "required_files", "pattern": "*.nii.gz",
             "status": "FAIL - file not found"},
        ])
        sessions = _build_sessions_data(self.JOB_STATUS, [], [], check_df=df)
        assert len(sessions[0]["suspicious"]) == 1


# ---------------------------------------------------------------------------
# check-results CSV must keep subject IDs as strings
# ---------------------------------------------------------------------------

class TestCheckCsvSubjectDtype:
    """pandas parses a subject column of 001/010 as int64, turning "001" into
    1. That breaks both the rendered labels and the join against job_status.
    """

    def _write_csv(self, tmp_path):
        csv_path = tmp_path / "check_results.csv"
        pd.DataFrame({
            "task":     ["recon", "recon"],
            "subject":  ["001", "010"],
            "session":  ["01", "01"],
            "status":   ["PASS", "FAIL - file not found"],
        }).to_csv(csv_path, index=False)
        return str(csv_path)

    def test_leading_zeros_preserved_after_round_trip(self, tmp_path):
        db_path = _make_db(tmp_path)
        csv_path = self._write_csv(tmp_path)
        captured = {}

        def fake_render(**kwargs):
            captured.update(kwargs)
            return "<html>mock</html>"

        with patch(TASK_ORDER_PATH, _mock_task_order), \
             patch("neuromaestro.pipeline.utils.report_generator.render_html",
                   side_effect=fake_render):
            generate_report(
                db_path=db_path, project_name="proj",
                check_results_path=csv_path,
                output_path=str(tmp_path / "r.html"), session="01",
            )

        check_df = captured["sessions_data"][0]["check_df"]
        assert set(check_df["subject"]) == {"001", "010"}

    def test_naive_read_csv_would_lose_them(self, tmp_path):
        # Documents the failure mode the dtype= argument prevents.
        csv_path = self._write_csv(tmp_path)
        naive = pd.read_csv(csv_path)
        assert set(naive["subject"].astype(str)) == {"1", "10"}


# ---------------------------------------------------------------------------
# Wrapper scripts are scoped to project and session
# ---------------------------------------------------------------------------

class TestWrapperScopedToProjectAndSession:
    """Every session used to receive the same globally-latest wrapper, so a
    session run with an older container was documented with a newer one.
    wrapper_scripts has no project or session column; both come from the
    execution the wrapper belongs to.
    """

    @staticmethod
    def _make_db(tmp_path):
        db_path = str(tmp_path / "wrappers.db")
        conn = get_db_connection(db_path)
        rows = [(1, "branch", "01"), (2, "branch", "02"), (3, "other", "01")]
        for eid, proj, sess in rows:
            conn.execute(
                "INSERT INTO pipeline_executions "
                "(execution_id, project_name, session, status, subjects, execution_time) "
                "VALUES (?, ?, ?, 'COMPLETED', '001', ?)",
                (eid, proj, sess, f"2026-0{eid}-01 09:00:00"),
            )
            conn.execute(
                "INSERT INTO job_status "
                "(execution_id, subject, task_name, session, status, start_time) "
                "VALUES (?, '001', 'recon', ?, 'SUCCESS', ?)",
                (eid, sess, f"2026-0{eid}-01 10:00:00"),
            )
            conn.execute(
                "INSERT INTO wrapper_scripts "
                "(execution_id, task_name, submission_time, slurm_cmd) "
                "VALUES (?, 'recon', ?, ?)",
                (eid, f"2026-0{eid}-01 09:00:00", f"sbatch {proj}-{sess}"),
            )
        conn.commit()
        conn.close()
        return db_path

    def test_other_projects_excluded(self, tmp_path):
        data = get_report_data(self._make_db(tmp_path), "branch", None)
        cmds = {w["slurm_cmd"] for w in data["wrapper_scripts"]}
        assert cmds == {"sbatch branch-01", "sbatch branch-02"}

    def test_each_session_gets_its_own_wrapper(self, tmp_path):
        data = get_report_data(self._make_db(tmp_path), "branch", None)
        sessions = _build_sessions_data(
            data["job_status"], [], [], wrapper_scripts=data["wrapper_scripts"]
        )
        got = {sd["session"]: [w["slurm_cmd"] for w in sd["wrapper_scripts"]]
               for sd in sessions}
        assert got == {"01": ["sbatch branch-01"], "02": ["sbatch branch-02"]}


class TestWrappersForSession:

    @staticmethod
    def _w(task, session, cmd, ts):
        return {"task_name": task, "session": session,
                "slurm_cmd": cmd, "submission_time": ts}

    def test_picks_latest_for_that_session(self):
        rows = [self._w("recon", "01", "old", "1"), self._w("recon", "01", "new", "2")]
        out = _wrappers_for_session(rows, "01")
        assert [w["slurm_cmd"] for w in out] == ["new"]

    def test_ignores_other_sessions(self):
        rows = [self._w("recon", "01", "a", "1"), self._w("recon", "02", "b", "2")]
        assert [w["slurm_cmd"] for w in _wrappers_for_session(rows, "01")] == ["a"]

    def test_sessionless_row_used_as_fallback(self):
        rows = [self._w("recon", None, "legacy", "1")]
        assert [w["slurm_cmd"] for w in _wrappers_for_session(rows, "01")] == ["legacy"]

    def test_session_specific_row_beats_fallback(self):
        rows = [self._w("recon", None, "legacy", "1"), self._w("recon", "01", "exact", "2")]
        assert [w["slurm_cmd"] for w in _wrappers_for_session(rows, "01")] == ["exact"]

    def test_tasks_sorted_by_name(self):
        rows = [self._w("volume", "01", "v", "1"), self._w("recon", "01", "r", "2")]
        assert [w["task_name"] for w in _wrappers_for_session(rows, "01")] == ["recon", "volume"]

    def test_none_session_keeps_everything(self):
        rows = [self._w("recon", "01", "a", "1"), self._w("volume", "02", "b", "2")]
        assert len(_wrappers_for_session(rows, None)) == 2
