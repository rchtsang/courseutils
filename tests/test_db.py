import sqlite3
import tempfile
import unittest
from pathlib import Path

from courseutils.db import SCHEMA_VERSION, open_sqlite_copy


V1_SCHEMA = Path(__file__).parent / "fixtures" / "schema_v1.sql"


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = Path(self.tempdir.name) / "course.db"

    def tearDown(self):
        self.tempdir.cleanup()

    def columns(self, db_conn, table):
        return [row['name'] for row in db_conn.execute(f"PRAGMA table_info({table})")]

    def test_v1_database_is_migrated_and_keeps_data(self):
        old = sqlite3.connect(self.path)
        old.executescript(V1_SCHEMA.read_text())
        old.executescript("""
            INSERT INTO students VALUES
              ('s1', 1, 'One, S', 'S One', 's1@example.edu', NULL, NULL, 'enrolled');
            INSERT INTO assignments VALUES ('q1', 1, NULL, 'Quiz 1', 'quiz', 10);
            INSERT INTO assignment_groups VALUES ('quiz', 5, 10);
            INSERT INTO submissions VALUES
              ('s1', 'q1', 7, 'Graded', 101, '', '0:00:00', 0, 1, '2026-01-01');
            INSERT INTO grades VALUES ('s1', 'q1', 7, 'kept');
            INSERT INTO grade_operations
              (sid, assignment_id, type, priority, parameters, policy)
            VALUES ('s1', 'q1', 'drop', 5, '{}', NULL);
        """)
        old.commit()
        self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 1)
        old.close()

        original = self.path.read_bytes()
        db_conn = open_sqlite_copy(self.path)

        # the legacy file is only read
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(
            db_conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(
            dict(db_conn.execute("SELECT * FROM grades").fetchone()),
            {'sid': 's1', 'assignment_id': 'q1', 'score': 7.0,
             'comments': 'kept', 'excused': 0},
        )
        with self.assertRaises(sqlite3.IntegrityError):
            db_conn.execute("UPDATE grades SET excused = 2")
        # rebuilding submissions must not cascade-delete dependent rows
        self.assertEqual(
            db_conn.execute("SELECT count(*) FROM grade_operations").fetchone()[0], 1)
        self.assertEqual(
            db_conn.execute("SELECT submission_id FROM submissions").fetchone()[0],
            '101',
        )
        self.assertEqual(
            tuple(db_conn.execute("SELECT * FROM assignments").fetchone()),
            ('q1', 1, None, 'Quiz 1', 'quiz', 10, None, None))
        self.assertEqual(
            tuple(db_conn.execute("SELECT * FROM assignment_groups").fetchone()),
            ('quiz', 5, 10))
        # submission IDs need not be unique (external data, group submissions)
        db_conn.executescript("""
            INSERT INTO students VALUES
              ('s2', 2, 'Two, S', 'S Two', 's2@example.edu', NULL, NULL, 'enrolled'),
              ('s3', 3, 'Three, S', 'S Three', 's3@example.edu', NULL, NULL, 'enrolled');
            INSERT INTO submissions VALUES
              ('s2', 'q1', 5, 'Graded', 'external', '', '0:00:00', 0, 1, ''),
              ('s3', 'q1', 6, 'Graded', 'external', '', '0:00:00', 0, 1, '');
        """)
        db_conn.execute(
            "UPDATE submissions SET submission_id = '101' WHERE sid = 's2'")
        self.assertIsNone(db_conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'unique_submission_id'"
        ).fetchone())
        # foreign keys are enforced again after migrating
        self.assertEqual(db_conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            db_conn.execute(
                "INSERT INTO grades (sid, assignment_id) VALUES ('x', 'y')")
        db_conn.close()

    def test_migrated_database_reopened_by_older_version(self):
        # courseutils 0.2-0.3 migrated in place, and older versions reset
        # user_version to 1 on open, leaving a v3 database marked as v1
        old = sqlite3.connect(self.path)
        old.executescript(V1_SCHEMA.read_text())
        old.execute(
            "ALTER TABLE grades ADD COLUMN excused INTEGER NOT NULL DEFAULT 0")
        old.commit()
        old.close()

        db_conn = open_sqlite_copy(self.path)

        self.assertEqual(
            db_conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(self.columns(db_conn, 'grades').count('excused'), 1)
        db_conn.close()


if __name__ == '__main__':
    unittest.main()
