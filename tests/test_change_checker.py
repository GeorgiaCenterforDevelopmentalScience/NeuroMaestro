"""
test_change_checker.py

Tests for pipeline/utils/change_checker.py and the check-changes command:
  - classify: modified, metadata only, missing, unchanged, whole-second comparison
  - check_changes: latest successful job per subject, task and session, and per task and session
    for a group task, added files, jobs without a record, filters, a database from before fingerprints,
    output records next to input records
  - changed_input_counts: changed inputs per skipped subject or group run, as --resume asks for them
  - check-changes: summary, CSV, missing database
"""

import csv
import json
import os
import re
import sqlite3
from types import SimpleNamespace

import pytest

from neuromaestro.pipeline.utils import change_checker
from neuromaestro.pipeline.utils.change_checker import (
    CSV_FIELDS,
    ChangeReport,
    changed_input_counts,
    check_changes,
    classify,
    summary_lines,
)
from neuromaestro.pipeline.utils.job_db import ensure_table_exists, log_job_end, log_job_start
from neuromaestro.pipeline.utils.merge_logs_create_db import merge_json_to_db

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

NS = 10 ** 9
RECORDED = {"size": 10, "mtime_ns": 100 * NS + 5, "ctime_ns": 200 * NS + 5, "inode": "77"}


def _current(size=10, mtime_ns=100 * NS + 5, ctime_ns=200 * NS + 5, ino=77):
    return SimpleNamespace(st_size=size, st_mtime_ns=mtime_ns, st_ctime_ns=ctime_ns, st_ino=ino)


class TestClassify:

    def test_unchanged(self):
        assert classify(RECORDED, _current()) is None

    def test_size_change_is_modified(self):
        assert classify(RECORDED, _current(size=11)) == "modified"

    def test_mtime_in_another_second_is_modified(self):
        assert classify(RECORDED, _current(mtime_ns=101 * NS)) == "modified"

    def test_sub_second_difference_is_ignored(self):
        assert classify(RECORDED, _current(mtime_ns=100 * NS + 999, ctime_ns=200 * NS)) is None

    def test_only_ctime_is_metadata(self):
        assert classify(RECORDED, _current(ctime_ns=230 * NS)) == "metadata"

    def test_a_ctime_no_later_than_the_unchanged_mtime_is_not_a_change(self):
        recorded = {**RECORDED, "ctime_ns": 98 * NS}
        assert classify(recorded, _current(ctime_ns=100 * NS + 7)) is None
        assert classify(recorded, _current(ctime_ns=101 * NS)) == "metadata"
        assert classify(recorded, _current(ctime_ns=100 * NS, ino=78)) == "metadata"

    def test_only_inode_is_metadata(self):
        assert classify(RECORDED, _current(ino=78)) == "metadata"

    def test_gone_is_missing(self):
        assert classify(RECORDED, None) == "missing"

    def test_unreadable_when_recorded_and_still_gone(self):
        assert classify({"error": "FileNotFoundError: x"}, None) is None

    def test_unreadable_when_recorded_and_now_present(self):
        assert classify({"error": "FileNotFoundError: x"}, _current()) == "modified"


@pytest.fixture
def study(tmp_path):
    bids = tmp_path / "BIDS"
    for subject in ("001", "002"):
        anat = bids / f"sub-{subject}" / "anat"
        anat.mkdir(parents=True)
        (anat / f"sub-{subject}_T1w.nii.gz").write_bytes(b"t1-" + subject.encode())
    (bids / "dataset_description.json").write_text("{}")
    db = tmp_path / "work" / "database" / "pipeline_jobs.db"
    return SimpleNamespace(bids=bids, db=db, t1=bids / "sub-001" / "anat" / "sub-001_T1w.nii.gz")


def _run(study, subject="001", task="rest_preprocess", job_id=None, status="SUCCESS", subjects=None):
    common = dict(session="01", job_id=job_id or f"{task}_{subject}", db_path=str(study.db))
    log_job_start(subject, task, input_dir=str(study.bids), prefix="sub-", subjects=subjects, **common)
    log_job_end(subject, task, status, **common)


def _merge(study):
    merge_json_to_db(str(study.db.parent / "json"), str(study.db))


