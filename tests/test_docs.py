"""The documentation is complete, and its examples are right."""

import doctest
import importlib
import inspect
import shutil
import subprocess
import sys
import unittest

from typer.main import get_command

from courseutils import CourseManager, cli, manpage
from courseutils import checks, config, gradescope, policy, scores

MODULES = (
    'courseutils', 'courseutils.canvas', 'courseutils.checks',
    'courseutils.config', 'courseutils.example', 'courseutils.gradescope',
    'courseutils.models', 'courseutils.policy', 'courseutils.scores',
)
# what scripts and notebooks are likely to use
SCRIPTING = (
    CourseManager,
    CourseManager.get_rows,
    CourseManager.import_scores,
    CourseManager.import_assignment,
    CourseManager.add_operation,
    CourseManager.register_policies,
    CourseManager.build_grades,
    CourseManager.save,
    checks.outdated_grades,
    checks.pending_uploads,
    config.find_config,
    config.load_config,
    gradescope.GradescopeManager.process_scores,
    gradescope.GradescopeManager.process_evaluations,
    policy.Policy,
    policy.Adjustment,
    policy.AdjustmentPolicy,
    policy.ClobberPolicy,
    policy.DropPolicy,
    policy.ExtensionPolicy,
    policy.LatePenaltyPolicy,
    policy.SlipDaysPolicy,
    scores.import_scores,
)


class DocstringTests(unittest.TestCase):
    def test_examples(self):
        for name in MODULES:
            with self.subTest(name):
                result = doctest.testmod(importlib.import_module(name))
                self.assertEqual(result.failed, 0)

    def test_scripting_functions_have_examples(self):
        for item in SCRIPTING:
            with self.subTest(item.__qualname__):
                self.assertIn('>>> ', item.__doc__)

    def test_modules_are_listed(self):
        text = importlib.import_module('courseutils').__doc__
        for name in MODULES[1:]:
            self.assertIn(f'\n{name}\n', text)
            self.assertTrue(importlib.import_module(name).__doc__, name)

    def test_public_methods_are_documented(self):
        from courseutils.canvas import CanvasManager
        for owner in (CourseManager, CanvasManager, gradescope.GradescopeManager):
            for name, item in vars(owner).items():
                if not name.startswith('_') and (
                        callable(item) or isinstance(item, property)):
                    with self.subTest(f'{owner.__name__}.{name}'):
                        self.assertTrue(inspect.getdoc(item))


class ManPageTests(unittest.TestCase):
    def test_installed_page_is_current(self):
        self.assertEqual(
            manpage.PAGE_PATH.read_text(encoding='utf-8'), manpage.render(),
            'run `python -m courseutils.manpage`')

    def test_every_command_and_parameter_is_explained(self):
        text = manpage.render()
        for name, command in get_command(cli.app).commands.items():
            self.assertIn(f'.SS \\fBcourse {name}\\fR', text)
            self.assertTrue(command.help, name)
            for parameter in command.params:
                self.assertTrue(parameter.help, f'{name} {parameter.name}')

    @unittest.skipUnless(shutil.which('groff'), 'groff is not installed')
    def test_page_has_no_formatting_errors(self):
        result = subprocess.run(
            ['groff', '-man', '-ww', '-Tutf8', '-z'], input=manpage.render(),
            capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stderr), (0, ''))

    @unittest.skipUnless(shutil.which('man'), 'man is not installed')
    def test_man_command(self):
        result = subprocess.run(
            [sys.executable, '-m', 'courseutils.cli', 'man'],
            capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('GETTING STARTED', result.stdout)


if __name__ == '__main__':
    unittest.main()
