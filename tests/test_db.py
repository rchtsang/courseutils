import sqlite3
import tempfile
import unittest
from pathlib import Path

from courseutils.db import SCHEMA_VERSION, open_db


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
            INSERT INTO submissions VALUES
              ('s1', 'q1', 7, 'Graded', NULL, '', '0:00:00', 0, 1, '2026-01-01');
            INSERT INTO grades VALUES ('s1', 'q1', 7, 'kept');
        """)
        old.commit()
        self.assertEqual(old.execute("PRAGMA user_version").fetchone()[0], 1)
        old.close()

        db_conn = open_db(self.path)

        self.assertEqual(
            db_conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(
            dict(db_conn.execute("SELECT * FROM grades").fetchone()),
            {'sid': 's1', 'assignment_id': 'q1', 'score': 7.0,
             'comments': 'kept', 'excused': 0},
        )
        with self.assertRaises(sqlite3.IntegrityError):
            db_conn.execute("UPDATE grades SET excused = 2")
        db_conn.close()

        # reopening is a no-op
        db_conn = open_db(self.path)
        self.assertEqual(self.columns(db_conn, 'grades').count('excused'), 1)
        db_conn.close()

    def test_migrated_database_reopened_by_older_version(self):
        open_db(self.path).close()
        # an older courseutils resets user_version to 1 on open
        old = sqlite3.connect(self.path)
        old.executescript(V1_SCHEMA.read_text())
        old.close()

        db_conn = open_db(self.path)

        self.assertEqual(
            db_conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        self.assertEqual(self.columns(db_conn, 'grades').count('excused'), 1)
        db_conn.close()


if __name__ == '__main__':
    unittest.main()