def _start_at(study, hours):
    conn = sqlite3.connect(study.db)
    for job_id, hour in hours.items():
        conn.execute("UPDATE job_status SET start_time = ? WHERE job_id = ?", (f"2026-11-30T{hour}:00:00", job_id))
    conn.commit()
    conn.close()


def _changes(study, **filters):
    report = check_changes(str(study.db), **filters)
    return report, {(r["subject"], r["change"], os.path.basename(r["path"])) for r in report.rows}


def _old_database(path):
    conn = sqlite3.connect(path)
    ensure_table_exists(conn, "job_status")
    conn.close()


@pytest.fixture
def no_stat_after_prefetch(monkeypatch):
    """Fails the test if the comparison stats a file the parallel prefetch left out."""
    real = change_checker._prefetch

    def prefetch_then_forbid(*args):
        caches = real(*args)

        def forbidden(path):
            raise AssertionError(f"stat after the prefetch: {path}")
        monkeypatch.setattr(change_checker, "_stat_or_none", forbidden)
        return caches
    monkeypatch.setattr(change_checker, "_prefetch", prefetch_then_forbid)


class TestCheckInputChanges:

    def test_unchanged_inputs_report_nothing(self, study):
        _run(study)
        _merge(study)
        report, changes = _changes(study)
        assert (report.checked, changes) == (1, set())

    def test_rewritten_file_is_modified(self, study):
        _run(study)
        _merge(study)
        study.t1.write_bytes(b"re-converted")
        assert _changes(study)[1] == {("001", "modified", "sub-001_T1w.nii.gz")}

    def test_deleted_file_is_missing(self, study):
        _run(study)
        _merge(study)
        study.t1.unlink()
        assert _changes(study)[1] == {("001", "missing", "sub-001_T1w.nii.gz")}

    def test_new_file_in_the_subject_folder_is_added(self, study):
        _run(study)
        _merge(study)
        (study.t1.parent / "sub-001_T2w.nii.gz").write_bytes(b"t2")
        assert _changes(study)[1] == {("001", "added", "sub-001_T2w.nii.gz")}

    def test_every_file_compared_was_stat_ed_by_the_prefetch(self, study, no_stat_after_prefetch):
        _run(study, "001")
        _run(study, "002")
        _merge(study)
        study.t1.write_bytes(b"re-converted")
        (study.bids / "sub-002" / "anat" / "sub-002_T1w.nii.gz").unlink()
        (study.t1.parent / "sub-001_T2w.nii.gz").write_bytes(b"t2")
        assert _changes(study)[1] == {("001", "modified", "sub-001_T1w.nii.gz"),
                                      ("002", "missing", "sub-002_T1w.nii.gz"),
                                      ("001", "added", "sub-001_T2w.nii.gz")}

    def test_new_dataset_sidecar_concerns_every_job(self, study):
        _run(study, "001")
        _run(study, "002")
        _merge(study)
        (study.bids / "task-rest_bold.json").write_text("{}")
        assert _changes(study)[1] == {("001", "added", "task-rest_bold.json"),
                                      ("002", "added", "task-rest_bold.json")}

    @staticmethod
    def _replace_keeping_timestamps(path, content):
        # what rsync -a does: a new file renamed over the old one, its timestamps copied
        st = path.stat()
        replacement = path.with_name("replacement.tmp")
        replacement.write_bytes(content)
        os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(replacement, path)

    def test_small_file_replaced_with_other_content_is_modified(self, study):
        _run(study)
        _merge(study)
        self._replace_keeping_timestamps(study.t1, b"t1-XYZ")
        assert _changes(study)[1] == {("001", "modified", "sub-001_T1w.nii.gz")}

    def test_small_file_replaced_with_the_same_content_is_unchanged(self, study):
        _run(study)
        _merge(study)
        self._replace_keeping_timestamps(study.t1, study.t1.read_bytes())
        assert _changes(study)[1] == set()

    def test_small_file_that_cannot_be_read_again_stays_metadata(self, study, monkeypatch):
        _run(study)
        _merge(study)
        self._replace_keeping_timestamps(study.t1, b"t1-XYZ")

        def denied(path):
            raise PermissionError(13, "Permission denied", path)
        monkeypatch.setattr(change_checker, "file_sha256", denied)
        assert _changes(study)[1] == {("001", "metadata", "sub-001_T1w.nii.gz")}

    def test_large_file_replaced_keeping_timestamps_is_metadata(self, study):
        big = study.t1.with_name("sub-001_dwi.nii.gz")
        big.write_bytes(b"x" * 1_000_000)
        _run(study)
        _merge(study)
        self._replace_keeping_timestamps(big, b"y" * 1_000_000)
        assert _changes(study)[1] == {("001", "metadata", "sub-001_dwi.nii.gz")}

    def test_only_the_latest_successful_run_counts(self, study):
        _run(study, job_id="7001_1")
        study.t1.write_bytes(b"version two")
        _run(study, job_id="7002_1")
        study.t1.write_bytes(b"version three!")
        _run(study, job_id="7003_1", status="FAILED")
        _merge(study)
        _start_at(study, {"7001_1": 10, "7002_1": 11, "7003_1": 12})
        report, changes = _changes(study)
        assert report.checked == 1
        assert {r["job_id"] for r in report.rows} == {"7002_1"}
        assert changes == {("001", "modified", "sub-001_T1w.nii.gz")}

    @staticmethod
    def _two_group_runs(study):
        # a group job is logged under its first subject, and the second run leaves 001 out
        _run(study, "001", task="mriqc_post", job_id="5001", subjects="001 002")
        _run(study, "002", task="mriqc_post", job_id="5002", subjects="002")
        _merge(study)
        _start_at(study, {"5001": 10, "5002": 11})

    def test_a_group_task_counts_only_its_latest_run_whichever_subject_it_starts_with(self, study):
        self._two_group_runs(study)
        study.t1.write_bytes(b"re-converted")
        (study.bids / "dataset_description.json").write_text('{"Name": "x"}')
        report, changes = _changes(study)
        assert report.checked == 1
        assert {r["job_id"] for r in report.rows} == {"5002"}
        assert changes == {("GROUP", "modified", "dataset_description.json")}

    def test_subject_filter_does_not_bring_back_a_replaced_group_run(self, study):
        self._two_group_runs(study)
        study.t1.write_bytes(b"re-converted")
        report, changes = _changes(study, subjects=["001"])
        assert (report.checked, changes) == (0, set())

    def test_subject_filter_matches_a_group_run_by_its_first_subject(self, study):
        self._two_group_runs(study)
        (study.bids / "dataset_description.json").write_text('{"Name": "x"}')
        report, changes = _changes(study, subjects=["002"])
        assert changes == {("GROUP", "modified", "dataset_description.json")}

    @pytest.mark.parametrize("job_id, group", [("5001", True), ("5000_3", False), ("1234[3].pbs01", False),
                                               ("1234.pbs01", True), ("", False), (None, False)])
    def test_group_jobs_are_told_apart_by_their_scheduler_id(self, job_id, group):
        assert change_checker._is_group_job(job_id) is group

    def test_jobs_without_a_record_are_counted(self, study):
        common = dict(session="01", job_id="old", db_path=str(study.db))
        log_job_start("001", "rest_preprocess", **common)
        log_job_end("001", "rest_preprocess", "SUCCESS", **common)
        _merge(study)
        report, changes = _changes(study)
        assert (report.checked, len(report.unrecorded), changes) == (0, 1, set())

    def test_filters(self, study):
        _run(study, "001")
        _run(study, "002")
        _run(study, "002", task="rest_post")
        _merge(study)
        (study.bids / "dataset_description.json").write_text('{"Name": "x"}')
        report, changes = _changes(study, tasks=["rest_preprocess"], subjects=["002"], sessions=["01"])
        assert report.checked == 1
        assert changes == {("002", "modified", "dataset_description.json")}

    def test_database_from_before_fingerprints_is_left_alone(self, tmp_path):
        db = tmp_path / "old.db"
        _old_database(db)
        assert check_changes(str(db)).has_records is False
        conn = sqlite3.connect(db)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn.close()
        assert "job_file_sets" not in tables


