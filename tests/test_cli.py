"""Run whole commands against a fake Canvas server."""

import io
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import openpyxl
from canvasapi.course import Course
from rich.console import Console
from test_canvas import FakeAssignmentServer, FakeResponse

from courseutils import cli
from courseutils.config import CONFIG_NAME, load_config


FIXTURES = Path(__file__).parent / 'fixtures'


def user(id, section_id, **fields):
    return {
        'id': id, 'name': f'User {id}', 'sortable_name': f'{id}, User',
        'sis_user_id': f's{id}', 'email': f's{id}@example.edu',
        'enrollments': [
            {'course_section_id': section_id, 'type': 'StudentEnrollment'}],
        **fields,
    }


class FakeCanvasServer(FakeAssignmentServer):
    def __init__(self):
        super().__init__()
        self.course = {
            'id': 1, 'course_id': 1, 'name': 'CPE "487" \\ Pointers',
            'time_zone': 'America/New_York',
            'apply_assignment_group_weights': False,
        }
        self.users = [user(1, 10), user(2, 10)]
        self.sections = [
            {'id': 20, 'name': '2026F CPE 487-LA', 'students': [{'id': 1}]},
            {'id': 10, 'name': '2026F CPE 487-A',
             'students': [{'id': 1}, {'id': 2}]},
            {'id': 30, 'name': 'Course staff', 'students': []},
        ]

    def request(self, method, endpoint=None, headers=None, use_auth=True,
                _url=None, _kwargs=None, json=False, **kwargs):
        if endpoint == 'courses/1' and method == 'PUT':
            self.writes.append((method, 'course', dict(_kwargs)))
            self.course['apply_assignment_group_weights'] = True
            return FakeResponse(self.course)
        if method == 'GET' and endpoint == 'courses/1/search_users':
            return FakeResponse(self.users)
        if method == 'GET' and endpoint == 'courses/1/sections':
            return FakeResponse(self.sections)
        return super().request(
            method, endpoint, headers, use_auth, _url, _kwargs, json, **kwargs)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name).resolve()
        self.addCleanup(self.tempdir.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.course = self.root / 'cpe487'
        self.workbook = self.course / 'data.xlsx'

        self.server = FakeCanvasServer()

        class Api:
            def __init__(api, url, token):
                pass

            def get_course(api, id):
                return Course(self.server, dict(self.server.course))

        for patcher in (
            patch('courseutils.canvas.canvasapi.Canvas', Api),
            patch.dict('os.environ', {'CANVAS_TOKEN': 'token'}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_cli(self, *args, stdin=''):
        """Run a command; return its exit code and everything it printed."""
        out = io.StringIO()
        console = Console(file=out, highlight=False, soft_wrap=True)
        with patch.object(cli, 'console', console), \
                patch.object(cli, 'error_console', console), \
                patch('sys.argv', ['course', *args]), \
                patch('sys.stdin', io.StringIO(stdin)), \
                redirect_stdout(out), redirect_stderr(out), \
                self.assertRaises(SystemExit) as exit:
            cli.main()
        return exit.exception.code or 0, out.getvalue()

    def ok(self, *args, **kwargs):
        code, output = self.run_cli(*args, **kwargs)
        self.assertEqual(code, 0, output)
        return output

    def setup_course(self):
        self.ok('setup', 'cpe487', '--canvas-id', '1')
        os.chdir(self.course)

    def fill_in(self, weights=(('homework', 60), ('quiz', 40))):
        wb = openpyxl.load_workbook(self.workbook)
        for sheet, rows in {
            'assignment_groups': [
                {'type': type, 'weight': weight} for type, weight in weights],
            'assignments': [
                {'id': 'hw1', 'type': 'homework', 'max_points': 100,
                 'due_at': '2026-09-23'},
                {'id': 'quiz1', 'type': 'quiz', 'max_points': 10},
            ],
        }.items():
            ws = wb[sheet]
            header = [cell.value for cell in ws[1]]
            for index, row in enumerate(rows, start=2):
                for name, value in row.items():
                    ws.cell(index, header.index(name) + 1).value = value
        wb.save(self.workbook)

    def rows(self, query):
        cm = load_config(self.course / CONFIG_NAME).open()
        try:
            return [tuple(row) for row in cm.db_conn.execute(query)]
        finally:
            cm.close()

    def test_setup(self):
        output = self.ok('setup', 'cpe487', '--canvas-id', '1')

        self.assertIn('1 section(s), 1 lab section(s) and 2 student(s)', output)
        self.assertIn('unusual names: Course staff', output)
        self.assertIn('course init', output)
        self.assertEqual(self.server.writes, [])
        self.assertEqual(
            self.rows("SELECT sid, section_id, lab_section_id FROM students"),
            [('s1', 10, 20), ('s2', 10, None)])
        self.assertTrue((self.course / 'exports').is_dir())
        self.assertEqual(load_config(self.course / CONFIG_NAME).canvas_id, 1)

    def test_setup_again_updates_the_roster(self):
        self.setup_course()
        config = self.course / CONFIG_NAME
        config.write_text(config.read_text() + "\n# mine\n")
        self.fill_in()
        self.server.users = [user(2, 10), user(3, 10)]

        output = self.ok('setup', '.', '--canvas-id', '1')

        self.assertIn('not linked to Canvas yet: homework, quiz, hw1', output)
        self.assertTrue(config.read_text().endswith("# mine\n"))
        self.assertEqual(self.rows("SELECT sid, status FROM students"), [
            ('s1', 'dropped'), ('s2', 'enrolled'), ('s3', 'enrolled')])
        self.assertEqual(
            self.rows("SELECT id FROM assignments"), [('hw1',), ('quiz1',)])

        code, output = self.run_cli('setup', '.', '--canvas-id', '2')
        self.assertEqual(code, 1)
        self.assertIn('is for Canvas course 1, not 2', output)

    def test_setup_problems(self):
        code, output = self.run_cli('setup', 'cpe487')
        self.assertNotEqual(code, 0)
        self.assertIn('--canvas-id', output)

        # nothing is left behind when Canvas cannot be read
        with patch.dict('os.environ', clear=True):
            code, output = self.run_cli('setup', 'cpe487', '--canvas-id', '1')
        self.assertEqual(code, 1)
        self.assertIn('CANVAS_TOKEN', output)
        self.assertFalse(self.course.exists())

        # before students are enrolled
        self.server.users = []
        self.assertIn(
            'no students were added',
            self.ok('setup', 'cpe487', '--canvas-id', '1'))
        self.assertEqual(self.rows("SELECT id FROM sections"), [(10,)])

    def test_setup_with_only_unusual_section_names(self):
        self.server.sections = [{'id': 10, 'name': 'Sandbox', 'students': [
            {'id': 1}, {'id': 2}]}]

        self.ok('setup', 'cpe487', '--canvas-id', '1')

        self.assertEqual(self.rows("SELECT name FROM sections"), [('Sandbox',)])
        self.assertEqual(
            self.rows("SELECT section_id FROM students"), [(10,), (10,)])

    def test_init(self):
        self.setup_course()
        self.fill_in()

        # declined: nothing changes
        code, output = self.run_cli('init', stdin='n\n')
        self.assertEqual(code, 1)
        self.assertRegex(output, r'create +assignment hw1 +points 100, due 2026-09-23 23:59')
        self.assertEqual(self.server.writes, [])

        output = self.ok('init', stdin='y\n')

        self.assertIn('not published on Canvas: hw1, quiz1', output)
        self.assertEqual(self.server.writes[0][1], 'course')
        assignments = self.server.objects['assignments']
        self.assertEqual(
            [(a['name'], a['published'], a['assignment_group_id'])
             for a in assignments.values()],
            [('hw1', False, 100), ('quiz1', False, 101)])
        self.assertEqual(
            self.rows("SELECT id, canvas_id FROM assignments"),
            [('hw1', 100), ('quiz1', 101)])
        self.assertEqual(
            self.rows("SELECT type, canvas_id FROM assignment_groups"),
            [('homework', 100), ('quiz', 101)])

        # published on canvas: the reminder disappears, and stays published
        self.server.writes.clear()
        assignments[100]['published'] = True
        output = self.ok('init')
        self.assertIn('already matches', output)
        self.assertIn('not published on Canvas: quiz1', output)
        self.assertEqual(self.server.writes, [])

    def test_init_requires_weights_adding_up_to_100(self):
        self.setup_course()
        for weights, message in {
            (('homework', 60), ('quiz', 30)): 'add up to 90',
            (('homework', 100), ('quiz', None)): 'quiz has no weight',
            (('homework', 100),): 'quiz has assignments but no row',
            (('homework', 110), ('quiz', -10)): 'negative weight',
        }.items():
            with self.subTest(message):
                (self.workbook).unlink()
                self.ok('setup', '.', '--canvas-id', '1')
                self.fill_in(weights)
                code, output = self.run_cli('init', '--yes')
                self.assertEqual(code, 1)
                self.assertIn(message, output)
                self.assertEqual(self.server.writes, [])
                self.assertIn(message, self.ok('status'))

    def test_init_failure_keeps_what_was_done(self):
        self.setup_course()
        self.fill_in()
        self.server.fail_on = 'quiz1'
        with self.assertRaisesRegex(RuntimeError, 'unavailable'):
            self.run_cli('init', '--yes')

        self.assertEqual(
            self.rows("SELECT id, canvas_id FROM assignments"),
            [('hw1', 100), ('quiz1', None)])

        self.server.fail_on = None
        self.ok('init', '--yes')
        self.assertEqual(len(self.server.objects['assignments']), 2)

    def test_open_workbook_stops_every_command(self):
        self.setup_course()
        self.fill_in()
        before = self.workbook.read_bytes()
        for name in ('~$data.xlsx', '.~lock.data.xlsx#'):
            lock = self.course / name
            lock.touch()
            for command in (['init', '--yes'], ['status'],
                            ['setup', '.', '--canvas-id', '1']):
                with self.subTest(name=name, command=command):
                    code, output = self.run_cli(*command)
                    self.assertEqual(code, 1)
                    self.assertIn('open in another program', output)
            lock.unlink()
        self.assertEqual(self.server.writes, [])
        self.assertEqual(self.workbook.read_bytes(), before)
        self.assertEqual(list(self.course.glob('*.unsaved')), [])

    def test_status(self):
        self.setup_course()
        self.fill_in()
        self.ok('init', '--yes')
        for assignment in self.server.objects['assignments'].values():
            assignment['published'] = True
        self.assertIn('Nothing needs attention', self.ok('status'))

        self.server.objects['assignments'][100]['due_at'] = '2026-10-01T00:00:00Z'
        self.server.objects['assignment_groups'][7] = {
            'id': 7, 'name': 'Extra', 'group_weight': 5.0}
        output = self.ok('status')
        self.assertIn('different on Canvas: hw1 (due_at)', output)
        self.assertIn('not in the workbook: Extra (5%)', output)

        # without Canvas, the rest is still checked
        with patch.dict('os.environ', clear=True):
            self.assertIn('could not be checked', self.ok('status'))

    def test_script_combines_scores(self):
        self.setup_course()
        self.fill_in()
        self.assertIn("not in the assignments sheet", self.run_cli('script', 'hw9')[1])

        self.ok('script', 'hw1')

        script = self.course / 'scripts' / 'scores_hw1.py'
        self.assertIn("already exists", self.run_cli('script', 'hw1')[1])
        header = ("Name,SID,Email,1: A (10.0 pts),Total Score,Max Points,Status,"
                  "Submission ID,Submission Time,Lateness (H:M:S),View Count,"
                  "Submission Count\n")
        exports = self.course / 'exports'
        (exports / 'scores-hw1-part1.csv').write_text(
            header
            + "User 1,s1,s1@example.edu,8,8,10,Graded,5,2026-01-01,1:00:00,1,1\n"
            + "User 2,s2,S2@example.edu,9,9,10,Graded,6,2026-01-01,0:00:00,1,1\n")
        (exports / 'scores-hw1-part2.csv').write_text(
            header
            + "User 1,s1,s1@example.edu,5,5,10,Graded,7,2026-01-02,26:00:00,1,1\n"
            + "User 2,s2,s2@example.edu,,,10,Missing,,,,,\n")
        # from another directory, as its own process
        result = subprocess.run(
            [sys.executable, str(script)], cwd=self.root,
            capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("s2@example.edu: part2 not submitted", result.stderr)
        self.assertEqual(
            self.rows("SELECT sid, total_score, status, lateness"
                      " FROM submissions ORDER BY sid"),
            [('s1', 13, 'Graded', '26:00:00'), ('s2', 9, 'Graded', '0:00:00')])
        self.assertEqual(
            self.rows("SELECT sid, question, score, comments"
                      " FROM question_scores ORDER BY sid, question"),
            [('s1', 'part1', 8, None), ('s1', 'part2', 5, None),
             ('s2', 'part1', 9, None), ('s2', 'part2', 0, 'not submitted')])

    def test_migrate(self):
        self.setup_course()
        self.assertIn("already up to date", self.ok('migrate'))
        shutil.copy(FIXTURES / 'workbook_v5.xlsx', self.workbook)
        code, output = self.run_cli('status')
        self.assertEqual(code, 1)
        self.assertIn("run `course migrate`", output)

        output = self.ok('migrate')

        self.assertIn("4 submission(s) and 4 grade(s) of 2 assignment(s)", output)
        self.assertIn("data.v5.xlsx", output)
        self.assertIn("1 rubric items", output)
        self.assertEqual(self.rows("SELECT count(*) FROM submissions"), [(4,)])

        # a database of courseutils < 0.4
        old = sqlite3.connect(self.root / 'course.db')
        old.executescript((FIXTURES / 'schema_v1.sql').read_text())
        old.close()
        self.ok('migrate', str(self.root / 'course.db'))
        self.assertTrue((self.root / 'course.xlsx').exists())
        self.assertIn("already exists", self.run_cli(
            'migrate', str(self.root / 'course.db'))[1])


if __name__ == '__main__':
    unittest.main()
