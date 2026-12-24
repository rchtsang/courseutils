import csv
import shutil
import tempfile
import unittest
from pathlib import Path

from courseutils import CourseManager
from courseutils.models import QuestionScore, Submission


SCORES_HEADER = [
    "Name", "SID", "Email", "Sections",
    "1: Short Answer (5.0 pts)", "Total Score", "Max Points", "Status",
    "Submission ID", "Submission Time", "Lateness (H:M:S)", "View Count",
    "Submission Count",
]
EVAL_HEADER = [
    "Assignment Submission ID", "Question Submission ID", "First Name",
    "Last Name", "SID", "Email", "Sections", "Score", "Submission Time",
    "Correct", "Partial", "Adjustment", "Comments", "Grader", "Tags",
]


def write_csv(path, header, rows):
    # csv default line terminator is \r\n, as in Gradescope exports
    with open(path, 'w', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(header)
        writer.writerows(rows)


class GradescopeImportTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.course = CourseManager(1, root / "course.xlsx", root=root)
        (root / "exports").mkdir()
        self.course.db_conn.executemany("""
            INSERT INTO students
              (sid, canvas_id, sortable_name, name, email, section_id,
               lab_section_id, status)
            VALUES (?, ?, ?, ?, ?, NULL, NULL, 'enrolled')
        """, [
            ('s1', 1, 'One, S', 'S One', 's1@example.edu'),
            ('s2', 2, 'Two, S', 'S Two', 's2@example.edu'),
        ])
        self.course.db_conn.execute("""
            INSERT INTO assignments
              (id, canvas_id, gradescope_id, title, type, max_points)
            VALUES ('quiz1', 1, 1, 'Quiz 1', 'quiz', 5)
        """)

        exports = root / "exports"
        write_csv(exports / "scores-quiz1.csv", SCORES_HEADER, [
            ["S One", "s1", "s1@example.edu", "", "4", "4", "5", "Graded",
             "101", "2026-01-01 10:00:00 -0500", "0:00:00", "1", "1"],
            ["S Two", "s2", "s2@example.edu", "", "", "", "5", "Ungraded",
             "102", "2026-01-01 10:00:00 -0500", "0:00:00", "1", "1"],
            ["Not Enrolled", "x9", "x9@example.edu", "", "5", "5", "5",
             "Graded", "103", "2026-01-01 10:00:00 -0500", "0:00:00", "1", "1"],
        ])
        (exports / "evaluations-quiz1").mkdir()
        write_csv(exports / "evaluations-quiz1" / "1_Short_Answer.csv", EVAL_HEADER, [
            ["101", "201", "S", "One", "s1", "s1@example.edu", "", "4",
             "2026-01-01", "false", "true", "", "line one\r\nline two", "TA", ""],
            ["103", "203", "Not", "Enrolled", "x9", "x9@example.edu", "", "5",
             "2026-01-01", "true", "false", "", "", "TA", ""],
            ["Point Values", "", "", "", "", "", "", "", "", "5", "4", "", "", "", ""],
        ])

    def tearDown(self):
        self.course.db_conn.close()
        self.tempdir.cleanup()

    def load(self):
        with self.assertWarns(UserWarning):
            return self.course.gradescope.load_assignment_data('quiz1')

    def test_skips_and_reports_students_not_in_roster(self):
        skipped = self.load()

        self.assertEqual({row['sid'] for row in skipped}, {'x9'})
        self.assertEqual(
            {s.sid for s in self.course.get_rows(Submission)}, {'s1', 's2'})

    def test_legacy_first_last_name_scores_export(self):
        exports = Path(self.tempdir.name) / "exports"
        write_csv(exports / "scores-quiz1.csv", [
            "First Name", "Last Name", *SCORES_HEADER[1:],
        ], [
            ["S", "One", "s1", "s1@example.edu", "", "4", "4", "5", "Graded",
             "101", "2026-01-01 10:00:00 -0500", "0:00:00", "1", "1"],
        ])

        self.load()

        self.assertEqual(
            [(s.sid, s.total_score) for s in self.course.get_rows(Submission)],
            [('s1', 4.0)],
        )

    def test_evaluation_for_unknown_question_raises_clear_error(self):
        exports = Path(self.tempdir.name) / "exports"
        write_csv(exports / "evaluations-quiz1" / "2_Extra.csv", EVAL_HEADER, [])

        with self.assertRaisesRegex(ValueError, r"2_Extra\.csv -> 2"):
            self.course.gradescope.load_assignment_data('quiz1')
        self.assertEqual(self.course.get_rows(Submission), [])

    def test_external_submissions(self):
        exports = Path(self.tempdir.name) / "exports"
        rows = [
            [name, sid, f"{sid}@example.edu", "", "3", "3", "5", "Graded",
             "external", "", "0:00:00", "", ""]
            for name, sid in (("S One", "s1"), ("S Two", "s2"))
        ]
        write_csv(exports / "scores-quiz1.csv", SCORES_HEADER, rows)

        self.load()

        self.assertEqual(
            sorted((s.sid, s.total_score) for s in self.course.get_rows(Submission)),
            [('s1', 3.0), ('s2', 3.0)],
        )

    def test_group_submission_shares_submission_id(self):
        exports = Path(self.tempdir.name) / "exports"
        rows = [
            [name, sid, f"{sid}@example.edu", "", "4", "4", "5", "Graded",
             "555", "2026-01-01 10:00:00 -0500", "0:00:00", "1", "1"]
            for name, sid in (("S One", "s1"), ("S Two", "s2"))
        ]
        write_csv(exports / "scores-quiz1.csv", SCORES_HEADER, rows)

        self.load()
        self.load()  # re-importing (e.g. after a regrade) updates in place

        self.assertEqual(
            sorted((s.sid, s.total_score) for s in self.course.get_rows(Submission)),
            [('s1', 4.0), ('s2', 4.0)],
        )

    def test_rows_shorter_than_header(self):
        exports = Path(self.tempdir.name) / "exports"
        write_csv(exports / "scores-quiz1.csv", SCORES_HEADER, [
            ["S One", "s1", "s1@example.edu", "", "", "", "5", "Missing"],
        ])

        self.load()

        [submission] = self.course.get_rows(Submission)
        self.assertEqual(
            (submission.status, submission.total_score), ('Missing', None))

    def test_blank_total_score_is_null(self):
        self.load()

        scores = {s.sid: s.total_score for s in self.course.get_rows(Submission)}
        self.assertEqual(scores, {'s1': 4.0, 's2': None})

    def test_multiline_comments_are_preserved(self):
        self.load()

        [score] = self.course.get_rows(QuestionScore)
        self.assertEqual(score, QuestionScore(
            's1', 'quiz1', '1', 4.0, "line one\nline two"))

    def test_question_scores_without_evaluations(self):
        exports = Path(self.tempdir.name) / "exports"
        shutil.rmtree(exports / "evaluations-quiz1")

        self.load()

        self.assertEqual(
            self.course.get_rows(QuestionScore),
            [QuestionScore('s1', 'quiz1', '1', 4.0, None)])


if __name__ == '__main__':
    unittest.main()
