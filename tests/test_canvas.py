import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

from canvasapi.assignment import Assignment
from canvasapi.course import Course
from canvasapi.exceptions import ResourceDoesNotExist

from courseutils.canvas import COMMENT_FOOTER, EXCUSED, CanvasManager
from courseutils.db import create_db
from courseutils.errors import CanvasError, CourseDataError, CourseUtilsError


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

    def get_assignments(self, **kwargs):
        return []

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
        self.edits = []

    def edit(self, **kwargs):
        self.edits.append(kwargs)
        return self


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
        # recorded, although an earlier run may have created it
        self.assertEqual(tuple(self.db_conn.execute(
            "SELECT type, canvas_id, weight FROM assignment_groups"
        ).fetchone()), ('homework', 654, 25))

        # a renamed group is still found by its recorded id
        existing_group.name = 'Problem Sets'
        self.assertIs(
            self.canvas.create_assignment_group('homework', 25), existing_group)

    def test_create_assignment_group_deleted_on_canvas(self):
        self.db_conn.execute(
            "INSERT INTO assignment_groups VALUES ('homework', 654, 25)")

        with self.assertRaisesRegex(CanvasError, 'no longer exists'):
            self.canvas.create_assignment_group('homework', 25)
        self.assertIsNone(self.canvas.course.data)

    def test_create_assignment_group_checks_type_before_canvas(self):
        with self.assertRaises(CourseDataError):
            self.canvas.create_assignment_group('homwork', 25)
        self.assertIsNone(self.canvas.course.data)

    def test_create_assignment_group_updates_canvas_weight(self):
        existing_group = FakeExistingAssignmentGroup(654, 'Homework', 30)
        self.canvas.course = FakeAssignmentGroupCreator([existing_group])

        self.canvas.create_assignment_group('homework', 25)

        self.assertIsNone(self.canvas.course.data)
        self.assertEqual(existing_group.edits, [{'group_weight': 25}])

    def test_connecting_does_not_change_the_course(self):
        course = FakeCourseSettings(enabled=False)

        with patch('courseutils.canvas.canvasapi.Canvas',
                   return_value=FakeCanvasApi(course)) as api, \
                patch.dict('os.environ', {'CANVAS_TOKEN': 'token'}):
            canvas = CanvasManager(1, self.db_conn)
        api.assert_called_once_with(CanvasManager.CANVAS_BASE, 'token')
        self.assertIsNone(course.data)

        self.assertTrue(canvas.enable_assignment_group_weights())
        self.assertEqual(course.data, {
            'course': {'apply_assignment_group_weights': True},
        })

    def test_enable_assignment_group_weights_already_enabled(self):
        self.canvas.course = FakeCourseSettings(enabled=True)

        self.assertFalse(self.canvas.enable_assignment_group_weights())
        self.assertIsNone(self.canvas.course.data)

    def test_missing_token(self):
        with patch.dict('os.environ', clear=True), \
                self.assertRaisesRegex(CanvasError, 'CANVAS_TOKEN'):
            CanvasManager(1, self.db_conn)


class FakeResponse:
    def __init__(self, data):
        self.data = data
        self.links = {}
        self.headers = {}

    def json(self):
        return self.data


class FakeAssignmentServer:
    """A canvasapi requester for a course's assignments and their groups."""

    base_url = new_quizzes_url = 'https://canvas.example'

    def __init__(self):
        self.objects = {'assignments': {}, 'assignment_groups': {}}
        self.writes = []
        self.fail_on = None

    def request(self, method, endpoint=None, headers=None, use_auth=True,
                _url=None, _kwargs=None, json=False, **kwargs):
        fields = {
            key.removeprefix('assignment[').removesuffix(']'): value
            for key, value in (_kwargs or [])
        }
        course, course_id, kind, *id = endpoint.split('/')
        assert (course, course_id) == ('courses', '1'), endpoint
        objects = self.objects[kind]
        if method == 'GET' and not id:
            return FakeResponse([dict(item) for item in objects.values()])
        if method == 'GET':
            if int(id[0]) not in objects:
                raise ResourceDoesNotExist('Not Found')
            return FakeResponse(dict(objects[int(id[0])]))
        if self.fail_on and fields.get('name') == self.fail_on:
            raise RuntimeError('Canvas unavailable')
        self.writes.append((method, kind, fields))
        if method == 'POST':
            id = [100 + len(objects)]
            objects[id[0]] = {'id': id[0], 'course_id': 1}
        objects[int(id[0])].update(fields)
        return FakeResponse(dict(objects[int(id[0])]))


