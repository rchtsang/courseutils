import doctest
import inspect
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from courseutils import CourseManager, scores
from courseutils.errors import CourseDataError
from courseutils.models import Question, QuestionScore, Submission


class ImportFormatTests(unittest.TestCase):
    """The documentation of the format, which is copied into scripts."""

    def test_examples(self):
        # they show every key of a record, so new ones have to be added
        result = doctest.testmod(scores)
        self.assertGreater(result.attempted, 10)
        self.assertEqual(result.failed, 0)

    def test_every_value_is_described(self):
        for name in inspect.signature(scores.score_record).parameters:
            self.assertRegex(scores.__doc__, rf"(?m)^{name}\n    \w")
        for helper in (scores.question_score, scores.question_info):
            for name in inspect.signature(helper).parameters:
                self.assertRegex(scores.__doc__, rf"\b{name}\b")

    def test_built_records_can_be_passed_again(self):
        record = scores.score_record(
            "s1", 5, lateness=timedelta(hours=1), questions={"a": 1})
        self.assertEqual(scores.score_record(**record), record)


class ImportScoresTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.cm = CourseManager(1, Path(self.tempdir.name) / "data.xlsx")
        self.addCleanup(self.cm.close)
        self.cm.db_conn.executescript("""
            INSERT INTO students VALUES
              ('s1', 1, 'S1', 'S1', 'S1@example.edu', NULL, NULL, 'enrolled'),
              ('s2', 2, 'S2', 'S2', 's2@example.edu', NULL, NULL, 'enrolled');
            INSERT INTO assignments (id, type) VALUES ('lab1', 'lab');
        """)

    def submissions(self):
        return {s.sid: s for s in self.cm.get_rows(Submission)}

    def test_records(self):
        self.cm.import_scores("lab1", [
            {
                "student": "s1@EXAMPLE.edu", "score": 86.504,
                "lateness": timedelta(hours=26), "submitted": "2026-10-07 21:14",
                "questions": {
                    "intro": True,
                    2: {"score": 44.5, "comments": "missing\r\nunits"},
                    "blank": None,
                },
            },
            {"student": "s2", "score": float("nan")},
        ])

        one, two = self.submissions()["s1"], self.submissions()["s2"]
        self.assertEqual(
            one[:6],
            ("s1", "lab1", 86.5, "Graded", "2026-10-07 21:14", "26:00:00"))
        self.assertEqual((two.total_score, two.status), (None, "Ungraded"))
        # the score is not the sum of the questions
        self.assertEqual(sorted(self.cm.get_rows(QuestionScore)), [
            ("s1", "lab1", "2", 44.5, "missing\nunits"),
            ("s1", "lab1", "intro", 1.0, None)])
        self.assertEqual(self.cm.get_rows(Question), [
            ("lab1", "intro", 1, None, None), ("lab1", "2", 2, None, None)])

    def test_blank_values_from_pandas(self):
        nan = float("nan")
        self.cm.import_scores("lab1", [{
            "student": "s1", "score": nan, "status": nan, "lateness": nan,
            "submitted": nan, "questions": {
                "a": {"score": 1, "comments": nan}, "b": nan},
        }])
        self.assertEqual(
            self.submissions()["s1"][2:6], (None, "Ungraded", "", ""))
        self.assertEqual(
            self.cm.get_rows(QuestionScore), [("s1", "lab1", "a", 1, None)])

    def test_last_updated_only_changes_with_the_data(self):
        records = [
            {"student": "s1", "score": 5, "questions": {"a": 5}},
            {"student": "s2", "score": 6, "questions": {"a": 6}},
        ]
        self.cm.import_scores("lab1", records)
        self.cm.db_conn.execute("UPDATE submissions SET last_updated = 'before'")
        self.cm.save()
        self.cm.close()
        self.cm = CourseManager(1, self.cm.path)  # as read from the workbook

        records[1]["questions"] = {"a": {"score": 6, "comments": "regraded"}}
        self.cm.import_scores("lab1", records)

        updated = {s.sid: s.last_updated for s in self.submissions().values()}
        self.assertEqual(updated["s1"], "before")
        self.assertRegex(updated["s2"], r"^20\d\d-\d\d-\d\dT")

    def test_other_students_are_kept(self):
        self.cm.import_scores("lab1", [{"student": "s1", "score": 1}])
        with self.assertWarnsRegex(UserWarning, "not in the roster: x@y.edu"):
            skipped = self.cm.import_scores("lab1", [
                {"student": "s2", "score": 2}, {"student": "x@y.edu", "score": 3}])

        self.assertEqual(skipped, ["x@y.edu"])
        self.assertEqual(
            {sid: s.total_score for sid, s in self.submissions().items()},
            {"s1": 1, "s2": 2})

    def test_given_questions_replace_the_existing_ones(self):
        self.cm.import_scores("lab1", [
            {"student": "s1", "score": 1, "questions": {"old": 1, "a": 1}}])

        self.cm.import_scores(
            "lab1", [{"student": "s2", "score": 1, "questions": {"a": 1}}],
            questions={"b": 5, "a": {"title": "First", "max_points": 2}})

        self.assertEqual(sorted(self.cm.get_rows(Question)), [
            ("lab1", "a", 2, "First", 2), ("lab1", "b", 1, None, 5)])
        self.assertEqual(
            sorted((s.sid, s.question) for s in self.cm.get_rows(QuestionScore)),
            [("s1", "a"), ("s2", "a")])

    def test_invalid_input_stores_nothing(self):
        good = {"student": "s1", "score": 1, "questions": {"a": 1}}
        for record, message in (
            ({"student": "s2"}, "record 2 has no score"),
            ("s2", "must be a mapping"),
            ({"student": "s2", "score": 1, "questions": {"a": {"points": 1}}},
             "question a has unknown keys"),
            ({"student": "s2", "scroe": 1}, "unknown keys"),
            ({"student": "s2", "score": "A"}, "must be a number"),
            ({"student": "s2", "score": 1, "status": "Done"}, "status must be"),
            ({"student": "s2", "score": 1, "lateness": "1 day"}, "26:00:00"),
            ({"student": "S1@example.edu", "score": 1}, "two records"),
            ({"student": "s2", "score": 1, "questions": {"Score": 1}}, "already exists"),
            ({"student": "s2", "score": 1, "questions": {"A": 1}}, "for question 'a'"),
            ({"student": "s2", "score": 1, "questions": {"a comments": 1}},
             "already exists"),
        ):
            with self.subTest(message), \
                    self.assertRaisesRegex(CourseDataError, message):
                self.cm.import_scores("lab1", [good, record])
        with self.assertRaisesRegex(CourseDataError, "not in the given questions"):
            self.cm.import_scores("lab1", [good], questions={"b": 1})
        with self.assertRaisesRegex(CourseDataError, "assignments sheet"):
            self.cm.import_scores("lab2", [good])
        self.assertEqual(self.cm.get_rows(Submission), [])
        self.assertEqual(self.cm.get_rows(Question), [])


if __name__ == "__main__":
    unittest.main()
