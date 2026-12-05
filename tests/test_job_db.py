"""
test_job_db.py

Tests for pipeline/utils/job_db.py:
  - get_db_connection: all tables and indexes created
  - log_job_start: JSONL file created with correct content
  - log_job_end: resolves its own log by job_id and subject, raises when absent
  - log_pipeline_execution: returns execution_id; serialises subjects correctly
  - update_pipeline_execution: appends update record; silent when file missing
  - log_command_output: truncates stdout/stderr to last 50 lines
  - query_pipeline_executions / query_jobs: filter logic on a pre-populated SQLite
  - input fingerprints: pattern expansion, the `inputs` event after the start record
  - output fingerprints: the `outputs` event of a successful job, before the end record
"""

import hashlib
import importlib
import importlib.metadata
import json
import platform
import os
import sqlite3
import sys
from datetime import datetime
import time
import pytest
import typer
from pathlib import Path

from neuromaestro.pipeline.utils.job_db import (
    get_db_connection,
    log_job_start,
    log_job_end,
    log_pipeline_execution,
    update_pipeline_execution,
    log_command_output,
    query_pipeline_executions,
    query_jobs,
    expand_patterns,
)
from neuromaestro.pipeline.utils import job_db


# ---------------------------------------------------------------------------
# get_db_connection — schema and indexes
# ---------------------------------------------------------------------------

class TestGetDbConnection:

    def test_all_tables_created(self, tmp_path):
        db_path = str(tmp_path / "test.db")
        conn = get_db_connection(db_path)
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row[0] for row in cursor.fetchall()}
        conn.close()
        assert {"job_status", "pipeline_executions", "command_outputs", "wrapper_scripts"} <= tables

    def test_indexes_created(self, tmp_path):
        db_path = str(tmp_path / "test.db")
        conn = get_db_connection(db_path)
        cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        indexes = {row[0] for row in cursor.fetchall()}
        conn.close()
        assert "idx_job_status_lookup" in indexes
        assert "idx_wrapper_execution" in indexes
        assert "idx_command_outputs_lookup" in indexes
        assert {"idx_job_file_sets_job", "idx_job_files_set"} <= indexes

    def test_fingerprint_tables_reach_an_existing_database(self, tmp_path):
        # a database from before fingerprints gains the tables on its next connection
        from neuromaestro.pipeline.utils.job_db import ensure_table_exists
        db_path = str(tmp_path / "old.db")
        conn = sqlite3.connect(db_path)
        for table in ("job_status", "pipeline_executions", "command_outputs", "wrapper_scripts"):
            ensure_table_exists(conn, table)
        conn.execute("INSERT INTO job_status (subject, task_name) VALUES ('001', 'recon')")
        conn.commit()
        conn.close()
        conn = get_db_connection(db_path)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        rows = conn.execute("SELECT subject FROM job_status").fetchall()
        conn.close()
        assert {"job_file_sets", "job_files"} <= tables
        assert rows == [("001",)]

    def test_creates_missing_directory(self, tmp_path):
        db_path = str(tmp_path / "nested" / "dir" / "test.db")
        conn = get_db_connection(db_path)
        conn.close()
        assert Path(db_path).exists()

    def test_idempotent_second_call(self, tmp_path):
        db_path = str(tmp_path / "test.db")
        conn = get_db_connection(db_path)
        conn.execute("INSERT INTO job_status (subject, task_name) VALUES ('001', 'recon')")
        conn.commit()
        conn.close()

        conn2 = get_db_connection(db_path)
        # re-running CREATE TABLE must not drop what a previous run wrote
        rows = conn2.execute("SELECT subject, task_name FROM job_status").fetchall()
        conn2.close()
        assert rows == [("001", "recon")]


# ---------------------------------------------------------------------------
# log_job_start
# ---------------------------------------------------------------------------

class TestLogJobStart:

    def test_creates_jsonl_with_start_event(self, tmp_path):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_job_start("001", "recon", session="01", job_id="12345", db_path=db_path)
        json_dir = tmp_path / "db" / "json" / "recon"
        files = list(json_dir.glob("*.jsonl"))
        assert len(files) == 1
        record = json.loads(files[0].read_text().strip())
        assert record["event"] == "start"
        assert record["subject"] == "001"
        assert record["task_name"] == "recon"
        assert record["session"] == "01"
        assert record["job_id"] == "12345"

    def test_file_named_by_job_id(self, tmp_path):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_job_start("001", "recon", job_id="42", db_path=db_path)
        json_dir = tmp_path / "db" / "json" / "recon"
        files = list(json_dir.glob("42_*.jsonl"))
        assert len(files) == 1

    def test_log_names_the_versions_the_job_runs_with(self, tmp_path, capsys):
        log_job_start("001", "recon", job_id="42", db_path=str(tmp_path / "db" / "pipeline_jobs.db"))
        expected = f"NeuroMaestro {job_db.package_version()}, Python {platform.python_version()}"
        assert expected in capsys.readouterr().out.splitlines()


