import importlib.util
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from courseutils.db import open_db


EXAMPLES_DIR = Path(__file__).parent.parent / "examples"
sys.path.insert(0, str(EXAMPLES_DIR))
spec = importlib.util.spec_from_file_location(
    "initialize_course",
    EXAMPLES_DIR / "initialize_course.py",
)
initialize_course = importlib.util.module_from_spec(spec)
spec.loader.exec_module(initialize_course)


class FakeAssignmentGroup:
    id = 100


class FakeCanvas:
    def __init__(self, db_conn):
        self.db_conn = db_conn
        self.created_groups = []
        self.created_assignments = []
        self.group_ids = {}

    def create_assignment_group(self, assignment_type, weight=None):
        if assignment_type not in self.group_ids:
            self.group_ids[assignment_type] = FakeAssignmentGroup()
            self.created_groups.append((assignment_type, weight))
            self.db_conn.execute("""
                INSERT INTO assignment_groups (type, canvas_id, weight)
                VALUES (?, ?, ?)
            """, (assignment_type, FakeAssignmentGroup.id, weight))
        return self.group_ids[assignment_type]

    def create_assignment(
        self,
        assignment_id,
        title,
        assignment_type,
        max_points,
        gradescope_id,
        **kwargs,
    ):
        self.created_assignments.append({
            "id": assignment_id,
            "title": title,
            "type": assignment_type,
            "max_points": max_points,
            "gradescope_id": gradescope_id,
            **kwargs,
        })
        self.db_conn.execute("""
            INSERT INTO assignments
              (id, canvas_id, gradescope_id, title, type, max_points)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            assignment_id,
            len(self.created_assignments),
            gradescope_id,
            title,
            assignment_type,
            max_points,
        ))


class FakeCourseManager:
    def __init__(self, db_conn):
        self.db_conn = db_conn
        self.canvas = FakeCanvas(db_conn)


class InitializeCourseTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_conn = open_db(Path(self.tempdir.name) / "course.db")
        self.cm = FakeCourseManager(self.db_conn)
        self.config = {
            "assignments": {
                "hw0": {
                    "type": "homework",
                    "title": "Homework 0",
                    "max_points": 100.0,
                    "deadline": datetime(2026, 9, 23, 23, 59, 59),
                    "late": datetime(2026, 10, 7, 23, 59, 59),
                },
            },
            "grade-weights": {"homework": 0.2},
        }

    def tearDown(self):
        self.db_conn.close()
        self.tempdir.cleanup()

    def test_create_assignments_uses_groups_and_updates_gradescope_ids(self):
        initialize_course.create_assignments(self.cm, self.config)

        self.assertEqual(self.cm.canvas.created_groups, [("homework", 20.0)])
        self.assertEqual(self.cm.canvas.created_assignments, [{
            "id": "hw0",
            "title": "Homework 0",
            "type": "homework",
            "max_points": 100.0,
            "gradescope_id": None,
            "assignment_group_id": 100,
            "due_at": "2026-09-23T23:59:59",
            "lock_at": "2026-10-07T23:59:59",
        }])

        self.config["assignments"]["hw0"]["gradescope_id"] = 123456
        initialize_course.create_assignments(self.cm, self.config)

        self.assertEqual(len(self.cm.canvas.created_assignments), 1)
        row = self.db_conn.execute(
            "SELECT gradescope_id FROM assignments WHERE id = 'hw0'"
        ).fetchone()
        self.assertEqual(row["gradescope_id"], 123456)
