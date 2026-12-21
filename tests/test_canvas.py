import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from courseutils.canvas import CanvasManager
from courseutils.db import create_db


class FakeAssignment:
    def __init__(self, error=None):
        self.deleted = False
        self.error = error

    def delete(self):
        if self.error:
            raise self.error
        self.deleted = True


class FakeCourse:
    def __init__(self, assignment):
        self.assignment = assignment
        self.assignment_id = None

    def get_assignment(self, assignment_id):
        self.assignment_id = assignment_id
        return self.assignment


class FakeCreatedAssignment:
    id = 789


class FakeAssignmentCreator:
    def __init__(self):
        self.data = None

    def create_assignment(self, assignment):
        self.data = assignment
        return FakeCreatedAssignment()


class FakeCreatedAssignmentGroup:
    id = 987
    group_weight = 25


class FakeExistingAssignmentGroup:
    def __init__(self, id, name, group_weight):
        self.id = id
        self.name = name
        self.group_weight = group_weight


class FakeAssignmentGroupCreator:
    def __init__(self, groups=()):
        self.data = None
        self.groups = groups

    def get_assignment_groups(self):
        return self.groups

    def create_assignment_group(self, **kwargs):
        self.data = kwargs
        return FakeCreatedAssignmentGroup()


class FakeCourseSettings:
    def __init__(self, enabled):
        self.apply_assignment_group_weights = enabled
        self.data = None

    def update(self, **kwargs):
        self.data = kwargs
        return True


class FakeCanvasApi:
    def __init__(self, course):
        self.course = course

    def get_course(self, course_id):
        return self.course


class DeleteAssignmentTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_conn = create_db()
        self.db_conn.execute("""
            INSERT INTO assignments
              (id, canvas_id, gradescope_id, title, type, max_points)
            VALUES
              ('hw1', 123, 456, 'Homework 1', 'homework', 100)
        """)
        self.canvas = CanvasManager.__new__(CanvasManager)
        self.canvas.db_conn = self.db_conn

    def tearDown(self):
        self.db_conn.close()
        self.tempdir.cleanup()

    def test_delete_assignment_removes_canvas_and_local_records(self):
        assignment = FakeAssignment()
        course = FakeCourse(assignment)
        self.canvas.course = course

        self.canvas.delete_assignment('hw1')

        self.assertEqual(course.assignment_id, 123)
        self.assertTrue(assignment.deleted)
        self.assertIsNone(self.db_conn.execute(
            "SELECT 1 FROM assignments WHERE id = 'hw1'"
        ).fetchone())

    def test_delete_assignment_keeps_local_record_when_canvas_delete_fails(self):
        assignment = FakeAssignment(error=RuntimeError('Canvas unavailable'))
        self.canvas.course = FakeCourse(assignment)

        with self.assertRaisesRegex(RuntimeError, 'Canvas unavailable'):
            self.canvas.delete_assignment('hw1')

        self.assertIsNotNone(self.db_conn.execute(
            "SELECT 1 FROM assignments WHERE id = 'hw1'"
        ).fetchone())


class GradescopeAssignmentIdTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_conn = create_db()

    def tearDown(self):
        self.db_conn.close()
        self.tempdir.cleanup()

    def test_canvas_creation_accepts_missing_gradescope_id(self):
        canvas = CanvasManager.__new__(CanvasManager)
        canvas.db_conn = self.db_conn
        canvas.course = FakeAssignmentCreator()

        canvas.create_assignment('lab0', 'Lab 0', 'lab', 10, None)

        row = self.db_conn.execute(
            "SELECT gradescope_id FROM assignments WHERE id = 'lab0'"
        ).fetchone()
        self.assertIsNone(row['gradescope_id'])


class AssignmentGroupTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_conn = create_db()
        self.canvas = CanvasManager.__new__(CanvasManager)
        self.canvas.db_conn = self.db_conn
        self.canvas.course = FakeAssignmentGroupCreator()

    def tearDown(self):
        self.db_conn.close()
        self.tempdir.cleanup()

    def test_create_assignment_group_records_canvas_group(self):
        group = self.canvas.create_assignment_group(
            'homework',
            25,
            rules={'drop_lowest': 1},
        )

        self.assertEqual(group.id, 987)
        self.assertEqual(self.canvas.course.data, {
            'name': 'Homework',
            'group_weight': 25,
            'rules': {'drop_lowest': 1},
        })
        row = self.db_conn.execute(
            "SELECT type, canvas_id, weight FROM assignment_groups"
        ).fetchone()
        self.assertEqual(dict(row), {
            'type': 'homework',
            'canvas_id': 987,
            'weight': 25,
        })

    def test_create_assignment_group_reuses_existing_canvas_group(self):
        existing_group = FakeExistingAssignmentGroup(654, 'Homework', 25)
        self.canvas.course = FakeAssignmentGroupCreator([existing_group])

        group = self.canvas.create_assignment_group('homework', 25)

        self.assertIs(group, existing_group)
        self.assertIsNone(self.canvas.course.data)
        self.assertIsNone(self.db_conn.execute(
            "SELECT 1 FROM assignment_groups"
        ).fetchone())

    def test_create_assignment_group_rejects_canvas_weight_mismatch(self):
        existing_group = FakeExistingAssignmentGroup(654, 'Homework', 30)
        self.canvas.course = FakeAssignmentGroupCreator([existing_group])

        with self.assertRaisesRegex(ValueError, 'has weight 30'):
            self.canvas.create_assignment_group('homework', 25)

        self.assertIsNone(self.canvas.course.data)
        self.assertIsNone(self.db_conn.execute(
            "SELECT 1 FROM assignment_groups"
        ).fetchone())

    def test_canvas_manager_enables_assignment_group_weights(self):
        course = FakeCourseSettings(enabled=False)
        canvasapi = FakeCanvasApi(course)

        with patch('courseutils.canvas.canvasapi.Canvas', return_value=canvasapi):
            CanvasManager(1, self.db_conn)

        self.assertEqual(course.data, {
            'course': {'apply_assignment_group_weights': True},
        })



class FakeProgress:
    def __init__(self, states, message=''):
        self.states = list(states)
        self.workflow_state = self.states.pop(0)
        self.message = message

    def query(self):
        return FakeProgress(self.states, self.message)


class FakeUploadAssignment:
    def __init__(self, progress, published=True):
        self.progress = progress
        self.published = published
        self.grade_data = None

    def submissions_bulk_update(self, grade_data):
        self.grade_data = grade_data
        return self.progress


class UploadGradesTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_conn = create_db()
        self.db_conn.executemany("""
            INSERT INTO students
              (sid, canvas_id, sortable_name, name, email, section_id,
               lab_section_id, status)
            VALUES (?, ?, ?, ?, ?, NULL, NULL, 'enrolled')
        """, [
            (f's{i}', i, f'S{i}', f'S{i}', f's{i}@example.edu') for i in (1, 2, 3)
        ])
        self.db_conn.execute("""
            INSERT INTO assignments
              (id, canvas_id, gradescope_id, title, type, max_points)
            VALUES ('quiz1', 55, NULL, 'Quiz 1', 'quiz', 10)
        """)
        self.db_conn.executemany("""
            INSERT INTO submissions
              (sid, assignment_id, total_score, status, submission_id,
               submission_time, lateness, view_count, submission_count,
               last_updated)
            VALUES (?, 'quiz1', ?, 'Graded', NULL, '', '', 0, 1, '')
        """, [('s1', 8), ('s2', 5), ('s3', None)])
        self.db_conn.executemany("""
            INSERT INTO grades (sid, assignment_id, score, comments, excused)
            VALUES (?, 'quiz1', ?, ?, ?)
        """, [
            ('s1', 8, 'Clobbered by midterm', 0),
            ('s2', 5, 'Dropped (medical)', 1),
            ('s3', None, None, 0),
        ])
        self.canvas = CanvasManager.__new__(CanvasManager)
        self.canvas.db_conn = self.db_conn

    def tearDown(self):
        self.db_conn.close()
        self.tempdir.cleanup()

    def upload(self, progress, **kwargs):
        assignment = FakeUploadAssignment(progress)
        self.canvas.course = FakeCourse(assignment)
        with patch('courseutils.canvas.time.sleep'):
            self.canvas.upload_grades('quiz1', **kwargs)
        return assignment.grade_data

    def test_upload_excuses_dropped_and_skips_ungraded(self):
        grade_data = self.upload(FakeProgress(['queued', 'completed']))

        self.assertEqual(grade_data, {
            1: {'posted_grade': 8.0, 'text_comment': 'Clobbered by midterm'},
            2: {'excuse': True, 'text_comment': 'Dropped (medical)'},
        })

    def test_upload_skips_students_not_enrolled(self):
        self.db_conn.executemany("""
            INSERT INTO students
              (sid, canvas_id, sortable_name, name, email, section_id,
               lab_section_id, status)
            VALUES (?, ?, ?, ?, ?, NULL, NULL, ?)
        """, [
            ('s4', 4, 'S4', 'S4', 's4@example.edu', 'dropped'),
            ('s5', 5, 'S5', 'S5', 's5@example.edu', 'audit'),
        ])
        self.db_conn.executemany("""
            INSERT INTO submissions
              (sid, assignment_id, total_score, status, submission_id,
               submission_time, lateness, view_count, submission_count,
               last_updated)
            VALUES (?, 'quiz1', 7, 'Graded', NULL, '', '', 0, 1, '')
        """, [('s4',), ('s5',)])
        self.db_conn.executemany("""
            INSERT INTO grades (sid, assignment_id, score, comments, excused)
            VALUES (?, 'quiz1', 7, NULL, 0)
        """, [('s4',), ('s5',)])

        grade_data = self.upload(FakeProgress(['completed']))

        self.assertEqual(sorted(grade_data), [1, 2])

    def test_upload_rejects_unpublished_assignment(self):
        assignment = FakeUploadAssignment(None, published=False)
        self.canvas.course = FakeCourse(assignment)

        with self.assertRaisesRegex(RuntimeError, 'not published'):
            self.canvas.upload_grades('quiz1')
        self.assertIsNone(assignment.grade_data)

    def test_upload_raises_on_failed_progress(self):
        with self.assertRaises(RuntimeError):
            self.upload(FakeProgress(['running', 'failed'], message='boom'))



