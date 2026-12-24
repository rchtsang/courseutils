import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from courseutils import CourseManager
from courseutils.models import Grade, GradeOperation, Operation
from courseutils.policy import (
    AdjustmentPolicy,
    Adjustment,
    ClobberPolicy,
    DropPolicy,
    ExtensionPolicy,
    LatePenaltyPolicy,
    Policy,
    SlipDaysPolicy,
)


class ScoreScalePolicy(Policy):
    type = "score_scale"

    def __init__(self, *args, factor: float, **kwargs):
        super().__init__(*args, **kwargs)
        self.factor = factor

    def generate_operations(self):
        for submission in self.submissions():
            yield Operation(
                submission.sid,
                submission.assignment_id,
                {'factor': self.factor},
            )

    def apply(self, context, grade, parameters):
        if grade.score is None:
            return grade
        return grade._replace(
            score=grade.score * float(parameters['factor']),
            comments=grade.comments + ("Custom score scale",),
        )


class PolicyPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.course = CourseManager(1, Path(self.tempdir.name) / "course.xlsx")
        self.course.db_conn.execute("""
            INSERT INTO students
              (sid, canvas_id, sortable_name, name, email, section_id,
               lab_section_id, status)
            VALUES
              ('student-1', 1, 'Student, One', 'Student One',
               'student@example.edu', NULL, NULL, 'enrolled')
        """)
        self.course.db_conn.executemany("""
            INSERT INTO assignments
              (id, canvas_id, gradescope_id, title, type, max_points)
            VALUES
              (?, ?, ?, ?, 'homework', 100)
        """, [
            ('hw1', 1, 1, 'Homework 1'),
            ('hw2', 2, 2, 'Homework 2'),
        ])
        self.course.db_conn.executemany("""
            INSERT INTO submissions
              (sid, assignment_id, total_score, status,
               submission_time, lateness, last_updated)
            VALUES
              ('student-1', ?, 100, 'Graded', ?, ?, '2026-01-01')
        """, [
            ('hw1', '2026-01-01T12:00:00', '12:00:00'),
            ('hw2', '2026-01-02T12:00:00', '36:00:00'),
        ])

    def tearDown(self):
        self.course.db_conn.close()
        self.tempdir.cleanup()

    def test_build_grades_rebuilds_generated_operations(self):
        self.course.register_policies([
            SlipDaysPolicy(
                self.course,
                id='slip-days',
                priority=10,
                allowance=timedelta(days=1),
                assignment_types=('homework',),
            ),
            LatePenaltyPolicy(
                self.course,
                id='late-penalty',
                priority=20,
                penalty=lambda score, lateness: score - 10 * (
                    lateness / timedelta(days=1)
                ),
                assignment_types=('homework',),
            ),
            AdjustmentPolicy(
                self.course,
                id='adjustment-handler',
                priority=30,
                adjustment=Adjustment(points=0),
                student_ids=('not-a-student',),
            ),
        ])
        self.course.add_operation(
            'student-1',
            'hw2',
            'score_adjustment',
            30,
            {
                'adjustment': Adjustment(points=-5).to_dict(),
                'reason': 'manual penalty',
            },
        )

        self.course.build_grades()

        grades = {
            (grade.sid, grade.assignment_id): grade
            for grade in self.course.get_rows(Grade)
        }
        self.assertEqual(grades[('student-1', 'hw1')].score, 100)
        self.assertEqual(grades[('student-1', 'hw2')].score, 85)
        self.assertIn('manual penalty', grades[('student-1', 'hw2')].comments)

        self.course.build_grades()

        operations = self.course.get_rows(GradeOperation)
        self.assertEqual(len(operations), 5)
        self.assertEqual(sum(operation.policy is None for operation in operations), 1)
        grades = {
            (grade.sid, grade.assignment_id): grade
            for grade in self.course.get_rows(Grade)
        }
        self.assertEqual(grades[('student-1', 'hw2')].score, 85)

    def test_custom_policy_generates_and_resolves_operations(self):
        self.course.register_policies([
            ScoreScalePolicy(
                self.course,
                id='half-credit',
                priority=10,
                factor=0.5,
                assignment_ids=('hw1',),
            ),
        ])

        self.course.build_grades()

        grades = {
            (grade.sid, grade.assignment_id): grade
            for grade in self.course.get_rows(Grade)
        }
        self.assertEqual(grades[('student-1', 'hw1')].score, 50)
        self.assertEqual(grades[('student-1', 'hw2')].score, 100)

    def test_generated_operation_conflicting_with_manual_operation(self):
        self.course.register_policies([
            ExtensionPolicy(
                self.course, id='ext', priority=10, extension=timedelta(days=1),
            ),
        ])
        self.course.add_operation('student-1', 'hw1', 'extension', 10,
                                  {'duration': '1:00:00'})

        with self.assertRaises(ValueError):
            self.course.build_grades()

    def test_operation_recorded_before_the_submission(self):
        self.course.db_conn.execute("DELETE FROM submissions WHERE assignment_id = 'hw2'")
        self.course.add_operation('student-1', 'hw2', 'drop', 5, {})
        self.course.register_policies([DropPolicy(self.course, 'drops', 5)])

        self.course.build_grades()
        self.assertEqual(
            [g.assignment_id for g in self.course.get_rows(Grade)], ['hw1'])

        self.course.import_scores('hw2', [{'student': 'student-1', 'score': 3}])
        self.course.build_grades()
        self.assertEqual(
            {g.assignment_id: g.excused for g in self.course.get_rows(Grade)},
            {'hw1': 0, 'hw2': 1})

    def test_grade_comments_break_down_questions(self):
        db = self.course.db_conn
        db.executemany("""
            INSERT INTO questions
              (assignment_id, name, position, title, max_points)
            VALUES ('hw1', ?, ?, ?, ?)
        """, [
            ('10', 3, 'Essay', 50),
            ('1.2', 2, None, 20),
            ('1.1', 1, 'Setup', 30),
            ('demo', 4, None, None),
        ])
        db.executemany("""
            INSERT INTO question_scores
              (sid, assignment_id, question, score, comments)
            VALUES ('student-1', 'hw1', ?, ?, ?)
        """, [
            ('1.1', 25, 'missing units\nsee solution'),
            ('10', 45.5, ''),
            ('demo', 1, None),
        ])
        self.course.register_policies([
            AdjustmentPolicy(
                self.course,
                id='bonus',
                priority=10,
                adjustment=Adjustment(points=5),
                reason='bonus',
                assignment_ids=('hw1',),
            ),
        ])

        self.course.build_grades()

        grades = {
            (grade.sid, grade.assignment_id): grade
            for grade in self.course.get_rows(Grade)
        }
        self.assertEqual(grades[('student-1', 'hw1')].comments, "\n".join([
            "Q1.1 (Setup): 25/30",
            "  missing units",
            "  see solution",
            "Q1.2: -/20",
            "Q10 (Essay): 45.5/50",
            "demo: 1",
            "Score adjustment: 100 -> 105 points (bonus)",
        ]))
        # no question scores: no breakdown
        self.assertIsNone(grades[('student-1', 'hw2')].comments)

    def test_extension_targets_specific_student_and_assignment(self):
        self.course.register_policies([
            ExtensionPolicy(
                self.course,
                id='hw1-extension',
                priority=10,
                extension=timedelta(days=1),
                student_ids=('student-1',),
                assignment_ids=('hw1',),
            ),
            LatePenaltyPolicy(
                self.course,
                id='late-penalty',
                priority=20,
                penalty=lambda score, lateness: score + Adjustment(
                    percent=max(
                        -50,
                        -20 * (lateness / timedelta(days=1)),
                    ),
                ),
            ),
        ])

        self.course.build_grades()

        grades = {
            (grade.sid, grade.assignment_id): grade
            for grade in self.course.get_rows(Grade)
        }
        self.assertEqual(grades[('student-1', 'hw1')].score, 100)
        self.assertEqual(grades[('student-1', 'hw2')].score, 70)



