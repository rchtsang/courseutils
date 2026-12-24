import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import openpyxl

from courseutils import CourseManager
from courseutils.models import Assignment, Grade, Student, Submission
from courseutils.policy import DropPolicy
from courseutils.workbook import (
    ASSIGNMENT_TABLES,
    GENERATED_TABLES,
    TABLE_ORDER,
    WorkbookConflictError,
    WorkbookError,
    WorkbookSaveError,
    convert_sqlite,
)


V1_SCHEMA = Path(__file__).parent / "fixtures" / "schema_v1.sql"


def populate(conn):
    conn.executescript("""
        INSERT INTO sections VALUES (1, 'A01', 'MWF 10:00', 'Room 1');
        INSERT INTO lab_sections VALUES (1, 'L01', 'Tu 14:00', 'Lab 1');
        INSERT INTO students VALUES
          ('00123', 1, 'One, S', 'S One', 's1@example.edu', 1, 1, 'enrolled'),
          ('s2', 2, 'Two, S', 'S Two', 's2@example.edu', NULL, NULL, 'audit');
        INSERT INTO assignments VALUES
          ('quiz1', 11, NULL, 'Quiz 1', 'quiz', 10, NULL, NULL),
          ('hw1', 12, 99, 'Homework 1', 'homework', NULL,
           '2026-09-23 23:59', NULL);
        INSERT INTO assignment_groups VALUES ('quiz', 21, 0.25);
        INSERT INTO submissions VALUES
          ('00123', 'quiz1', 7, 'Graded', '2026-01-01', '36:00:00', 'x'),
          ('s2', 'quiz1', NULL, 'Ungraded', '', '0:00:00', 'x');
        INSERT INTO questions VALUES ('quiz1', '1', 1, 'Short', 10);
        INSERT INTO question_scores VALUES
          ('00123', 'quiz1', '1', 7, '=5 points' || char(10) || 'line two');
        INSERT INTO grade_operations
          (sid, assignment_id, type, priority, parameters, policy)
        VALUES ('s2', 'quiz1', 'drop', 5, '{"reason": "medical"}', NULL);
    """)


def dump(conn):
    return {
        table: sorted(
            tuple(row) for row in conn.execute(f"SELECT * FROM {table}"))
        for table in (*TABLE_ORDER, *ASSIGNMENT_TABLES)
    }


class WorkbookTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.path = self.root / "course.xlsx"

    def tearDown(self):
        self.tempdir.cleanup()

    def course(self):
        return CourseManager(1, self.path, root=self.root)

    def create(self):
        with self.course() as cm:
            populate(cm.db_conn)
            # one generated drop; s2's drop is a manual operation
            cm.register_policies([DropPolicy(cm, 'drop', 5, ['00123'], ['quiz1'])])
            cm.build_grades()
            return dump(cm.db_conn)

    def edit(self, fn):
        """Edit the workbook file with openpyxl, as a person in Excel would."""
        wb = openpyxl.load_workbook(self.path)
        fn(wb)
        wb.save(self.path)

    def header(self, ws):
        return [cell.value for cell in ws[1] if cell.value is not None]

    def test_rejects_sqlite_path(self):
        with self.assertRaisesRegex(ValueError, "convert_sqlite"):
            CourseManager(1, self.root / "course.db")

    def test_missing_workbook_starts_empty_and_round_trips(self):
        expected = self.create()

        wb = openpyxl.load_workbook(self.path)
        self.assertEqual(
            wb.sheetnames, [*TABLE_ORDER, 'gradebook', 'quiz1', 'hw1'])
        cm = self.course()
        self.assertEqual(dump(cm.db_conn), expected)
        # values that Excel would otherwise convert stay text
        [student] = [s for s in cm.get_rows(Student) if s.name == 'S One']
        self.assertEqual(student.sid, '00123')
        self.assertEqual(
            [s.lateness for s in cm.get_rows(Submission) if s.sid == '00123'],
            ['36:00:00'])
        cm.close()

    def test_sheets_are_typed_tables_with_notes_and_validation(self):
        self.create()
        wb = openpyxl.load_workbook(self.path)
        ws = wb['students']

        self.assertIn('students', ws.tables)
        self.assertEqual(ws['A2'].number_format, '@')
        self.assertIn('primary key', ws['A1'].comment.text)
        validations = {
            str(v.sqref): v.formula1 for v in ws.data_validations.dataValidation
        }
        status_col = self.header(ws).index('status') + 1
        status_letter = openpyxl.utils.get_column_letter(status_col)
        self.assertEqual(
            validations[f"{status_letter}2:{status_letter}1048576"],
            '"enrolled,audit,dropped"')
        self.assertIn('INDIRECT("sections[id]")', validations.values())

    def test_generated_sheet_is_marked_and_protected(self):
        self.create()
        wb = openpyxl.load_workbook(self.path)
        self.assertTrue(wb['uploaded_grades'].protection.sheet)
        self.assertIn(GENERATED_TABLES['uploaded_grades'],
                      wb['uploaded_grades']['A1'].comment.text)
        self.assertTrue(wb['gradebook'].protection.sheet)
        self.assertEqual(
            [[cell.value for cell in row] for row in wb['gradebook'].rows],
            [['email', 'name', 'sid', 'quiz1', 'hw1'],
             ['s1@example.edu', 'S One', '00123', 'EX', None],
             ['s2@example.edu', 'S Two', 's2', 'EX', None]])
        ops = wb['grade_operations']
        policy_col = self.header(ops).index('policy')
        fonts = {
            row[policy_col].value: row[0].font.i
            for row in ops.iter_rows(min_row=2)
        }
        self.assertEqual(fonts, {None: False, 'drop': True})

    def test_cell_coercion_and_defaults(self):
        self.create()

        def change(wb):
            ws = wb['students']
            # Excel turned a numeric SID and canvas id into numbers
            ws.append([4567.0, 3.0, 'Three, S', 'S Three', 's3@example.edu',
                       None, None, 'enrolled'])
            quiz = wb['quiz1']
            excused = self.header(quiz).index('excused')
            quiz.cell(row=2, column=excused + 1).value = None
        self.edit(change)

        cm = self.course()
        students = {s.sid: s for s in cm.get_rows(Student)}
        self.assertEqual(students['4567'].canvas_id, 3)
        self.assertEqual({g.excused for g in cm.get_rows(Grade)}, {0, 1})
        cm.close()

    def test_real_values_are_rounded_to_hundredths(self):
        with self.course() as cm:
            populate(cm.db_conn)
            # float noise from policy arithmetic, and a value typed with
            # more precision
            cm.db_conn.execute(
                "UPDATE submissions SET total_score = 101.49999999999999")
            cm.db_conn.execute(
                "UPDATE assignment_groups SET weight = 33.3333")
            cm.register_policies([DropPolicy(cm, 'drop', 5)])
            cm.build_grades()
            self.assertEqual(
                {g.score for g in cm.get_rows(Grade)}, {101.5})

        cm = self.course()
        self.assertEqual(
            {s.total_score for s in cm.get_rows(Submission)}, {101.5})
        self.assertEqual(
            cm.db_conn.execute(
                "SELECT weight FROM assignment_groups").fetchone()[0], 33.33)
        cm.close()

    def test_errors_name_sheet_and_row(self):
        self.create()

        def change(wb):
            ws = wb['students']
            status = self.header(ws).index('status')
            ws.cell(row=2, column=status + 1).value = 'graduated'
            ws.append(['s9', 9, 'Nine, S', 'S Nine', 's9@example.edu',
                       42, None, 'enrolled'])
            ws.append(['s8', 'eight', 'Eight, S', 'S Eight', 's8@example.edu',
                       None, None, 'enrolled'])
        self.edit(change)

        with self.assertRaises(WorkbookError) as raised:
            self.course()
        message = str(raised.exception)
        self.assertIn("students row 2: CHECK constraint failed", message)
        self.assertIn("students row 4: section_id=42 not found in sections", message)
        self.assertIn("students!B5 (canvas_id): expected a whole number", message)

    def test_missing_required_column(self):
        self.create()
        self.edit(lambda wb: wb['students'].delete_cols(
            self.header(wb['students']).index('email') + 1))

        with self.assertRaisesRegex(WorkbookError, "missing required column 'email'"):
            self.course()

    def test_reordered_and_extra_columns_survive(self):
        self.create()

        def change(wb):
            ws = wb['students']
            del ws.tables['students']
            # move sid to column J (with a blank gap), add notes in K
            ws.move_range("A1:A3", cols=9)
            ws['K1'] = 'notes'
            for row in range(2, 4):
                ws.cell(row=row, column=11).value = f"note {ws.cell(row, 10).value}"
        self.edit(change)

        with self.course() as cm:
            cm.db_conn.execute("DELETE FROM students WHERE sid = 's2'")
            cm.db_conn.execute("""
                INSERT INTO students VALUES
                  ('s5', 5, 'Five, S', 'S Five', 's5@example.edu',
                   NULL, NULL, 'enrolled')
            """)
            cm.db_conn.execute("UPDATE students SET name = 'Renamed'"
                               " WHERE sid = '00123'")

        ws = openpyxl.load_workbook(self.path)['students']
        header = self.header(ws)
        self.assertEqual(header[-2:], ['sid', 'notes'])
        rows = [dict(zip(header, [c.value for c in row]))
                for row in ws.iter_rows(min_row=2)]
        self.assertEqual(
            [(r['sid'], r['name'], r['notes']) for r in rows],
            [('00123', 'Renamed', 'note 00123'), ('s5', 'S Five', None)])

    def test_save_conflicts(self):
        self.create()
        cm = self.course()
        # e.g. a mounted drive changed the time but not the contents
        os.utime(self.path, (1, 1))
        cm.save()

        # someone edited the file meanwhile
        self.edit(lambda wb: wb.create_sheet("Notes"))

        edited = self.path.read_bytes()
        unsaved = self.root / "course.xlsx.unsaved"
        with self.assertRaisesRegex(WorkbookConflictError, "xlsx.unsaved"):
            cm.save()
        # both versions are kept
        self.assertEqual(self.path.read_bytes(), edited)
        self.assertTrue(unsaved.exists())
        cm.save(force=True)
        self.assertFalse(unsaved.exists())  # superseded
        cm.save()  # the stamp is refreshed after saving

        lock = self.root / "~$course.xlsx"
        lock.touch()
        with self.assertRaisesRegex(WorkbookConflictError, "open in another program"):
            cm.save()
        lock.unlink()
        # a later session does not overwrite unsaved changes
        cm.close()
        cm = self.course()
        lock.touch()
        with self.assertRaises(WorkbookConflictError) as raised:
            cm.save()
        self.assertEqual(
            raised.exception.recovery_path, self.root / "course.xlsx.unsaved2")
        lock.unlink()
        cm.close()
        self.assertTrue((self.root / "course.xlsx.bak").exists())

    def test_failed_write_is_saved_elsewhere(self):
        self.create()
        before = self.path.read_bytes()
        replace = os.replace

        def fail(*blocked):
            def fake(source, target):
                if Path(target).parent in blocked and (
                        len(blocked) > 1 or Path(target) == self.path):
                    raise PermissionError(13, "in use", str(target))
                replace(source, target)
            return patch("courseutils.workbook.os.replace", fake)

        cm = self.course()
        cm.db_conn.execute("UPDATE students SET name = 'Changed'")
        with fail(self.root), self.assertRaisesRegex(
                WorkbookSaveError, "in use") as raised:
            cm.save()
        self.assertEqual(self.path.read_bytes(), before)
        recovered = self.root / "recovered.xlsx"
        raised.exception.recovery_path.rename(recovered)
        with CourseManager(1, recovered) as other:
            self.assertEqual(
                {s.name for s in other.get_rows(Student)}, {'Changed'})

        # e.g. the drive is gone
        home = self.root / "home"
        with patch("courseutils.workbook.Path.home", return_value=home):
            with fail(self.root, None), \
                    self.assertRaises(WorkbookSaveError) as raised:
                cm.save()
            self.assertEqual(
                raised.exception.recovery_path, home / "course.xlsx.unsaved")
            with fail(self.root, home), \
                    self.assertRaisesRegex(WorkbookSaveError, "NOT saved"):
                cm.save()
        cm.close()
        self.assertEqual(list(self.root.glob(".*.xlsx")), [])

    def test_assignments_entered_by_hand(self):
        with self.course():
            pass

        def fill(wb):
            header = self.header(wb['assignments'])
            for row, values in enumerate([
                {'id': 'hw1', 'type': 'homework', 'max_points': 100,
                 'due_at': datetime(2026, 9, 23, 23, 59, 59)},
                {'id': 'hw2', 'type': 'homework', 'due_at': '2026-10-01'},
            ], start=2):
                for name, value in values.items():
                    wb['assignments'].cell(row, header.index(name) + 1, value)
        self.edit(fill)

        with self.course() as cm:
            self.assertEqual(
                [(a.id, a.canvas_id, a.title, a.due_at)
                 for a in cm.get_rows(Assignment)],
                [('hw1', None, None, '2026-09-23T23:59:59'),
                 ('hw2', None, None, '2026-10-01')])

        due = None

        def break_date(wb):
            wb['assignments'].cell(
                2, self.header(wb['assignments']).index('due_at') + 1, due)
        for due in ('9/23/2026 11:59 PM', 'now', '2026-99-99'):
            self.edit(break_date)
            with self.subTest(due), self.assertRaisesRegex(
                    WorkbookError, "assignments row 2: .*must look like 2026"):
                self.course()

    def test_context_manager_discards_on_error(self):
        self.create()
        before = self.path.read_bytes()

        with self.assertRaises(RuntimeError):
            with self.course() as cm:
                cm.db_conn.execute("DELETE FROM grades")
                raise RuntimeError("boom")

        self.assertEqual(self.path.read_bytes(), before)

    def test_convert_sqlite(self):
        db_path = self.root / "course.db"
        old = sqlite3.connect(db_path)
        old.executescript(V1_SCHEMA.read_text())
        old.executescript("""
            INSERT INTO students VALUES
              ('s1', 1, 'One, S', 'S One', 's1@example.edu', NULL, NULL, 'enrolled');
            INSERT INTO assignments VALUES ('q1', 1, NULL, 'Quiz 1', 'quiz', 10);
            INSERT INTO submissions VALUES
              ('s1', 'q1', 7, 'Graded', 101, '', '0:00:00', 0, 1, '2026-01-01');
            INSERT INTO grades VALUES ('s1', 'q1', 39.209999999999994, 'kept');
        """)
        old.commit()
        old.close()
        original = db_path.read_bytes()

        convert_sqlite(db_path, self.path)

        self.assertEqual(db_path.read_bytes(), original)
        cm = self.course()
        self.assertEqual(
            cm.get_rows(Grade), [Grade('s1', 'q1', 39.21, 'kept', 0)])
        self.assertEqual(cm.get_rows(Submission)[0].total_score, 7)
        cm.close()
        with self.assertRaises(FileExistsError):
            convert_sqlite(db_path, self.path)


if __name__ == '__main__':
    unittest.main()
