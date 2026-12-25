import re
import tempfile
import unittest
from pathlib import Path

import openpyxl

from courseutils import CourseManager
from courseutils.config import (
    CONFIG_NAME, _config_text, find_config, load_config)
from courseutils.errors import ConfigError


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name).resolve()
        self.path = self.root / CONFIG_NAME

    def tearDown(self):
        self.tempdir.cleanup()

    def test_template(self):
        self.path.write_text(_config_text(12, 'A "quoted\\" name """ x'))
        CourseManager(12, self.root / "data" / "data.xlsx").save()

        cm = load_config(self.path).open()

        self.addCleanup(cm.close)
        self.assertEqual(cm.course_id, 12)
        self.assertEqual(cm.root, self.root)
        self.assertEqual(cm.grading_path, self.root / "data")
        self.assertEqual([policy.id for policy in cm._policies], ["drops"])

    def test_template_examples_are_valid(self):
        # the policies that are commented out
        text = re.sub(
            r"^( +)# ((?: |[A-Z]\w+Policy\(|\)).*)$", r"\1\2",
            _config_text(12, "x"), flags=re.MULTILINE)
        start = text.index("cm.register_policies([")
        body = "\n".join(
            line for line in text[start:].splitlines()
            if not line.strip().startswith("#")
            and "cm.add_operation(" not in line and '"reason": "medical"' not in line)
        self.path.write_text(text[:start] + body)
        CourseManager(12, self.root / "data" / "data.xlsx").save()

        cm = load_config(self.path).open()

        self.addCleanup(cm.close)
        self.assertEqual(len(cm._policies), 6)
        cm.build_grades()

    def test_setup_sheets_are_marked(self):
        CourseManager(12, self.root / "data" / "data.xlsx").save()
        wb = openpyxl.load_workbook(self.root / "data" / "data.xlsx")
        green = [
            ws.title for ws in wb if ws.sheet_properties.tabColor
            and ws.sheet_properties.tabColor.rgb.endswith("70AD47")]
        self.assertEqual(green, [
            "sections", "lab_sections", "assignments", "assignment_groups"])
        header = {cell.value: cell for cell in wb["assignments"][1]}
        self.assertIn("title on Canvas", header["id"].comment.text)

    def test_config_found_from_subdirectory(self):
        self.path.write_text("CANVAS_ID = 1\n")
        (self.root / "data").mkdir()

        self.assertEqual(find_config(self.root / "data"), self.path)

    def test_workbook_path(self):
        for source, expected in {
            "": "data/data.xlsx",
            "DATA_DIR = 'private'\n": "private/data.xlsx",
            # as in configs from before it was in the data directory
            "WORKBOOK = 'data.xlsx'\n": "data.xlsx",
        }.items():
            with self.subTest(source):
                self.path.write_text("CANVAS_ID = 1\n" + source)
                self.assertEqual(
                    load_config(self.path).workbook, self.root / expected)

    def test_config_imports_modules_next_to_it(self):
        (self.root / "my_course_values.py").write_text("ID = 40 + 2\n")
        self.path.write_text("from my_course_values import ID as CANVAS_ID\n")

        self.assertEqual(load_config(self.path).canvas_id, 42)

    def test_errors(self):
        with self.assertRaisesRegex(ConfigError, "course setup"):
            find_config(self.root)
        for source, message in {
            "x = 1\ny = x / 0\n": r"config\.py:2: ZeroDivisionError",
            "x = (\n": r"config\.py:1: ",
            "CANVAS_ID = '12'\n": "CANVAS_ID must be a number",
            "CANVAS_ID = 1\nWORKBOOK = 3\n": "WORKBOOK must be a path",
            "CANVAS_ID = 1\nEXPORTS = 'exports'\n": "now called DATA_DIR",
            "CANVAS_ID = 1\nconfigure_policies = 3\n": "must be a function",
        }.items():
            with self.subTest(source):
                self.path.write_text(source)
                with self.assertRaisesRegex(ConfigError, message):
                    load_config(self.path)
        self.path.write_text("CANVAS_ID = 1\n")
        with self.assertRaisesRegex(ConfigError, "workbook not found"):
            load_config(self.path).open()


if __name__ == '__main__':
    unittest.main()