class SyncAssignmentTests(unittest.TestCase):
    def setUp(self):
        self.db_conn = create_db()
        self.db_conn.executescript("""
            INSERT INTO assignment_groups (type, weight) VALUES
              ('homework', 60), ('quiz', 40);
            INSERT INTO assignments (id, type, title, max_points, due_at, lock_at)
            VALUES
              ('hw1', 'homework', 'Homework 1', 100, '2026-09-23 23:59:59',
               '2026-10-01'),
              ('quiz1', 'quiz', NULL, 10, NULL, NULL);
        """)
        self.server = FakeAssignmentServer()
        self.canvas = CanvasManager.__new__(CanvasManager)
        self.canvas.db_conn = self.db_conn
        self.canvas.course = Course(
            self.server, {'id': 1, 'time_zone': 'America/New_York'})

    def tearDown(self):
        self.db_conn.close()

    def ids(self, table='assignments', key='id'):
        return {row[0]: row[1] for row in self.db_conn.execute(
            f"SELECT {key}, canvas_id FROM {table}")}

    def test_sync_creates_then_only_sends_differences(self):
        changes = self.canvas.sync_assignments()

        self.assertEqual([(c.action, c.kind, c.id) for c in changes], [
            ('create', 'assignment group', 'homework'),
            ('create', 'assignment group', 'quiz'),
            ('create', 'assignment', 'hw1'),
            ('create', 'assignment', 'quiz1'),
        ])
        self.assertEqual(self.server.writes, [
            ('POST', 'assignment_groups', {'name': 'Homework', 'group_weight': 60.0}),
            ('POST', 'assignment_groups', {'name': 'Quiz', 'group_weight': 40.0}),
            ('POST', 'assignments', {
                'name': 'hw1',
                'published': False,
                'points_possible': 100.0,
                # course time, sent as UTC
                'due_at': '2026-09-24T03:59:59Z',
                # no time: the end of the day
                'lock_at': '2026-10-02T03:59:59Z',
                'assignment_group_id': 100,
            }),
            ('POST', 'assignments', {
                'name': 'quiz1', 'published': False, 'points_possible': 10.0,
                'assignment_group_id': 101}),
        ])
        self.assertEqual(self.ids(), {'hw1': 100, 'quiz1': 101})

        self.server.writes.clear()
        self.assertEqual(self.canvas.sync_assignments(), [])

        self.db_conn.execute(
            "UPDATE assignments SET max_points = 90 WHERE id = 'hw1'")
        # set on canvas by hand: a blank cell does not clear it
        self.server.objects['assignments'][101]['due_at'] = '2026-10-01T00:00:00Z'
        changes = self.canvas.sync_assignments()
        self.assertEqual([(c.action, c.id, c.fields) for c in changes], [
            ('update', 'hw1', {'points_possible': (100.0, 90.0)})])
        self.assertEqual(self.server.writes, [
            ('PUT', 'assignments', {'points_possible': 90.0})])

    def test_dry_run_changes_nothing(self):
        changes = self.canvas.sync_assignments(dry_run=True)

        self.assertEqual(len(changes), 4)
        self.assertEqual(self.server.writes, [])
        self.assertEqual(self.ids(), {'hw1': None, 'quiz1': None})
        self.assertEqual(
            self.ids('assignment_groups', 'type'), {'homework': None, 'quiz': None})

    def test_rerun_links_what_a_failed_run_created(self):
        self.server.fail_on = 'quiz1'
        with self.assertRaisesRegex(RuntimeError, 'unavailable'):
            self.canvas.sync_assignments()
        # the workbook was not saved
        self.db_conn.execute("UPDATE assignments SET canvas_id = NULL")
        self.db_conn.execute("UPDATE assignment_groups SET canvas_id = NULL")
        self.server.fail_on = None
        self.server.writes.clear()

        changes = self.canvas.sync_assignments()

        self.assertEqual([(c.action, c.id) for c in changes], [
            ('link', 'homework'), ('link', 'quiz'), ('link', 'hw1'),
            ('create', 'quiz1')])
        self.assertEqual(len(self.server.writes), 1)

    def test_only_a_title_equal_to_the_id_is_linked(self):
        self.server.objects['assignments'].update({
            5: {'id': 5, 'course_id': 1, 'name': 'Homework 1'},
            6: {'id': 6, 'course_id': 1, 'name': 'HW1'},
        })
        self.assertEqual(self.canvas.sync_assignment('hw1').action, 'create')

        # once linked, the title no longer matters and is not changed
        id = self.ids()['hw1']
        self.server.objects['assignments'][id]['name'] = 'Pointers'
        self.assertIsNone(self.canvas.sync_assignment('hw1'))

    def test_ambiguous_title(self):
        for id in (5, 6):
            self.server.objects['assignments'][id] = {'id': id, 'name': 'hw1'}

        with self.assertRaisesRegex(CanvasError, r'2 assignments named .*: 5, 6'):
            self.canvas.sync_assignment('hw1')

    def test_create_assignment(self):
        self.canvas.create_assignment(
            'hw2', 'Homework 2', 'homework', 50, due_at=datetime(2026, 10, 7, 12))
        self.assertEqual(self.server.writes, [('POST', 'assignments', {
            'name': 'hw2', 'published': False, 'points_possible': 50.0,
            'due_at': '2026-10-07T16:00:00Z'})])

        self.server.fail_on = 'hw3'
        with self.assertRaisesRegex(RuntimeError, 'unavailable'):
            self.canvas.create_assignment('hw3', None, 'homework', 50)
        with self.assertRaises(CourseDataError):  # already exists
            self.canvas.create_assignment('hw1', None, 'homework', 50)
        with self.assertRaises(CourseDataError):  # invalid type
            self.canvas.create_assignment('hw4', None, 'homwork', 50)
        self.assertEqual(set(self.ids()), {'hw1', 'quiz1', 'hw2'})
        self.assertEqual(len(self.server.writes), 1)

    def test_deleted_on_canvas(self):
        self.canvas.sync_assignment('hw1')
        self.server.objects['assignments'].clear()

        with self.assertRaisesRegex(CanvasError, 'no longer exists'):
            self.canvas.sync_assignment('hw1')

        # deleting it catches up with canvas
        self.canvas.delete_assignment('hw1')
        self.canvas.delete_assignment('quiz1')  # never synced
        self.assertEqual(self.ids(), {})

    def test_upload_before_sync(self):
        with self.assertRaisesRegex(CourseDataError, 'not on Canvas yet'):
            self.canvas.upload_grades('hw1')