class TestOutputChanges:

    @pytest.fixture
    def out(self, study):
        root = study.db.parent.parent.parent / "out"
        (root / "sub-001").mkdir(parents=True)
        (root / "sub-001" / "result.nii.gz").write_bytes(b"result")
        (root / "sub-001.html").write_text("<html>")
        return root

    @staticmethod
    def _run(study, out, with_inputs=True):
        common = dict(session="01", job_id="post_001", db_path=str(study.db))
        log_job_start("001", "rest_post", input_dir=str(study.bids) if with_inputs else None,
                      prefix="sub-", **common)
        scope = {"root": str(out), "patterns": ["sub-{subject}", "sub-{subject}[._]*"]}
        log_job_end("001", "rest_post", "SUCCESS", subjects="001", output_scope=json.dumps(scope), **common)
        _merge(study)

    @staticmethod
    def _roles(report):
        return {(r["role"], r["change"], os.path.basename(r["path"])) for r in report.rows}

    def test_untouched_outputs_report_nothing(self, study, out):
        self._run(study, out)
        report = check_changes(str(study.db))
        assert (report.checked, report.rows) == (1, [])

    def test_deleted_and_added_outputs(self, study, out):
        self._run(study, out)
        (out / "sub-001" / "result.nii.gz").unlink()
        (out / "sub-001" / "extra.tsv").write_text("x")
        assert self._roles(check_changes(str(study.db))) == {
            ("output", "missing", "result.nii.gz"), ("output", "added", "extra.tsv")}

    def test_input_and_output_changes_of_one_job_are_told_apart(self, study, out):
        self._run(study, out)
        study.t1.write_bytes(b"re-converted")
        (out / "sub-001.html").write_text("<html>edited by hand</html>")
        report = check_changes(str(study.db))
        assert self._roles(report) == {("input", "modified", "sub-001_T1w.nii.gz"),
                                       ("output", "modified", "sub-001.html")}
        assert "  rest_post  001  session 01: input modified 1, output modified 1" in summary_lines(report)

    def test_output_files_are_stat_ed_by_the_prefetch(self, study, out, no_stat_after_prefetch):
        self._run(study, out)
        (out / "sub-001" / "result.nii.gz").unlink()
        (out / "sub-001" / "extra.tsv").write_text("x")
        assert self._roles(check_changes(str(study.db))) == {
            ("output", "missing", "result.nii.gz"), ("output", "added", "extra.tsv")}

    def test_job_with_only_an_output_record_is_checked(self, study, out):
        self._run(study, out, with_inputs=False)
        (out / "sub-001.html").unlink()
        report = check_changes(str(study.db))
        assert (report.checked, len(report.unrecorded)) == (1, 0)
        assert self._roles(report) == {("output", "missing", "sub-001.html")}