class FakeUser:
    def __init__(self, id, sis_user_id, email, enrollments):
        self.id = id
        self.sis_user_id = sis_user_id
        self.email = email
        self.name = f'User {id}'
        self.sortable_name = f'{id}, User'
        self.enrollments = enrollments


class FakeSection:
    def __init__(self, id, name, students):
        self.id = id
        self.name = name
        self.students = students


class FakeRosterCourse:
    def __init__(self, users, sections):
        self.users = users
        self.sections = sections

    def get_users(self, **kwargs):
        return self.users

    def get_sections(self, **kwargs):
        return self.sections


def enrollment(section_id, type='StudentEnrollment'):
    return {'course_section_id': section_id, 'type': type}


class PullStudentsTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_conn = create_db()
        self.db_conn.execute(
            "INSERT INTO sections VALUES (10, '2026F CPE 487-A', 'MW', 'B1')")
        self.db_conn.execute(
            "INSERT INTO lab_sections VALUES (20, '2026F CPE 487-LA', 'F', 'B2')")
        self.canvas = CanvasManager.__new__(CanvasManager)
        self.canvas.db_conn = self.db_conn

    def tearDown(self):
        self.db_conn.close()
        self.tempdir.cleanup()

    def sections(self, lecture, lab=()):
        return [
            FakeSection(10, '2026F CPE 487-A', [{'id': i} for i in lecture]),
            FakeSection(20, '2026F CPE 487-LA', [{'id': i} for i in lab]),
            FakeSection(99, '2026F CPE 999-A', [{'id': 3}]),
        ]

    def test_pull_students_statuses_and_sections(self):
        self.canvas.course = FakeRosterCourse([
            # observer enrollment listed first, but also a student
            FakeUser(1, 's1', 's1@example.edu', [
                enrollment(10, 'ObserverEnrollment'), enrollment(10),
            ]),
            FakeUser(2, 's2', 's2@example.edu', [
                enrollment(10, 'ObserverEnrollment'),
            ]),
            # only in an unknown section: skipped
            FakeUser(3, 's3', 's3@example.edu', [enrollment(99)]),
        ], self.sections(lecture=[1, 2, 3, 404], lab=[1]))

        self.canvas.pull_students()

        rows = {
            row['sid']: dict(row)
            for row in self.db_conn.execute("SELECT * FROM students")
        }
        self.assertEqual(set(rows), {'s1', 's2'})
        self.assertEqual(rows['s1']['status'], 'enrolled')
        self.assertEqual(rows['s1']['section_id'], 10)
        self.assertEqual(rows['s1']['lab_section_id'], 20)
        self.assertEqual(rows['s2']['status'], 'audit')

    def test_pull_students_rejects_missing_sis_id_or_email(self):
        self.canvas.course = FakeRosterCourse([
            FakeUser(1, None, 's1@example.edu', [enrollment(10)]),
            FakeUser(2, 's2', None, [enrollment(10)]),
        ], self.sections(lecture=[1, 2]))

        with self.assertRaises(ValueError):
            self.canvas.pull_students()

        self.assertIsNone(self.db_conn.execute("SELECT 1 FROM students").fetchone())
