"""Assignment sheets, the gradebook, and converting older workbooks."""

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import openpyxl

from courseutils import CourseManager
from courseutils.errors import CourseDataError
from courseutils.models import (
    Grade, GradeOperation, Question, QuestionScore, Submission)
from courseutils.workbook import WorkbookError, migrate_workbook

V5_WORKBOOK = Path(__file__).parent / "fixtures" / "workbook_v5.xlsx"


class SheetTestCase(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.path = Path(self.tempdir.name) / "data.xlsx"

    def course(self):
        cm = CourseManager(1, self.path)
        self.addCleanup(cm.close)
        return cm

    def read(self, sheet):
        """Return the rows of a sheet as dictionaries."""
        ws = openpyxl.load_workbook(self.path)[sheet]
        header, *rows = ws.iter_rows(values_only=True)
        return [dict(zip(header, row)) for row in rows]

    def edit(self, sheet, cells):
        """Set cells by row number and column name; new columns are added."""
        wb = openpyxl.load_workbook(self.path)
        ws = wb[sheet]
        for row, name, value in cells:
            header = [cell.value for cell in ws[1]]
            if name not in header:
                ws.cell(1, len(header) + 1).value = name
                header.append(name)
            ws.cell(row, header.index(name) + 1).value = value
        wb.save(self.path)


class AssignmentSheetTests(SheetTestCase):
    def setUp(self):
        super().setUp()
        with CourseManager(1, self.path) as cm:
            cm.db_conn.executescript("""
                INSERT INTO students VALUES
                  ('s1', 1, 'A', 'S One', 's1@example.edu', NULL, NULL, 'enrolled'),
                  ('s2', 2, 'B', 'S Two', 's2@example.edu', NULL, NULL, 'enrolled'),
                  ('s3', 3, 'C', 'S Three', 's3@example.edu', NULL, NULL, 'dropped');
                INSERT INTO assignments (id, type) VALUES ('hw3', 'homework');
                INSERT INTO questions VALUES ('hw3', '2', 2, NULL, 5),
                                             ('hw3', '1.1', 1, 'Setup', 5);
            """)

    def test_layout(self):
        self.assertEqual(self.read("hw3"), [
            {"email": f"{sid}@example.edu", "name": name, "sid": sid,
             **dict.fromkeys([
                 "grade", "grade_comments", "excused", "score", "status",
                 "lateness", "submitted", "last_updated",
                 "1.1", "1.1 comments", "2", "2 comments"])}
            for sid, name in (("s1", "S One"), ("s2", "S Two"))
        ])
        ws = openpyxl.load_workbook(self.path)["hw3"]
        self.assertEqual(
            [cell.value for cell in ws[1]][3:],
            ["grade", "grade_comments", "excused", "score", "status",
             "lateness", "submitted", "last_updated",
             "1.1", "1.1 comments", "2", "2 comments"])
        self.assertIn("Setup\nmax 5", ws["L1"].comment.text)
        [table] = ws.tables
        # hw3 is a cell reference, so Excel would not accept it
        self.assertEqual(table, "scores1_hw3")
        # nothing typed: no submissions
        self.assertEqual(self.course().get_rows(Submission), [])

    def test_scores_typed_by_hand(self):
        self.edit("hw3", [
            (2, "score", 8), (2, "1.1", 5), (2, "2 comments", "no units"),
            (2, "note", "asked for a regrade"),
            (3, "lateness", "1:00:00"),
            # a new row with only an email
            (4, "email", " S3@example.edu "), (4, "score", 0), (4, "status", "Missing"),
        ])

        with CourseManager(1, self.path) as cm:
            cm.build_grades()
            self.assertEqual(
                [(s.sid, s.total_score, s.status) for s in cm.get_rows(Submission)],
                [("s1", 8, "Graded"), ("s2", None, "Ungraded"), ("s3", 0, "Missing")])
            self.assertEqual(cm.get_rows(QuestionScore), [
                ("s1", "hw3", "1.1", 5, None), ("s1", "hw3", "2", None, "no units")])
            before = cm.get_rows(Submission), cm.get_rows(Grade)

        rows = self.read("hw3")
        self.assertEqual(
            {name: rows[0][name] for name in
             ("grade", "grade_comments", "excused", "note")},
            {"grade": 8, "excused": 0, "note": "asked for a regrade",
             "grade_comments": "Q1.1 (Setup): 5/5\nQ2: -/5\n  no units"})
        self.assertEqual((rows[2]["sid"], rows[2]["name"]), ("s3", "S Three"))
        self.assertTrue(rows[0]["last_updated"])
        cm = self.course()
        self.assertEqual((cm.get_rows(Submission), cm.get_rows(Grade)), before)
        self.assertEqual(
            [(row["sid"], row["hw3"]) for row in self.read("gradebook")],
            [("s1", 8), ("s2", None)])

    def test_new_questions_get_columns(self):
        with CourseManager(1, self.path) as cm:
            cm.import_scores(
                "hw3", [{"student": "s1", "score": 1, "questions": {"3": 1}}],
                questions={"1.1": 5, "3": 1})

        row = self.read("hw3")[0]
        self.assertNotIn("2", row)
        self.assertNotIn(None, row)
        self.assertEqual((row["3"], row["3 comments"]), (1, None))

    def test_mistakes_name_the_row(self):
        self.edit("hw3", [
            (2, "sid", "s2"),  # still has the email of s1
            (3, "lateness", "a day"),
            (4, "email", "x@example.edu"),
            (5, "sid", "s2"), (5, "score", "A+"),
        ])
        with self.assertRaises(WorkbookError) as raised:
            self.course()
        message = str(raised.exception)
        for expected in (
            "hw3 row 2: sid 's2' and email 's1@example.edu' belong to different",
            "hw3 row 3: lateness must look like 26:00:00",
            "hw3 row 4: email 'x@example.edu' not found in students",
            "hw3!G5 (score): expected a number, found 'A+'",
            "hw3 row 5: student 's2' is already in row 3",
        ):
            self.assertIn(expected, message)

    def test_changed_email_is_refreshed(self):
        with CourseManager(1, self.path) as cm:
            cm.import_scores("hw3", [{"student": "s1", "score": 1}])
            cm.add_operation("s1", "hw3", "drop", 5, {})
        self.edit("students", [(2, "email", "new@example.edu")])

        with CourseManager(1, self.path) as cm:
            self.assertEqual(len(cm.get_rows(Submission)), 1)
        self.assertEqual(self.read("hw3")[0]["email"], "new@example.edu")
        self.assertEqual(
            self.read("grade_operations")[0]["email"], "new@example.edu")

    def test_operation_by_email(self):
        self.edit("grade_operations", [
            (2, "email", "s2@example.edu"), (2, "assignment_id", "hw3"),
            (2, "type", "drop"), (2, "priority", 5)])

        [operation] = self.course().get_rows(GradeOperation)
        self.assertEqual(operation.sid, "s2")

    def test_sheets_follow_the_assignments(self):
        wb = openpyxl.load_workbook(self.path)
        wb.create_sheet("quiz1")["A1"] = "my own"
        wb.save(self.path)
        with CourseManager(1, self.path) as cm:
            cm.db_conn.execute("DELETE FROM assignments")
            cm.db_conn.execute(
                "INSERT INTO assignments (id, type) VALUES ('quiz1', 'quiz')")
            with self.assertWarnsRegex(UserWarning, r"renamed to 'quiz1 \(old\)'"):
                cm.save()

        wb = openpyxl.load_workbook(self.path)
        self.assertNotIn("hw3", wb.sheetnames)
        self.assertEqual(wb["quiz1 (old)"]["A1"].value, "my own")
        self.assertEqual(wb["quiz1"]["A1"].value, "email")

        # renamed in the assignments sheet only
        self.edit("assignments", [(2, "id", "quiz2")])
        with self.assertWarnsRegex(UserWarning, "rename the sheet too"):
            self.course()

    def test_unusable_assignment_ids(self):
        for id, message in (
            ("students", "name of another sheet"), ("a/b", "must not contain"),
            ("x" * 32, "31 characters"),
        ):
            self.edit("assignments", [(2, "id", id)])
            with self.subTest(id), self.assertRaisesRegex(WorkbookError, message):
                self.course()


class MigrateWorkbookTests(SheetTestCase):
    def setUp(self):
        super().setUp()
        shutil.copy(V5_WORKBOOK, self.path)

    def test_migrate(self):
        original = self.path.read_bytes()
        with self.assertRaisesRegex(WorkbookError, "run `course migrate`"):
            self.course()

        result = migrate_workbook(self.path)

        self.assertEqual(result.backup, self.path.with_name("data.v5.xlsx"))
        self.assertEqual(result.backup.read_bytes(), original)
        self.assertEqual(
            result.counts, {"assignments": 2, "submissions": 4, "grades": 4})
        self.assertEqual(result.dropped, [
            "1 rubric items", "1 applied rubric items",
            "1 question scores of students without a submission",
            "columns you added to rubric_items: why"])
        self.assertEqual(
            sorted(p.name for p in self.path.parent.iterdir()),
            ["data.v5.xlsx", "data.xlsx"])

        self.assertEqual(openpyxl.load_workbook(self.path).sheetnames, [
            "sections", "lab_sections", "students", "assignments",
            "assignment_groups", "grade_operations", "uploaded_grades",
            "My notes", "questions", "gradebook", "quiz1", "hw1"])
        cm = self.course()
        self.assertEqual(sorted(cm.get_rows(Submission)), [
            ("00123", "hw1", 17, "Graded", "2026-09-24 11:59:00 -0400",
             "12:00:00", "2026-10-01T10:00:00"),
            ("00123", "quiz1", 0, "Missing", "", "", "2026-10-01T10:00:00"),
            ("s2", "hw1", None, "Ungraded", "2026-09-23 10:00:00 -0400",
             "0:00:00", "2026-10-01T10:00:00"),
            ("s2", "quiz1", 7.25, "Graded", "", "0:00:00", "2026-10-01T10:00:00"),
        ])
        self.assertEqual([q[1:3] for q in cm.get_rows(Question)],
                         [("1.1", 1), ("2", 2), ("10", 3)])
        self.assertEqual(sorted(cm.get_rows(QuestionScore)), [
            ("00123", "hw1", "1.1", 9.5, "=5 points\nline two"),
            ("00123", "hw1", "2", 7.5, None)])
        # building again changes nothing, so nothing is uploaded again
        from courseutils.policy import DropPolicy
        before = sorted(cm.get_rows(Grade))
        self.assertEqual(before[0].comments, (
            "Q1.1 (Setup): 9.5/10\n  =5 points\n  line two\n"
            "Q2: 7.5/10\nQ10 (Essay): -/5"))
        cm.register_policies([DropPolicy(cm, "drops", 5)])
        cm.build_grades()
        self.assertEqual(sorted(cm.get_rows(Grade)), before)
        # columns added to submissions move to the assignment's sheet
        self.assertIn("emailed me", [row.get("notes") for row in self.read("hw1")])

        self.assertIsNone(migrate_workbook(self.path).backup)

    def test_nothing_changes_if_the_result_is_different(self):
        original = self.path.read_bytes()
        with patch("courseutils.workbook._migrated_scores", return_value={
            "submissions": [], "grades": [], "question_scores": [],
            "grade_operations": [],
        }), self.assertRaisesRegex(WorkbookError, "submissions would change"):
            migrate_workbook(self.path)

        self.edit("assignments", [(2, "id", "a/b")])
        edited = self.path.read_bytes()
        with self.assertRaises(CourseDataError):
            migrate_workbook(self.path)
        self.assertNotEqual(original, edited)
        self.assertEqual(self.path.read_bytes(), edited)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