class TestPackageVersion:

    @staticmethod
    def _place_module_in(monkeypatch, site):
        monkeypatch.setattr(job_db, "__file__", str(site / "neuromaestro" / "pipeline" / "utils" / "job_db.py"))

    def test_reads_the_distribution_installed_beside_this_file(self, tmp_path, monkeypatch):
        dist = tmp_path / "site-packages" / "neuromaestro-9.9.9.dist-info"
        dist.mkdir(parents=True)
        (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: neuromaestro\nVersion: 9.9.9\n")
        self._place_module_in(monkeypatch, tmp_path / "site-packages")
        assert job_db.package_version() == "9.9.9"

    def test_falls_back_to_the_installation_the_interpreter_finds(self, tmp_path, monkeypatch):
        self._place_module_in(monkeypatch, tmp_path / "src")
        assert job_db.package_version() == importlib.metadata.version("neuromaestro")


# ---------------------------------------------------------------------------
# log_job_end
# ---------------------------------------------------------------------------

class TestLogJobEnd:

    def test_appends_end_event_by_job_id(self, tmp_path):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_job_start("001", "recon", session="01", job_id="12345", db_path=db_path)
        log_job_end("001", "recon", "COMPLETED", session="01", job_id="12345", db_path=db_path)

        json_dir = tmp_path / "db" / "json" / "recon"
        files = list(json_dir.glob("*.jsonl"))
        assert len(files) == 1
        lines = files[0].read_text().strip().splitlines()
        assert len(lines) == 2
        end_record = json.loads(lines[1])
        assert end_record["event"] == "end"
        assert end_record["status"] == "COMPLETED"

    def test_unmatched_job_id_raises_instead_of_guessing(self, tmp_path, capsys):
        # The regression: it fell back to the most recently written file in the
        # directory, which belongs to whichever array task logged last
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        json_dir = tmp_path / "db" / "json" / "recon"
        json_dir.mkdir(parents=True)
        other = json_dir / "unknown_000000.jsonl"
        other.write_text(json.dumps(
            {"event": "start", "subject": "002", "session": "01"}) + "\n")

        with pytest.raises(typer.Exit) as excinfo:
            log_job_end("001", "recon", "FAILED", session="01",
                        job_id="nonexistent_id", db_path=db_path)
        assert excinfo.value.exit_code == 1

        assert len(other.read_text().strip().splitlines()) == 1
        # the wrapper's own log is the only place this job leaves a trace
        assert capsys.readouterr().err.splitlines() == [
            f"Error: no start log for 001/recon (job nonexistent_id) under {json_dir}. "
            "This job will be absent from the database."]

    def test_subject_disambiguates_when_there_is_no_job_id(self, tmp_path):
        # Outside SLURM every task of one name writes unknown_*.jsonl
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        json_dir = tmp_path / "db" / "json" / "recon"
        json_dir.mkdir(parents=True)

        mine = json_dir / "unknown_100.jsonl"
        mine.write_text(json.dumps(
            {"event": "start", "subject": "001", "session": "01"}) + "\n")
        newer = json_dir / "unknown_200.jsonl"
        newer.write_text(json.dumps(
            {"event": "start", "subject": "002", "session": "01"}) + "\n")
        os.utime(newer, (2_000_000_000, 2_000_000_000))

        log_job_end("001", "recon", "SUCCESS", session="01", job_id="",
                    db_path=db_path)

        assert len(mine.read_text().strip().splitlines()) == 2
        assert len(newer.read_text().strip().splitlines()) == 1

    def test_requeued_job_ends_in_its_latest_start_log(self, tmp_path):
        # a requeue writes a second start log with the same job id, subject and session
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        json_dir = tmp_path / "db" / "json" / "recon"
        json_dir.mkdir(parents=True)
        start = json.dumps({"event": "start", "subject": "001", "session": "01"}) + "\n"
        first = json_dir / "77_100.jsonl"
        first.write_text(start)
        os.utime(first, (1_000_000_000, 1_000_000_000))
        requeued = json_dir / "77_200.jsonl"
        requeued.write_text(start)
        os.utime(requeued, (2_000_000_000, 2_000_000_000))

        log_job_end("001", "recon", "SUCCESS", session="01", job_id="77", db_path=db_path)

        assert len(requeued.read_text().strip().splitlines()) == 2
        assert len(first.read_text().strip().splitlines()) == 1

    def test_session_is_part_of_the_identity(self, tmp_path):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_job_start("001", "recon", session="01", job_id="900", db_path=db_path)

        with pytest.raises(typer.Exit) as excinfo:
            log_job_end("001", "recon", "SUCCESS", session="02", job_id="900",
                        db_path=db_path)
        assert excinfo.value.exit_code == 1

    def test_missing_json_dir_raises(self, tmp_path):
        # Returning 0 here meant warn_if_failed in the wrapper never fired, so
        # a job absent from the database left no trace in its own log
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        with pytest.raises(typer.Exit) as excinfo:
            log_job_end("001", "recon", "COMPLETED", db_path=db_path)
        assert excinfo.value.exit_code == 1

    @pytest.mark.parametrize("seconds, hours", [(7200, 2.0), (4000, 1.111), (0, 0.0), (None, None)])
    def test_duration_is_recorded_in_hours(self, tmp_path, seconds, hours):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_job_start("001", "recon", session="01", job_id="5", db_path=db_path)
        log_job_end("001", "recon", "SUCCESS", session="01", job_id="5",
                    duration_seconds=seconds, db_path=db_path)
        (log,) = (tmp_path / "db" / "json" / "recon").glob("*.jsonl")
        assert json.loads(log.read_text().splitlines()[1])["duration_hours"] == hours


# ---------------------------------------------------------------------------
# log_pipeline_execution + update_pipeline_execution
# ---------------------------------------------------------------------------

class TestLogPipelineExecution:

    def test_returns_integer_execution_id(self, tmp_path):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        eid = log_pipeline_execution(
            command_line="neuromaestro run",
            project_name="proj",
            input_dir="/in",
            output_dir="/out",
            work_dir="/work",
            db_path=db_path,
        )
        assert isinstance(eid, int)

    def test_subjects_list_serialised_as_csv(self, tmp_path):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_pipeline_execution(
            command_line="cmd",
            project_name="proj",
            input_dir="/in",
            output_dir="/out",
            work_dir="/work",
            subjects=["001", "002", "003"],
            db_path=db_path,
        )
        json_dir = tmp_path / "db" / "json" / "_pipeline"
        records = [
            json.loads(line)
            for f in json_dir.glob("*.jsonl")
            for line in f.read_text().splitlines()
            if line
        ]
        start = next(r for r in records if r["event"] == "pipeline_start")
        assert start["subjects"] == "001,002,003"
        assert start["neuromaestro_version"] == job_db.package_version()

    def test_subjects_string_preserved(self, tmp_path):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_pipeline_execution(
            command_line="cmd",
            project_name="proj",
            input_dir="/in",
            output_dir="/out",
            work_dir="/work",
            subjects="001,002",
            db_path=db_path,
        )
        json_dir = tmp_path / "db" / "json" / "_pipeline"
        records = [
            json.loads(line)
            for f in json_dir.glob("*.jsonl")
            for line in f.read_text().splitlines()
            if line
        ]
        start = next(r for r in records if r["event"] == "pipeline_start")
        assert start["subjects"] == "001,002"

    def test_tasks_list_serialised_as_csv(self, tmp_path):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_pipeline_execution(
            command_line="cmd",
            project_name="proj",
            input_dir="/in",
            output_dir="/out",
            work_dir="/work",
            requested_tasks=["recon", "volume"],
            db_path=db_path,
        )
        json_dir = tmp_path / "db" / "json" / "_pipeline"
        records = [
            json.loads(line)
            for f in json_dir.glob("*.jsonl")
            for line in f.read_text().splitlines()
            if line
        ]
        start = next(r for r in records if r["event"] == "pipeline_start")
        assert start["requested_tasks"] == "recon,volume"


class TestUpdatePipelineExecution:

    def test_appends_update_record(self, tmp_path):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        eid = log_pipeline_execution(
            command_line="cmd",
            project_name="proj",
            input_dir="/in",
            output_dir="/out",
            work_dir="/work",
            db_path=db_path,
        )
        update_pipeline_execution(eid, status="COMPLETED", db_path=db_path)

        json_dir = tmp_path / "db" / "json" / "_pipeline"
        jsonl_file = json_dir / f"execution_{eid}.jsonl"
        lines = jsonl_file.read_text().strip().splitlines()
        assert len(lines) == 2
        update_record = json.loads(lines[1])
        assert update_record["event"] == "pipeline_update"
        assert update_record["status"] == "COMPLETED"

    def test_missing_file_does_not_raise(self, tmp_path, capsys):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        update_pipeline_execution(999999, status="COMPLETED", db_path=db_path)

        # warns instead of raising, and does not fabricate the missing log
        assert "not found" in capsys.readouterr().err
        assert not (tmp_path / "db" / "json").exists()


# ---------------------------------------------------------------------------
# log_command_output — stdout/stderr truncation
# ---------------------------------------------------------------------------

class TestLogCommandOutput:

    def _setup_job(self, tmp_path, job_id="99"):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_job_start("001", "recon", job_id=job_id, db_path=db_path)
        return db_path

    def _read_command_record(self, tmp_path):
        json_dir = tmp_path / "db" / "json" / "recon"
        lines = list(json_dir.glob("*.jsonl"))[0].read_text().strip().splitlines()
        return json.loads(lines[1])

    def test_long_stdout_truncated_to_last_50_lines(self, tmp_path):
        db_path = self._setup_job(tmp_path)
        long_out = "\n".join(f"line {i}" for i in range(100))
        log_command_output("001", "recon", "script.sh", "cmd",
                           stdout=long_out, job_id="99", db_path=db_path)
        record = self._read_command_record(tmp_path)
        result_lines = record["stdout"].split("\n")
        assert len(result_lines) == 50
        assert result_lines[-1] == "line 99"

    def test_short_stdout_unchanged(self, tmp_path):
        db_path = self._setup_job(tmp_path)
        short_out = "\n".join(f"line {i}" for i in range(10))
        log_command_output("001", "recon", "script.sh", "cmd",
                           stdout=short_out, job_id="99", db_path=db_path)
        record = self._read_command_record(tmp_path)
        assert len(record["stdout"].split("\n")) == 10

    def test_long_stderr_truncated(self, tmp_path):
        db_path = self._setup_job(tmp_path)
        long_err = "\n".join(f"err {i}" for i in range(80))
        log_command_output("001", "recon", "script.sh", "cmd",
                           stderr=long_err, job_id="99", db_path=db_path)
        record = self._read_command_record(tmp_path)
        assert len(record["stderr"].split("\n")) == 50

    @pytest.mark.parametrize("stream", ["stdout", "stderr"])
    def test_one_line_over_the_limit_drops_the_oldest(self, tmp_path, stream):
        db_path = self._setup_job(tmp_path)
        text = "\n".join(f"line {i}" for i in range(51))
        log_command_output("001", "recon", "script.sh", "cmd", job_id="99", db_path=db_path, **{stream: text})
        kept = self._read_command_record(tmp_path)[stream].split("\n")
        assert (kept[0], kept[-1], len(kept)) == ("line 1", "line 50", 50)

    def test_missing_json_dir_raises(self, tmp_path, capsys):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        with pytest.raises(typer.Exit) as excinfo:
            log_command_output("001", "recon", "script.sh", "cmd", db_path=db_path)
        assert excinfo.value.exit_code == 1
        json_dir = tmp_path / "db" / "json" / "recon"
        assert capsys.readouterr().err.splitlines() == [
            f"Error: no start log for 001/recon (job unknown) under {json_dir}"]

    def test_output_goes_to_its_own_subject(self, tmp_path):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        json_dir = tmp_path / "db" / "json" / "recon"
        json_dir.mkdir(parents=True)

        mine = json_dir / "unknown_100.jsonl"
        mine.write_text(json.dumps({"event": "start", "subject": "001"}) + "\n")
        newer = json_dir / "unknown_200.jsonl"
        newer.write_text(json.dumps({"event": "start", "subject": "002"}) + "\n")
        os.utime(newer, (2_000_000_000, 2_000_000_000))

        log_command_output("001", "recon", "script.sh", "cmd",
                           stdout="hello", job_id="", db_path=db_path)

        assert len(mine.read_text().strip().splitlines()) == 2
        assert len(newer.read_text().strip().splitlines()) == 1


# ---------------------------------------------------------------------------
# query_pipeline_executions / query_jobs
# ---------------------------------------------------------------------------

class TestQueryFunctions:

    def _make_db(self, tmp_path):
        db_path = str(tmp_path / "test.db")
        conn = get_db_connection(db_path)
        conn.execute(
            "INSERT INTO pipeline_executions "
            "(execution_id, project_name, session, status, subjects, requested_tasks, dry_run, total_jobs) "
            "VALUES (1001, 'proj_a', '01', 'COMPLETED', '001,002', 'recon', 0, 2)"
        )
        conn.execute(
            "INSERT INTO pipeline_executions "
            "(execution_id, project_name, session, status, subjects, requested_tasks, dry_run, total_jobs) "
            "VALUES (1002, 'proj_b', '02', 'RUNNING', '003', 'volume', 0, 1)"
        )
        conn.execute(
            "INSERT INTO job_status "
            "(execution_id, subject, task_name, session, status) "
            "VALUES (1001, '001', 'recon', '01', 'COMPLETED')"
        )
        conn.execute(
            "INSERT INTO job_status "
            "(execution_id, subject, task_name, session, status) "
            "VALUES (1001, '002', 'recon', '01', 'FAILED')"
        )
        conn.commit()
        conn.close()
        return db_path

    # pipeline_executions queries
    # col order: id(0), execution_id(1), execution_time(2), command_line(3),
    #            project_name(4), session(5), ..., total_jobs(12), status(13), error_msg(14)

    def test_query_executions_filter_by_project(self, tmp_path):
        db_path = self._make_db(tmp_path)
        rows = query_pipeline_executions(project_name="proj_a", db_path=db_path)
        assert len(rows) == 1
        assert rows[0][4] == "proj_a"

    def test_query_executions_filter_by_session(self, tmp_path):
        db_path = self._make_db(tmp_path)
        rows = query_pipeline_executions(session="02", db_path=db_path)
        assert len(rows) == 1
        assert rows[0][5] == "02"

    def test_query_executions_filter_by_status(self, tmp_path):
        db_path = self._make_db(tmp_path)
        rows = query_pipeline_executions(status="RUNNING", db_path=db_path)
        assert len(rows) == 1
        assert rows[0][13] == "RUNNING"

    def test_query_executions_no_match_returns_empty(self, tmp_path):
        db_path = self._make_db(tmp_path)
        rows = query_pipeline_executions(project_name="nonexistent", db_path=db_path)
        assert rows == []

    def test_query_executions_default_returns_all(self, tmp_path):
        db_path = self._make_db(tmp_path)
        rows = query_pipeline_executions(limit=10, db_path=db_path)
        assert len(rows) == 2

    # job_status queries
    # col order: id(0), execution_id(1), subject(2), task_name(3), session(4),
    #            start_time(5), end_time(6), status(7), exit_code(8), ...

    def test_query_jobs_filter_by_subject(self, tmp_path):
        db_path = self._make_db(tmp_path)
        rows = query_jobs(subject="001", db_path=db_path)
        assert len(rows) == 1
        assert rows[0][2] == "001"

    def test_query_jobs_filter_by_status(self, tmp_path):
        db_path = self._make_db(tmp_path)
        rows = query_jobs(status="FAILED", db_path=db_path)
        assert len(rows) == 1
        assert rows[0][7] == "FAILED"

    @staticmethod
    def _add_other_job(db_path):
        # the fixture's jobs are all recon/01, which no task or session filter can tell apart
        conn = sqlite3.connect(db_path)
        conn.execute("INSERT INTO job_status (execution_id, subject, task_name, session, status) "
                     "VALUES (1002, '003', 'volume', '02', 'SUCCESS')")
        conn.commit()
        conn.close()

    def test_query_jobs_filter_by_task(self, tmp_path):
        db_path = self._make_db(tmp_path)
        self._add_other_job(db_path)
        rows = query_jobs(task_name="recon", db_path=db_path)
        assert sorted(r[2] for r in rows) == ["001", "002"]

    def test_query_jobs_filter_by_session(self, tmp_path):
        db_path = self._make_db(tmp_path)
        self._add_other_job(db_path)
        rows = query_jobs(session="02", db_path=db_path)
        assert [r[2] for r in rows] == ["003"]

    def test_query_jobs_no_match_returns_empty(self, tmp_path):
        db_path = self._make_db(tmp_path)
        rows = query_jobs(subject="999", db_path=db_path)
        assert rows == []


class TestQueryOutput:
    """What the query commands print, through the CLI that run() tells users to call."""

    @staticmethod
    def _insert(db_path, table, rows):
        conn = get_db_connection(db_path)
        for row in rows:
            cols = ", ".join(row)
            conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
        conn.commit()
        conn.close()

    @staticmethod
    def _cli(*args):
        from typer.testing import CliRunner
        from neuromaestro.pipeline.utils.job_db import app
        result = CliRunner().invoke(app, list(args))
        assert result.exit_code == 0, result.output
        return result.output.splitlines()

    FAILED_JOB = dict(execution_id=1001, subject="001", task_name="recon", session="01",
                      start_time="2026-10-01T10:00:00", end_time="2026-10-01T12:30:00", status="FAILED",
                      exit_code=1, error_msg="segfault", duration_hours=2.5, log_path="/logs/recon_1.out",
                      job_id="555_1", node_name="node7")
    RUNNING_JOB = dict(execution_id=1001, subject="002", task_name="recon", session=None,
                       start_time="2026-10-01T11:00:00", status="RUNNING", log_path="/logs/recon_2.out",
                       job_id="555_2", node_name="node8")

    def test_job_fields_are_printed_from_the_right_columns(self, tmp_path):
        db = str(tmp_path / "jobs.db")
        self._insert(db, "job_status", [self.FAILED_JOB, self.RUNNING_JOB])
        # newest start first
        assert self._cli("query_jobs", "--db-path", db) == [
            "Subject: 002 | Task: recon | Session: N/A",
            "Status: RUNNING | Exit code: None",
            "Start: 2026-10-01T11:00:00",
            "End: Running",
            "Log: /logs/recon_2.out",
            "Job ID: 555_2 | Node: node8",
            "-" * 60,
            "Subject: 001 | Task: recon | Session: 01",
            "Status: FAILED | Exit code: 1",
            "Start: 2026-10-01T10:00:00",
            "End: 2026-10-01T12:30:00",
            "Duration: 2.500h",
            "Error: segfault",
            "Log: /logs/recon_1.out",
            "Job ID: 555_1 | Node: node7",
            "-" * 60,
        ]

    def test_job_filters_parse_from_the_command_line(self, tmp_path):
        db = str(tmp_path / "jobs.db")
        self._insert(db, "job_status", [self.FAILED_JOB, self.RUNNING_JOB])
        lines = self._cli("query_jobs", "--task-name", "recon", "--status", "FAILED", "--subject", "001",
                          "--session", "01", "--db-path", db)
        assert [l for l in lines if l.startswith("Subject:")] == ["Subject: 001 | Task: recon | Session: 01"]

    @pytest.mark.parametrize("args, shown", [((), 20), (("--limit", "3"), 3)])
    def test_job_limit(self, tmp_path, args, shown):
        db = str(tmp_path / "jobs.db")
        self._insert(db, "job_status", [{**self.FAILED_JOB, "subject": f"{i:03d}",
                                         "start_time": f"2026-10-01T10:{i:02d}:00"} for i in range(21)])
        lines = self._cli("query_jobs", *args, "--db-path", db)
        assert len([l for l in lines if l.startswith("Subject:")]) == shown

    def test_no_jobs(self, tmp_path):
        db = str(tmp_path / "jobs.db")
        self._insert(db, "job_status", [])
        assert self._cli("query_jobs", "--db-path", db) == ["No matching records found"]

    @pytest.mark.parametrize("command", ["query_jobs", "query_pipeline_executions"])
    def test_missing_database_is_an_error_not_a_new_empty_one(self, tmp_path, command):
        # a typo'd --db-path used to create an empty database and report "No matching records found"
        from typer.testing import CliRunner
        from neuromaestro.pipeline.utils.job_db import app
        db = tmp_path / "typo" / "jobs.db"
        result = CliRunner().invoke(app, [command, "--db-path", str(db)])
        assert result.exit_code == 1
        assert result.output.splitlines() == [
            f"Error: no database at {db}. Check --db-path, or run merge-logs first."]
        assert not db.parent.exists()

    FAILED_RUN = dict(execution_id=1001, execution_time="2026-10-01T10:00:00", command_line="neuromaestro run",
                      project_name="proj_a", session="01", subjects="001,002", requested_tasks="recon",
                      dry_run=0, total_jobs=2, status="FAILED", error_msg="scheduler down")
    BARE_RUN = dict(execution_id=1002, execution_time="2026-10-01T11:00:00", project_name="proj_b",
                    total_jobs=0, status="COMPLETED")

    def test_execution_fields_are_printed_from_the_right_columns(self, tmp_path):
        db = str(tmp_path / "jobs.db")
        self._insert(db, "pipeline_executions", [self.FAILED_RUN, self.BARE_RUN])
        assert self._cli("query_pipeline_executions", "--db-path", db) == [
            "Execution ID: 1002",
            "Project: proj_b",
            "Session: N/A",
            "Status: COMPLETED",
            "Execution time: 2026-10-01T11:00:00",
            "Subjects: N/A",
            "Tasks: N/A",
            "Total jobs: 0",
            "-" * 40,
            "Execution ID: 1001",
            "Project: proj_a",
            "Session: 01",
            "Status: FAILED",
            "Execution time: 2026-10-01T10:00:00",
            "Subjects: 001,002",
            "Tasks: recon",
            "Total jobs: 2",
            "Error: scheduler down",
            "-" * 40,
        ]

    def test_execution_filters_parse_from_the_command_line(self, tmp_path):
        db = str(tmp_path / "jobs.db")
        self._insert(db, "pipeline_executions", [self.FAILED_RUN, self.BARE_RUN])
        lines = self._cli("query_pipeline_executions", "--project-name", "proj_a", "--session", "01",
                          "--status", "FAILED", "--db-path", db)
        assert [l for l in lines if l.startswith("Execution ID:")] == ["Execution ID: 1001"]

    @pytest.mark.parametrize("args, shown", [((), 10), (("--limit", "2"), 2)])
    def test_execution_limit(self, tmp_path, args, shown):
        db = str(tmp_path / "jobs.db")
        self._insert(db, "pipeline_executions", [{**self.BARE_RUN, "execution_id": i,
                                                  "execution_time": f"2026-10-01T10:{i:02d}:00"} for i in range(11)])
        lines = self._cli("query_pipeline_executions", *args, "--db-path", db)
        assert len([l for l in lines if l.startswith("Execution ID:")]) == shown

    def test_no_executions(self, tmp_path):
        db = str(tmp_path / "jobs.db")
        self._insert(db, "pipeline_executions", [])
        assert self._cli("query_pipeline_executions", "--db-path", db) == ["No matching records found"]


# ---------------------------------------------------------------------------
# Input fingerprints
# ---------------------------------------------------------------------------

class TestInputPatterns:

    def test_placeholders_and_job_variables_are_filled(self, monkeypatch):
        monkeypatch.setenv("STIMULUS_DIR", "/stim")
        assert expand_patterns(["$STIMULUS_DIR/{prefix}{subject}/ses-{session}"],
                                     ["001"], "sub-", "01") == ["/stim/sub-001/ses-01"]

    def test_braced_variable_is_not_taken_for_a_placeholder(self, monkeypatch):
        monkeypatch.setenv("STIMULUS_DIR", "/stim")
        assert expand_patterns(["${STIMULUS_DIR}/{subject}"], ["001"]) == ["/stim/001"]

    def test_group_job_gets_one_pattern_per_subject(self):
        assert expand_patterns(["{prefix}{subject}", "*.json"], ["001", "002"], "sub-") == [
            "sub-001", "sub-002", "*.json"]

    def test_unset_variable_is_left_as_written(self, monkeypatch):
        monkeypatch.delenv("NM_TEST_UNSET", raising=False)
        assert expand_patterns(["$NM_TEST_UNSET/x"], ["001"]) == ["$NM_TEST_UNSET/x"]

    def test_repeated_patterns_are_kept_once(self):
        assert expand_patterns(["{prefix}{subject}", "sub-001"], ["001"], "sub-") == ["sub-001"]


@pytest.fixture
def bids(tmp_path):
    root = tmp_path / "BIDS"
    files = {
        "sub-001/anat/sub-001_T1w.nii.gz": b"t1-001",
        "sub-001/func/sub-001_task-rest_bold.nii.gz": b"bold-001",
        "sub-002/anat/sub-002_T1w.nii.gz": b"t1-002",
        "dataset_description.json": b"{}",
        "task-rest_bold.json": b'{"RepetitionTime": 2}',
        "participants.tsv": b"participant_id\n",
    }
    for rel, content in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(content)
    return root


def _job_events(db_path, task="rest"):
    [log] = (Path(db_path).parent / "json" / task).glob("*.jsonl")
    return [json.loads(line) for line in log.read_text().splitlines() if line.strip()]


class TestInputFingerprint:

    @staticmethod
    def _start(tmp_path, bids, subject="001", **kwargs):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_job_start(subject, "rest", session="01", job_id="7_1", db_path=db_path,
                      input_dir=str(bids), prefix="sub-", **kwargs)
        return db_path

    @staticmethod
    def _paths(event):
        return {f["path"] for f in event["files"]}

    def test_start_record_stays_first(self, tmp_path, bids):
        events = _job_events(self._start(tmp_path, bids))
        assert [e["event"] for e in events] == ["start", "inputs"]

    def test_subject_folder_and_dataset_sidecars(self, tmp_path, bids):
        _start, inputs = _job_events(self._start(tmp_path, bids))
        expected = {"sub-001/anat/sub-001_T1w.nii.gz", "sub-001/func/sub-001_task-rest_bold.nii.gz",
                    "dataset_description.json", "task-rest_bold.json"}
        assert self._paths(inputs) == expected
        assert inputs["root"] == str(bids)
        assert inputs["n_files"] == 4
        assert inputs["total_bytes"] == sum((bids / p).stat().st_size for p in expected)

    def test_stat_fields_match_the_file(self, tmp_path, bids):
        _start, inputs = _job_events(self._start(tmp_path, bids))
        entry = next(f for f in inputs["files"] if f["path"] == "task-rest_bold.json")
        st = os.stat(bids / "task-rest_bold.json")
        assert entry == {"path": "task-rest_bold.json", "size": st.st_size, "mtime_ns": st.st_mtime_ns,
                         "ctime_ns": st.st_ctime_ns, "inode": st.st_ino,
                         "sha256": hashlib.sha256((bids / "task-rest_bold.json").read_bytes()).hexdigest()}
        assert inputs["mode"] == "stat+sha256"

    @pytest.mark.parametrize("size, hashed", [(999_999, True), (1_000_000, False)])
    def test_only_files_under_1_mb_are_hashed(self, tmp_path, bids, size, hashed):
        (bids / "sub-001" / "func" / "big.nii").write_bytes(b"x" * size)
        _start, inputs = _job_events(self._start(tmp_path, bids))
        entry = next(f for f in inputs["files"] if f["path"] == "sub-001/func/big.nii")
        assert ("sha256" in entry) is hashed

    def test_upstream_folders_replace_the_subject_folder(self, tmp_path):
        afni = tmp_path / "AFNI_derivatives"
        for rel in ("sub-001/emomatching_output/stats.HEAD", "sub-002/emomatching_output/stats.HEAD",
                    "sub-001/stopsignal_output/stats.HEAD", "sub-001/sswarp2/anat.nii", "notes.json"):
            (afni / rel).parent.mkdir(parents=True, exist_ok=True)
            (afni / rel).write_text("x")
        _start, inputs = _job_events(self._start(
            tmp_path, afni, subjects="001 002", input_patterns=json.dumps(["sub-{subject}/emomatching_output"])))
        assert self._paths(inputs) == {"sub-001/emomatching_output/stats.HEAD",
                                       "sub-002/emomatching_output/stats.HEAD"}

    def test_without_an_input_dir_nothing_is_recorded(self, tmp_path):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_job_start("001", "rest", job_id="7_1", db_path=db_path)
        assert [e["event"] for e in _job_events(db_path)] == ["start"]

    def test_group_job_covers_every_subject(self, tmp_path, bids):
        _start, inputs = _job_events(self._start(tmp_path, bids, subjects="001 002"))
        assert "sub-002/anat/sub-002_T1w.nii.gz" in self._paths(inputs)

    def test_no_input_file_at_all_is_a_warning(self, tmp_path, capsys):
        empty = tmp_path / "empty"
        empty.mkdir()
        self._start(tmp_path, empty)
        assert "WARNING: no input files found to record" in capsys.readouterr().err

    def test_extra_path_outside_the_input_dir(self, tmp_path, bids, monkeypatch):
        stim = tmp_path / "stimuli" / "sub-001"
        stim.mkdir(parents=True)
        (stim / "rest_onsets.1D").write_text("0 30 60\n")
        monkeypatch.setenv("STIMULUS_DIR", str(tmp_path / "stimuli"))
        _start, inputs = _job_events(self._start(
            tmp_path, bids, fingerprint_paths=json.dumps(["$STIMULUS_DIR/{prefix}{subject}"])))
        assert str(stim / "rest_onsets.1D") in self._paths(inputs)
        # recorded expanded: the variable is not set where the record is read later
        assert inputs["patterns"][-1] == str(tmp_path / "stimuli") + "/sub-001"

    def test_relative_extra_path_is_taken_from_the_input_dir(self, tmp_path, bids):
        raw = bids / "ses-01" / "sub-001"
        raw.mkdir(parents=True)
        (raw / "dicom.zip").write_bytes(b"zip")
        _start, inputs = _job_events(self._start(
            tmp_path, bids, fingerprint_paths=json.dumps(["ses-{session}/{prefix}{subject}"])))
        assert "ses-01/sub-001/dicom.zip" in self._paths(inputs)

    def test_missing_subject_folder_is_a_note_not_an_error(self, tmp_path, bids, capsys):
        _start, inputs = _job_events(self._start(tmp_path, bids, subject="009"))
        assert inputs["unmatched"] == ["sub-009"]
        assert self._paths(inputs) == {"dataset_description.json", "task-rest_bold.json"}
        assert "No files matched 1 pattern(s): sub-009" in capsys.readouterr().out

    def test_summary_line_goes_to_the_job_log(self, tmp_path, bids, capsys):
        self._start(tmp_path, bids)
        captured = capsys.readouterr()
        assert "Input fingerprint: 4 files" in captured.out
        assert "WARNING" not in captured.err

    def test_failure_is_recorded_and_the_job_goes_on(self, tmp_path, bids, monkeypatch, capsys):
        job_db = importlib.import_module("neuromaestro.pipeline.utils.job_db")

        def broken(*args, **kwargs):
            raise RuntimeError("disk on fire")

        monkeypatch.setattr(job_db, "fingerprint_inputs", broken)
        start, inputs = _job_events(self._start(tmp_path, bids))
        assert start["event"] == "start"
        assert inputs["error"] == "RuntimeError: disk on fire"
        assert inputs["files"] == []
        assert "WARNING: input fingerprint failed" in capsys.readouterr().err

    def test_unreadable_file_keeps_its_stat(self, tmp_path, bids, monkeypatch):
        job_db = importlib.import_module("neuromaestro.pipeline.utils.job_db")

        def denied(path):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(job_db, "file_sha256", denied)
        _start, inputs = _job_events(self._start(tmp_path, bids))
        entry = next(f for f in inputs["files"] if f["path"] == "dataset_description.json")
        assert entry["size"] == 2
        assert entry["error"] == "PermissionError: Permission denied"
        assert "sha256" not in entry

    @pytest.mark.skipif(sys.platform == "win32", reason="creating symlinks needs extra privileges on Windows")
    def test_broken_symlink_is_recorded_with_its_error(self, tmp_path, bids):
        (bids / "sub-001" / "anat" / "sub-001_T2w.nii.gz").symlink_to(tmp_path / "annex" / "missing")
        _start, inputs = _job_events(self._start(tmp_path, bids))
        entry = next(f for f in inputs["files"] if f["path"] == "sub-001/anat/sub-001_T2w.nii.gz")
        assert entry["error"].startswith("FileNotFoundError")

    def test_later_events_still_find_the_log(self, tmp_path, bids):
        db_path = self._start(tmp_path, bids)
        log_command_output("001", "rest", "fmriprep.sh", "fmriprep.sh 001",
                           session="01", job_id="7_1", db_path=db_path)
        log_job_end("001", "rest", "SUCCESS", session="01", job_id="7_1", db_path=db_path)
        assert [e["event"] for e in _job_events(db_path)] == ["start", "inputs", "command_output", "end"]

    def test_command_line_options_reach_the_fingerprint(self, tmp_path, bids, monkeypatch):
        # the wrapper reaches log_start through the command line
        from typer.testing import CliRunner
        from neuromaestro.pipeline.utils.job_db import app
        stim = tmp_path / "stim"
        stim.mkdir()
        (stim / "onsets.1D").write_text("1\n")
        monkeypatch.setenv("STIM", str(stim))
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        result = CliRunner().invoke(app, [
            "log_start", "001", "rest", "--session", "01", "--job-id", "7_1", "--db-path", db_path,
            "--input-dir", str(bids), "--prefix", "sub-", "--subjects", "001 002",
            "--fingerprint-paths", '["$STIM"]'])
        assert result.exit_code == 0, result.output
        _start, inputs = _job_events(db_path)
        assert {"sub-002/anat/sub-002_T1w.nii.gz", str(stim / "onsets.1D")} <= self._paths(inputs)

    def test_input_patterns_option_reaches_the_fingerprint(self, tmp_path, bids):
        from typer.testing import CliRunner
        from neuromaestro.pipeline.utils.job_db import app
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        result = CliRunner().invoke(app, [
            "log_start", "001", "rest", "--job-id", "7_1", "--db-path", db_path, "--input-dir", str(bids),
            "--prefix", "sub-", "--subjects", "001", "--input-patterns", '["{prefix}{subject}/anat"]'])
        assert result.exit_code == 0, result.output
        _start, inputs = _job_events(db_path)
        assert self._paths(inputs) == {"sub-001/anat/sub-001_T1w.nii.gz"}


# ---------------------------------------------------------------------------
# Output fingerprints
# ---------------------------------------------------------------------------

@pytest.fixture
def results(tmp_path):
    root = tmp_path / "out" / "fmriprep"
    files = {
        "sub-001/func/sub-001_bold.nii.gz": b"bold-001",
        "sub-001.html": b"<html>",
        "sub-0010.html": b"another subject",
        "sub-002/anat/sub-002_T1w.nii.gz": b"t1-002",
        "dataset_description.json": b"{}",
        "logs/CITATION.md": b"cite",
    }
    # dated after the job's start, as if the job had written them
    later = time.time() + 600
    for rel, content in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(content)
        os.utime(root / rel, (later, later))
    return root


def _subject_scope(root):
    return {"root": str(root), "patterns": ["sub-{subject}", "sub-{subject}[._]*"]}


class TestOutputFingerprint:

    @staticmethod
    def _run(tmp_path, scope, status="SUCCESS", **kwargs):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_job_start("001", "rest", session="01", job_id="7_1", db_path=db_path)
        log_job_end("001", "rest", status, session="01", job_id="7_1", db_path=db_path,
                    output_scope=None if scope is None else json.dumps(scope), **kwargs)
        return _job_events(db_path)

    @staticmethod
    def _paths(event):
        return {f["path"] for f in event["files"]}

    def test_outputs_come_before_the_end_record(self, tmp_path, results):
        events = self._run(tmp_path, _subject_scope(results))
        assert [e["event"] for e in events] == ["start", "outputs", "end"]

    def test_subject_scope_takes_the_subjects_entries_only(self, tmp_path, results):
        _start, outputs, _end = self._run(tmp_path, _subject_scope(results))
        assert self._paths(outputs) == {"sub-001/func/sub-001_bold.nii.gz", "sub-001.html"}
        assert outputs["root"] == str(results)
        assert outputs["patterns"] == ["sub-001", "sub-001[._]*"]

    def test_group_scope_leaves_the_subjects_entries_out(self, tmp_path, results):
        _start, outputs, _end = self._run(tmp_path, {"root": str(results), "patterns": ["*", "!sub-*"]},
                                          subjects="001 002")
        assert self._paths(outputs) == {"dataset_description.json", "logs/CITATION.md"}

    def test_files_older_than_the_job_are_counted_apart(self, tmp_path, results, capsys):
        os.utime(results / "sub-001.html", (946684800, 946684800))
        _start, outputs, _end = self._run(tmp_path, _subject_scope(results))
        assert (outputs["n_files"], outputs["n_written"]) == (2, 1)
        assert "1 written by this job" in capsys.readouterr().out

    def test_file_from_the_second_the_job_started_counts_as_written(self, tmp_path, results):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_job_start("001", "rest", session="01", job_id="7_1", db_path=db_path)
        started = int(datetime.fromisoformat(_job_events(db_path)[0]["timestamp"]).timestamp())
        for name in ("sub-001.html", "sub-001/func/sub-001_bold.nii.gz"):
            os.utime(results / name, (started, started))
        log_job_end("001", "rest", "SUCCESS", session="01", job_id="7_1", db_path=db_path,
                    output_scope=json.dumps(_subject_scope(results)))
        assert _job_events(db_path)[1]["n_written"] == 2

    def test_summary_line_goes_to_the_job_log(self, tmp_path, results, capsys):
        self._run(tmp_path, _subject_scope(results))
        out = capsys.readouterr().out
        assert "Output fingerprint: 2 files" in out
        assert "2 written by this job" in out

    def test_failed_job_records_no_outputs(self, tmp_path, results):
        events = self._run(tmp_path, _subject_scope(results), status="FAILED")
        assert [e["event"] for e in events] == ["start", "end"]

    def test_wrapper_without_a_scope_records_nothing(self, tmp_path, capsys):
        events = self._run(tmp_path, None)
        assert [e["event"] for e in events] == ["start", "end"]
        assert "Output fingerprint" not in capsys.readouterr().out

    def test_task_without_a_check_entry_says_why(self, tmp_path, capsys):
        events = self._run(tmp_path, {"skip": "no output check entry for this task"})
        assert [e["event"] for e in events] == ["start", "end"]
        assert "Output fingerprint: not recorded, no output check entry for this task" in capsys.readouterr().out

    def test_empty_scope_is_warned(self, tmp_path, capsys):
        (tmp_path / "empty").mkdir()
        _start, outputs, _end = self._run(tmp_path, _subject_scope(tmp_path / "empty"))
        assert outputs["n_files"] == 0
        assert "WARNING: no output files found" in capsys.readouterr().err

    def test_failure_is_recorded_and_the_end_record_written(self, tmp_path, results, monkeypatch, capsys):
        job_db = importlib.import_module("neuromaestro.pipeline.utils.job_db")

        def broken(*args, **kwargs):
            raise RuntimeError("disk on fire")

        monkeypatch.setattr(job_db, "fingerprint_outputs", broken)
        _start, outputs, end = self._run(tmp_path, _subject_scope(results))
        assert (outputs["error"], outputs["files"]) == ("RuntimeError: disk on fire", [])
        assert end["status"] == "SUCCESS"
        assert "WARNING: output fingerprint failed" in capsys.readouterr().err

    @pytest.mark.parametrize("scope", ["{not json", "[1, 2]"])
    def test_unreadable_scope_keeps_the_end_record(self, tmp_path, capsys, scope):
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_job_start("001", "rest", session="01", job_id="7_1", db_path=db_path)
        log_job_end("001", "rest", "SUCCESS", session="01", job_id="7_1", db_path=db_path,
                    output_scope=scope)
        assert [e["event"] for e in _job_events(db_path)] == ["start", "end"]
        assert "unreadable scope" in capsys.readouterr().err

    def test_command_line_options_reach_the_fingerprint(self, tmp_path, results):
        from typer.testing import CliRunner
        from neuromaestro.pipeline.utils.job_db import app
        db_path = str(tmp_path / "db" / "pipeline_jobs.db")
        log_job_start("002", "rest", session="01", job_id="7_2", db_path=db_path)
        result = CliRunner().invoke(app, [
            "log_end", "002", "rest", "SUCCESS", "--session", "01", "--job-id", "7_2", "--db-path", db_path,
            "--subjects", "002", "--output-scope", json.dumps(_subject_scope(results))])
        assert result.exit_code == 0, result.output
        _start, outputs, _end = _job_events(db_path)
        assert self._paths(outputs) == {"sub-002/anat/sub-002_T1w.nii.gz"}