class SyncSectionsTests(unittest.TestCase):
    def setUp(self):
        self.db_conn = create_db()
        self.db_conn.executescript("""
            INSERT INTO sections (name, time, location) VALUES
              ('2026F CPE 487-A', '', ''), ('2026F CPE 487-B', '', '');
            INSERT INTO lab_sections (name, time, location) VALUES
              ('2026F CPE 487-LA', '', '');
            INSERT INTO students VALUES
              ('s1', 1, 'S', 'S', 's1@example.edu', 1, 1, 'enrolled');
        """)
        self.canvas = CanvasManager.__new__(CanvasManager)
        self.canvas.db_conn = self.db_conn

    def tearDown(self):
        self.db_conn.close()

    def rows(self):
        return [row[0] for row in self.db_conn.execute(
            "SELECT id FROM sections UNION ALL SELECT id FROM lab_sections")]

    def test_blank_ids_are_looked_up_by_name(self):
        self.canvas.course = FakeRosterCourse([], [
            FakeSection(41001, '2026F CPE 487-A', []),
            FakeSection(41002, '2026F CPE 487-B', []),
            FakeSection(41003, '2026F CPE 487-LA', []),
        ])

        self.assertEqual(len(self.canvas.sync_sections()), 3)
        self.assertEqual(self.rows(), [41001, 41002, 41003])
        self.assertEqual(tuple(self.db_conn.execute(
            "SELECT section_id, lab_section_id FROM students").fetchone()),
            (41001, 41003))
        self.assertEqual(self.canvas.sync_sections(), [])

    def test_unknown_name_changes_nothing(self):
        self.canvas.course = FakeRosterCourse(
            [], [FakeSection(41001, '2026F CPE 487-A', [])])

        with self.assertRaisesRegex(CourseDataError, "487-B.*Canvas has"):
            self.canvas.sync_sections()
        self.assertEqual(self.rows(), [1, 2, 1])


