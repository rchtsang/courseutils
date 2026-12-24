import importlib.util
import unittest
from pathlib import Path
from unittest.mock import MagicMock, call

spec = importlib.util.spec_from_file_location(
    "initialize_course",
    Path(__file__).parent.parent / "examples" / "initialize_course.py",
)
initialize_course = importlib.util.module_from_spec(spec)
spec.loader.exec_module(initialize_course)


class InitializeCourseTests(unittest.TestCase):
    def test_order(self):
        cm = MagicMock()
        cm.canvas.sync_assignments.return_value = []

        initialize_course.initialize(cm)

        # sections must be known before students, who are put in them
        self.assertEqual(cm.canvas.mock_calls[:4], [
            call.enable_assignment_group_weights(),
            call.sync_sections(),
            call.pull_students(),
            call.sync_assignments(),
        ])


if __name__ == '__main__':
    unittest.main()