class TestChangedInputCounts:
    """What --resume asks for the subjects it skips."""

    def test_changed_files_are_counted_per_subject(self, study):
        _run(study, "001")
        _run(study, "002")
        _merge(study)
        study.t1.write_bytes(b"re-converted")
        (study.bids / "dataset_description.json").write_text('{"Name": "x"}')
        assert changed_input_counts(str(study.db), "rest_preprocess", "01") == {"001": 2, "002": 1}

    def test_every_input_compared_was_stat_ed_by_the_prefetch(self, study, no_stat_after_prefetch):
        _run(study, "001")
        _run(study, "002")
        _merge(study)
        study.t1.write_bytes(b"re-converted")
        (study.bids / "sub-002" / "anat" / "sub-002_T1w.nii.gz").unlink()
        assert changed_input_counts(str(study.db), "rest_preprocess", "01") == {"001": 1, "002": 1}

    def test_added_files_are_left_out(self, study):
        _run(study)
        _merge(study)
        later_session = study.bids / "sub-001" / "ses-02" / "anat"
        later_session.mkdir(parents=True)
        (later_session / "sub-001_ses-02_T1w.nii.gz").write_bytes(b"t1")
        (study.bids / "task-rest_bold.json").write_text("{}")
        assert changed_input_counts(str(study.db), "rest_preprocess", "01") == {}
        assert {row["change"] for row in check_changes(str(study.db)).rows} == {"added"}

    def test_missing_files_count(self, study):
        _run(study)
        _merge(study)
        study.t1.unlink()
        assert changed_input_counts(str(study.db), "rest_preprocess", "01") == {"001": 1}

    def test_metadata_only_changes_are_left_out(self, study):
        big = study.t1.with_name("sub-001_dwi.nii.gz")
        big.write_bytes(b"x" * 1_000_000)
        _run(study)
        _merge(study)
        TestCheckInputChanges._replace_keeping_timestamps(big, b"y" * 1_000_000)
        assert changed_input_counts(str(study.db), "rest_preprocess", "01") == {}

    def test_only_the_named_task_session_and_subjects(self, study):
        _run(study, "001")
        _run(study, "002")
        _run(study, "001", task="rest_post")
        _merge(study)
        (study.bids / "dataset_description.json").write_text('{"Name": "x"}')
        assert changed_input_counts(str(study.db), "rest_preprocess", "01", ["002"]) == {"002": 1}
        assert changed_input_counts(str(study.db), "rest_post", "01") == {"001": 1}
        assert changed_input_counts(str(study.db), "rest_preprocess", "02") == {}

    def test_only_the_latest_successful_run_counts(self, study):
        _run(study, job_id="7001_1")
        study.t1.write_bytes(b"version two")
        _run(study, job_id="7002_1")
        _merge(study)
        _start_at(study, {"7001_1": 10, "7002_1": 11})
        assert changed_input_counts(str(study.db), "rest_preprocess", "01") == {}

    def test_a_group_run_is_counted_under_none(self, study):
        _run(study, "001", task="mriqc_post", job_id="5001", subjects="001 002")
        _merge(study)
        study.t1.write_bytes(b"re-converted")
        assert changed_input_counts(str(study.db), "mriqc_post", "01") == {None: 1}

    def test_changed_outputs_are_not_counted(self, study):
        out = study.db.parent.parent.parent / "out"
        (out / "sub-001").mkdir(parents=True)
        (out / "sub-001" / "result.nii.gz").write_bytes(b"result")
        TestOutputChanges._run(study, out)
        (out / "sub-001" / "result.nii.gz").unlink()
        assert changed_input_counts(str(study.db), "rest_post", "01") == {}

    def test_database_from_before_fingerprints_has_nothing_to_count(self, tmp_path):
        db = tmp_path / "old.db"
        _old_database(db)
        assert changed_input_counts(str(db), "rest_preprocess", "01") == {}


