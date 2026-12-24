import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import openpyxl

from courseutils.config import (
    CONFIG_NAME, find_config, load_config, setup_course)
from courseutils.errors import ConfigError


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name).resolve()
        self.path = self.root / CONFIG_NAME

    def tearDown(self):
        self.tempdir.cleanup()

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "courseutils.cli", *args],
            cwd=self.root, capture_output=True, text=True,
            env={**os.environ, "NO_COLOR": "1"})

    def test_setup_creates_a_course_that_opens(self):
        config, created = setup_course(self.root, 1234)

        self.assertEqual(
            created, [self.path, self.root / "data.xlsx", self.root / "exports"])
        with config.open() as cm:
            self.assertEqual(cm.course_id, 1234)
            self.assertEqual(cm.root, self.root)
            self.assertEqual(cm.grading_path, self.root / "exports")
            self.assertEqual([policy.id for policy in cm._policies], ["drops"])

        wb = openpyxl.load_workbook(self.root / "data.xlsx")
        green = [
            ws.title for ws in wb if ws.sheet_properties.tabColor
            and ws.sheet_properties.tabColor.rgb.endswith("70AD47")]
        self.assertEqual(green, [
            "sections", "lab_sections", "assignments", "assignment_groups"])
        header = {cell.value: cell for cell in wb["assignments"][1]}
        self.assertIn("title on Canvas", header["id"].comment.text)

    def test_setup_keeps_existing_files(self):
        self.path.write_text('COURSE_ID = 7\nWORKBOOK = "course.xlsx"\n')
        workbook = self.root / "course.xlsx"

        self.assertEqual(
            setup_course(self.root, 1234)[1], [workbook, self.root / "exports"])
        before = self.path.read_bytes(), workbook.read_bytes()
        config, created = setup_course(self.root, 1234)

        self.assertEqual(created, [])
        self.assertEqual(config.course_id, 7)
        self.assertEqual((self.path.read_bytes(), workbook.read_bytes()), before)

    def test_config_found_from_subdirectory(self):
        setup_course(self.root)

        self.assertEqual(find_config(self.root / "exports"), self.path)

    def test_config_imports_modules_next_to_it(self):
        (self.root / "my_course_values.py").write_text("ID = 40 + 2\n")
        self.path.write_text("from my_course_values import ID as COURSE_ID\n")

        self.assertEqual(load_config(self.path).course_id, 42)

    def test_errors(self):
        with self.assertRaisesRegex(ConfigError, "courseutils setup"):
            find_config(self.root)
        for source, message in {
            "x = 1\ny = x / 0\n": r"config\.py:2: ZeroDivisionError",
            "x = (\n": r"config\.py:1: ",
            "COURSE_ID = '12'\n": "COURSE_ID must be a number",
            "WORKBOOK = 3\n": "WORKBOOK must be a path",
            "configure_policies = 3\n": "must be a function",
        }.items():
            with self.subTest(source):
                self.path.write_text(source)
                with self.assertRaisesRegex(ConfigError, message):
                    load_config(self.path)
        self.path.write_text("COURSE_ID = None\n")
        with self.assertRaisesRegex(ConfigError, "set COURSE_ID"):
            load_config(self.path).open()
        self.path.write_text("COURSE_ID = 1\n")
        with self.assertRaisesRegex(ConfigError, "workbook not found"):
            load_config(self.path).open()

    def test_setup_command(self):
        result = self.cli("setup", "course", "--course-id", "12")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("COURSE_ID = 12", (self.root / "course" / CONFIG_NAME).read_text())
        self.assertNotIn("set COURSE_ID", result.stdout)

        (self.root / "course" / CONFIG_NAME).write_text("1 / 0\n")
        result = self.cli("setup", "course")
        self.assertEqual(result.returncode, 1)
        self.assertIn("ZeroDivisionError", result.stderr)
        self.assertNotIn("Traceback", result.stderr)


if __name__ == '__main__':
    unittest.main()