class FakeProgress:
    def __init__(self, states, message=''):
        self.states = list(states)
        self.workflow_state = self.states.pop(0)
        self.message = message

    def query(self):
        return FakeProgress(self.states, self.message)


class FakeSubmissionServer:
    """A canvasapi requester for one assignment's submissions."""

    base_url = new_quizzes_url = 'https://canvas.example'

    PATH = 'courses/1/assignments/55/submissions'

    def __init__(self, submissions=()):
        self.submissions = list(submissions)
        self.deleted = []

    def request(self, method, endpoint=None, headers=None, use_auth=True,
                _url=None, _kwargs=None, json=False, **kwargs):
        if method == 'GET' and endpoint == self.PATH:
            assert ('include[]', 'submission_comments') in _kwargs, _kwargs
            return FakeResponse(self.submissions)
        if method == 'DELETE':
            self.deleted.append(endpoint)
            raise ResourceDoesNotExist('someone else deleted it first')
        raise AssertionError((method, endpoint))


class FakeUploadAssignment(Assignment):
    def __init__(self, progress, published=True, submissions=()):
        self.server = FakeSubmissionServer(submissions)
        super().__init__(self.server, {
            'id': 55, 'course_id': 1, 'published': published,
        })
        self.progress = progress
        self.grade_data = None

    def submissions_bulk_update(self, grade_data):
        self.grade_data = grade_data
        return self.progress


def submission(user_id, score=None, comments=(), **fields):
    """Canvas submission JSON; comments are (id, author_id, text)."""
    return {
        'user_id': user_id,
        'score': score,
        'submission_comments': [
            {'id': id, 'author_id': author_id, 'comment': text}
            for id, author_id, text in comments
        ],
        **fields,
    }


