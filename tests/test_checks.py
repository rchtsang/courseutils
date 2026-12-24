import tempfile
import unittest
from pathlib import Path

from courseutils import CourseManager
from courseutils.checks import find_reminders, outdated_grades, pending_uploads
from courseutils.policy import DropPolicy


class GradeCheckTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.cm = CourseManager(1, Path(self.tempdir.name) / "data.xlsx")
        self.addCleanup(self.cm.close)
        self.cm.register_policies([DropPolicy(self.cm, id="drops", priority=5)])
        self.db = self.cm.db_conn
        self.db.executescript("""
            INSERT INTO students VALUES
              ('s1', 1, 'S1', 'S1', 's1@example.edu', NULL, NULL, 'enrolled'),
              ('s2', 2, 'S2', 'S2', 's2@example.edu', NULL, NULL, 'enrolled'),
              ('s3', 3, 'S3', 'S3', 's3@example.edu', NULL, NULL, 'enrolled');
            INSERT INTO assignments (id, canvas_id, type, max_points) VALUES
              ('hw1', 55, 'homework', 10), ('hw2', 56, 'homework', 10);
            INSERT INTO submissions
              (sid, assignment_id, total_score, status, submission_time,
               lateness, last_updated)
            VALUES ('s1', 'hw1', 8, 'Graded', '', '0:00:00', ''),
                   ('s2', 'hw1', 5, 'Graded', '', '0:00:00', ''),
                   ('s3', 'hw1', NULL, 'Ungraded', '', '0:00:00', '');
        """)

    def record_upload(self):
        from courseutils.canvas import CanvasManager
        canvas = CanvasManager.__new__(CanvasManager)
        canvas.db_conn = self.db
        canvas._record_upload("hw1")

    def test_reminder_lasts_until_resolved(self):
        self.assertEqual(outdated_grades(self.cm), ["hw1"])
        # only checked, not built
        self.assertIsNone(self.db.execute("SELECT 1 FROM grades").fetchone())

        self.cm.build_grades()
        self.assertEqual(outdated_grades(self.cm), [])
        # ungraded work is not uploaded
        self.assertEqual(pending_uploads(self.db), {"hw1": 2})

        self.record_upload()
        self.assertEqual(pending_uploads(self.db), {})

        # regraded
        self.db.execute("UPDATE submissions SET total_score = 9 WHERE sid = 's1'")
        self.assertEqual(outdated_grades(self.cm), ["hw1"])
        self.cm.build_grades()
        self.assertEqual(pending_uploads(self.db), {"hw1": 1})

        # a student who leaves is no longer uploaded
        self.db.execute("UPDATE students SET status = 'dropped' WHERE sid = 's1'")
        self.assertEqual(pending_uploads(self.db), {})

        self.cm.add_operation("s2", "hw1", "drop", 5, {})
        self.cm.build_grades()
        self.assertEqual(pending_uploads(self.db), {"hw1": 1})

    def test_records_survive_a_save(self):
        self.cm.build_grades()
        self.record_upload()
        self.cm.save()

        reopened = CourseManager(1, self.cm.path)
        self.addCleanup(reopened.close)
        self.assertEqual(pending_uploads(reopened.db_conn), {})

    def test_find_reminders(self):
        self.cm.build_grades()
        self.cm.add_operation("s1", "hw1", "bonus", 9, {})

        reminders = find_reminders(self.cm)

        self.assertEqual(len(reminders), 3)
        self.assertIn("cannot be built", reminders[0])
        self.assertIn("not uploaded to Canvas: hw1 (2)", reminders[1])
        self.assertIn("must add up to 100", reminders[2])


if __name__ == "__main__":
    unittest.main()