class TestSummary:

    def test_long_lists_are_cut_in_the_terminal(self):
        rows = [{"task": "t", "subject": f"{i:03d}", "session": "01", "role": "input", "change": "modified"}
                for i in range(5)]
        lines = summary_lines(ChangeReport(has_records=True, checked=5, rows=rows), max_jobs=2)
        assert lines[-1] == "  ... and 3 more, see the CSV"

    def test_metadata_changes_are_explained(self):
        rows = [{"task": "t", "subject": "001", "session": "01", "role": "input", "change": "metadata"}]
        lines = summary_lines(ChangeReport(has_records=True, checked=1, rows=rows))
        assert lines[-1].startswith("'metadata' means only the change time or inode of a file of 1 MB or more")


class TestCheckChangesCommand:

    @staticmethod
    def _invoke(*args):
        from typer.testing import CliRunner
        from neuromaestro.pipeline.core import app
        result = CliRunner().invoke(app, ["check-changes", *args])
        return result, _ANSI.sub("", result.output)

    def test_summary_and_csv(self, study):
        _run(study)
        _merge(study)
        study.t1.unlink()
        out_csv = study.db.parent / "changes.csv"
        result, output = self._invoke("--db-path", str(study.db), "--output", str(out_csv))
        assert result.exit_code == 0, output
        assert "Files changed since the job ran: 1 job(s)" in output
        assert "rest_preprocess  001  session 01: input missing 1" in output
        with open(out_csv, newline="", encoding="utf-8") as f:
            [row] = list(csv.DictReader(f))
        assert (row["subject"], row["role"], row["change"], row["current_size"]) == ("001", "input", "missing", "")

    def test_default_csv_lands_next_to_the_database(self, study):
        _run(study)
        _merge(study)
        result, output = self._invoke("--db-path", str(study.db))
        assert result.exit_code == 0, output
        assert "No changes found." in output
        [csv_file] = study.db.parent.glob("file_changes_*.csv")
        assert csv_file.read_text(encoding="utf-8").splitlines() == [",".join(CSV_FIELDS)]

    def test_missing_database_is_an_error(self, tmp_path):
        result, output = self._invoke("--db-path", str(tmp_path / "nope.db"))
        assert result.exit_code == 1
        assert "no database at" in output

    def test_database_without_fingerprints_says_so(self, tmp_path):
        db = tmp_path / "old.db"
        _old_database(db)
        result, output = self._invoke("--db-path", str(db))
        assert result.exit_code == 0, output
        assert "holds no file fingerprints yet" in output