def generated(text):
    return f"{text}\n\n{COMMENT_FOOTER}"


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
              (sid, assignment_id, total_score, status,
               submission_time, lateness, last_updated)
            VALUES (?, 'quiz1', ?, 'Graded', '', '', '')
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

    def upload(self, progress, submissions=(), **kwargs):
        assignment = FakeUploadAssignment(progress, submissions=submissions)
        self.canvas.course = FakeCourse(assignment)
        with patch('courseutils.canvas.sleep'):
            self.changes = self.canvas.upload_grades('quiz1', **kwargs)
        self.deleted = assignment.server.deleted
        return assignment.grade_data

    def test_upload_excuses_dropped_and_skips_ungraded(self):
        grade_data = self.upload(FakeProgress(['queued', 'completed']))

        self.assertEqual(grade_data, {
            1: {'posted_grade': 8.0,
                'text_comment': generated('Clobbered by midterm')},
            2: {'excuse': True, 'text_comment': generated('Dropped (medical)')},
        })

    def test_upload_sends_only_differences(self):
        grade_data = self.upload(FakeProgress(['completed']), [
            submission(1, 8.0, [(1, 900, generated('Clobbered by midterm'))]),
            submission(2, 5.0, [(2, 900, generated('Dropped (medical)'))]),
        ])

        self.assertEqual(grade_data, {2: {'excuse': True}})
        self.assertEqual(self.deleted, [])
        self.assertEqual(
            [(c.sid, c.old, c.new) for c in self.changes], [('s2', 5.0, EXCUSED)])

    def test_upload_does_nothing_when_canvas_is_current(self):
        grade_data = self.upload(None, [
            # the entered score is compared, not the one after Canvas's own
            # late policy. A comment from before the footer existed counts.
            submission(1, 6.0, [(1, 900, 'Clobbered by midterm\r\n')],
                       entered_score=8.0, points_deducted=2.0),
            submission(2, None, [(2, 900, generated('Dropped (medical)'))],
                       excused=True),
        ])

        self.assertIsNone(grade_data)
        self.assertEqual(self.changes, [])

    def test_upload_replaces_only_generated_comments(self):
        submissions = [
            submission(1, 8.0, [
                (1, 900, generated('Late penalty')),
                (2, 900, 'Come see me'),
                # quoted by the student
                (3, 1, generated('Late penalty')),
            ]),
            submission(2, 5.0, [(4, 900, generated('Old'))], excused=True),
        ]
        grade_data = self.upload(FakeProgress(['completed']), submissions)

        self.assertEqual(self.deleted, [
            'courses/1/assignments/55/submissions/1/comments/1',
            'courses/1/assignments/55/submissions/2/comments/4',
        ])
        self.assertEqual(grade_data[1], {
            'posted_grade': 8.0,
            'text_comment': generated('Clobbered by midterm'),
        })

        self.assertIsNone(
            self.upload(None, submissions, include_comments=False))
        self.assertEqual(self.deleted, [])

    def test_upload_deletes_comment_that_no_longer_applies(self):
        self.db_conn.execute("UPDATE grades SET comments = NULL")

        grade_data = self.upload(None, [
            submission(1, 8.0, [(1, 900, generated('Late penalty'))]),
            submission(2, excused=True),
        ])

        self.assertIsNone(grade_data)
        self.assertEqual(len(self.deleted), 1)

    def test_diff_grades_only_reads(self):
        assignment = FakeUploadAssignment(None, submissions=[
            submission(1, 7.0, [(1, 900, generated('Late penalty'))]),
        ])
        self.canvas.course = FakeCourse(assignment)

        changes = self.canvas.diff_grades('quiz1')

        self.assertEqual([(c.sid, c.old, c.new) for c in changes], [
            ('s1', 7.0, 8.0), ('s2', None, EXCUSED)])
        self.assertEqual(changes[0].stale_comment_ids, (1,))
        self.assertEqual(assignment.server.deleted, [])
        self.assertIsNone(assignment.grade_data)

    def test_diff_grades_can_include_what_only_canvas_has(self):
        self.db_conn.execute("DELETE FROM grades WHERE sid = 's2'")
        self.canvas.course = FakeCourse(FakeUploadAssignment(None, submissions=[
            submission(1, 8.0, [(1, 900, generated('Clobbered by midterm'))]),
            submission(2, 5.0),
            submission(3, excused=True),
            submission(9, 1.0),  # not in the workbook
        ]))

        self.assertEqual(self.canvas.diff_grades('quiz1'), [])
        self.assertEqual(
            [(c.sid, c.old, c.new)
             for c in self.canvas.diff_grades('quiz1', canvas_only=True)],
            [('s2', 5.0, None), ('s3', EXCUSED, None)])

    def test_unknown_assignment(self):
        with self.assertRaisesRegex(CourseUtilsError, 'no such assignment: hw9'):
            self.canvas.upload_grades('hw9')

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
              (sid, assignment_id, total_score, status,
               submission_time, lateness, last_updated)
            VALUES (?, 'quiz1', 7, 'Graded', '', '', '')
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



class FakeEnrollment:
    def __init__(self, user_id, grades=None):
        self.user_id = user_id
        if grades is not None:
            self.grades = grades


class FakeGroup:
    def __init__(self, position, assignments):
        self.position = position
        self.assignments = assignments


