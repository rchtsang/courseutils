import importlib.util
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from courseutils.db import create_db
from courseutils.errors import CourseDataError

spec = importlib.util.spec_from_file_location(
    "initialize_course",
    Path(__file__).parent.parent / "examples" / "initialize_course.py",
)
initialize_course = importlib.util.module_from_spec(spec)
spec.loader.exec_module(initialize_course)


class InitializeCourseTests(unittest.TestCase):
    def test_weights_are_checked_before_canvas_is_changed(self):
        cm = MagicMock()
        cm.db_conn = create_db()
        self.addCleanup(cm.db_conn.close)
        cm.canvas.sync_assignments.return_value = []

        with self.assertRaises(CourseDataError):
            initialize_course.initialize(cm)
        self.assertEqual(cm.canvas.mock_calls, [])

        cm.db_conn.execute(
            "INSERT INTO assignment_groups (type, weight) VALUES ('quiz', 100)")
        initialize_course.initialize(cm)
        cm.canvas.enable_assignment_group_weights.assert_called_once_with()
        cm.canvas.sync_assignments.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
