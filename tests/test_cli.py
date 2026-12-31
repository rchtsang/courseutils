"""Run whole commands against a fake Canvas server."""

import ast
import io
import os
import re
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
from test_gradescope import SCORES_HEADER, write_csv

from courseutils import cli, scores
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
        # assignment id -> user id -> submission
        self.grades = {}
        self.uploads = []
        self.last_comment = 0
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
        if endpoint.endswith('/submissions') and method == 'GET':
            return FakeResponse(self.submissions(endpoint.split('/')[3]))
        if endpoint.endswith('/submissions/update_grades'):
            return self.update_grades(endpoint.split('/')[3], _kwargs)
        if '/comments/' in endpoint and method == 'DELETE':
            *_, assignment_id, _, user_id, _, comment_id = endpoint.split('/')
            submission = self.grades[assignment_id][int(user_id)]
            submission['submission_comments'] = [
                comment for comment in submission['submission_comments']
                if comment['id'] != int(comment_id)]
            return FakeResponse({})
        if method == 'GET' and endpoint == 'courses/1/search_users':
            return FakeResponse(self.users)
        if method == 'GET' and endpoint == 'courses/1/sections':
            return FakeResponse(self.sections)
        return super().request(
            method, endpoint, headers, use_auth, _url, _kwargs, json, **kwargs)


    def submissions(self, assignment_id):
        return list(self.grades.get(assignment_id, {}).values())

    def update_grades(self, assignment_id, fields):
        """Store uploaded grades as Canvas would."""
        if self.fail_on == assignment_id:
            raise ConnectionError('Canvas unavailable')
        self.uploads.append(assignment_id)
        for name, value in fields:
            user_id, field = re.fullmatch(
                r'grade_data\[(\d+)\]\[(\w+)\]', name).groups()
            submission = self.grades.setdefault(assignment_id, {}).setdefault(
                int(user_id), {
                    'user_id': int(user_id), 'score': None, 'excused': False,
                    'submission_comments': []})
            if field == 'posted_grade':
                submission.update(score=float(value), excused=False)
            elif field == 'excuse':
                submission['excused'] = True
            else:
                self.last_comment += 1
                submission['submission_comments'].append({
                    'id': self.last_comment, 'author_id': 900, 'comment': value})
        return FakeResponse({'id': 1, 'workflow_state': 'completed'})


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name).resolve()
        self.addCleanup(self.tempdir.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.course = self.root / 'cpe487'
        self.workbook = self.course / 'data' / 'data.xlsx'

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
        self.assertIn('not in the workbook: Course staff', output)
        self.assertIn('course init', output)
        self.assertEqual(self.server.writes, [])
        self.assertEqual(
            self.rows("SELECT sid, section_id, lab_section_id FROM students"),
            [('s1', 10, 20), ('s2', 10, None)])
        self.assertTrue((self.course / 'data').is_dir())
        self.assertTrue((self.course / 'scripts').is_dir())
        self.assertEqual(output.count('created'), 6)
        self.assertEqual(
            (self.course / '.gitignore').read_text(),
            '**/.DS_Store\n**/__pycache__/\n**/__marimo__/\n')
        readme = (self.course / 'README.md').read_text()
        self.assertTrue(readme.startswith('# CPE "487" \\ Pointers\n'), readme)
        self.assertIn('## required software', readme)
        self.assertIn('github.com/rchtsang/courseutils', readme)
        self.assertIn('In data/data.xlsx, fill in', output)
        self.assertEqual(list(self.course.rglob('*.xlsx')), [self.workbook])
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

    def test_setup_overwrites_only_if_asked(self):
        self.setup_course()
        self.fill_in()
        files = [self.course / name for name in (
            CONFIG_NAME, 'README.md', '.gitignore')]
        generated = [file.read_text() for file in files]
        for file in files:
            file.write_text(file.read_text() + '# mine\n')
        mine = [file.read_text() for file in files]

        output = self.ok('setup', '.', '--canvas-id', '1')
        self.assertEqual([file.read_text() for file in files], mine)
        self.assertNotIn('replaced', output)

        # a file that is missing is added, without touching the others
        files[1].unlink()
        output = self.ok('setup', '.', '--canvas-id', '1')
        self.assertIn(f'created  {files[1]}', output)
        self.assertEqual(files[1].read_text(), generated[1])
        self.assertEqual(files[0].read_text(), mine[0])
        files[1].write_text(mine[1])

        # the second time, there is nothing to replace
        for count in (3, 0):
            output = self.ok('setup', '.', '--canvas-id', '1', '--overwrite')
            self.assertEqual(output.count('replaced'), count)
            self.assertEqual([file.read_text() for file in files], generated)
            self.assertEqual(
                [file.with_name(file.name + '.bak').read_text()
                 for file in files], mine)
        self.assertEqual(
            self.rows("SELECT id FROM assignments"), [('hw1',), ('quiz1',)])

    def test_setup_does_not_overwrite_custom_paths(self):
        self.setup_course()
        config = self.course / CONFIG_NAME
        config.write_text(config.read_text().replace(
            'DATA_DIR = "data"', 'DATA_DIR = "private"'))
        (self.course / 'data').rename(self.course / 'private')
        before = config.read_text()

        code, output = self.run_cli(
            'setup', '.', '--canvas-id', '1', '--overwrite')

        self.assertEqual(code, 1)
        self.assertIn('nothing was changed', output)
        self.assertEqual(config.read_text(), before)
        self.assertFalse((self.course / 'data').exists())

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
            lock = self.workbook.with_name(name)
            lock.touch()
            for command in (['init', '--yes'], ['status'], ['pull'],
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

    def test_diff(self):
        self.start_grading()
        self.export('quiz1', {'s1': 8, 's2': 9})
        self.ok('import', 'hw1', 'quiz1')
        self.ok('build')
        self.ok('push', '--yes')
        workbook = self.workbook.read_bytes()
        self.assertEqual(self.ok('diff').count('No differences.'), 3)

        # everything changes on Canvas
        uploads, writes = list(self.server.uploads), list(self.server.writes)
        self.server.users = [user(1, 10), user(2, 10, email='new@example.edu'),
                             user(3, 10)]
        self.server.objects['assignments'][100]['points_possible'] = 50.0
        self.server.objects['assignments'][105] = {
            'id': 105, 'course_id': 1, 'name': 'Survey', 'published': True}
        self.server.grades['100'][1]['score'] = 70.0
        self.assertNotIn('course push', self.ok('status'))
        output = self.ok('diff')

        self.assertIn('1 student(s) only on Canvas\n  User 3\n', output)
        self.assertIn('User 2: email s2@example.edu -> new@example.edu', output)
        self.assertIn('points 50 -> 100', output)
        self.assertIn('not in the workbook: Survey', output)
        self.assertIn('hw1  1 changed grade(s)\n  User 1: 70 -> 80\n', output)
        self.assertNotIn('quiz1', output)
        self.assertIn('`course push hw1`', output)

        # nothing was changed
        self.assertEqual(self.workbook.read_bytes(), workbook)
        self.assertEqual(self.server.uploads, uploads)
        self.assertEqual(self.server.writes, writes)

        # the suggested command does push this
        self.ok('push', 'hw1', '--yes')
        self.assertEqual(self.server.grades['100'][1]['score'], 80)

    def test_diff_of_an_assignment_lists_every_student(self):
        self.start_grading()
        self.export('hw1', {'s1': 80})
        self.ok('import', 'hw1')
        self.assertIn('hw1 are out of date', self.ok('diff', 'hw1'))
        self.ok('build')
        self.server.grades['100'] = {2: {
            'user_id': 2, 'score': 60.0, 'excused': False,
            'submission_comments': []}}

        output = self.ok('diff')
        self.assertIn(
            'hw1  1 new grade(s), 1 comment(s) to post, 1 grade(s) only on '
            'Canvas\n`course push hw1`', output)
        output = self.ok('diff', 'hw1')
        self.assertIn('  User 1: none -> 80, comment to post\n', output)
        self.assertIn('  User 2: 60 -> none\n', output)
        self.assertNotIn('Roster', output)
        self.assertNotIn('comment', self.ok('diff', 'hw1', '--no-comments'))

        code, output = self.run_cli('diff', 'hw9')
        self.assertEqual(code, 1)
        self.assertIn('hw9', output)

    def test_diff_compares_the_rest_after_a_problem(self):
        self.setup_course()
        self.fill_in()
        output = self.ok('diff')
        self.assertIn('does not weight grades', output)
        self.assertIn('assignment hw1', output)
        self.assertIn('No published assignments to compare', output)

        self.ok('init', '--yes')
        self.assertIn('without grades: hw1, quiz1', self.ok('diff'))

        self.server.objects['assignments'][101]['published'] = True
        del self.server.objects['assignments'][100]
        self.server.users = []
        output = self.ok('diff')
        self.assertIn('the roster was not compared', output)
        self.assertIn('the assignments were not compared', output)
        self.assertIn('the grades of hw1 were not compared', output)
        self.assertNotIn('the grades of quiz1', output)

    def test_script(self):
        self.setup_course()
        self.fill_in()
        self.assertIn("not in the assignments sheet", self.run_cli('script', 'hw9')[1])

        self.ok('script', 'hw1')

        script = self.course / 'scripts' / 'scores_hw1.py'
        self.assertIn("already exists", self.run_cli('script', 'hw1')[1])
        text = script.read_text()
        self.assertIn(scores.__doc__.strip(), ast.get_docstring(ast.parse(text)))
        self.assertNotIn("__", re.sub(r"__(name|main|file)__", "", text))

        def run():
            # from another directory, as its own process
            return subprocess.run(
                [sys.executable, str(script)], cwd=self.root,
                capture_output=True, text=True)

        before = self.workbook.read_bytes()
        self.assertIn("fill in build_records() first", run().stderr)
        self.assertEqual(self.workbook.read_bytes(), before)

        placeholder = '''raise NotImplementedError("fill in build_records() first")'''
        self.assertIn(placeholder, text)
        script.write_text(text.replace(placeholder, """return [
        score_record(student.email, 8, questions={
            "a": question_score(3, comments="see notes")})
        for student in cm.get_rows(Student)
    ]""").replace("QUESTIONS = None", "QUESTIONS = {'a': question_info('A', 5)}"))
        result = run()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("hw1: stored 2 record(s)", result.stdout)
        self.assertEqual(
            self.rows("SELECT sid, total_score FROM submissions ORDER BY sid"),
            [('s1', 8), ('s2', 8)])
        self.assertEqual(
            self.rows("SELECT DISTINCT question, score, comments FROM question_scores"),
            [('a', 3, 'see notes')])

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

    def test_pull(self):
        self.setup_course()
        before = self.workbook.read_bytes()
        output = self.ok('pull')
        self.assertIn('already up to date', output)
        self.assertIn('not in the workbook: Course staff', output)
        self.assertEqual(self.workbook.read_bytes(), before)

        # one leaves, one changes lab, one joins
        self.server.users = [
            user(2, 10, email='new@example.edu'), user(3, 10)]
        self.server.sections[0]['students'] = [{'id': 2}]
        self.server.sections[1]['students'] = [{'id': 2}, {'id': 3}]
        output = self.ok('pull')

        self.assertIn('1 student(s) added\n  User 3\n', output)
        self.assertIn('2 student(s) changed\n', output)
        self.assertIn('User 1: status enrolled -> dropped\n', output)
        self.assertIn('email s2@example.edu -> new@example.edu', output)
        self.assertIn('lab section none -> 2026F CPE 487-LA', output)
        self.assertEqual(self.rows("SELECT sid, status FROM students"), [
            ('s1', 'dropped'), ('s2', 'enrolled'), ('s3', 'enrolled')])
        self.assertEqual(self.server.writes, [])

    def test_pull_first_roster(self):
        users, self.server.users = self.server.users, []
        output = self.ok('setup', 'cpe487', '--canvas-id', '1')
        self.assertIn('Run `course pull`', output)
        os.chdir(self.course)

        self.assertEqual(self.run_cli('pull')[0], 1)
        self.server.users = users
        self.assertIn('2 student(s) added\n', self.ok('pull'))

    def start_grading(self):
        """Set up a course with published assignments and a hw1 export."""
        self.setup_course()
        self.fill_in()
        self.ok('init', '--yes')
        for assignment in self.server.objects['assignments'].values():
            assignment['published'] = True
        self.export('hw1', {'s1': 80, 's2': 90})

    def export(self, id, scores_by_sid):
        write_csv(self.course / 'data' / f'scores-{id}.csv', SCORES_HEADER, [
            [sid, sid, f'{sid}@example.edu', '', '4', score, '100', 'Graded',
             '1', '', '0:00:00', '1', '1']
            for sid, score in scores_by_sid.items()])

    def test_import_build_push(self):
        self.start_grading()

        output = self.ok('import', 'hw1')
        self.assertIn('2 submission(s), 2 new or changed', output)
        self.assertIn('changed: hw1; run `course build`', output)

        code, output = self.run_cli('push')
        self.assertEqual(code, 1)
        self.assertIn('hw1 are out of date', output)

        output = self.ok('build')
        self.assertIn('hw1  2 grade(s) new or changed', output)
        self.assertIn('hw1 (2); run `course push`', output)

        code, output = self.run_cli('push', stdin='n\n')
        self.assertEqual(code, 1)
        self.assertIn('hw1  2 new grade(s), 2 comment(s) to post', output)
        self.assertEqual(self.server.uploads, [])

        output = self.ok('push', stdin='y\n')
        self.assertIn('pushed 2 change(s)', output)
        self.assertNotIn('Reminders', output)
        self.assertIn('No grades changed', self.ok('push'))
        self.assertEqual(self.server.uploads, ['100'])

        # everything is safe to repeat, and leaves the file alone
        before = self.workbook.read_bytes()
        self.assertIn('0 new or changed', self.ok('import', 'hw1', 'hw1'))
        self.assertIn('already up to date', self.ok('build'))
        self.assertEqual(self.workbook.read_bytes(), before)
        self.assertIn('already has these grades', self.ok('push', 'hw1'))
        self.assertEqual(self.server.uploads, ['100'])

        # a regrade
        self.export('hw1', {'s1': 85, 's2': 90})
        self.assertIn('1 new or changed', self.ok('import', 'hw1'))
        self.ok('build')
        output = self.ok('push', '--yes', '--no-comments')
        self.assertIn('hw1  1 changed grade(s)\n  User 1: 80 -> 85\n', output)
        self.assertEqual(self.server.grades['100'][1]['score'], 85)

    def test_import_problems(self):
        self.start_grading()
        before = self.workbook.read_bytes()
        for args, message in {
            ('hw9',): "'hw9' is not in the assignments sheet",
            # hw1 is not stored either
            ('hw1', 'quiz1'): 'no scores found for quiz1',
        }.items():
            code, output = self.run_cli('import', *args)
            self.assertEqual(code, 1)
            self.assertIn(message, output)
        self.assertEqual(self.workbook.read_bytes(), before)

        self.export('hw1', {'s1': 80, 's9': 90})
        output = self.ok('import', 'hw1')
        self.assertIn('warning: hw1: skipped 1 rows', output)
        self.assertNotIn('UserWarning', output)
        self.assertIn('1 submission(s)', output)

    def test_import_prefers_the_script(self):
        self.start_grading()
        self.ok('script', 'hw1')
        script = self.course / 'scripts' / 'scores_hw1.py'
        code, output = self.run_cli('import', 'hw1')
        self.assertEqual(code, 1)
        self.assertRegex(output, r'scores_hw1\.py:\d+: NotImplementedError: fill in')

        script.write_text(script.read_text().replace(
            'raise NotImplementedError("fill in build_records() first")',
            'yield score_record("s1", 7, questions={"a": 7})'))
        output = self.ok('import', 'hw1')

        self.assertIn('scores_hw1.py', output)
        self.assertEqual(
            self.rows("SELECT sid, total_score FROM submissions"), [('s1', 7)])

        script.write_text('print("mine")\n')
        self.assertIn(
            'no build_records function', self.run_cli('import', 'hw1')[1])

    def test_push_several(self):
        self.start_grading()
        self.export('quiz1', {'s1': 8, 's2': 9})
        self.ok('import', 'hw1', 'quiz1')
        self.ok('build')

        # unpublished: skipped, unless it was asked for
        assignments = self.server.objects['assignments']
        assignments[100]['published'] = False
        code, output = self.run_cli('push', 'hw1', 'quiz1', '--yes')
        self.assertEqual(code, 1)
        self.assertIn('not published', output)
        self.assertEqual(self.server.uploads, [])
        output = self.ok('push', '--yes')
        self.assertIn('warning: skipped hw1', output)
        self.assertEqual(self.server.uploads, ['101'])
        self.assertIn('not uploaded to Canvas: hw1 (2)', output)

    def test_push_failure_keeps_what_was_done(self):
        self.start_grading()
        self.export('quiz1', {'s1': 8, 's2': 9})
        self.ok('import', 'hw1', 'quiz1')
        self.ok('build')
        self.server.fail_on = '101'

        with self.assertRaises(ConnectionError):
            self.run_cli('push', '--yes')

        self.assertEqual(
            self.rows("SELECT DISTINCT assignment_id FROM uploaded_grades"),
            [('hw1',)])
        self.server.fail_on = None
        self.ok('push', '--yes')
        self.assertEqual(self.server.uploads, ['100', '101'])

    def test_repl(self):
        self.start_grading()

        with patch.object(cli, 'start_repl', lambda cm: None):
            self.assertNotIn('Save', self.ok('repl'))
        query = "SELECT title FROM assignments WHERE id = 'hw1'"

        def edit(cm):
            cm.db_conn.execute(
                "UPDATE assignments SET title = 'Pointers' WHERE id = 'hw1'")

        with patch.object(cli, 'start_repl', edit):
            self.assertIn('Not saved', self.ok('repl', stdin='n\n'))
            self.assertEqual(self.rows(query), [(None,)])
            self.assertIn('saved', self.ok('repl', stdin='\n'))
        self.assertEqual(self.rows(query), [('Pointers',)])

        def edit_and_save(cm):
            edit(cm)
            cm.save()

        with patch.object(cli, 'start_repl', edit_and_save):
            self.assertNotIn('Save the changes', self.ok('repl'))

    def test_repl_session(self):
        """IPython itself starts with the course defined."""
        self.setup_course()
        result = subprocess.run(
            [sys.executable, '-m', 'courseutils.cli', 'repl'],
            input='print(len(cm.get_rows(Student)), db is cm.db_conn)\nexit\n',
            capture_output=True, text=True,
            env={**os.environ, 'IPYTHONDIR': str(self.root / 'ipython'),
                 'CANVAS_TOKEN': ''})
        self.assertIn('2 True', result.stdout, result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