class FakeSubmission:
    def __init__(self, user_id, assignment_id, score, excused=False):
        self.user_id = user_id
        self.assignment_id = assignment_id
        self.score = score
        self.excused = excused


class FakeGradebookCourse:
    def __init__(self, groups, enrollments, submissions):
        self.groups = groups
        self.enrollments = enrollments
        self.submissions = submissions

    def get_assignment_groups(self, **kwargs):
        return self.groups

    def get_enrollments(self, **kwargs):
        return self.enrollments

    def get_multiple_submissions(self, **kwargs):
        return self.submissions


class FetchGradesTests(unittest.TestCase):
    def setUp(self):
        self.db_conn = create_db()
        self.db_conn.executemany("""
            INSERT INTO students
              (sid, canvas_id, sortable_name, name, email, section_id,
               lab_section_id, status)
            VALUES (?, ?, ?, ?, ?, NULL, NULL, 'enrolled')
        """, [
            ('s1', 1, 'B, Student', 'Student B', 's1@example.edu'),
            ('s2', 2, 'A, Student', 'Student A', 's2@example.edu'),
        ])
        self.canvas = CanvasManager.__new__(CanvasManager)
        self.canvas.db_conn = self.db_conn

    def tearDown(self):
        self.db_conn.close()

    def test_fetch_grades(self):
        totals = {
            'current_score': 91.5, 'current_grade': 'A-',
            'final_score': 80.25, 'final_grade': 'B-',
            'unposted_current_score': 92.0, 'unposted_final_score': 81.0,
            'html_url': 'https://canvas.example/grades',
        }
        self.canvas.course = FakeGradebookCourse(
            groups=[
                FakeGroup(2, [{'id': 30, 'name': 'Exam 1', 'position': 1}]),
                FakeGroup(1, [
                    {'id': 11, 'name': 'Quiz', 'position': 2},
                    {'id': 10, 'name': 'Quiz', 'position': 1},
                    {'id': 20, 'name': 'HW 1', 'position': 3},
                ]),
            ],
            enrollments=[
                FakeEnrollment(1, totals),
                # second section of a cross-listed student
                FakeEnrollment(1, {'current_score': 0}),
                # no grades yet
                FakeEnrollment(2),
                # not in the local students table
                FakeEnrollment(3, totals),
            ],
            submissions=[
                FakeSubmission(1, 10, 8.0),
                FakeSubmission(1, 11, None, excused=True),
                FakeSubmission(1, 30, 45.5),
                FakeSubmission(3, 10, 9.0),
                # assignment not in any group
                FakeSubmission(1, 99, 1.0),
            ],
        )

        rows = self.canvas.fetch_grades()

        self.assertEqual([r['sid'] for r in rows], ['s2', 's1'])
        self.assertEqual(list(rows[1]), [
            'sid', 'canvas_id', 'name', 'sortable_name', 'email', 'status',
            'Quiz (10)', 'Quiz (11)', 'HW 1', 'Exam 1',
            'current_score', 'current_grade', 'final_score', 'final_grade',
            'unposted_current_score', 'unposted_final_score',
        ])
        self.assertEqual(rows[1]['Quiz (10)'], 8.0)
        self.assertEqual(rows[1]['Quiz (11)'], 'EX')
        self.assertIsNone(rows[1]['HW 1'])
        self.assertEqual(rows[1]['Exam 1'], 45.5)
        self.assertEqual(rows[1]['final_grade'], 'B-')
        self.assertEqual(rows[1]['email'], 's1@example.edu')
        self.assertEqual(rows[0]['Quiz (10)'], None)
        self.assertIsNone(rows[0]['current_score'])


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

    def test_pull_students_without_sections(self):
        self.db_conn.execute("DELETE FROM sections")
        self.db_conn.execute("DELETE FROM lab_sections")
        self.canvas.course = FakeRosterCourse(
            [FakeUser(1, 's1', 's1@example.edu', [enrollment(10)])], [])

        with self.assertRaisesRegex(CourseDataError, 'no sections'):
            self.canvas.pull_students()