class QuizPolicyTests(unittest.TestCase):
    """Drops and clobbers across quizzes and exams."""

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.course = CourseManager(1, Path(self.tempdir.name) / "course.xlsx")
        db = self.course.db_conn
        db.executemany("""
            INSERT INTO students
              (sid, canvas_id, sortable_name, name, email, section_id,
               lab_section_id, status)
            VALUES (?, ?, ?, ?, ?, NULL, NULL, 'enrolled')
        """, [
            ('s1', 1, 'One, S', 'S One', 's1@example.edu'),
            ('s2', 2, 'Two, S', 'S Two', 's2@example.edu'),
        ])
        db.executemany("""
            INSERT INTO assignments
              (id, canvas_id, gradescope_id, title, type, max_points)
            VALUES (?, ?, NULL, ?, ?, ?)
        """, [
            ('quiz1', 1, 'Quiz 1', 'quiz', 10),
            ('quiz2', 2, 'Quiz 2', 'quiz', 20),
            ('midterm', 3, 'Midterm', 'midterm', 100),
            ('final', 4, 'Final', 'final', None),
        ])
        # the final has no max_points; it falls back to its questions
        db.executemany("""
            INSERT INTO questions (assignment_id, name, max_points)
            VALUES ('final', ?, ?)
        """, [('1', 120), ('2', 80), ('bonus', None)])
        self.set_scores({
            ('s1', 'quiz1'): 5,
            ('s1', 'quiz2'): 18,
            ('s1', 'midterm'): 80,
            ('s1', 'final'): 120,
            ('s2', 'quiz1'): 2,
            ('s2', 'midterm'): 50,
        })

    def set_scores(self, scores, status='Graded'):
        self.course.db_conn.executemany("""
            INSERT INTO submissions
              (sid, assignment_id, total_score, status,
               submission_time, lateness, last_updated)
            VALUES (?, ?, ?, ?, '', '0:00:00', '2026-01-01')
        """, [
            (sid, assignment_id, score, status)
            for (sid, assignment_id), score in scores.items()
        ])

    def tearDown(self):
        self.course.db_conn.close()
        self.tempdir.cleanup()

    def grades(self):
        self.course.build_grades()
        return {
            (grade.sid, grade.assignment_id): grade
            for grade in self.course.get_rows(Grade)
        }

    def clobber(self, priority=50, clobbers=None):
        return ClobberPolicy(
            self.course,
            id='clobber',
            priority=priority,
            clobbers=clobbers or {
                'midterm': ['quiz1'],
                'final': ['quiz1', 'quiz2'],
            },
        )

    def test_drop_excuses_only_targeted_submission(self):
        self.course.register_policies([
            DropPolicy(
                self.course,
                id='drop',
                priority=10,
                student_ids=['s2'],
                assignment_ids=['quiz1'],
                reason='medical',
            ),
        ])

        grades = self.grades()

        self.assertEqual(grades[('s2', 'quiz1')].excused, 1)
        self.assertEqual(grades[('s2', 'quiz1')].score, 2)
        self.assertEqual(grades[('s1', 'quiz1')].excused, 0)
        self.assertEqual(grades[('s2', 'midterm')].excused, 0)

    def test_manual_drop(self):
        self.course.register_policies([
            DropPolicy(self.course, 'drop', 10),
        ])
        self.course.add_operation('s1', 'quiz2', 'drop', 10, {'reason': 'family'})

        grades = self.grades()

        self.assertEqual(grades[('s1', 'quiz2')].excused, 1)
        self.assertEqual(
            sum(grade.excused for grade in grades.values()), 1)

    def test_clobber_uses_best_covering_exam(self):
        self.course.register_policies([self.clobber()])

        grades = self.grades()

        # s1: midterm 80%, final 120/200 = 60% -> quiz1 5/10 becomes 8/10
        self.assertAlmostEqual(grades[('s1', 'quiz1')].score, 8)
        # quiz2 is only covered by the final (60% of 20 = 12 < 18)
        self.assertEqual(grades[('s1', 'quiz2')].score, 18)
        # s2: midterm 50% -> quiz1 2/10 becomes 5/10; final missing is ignored
        self.assertAlmostEqual(grades[('s2', 'quiz1')].score, 5)

    def test_clobber_never_lowers_score(self):
        self.course.register_policies([self.clobber(clobbers={'final': ['quiz2']})])

        grades = self.grades()

        self.assertEqual(grades[('s1', 'quiz2')].score, 18)

    def test_clobber_respects_priority_of_exam_adjustments(self):
        bonus = AdjustmentPolicy(
            self.course,
            id='midterm-bonus',
            priority=30,
            adjustment=Adjustment(points=10),
            assignment_ids=['midterm'],
            student_ids=['s1'],
        )

        self.course.register_policies([bonus, self.clobber(priority=50)])
        self.assertAlmostEqual(self.grades()[('s1', 'quiz1')].score, 9)

        self.course.register_policies([bonus, self.clobber(priority=20)])
        grades = self.grades()
        self.assertAlmostEqual(grades[('s1', 'quiz1')].score, 8)
        self.assertEqual(grades[('s1', 'midterm')].score, 90)

    def test_clobber_skips_dropped_quiz(self):
        self.course.register_policies([
            DropPolicy(self.course, 'drop', 10, ['s1'], ['quiz1']),
            self.clobber(),
        ])

        grade = self.grades()[('s1', 'quiz1')]

        self.assertEqual(grade.score, 5)
        self.assertEqual(grade.excused, 1)

    def test_clobber_ignores_dropped_exam(self):
        self.course.register_policies([
            DropPolicy(self.course, 'drop', 10, ['s1'], ['midterm']),
            self.clobber(),
        ])

        # only the final (60%) remains -> 6/10
        self.assertAlmostEqual(self.grades()[('s1', 'quiz1')].score, 6)

    def test_clobber_skips_ungraded_quiz_and_exam(self):
        self.set_scores({('s2', 'quiz2'): None, ('s2', 'final'): None},
                        status='Ungraded')
        self.course.register_policies([self.clobber()])

        grades = self.grades()

        self.assertIsNone(grades[('s2', 'quiz2')].score)
        self.assertAlmostEqual(grades[('s2', 'quiz1')].score, 5)

    def test_clobber_treats_ungraded_quiz_as_zero(self):
        self.set_scores({('s2', 'quiz2'): None}, status='Ungraded')
        self.set_scores({('s2', 'final'): 100})
        self.course.register_policies([self.clobber()])

        grade = self.grades()[('s2', 'quiz2')]

        # final 100/200 = 50% -> 10/20
        self.assertAlmostEqual(grade.score, 10)
        self.assertIn("0 (ungraded) -> 10 points", grade.comments)

    def test_missing_quiz_starts_at_zero_and_can_be_clobbered(self):
        self.set_scores({('s2', 'quiz2'): None}, status='Missing')
        self.set_scores({('s2', 'final'): 100})

        self.assertEqual(self.grades()[('s2', 'quiz2')].score, 0)

        self.course.register_policies([self.clobber()])
        # quiz2 missing -> 0, final 100/200 = 50% -> 10/20
        self.assertAlmostEqual(self.grades()[('s2', 'quiz2')].score, 10)


if __name__ == '__main__':
    unittest.main()
